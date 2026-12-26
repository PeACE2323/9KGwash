"""LTX 频道投稿：配置持久化 + 队列/去重状态 + 定时巡检调度线程。

配置独立存于 ``/config/ltx_submit.json``，状态存于
``/config/ltx_submit_state.json``，抽帧缓存位于
``/config/ltx_submit_frames/``，Telegram Session 位于
``/config/tg_submit.session``。

本模块**不**导入 ``tg_submitter`` / ``javdb_crawler`` / ``ltx_submit_pipeline``
（避免循环依赖），定时任务在需要时才惰性导入。
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time

from .. import config as app_config
from ..logging_setup import categorized
from . import ltx_store

logger = categorized("submit")

SUBMIT_CONFIG_FILE = os.path.join(app_config.CONFIG_DIR, "ltx_submit.json")
SUBMIT_STATE_FILE = os.path.join(app_config.CONFIG_DIR, "ltx_submit_state.json")
SUBMIT_FRAMES_DIR = os.path.join(app_config.CONFIG_DIR, "ltx_submit_frames")
TG_SESSION_BASE = os.path.join(app_config.CONFIG_DIR, "tg_submit")

# 状态条目安全上限（按 updated_at 淘汰最老的已终结条目，不淘汰活跃条目）
MAX_STATE_ITEMS = 50000
MAX_SEEN_JAVDB = 50000

VALID_STATUSES = (
    "collected",
    "checking",
    "skipped_dup",
    "need_preview",
    "previewing",
    "ready_review",
    "queued_submit",
    "skipped_98t",
    "ignored",
    "submitting",
    "submitted",
    "failed",
)

SECRET_KEYS = ("TG_API_HASH", "CD2_PASS", "CD2_TOKEN", "JAVDB_COOKIE", "VLM_API_KEY")

DEFAULT_SUBMIT_CONFIG = {
    # 定时自动巡检与自动流水线总开关（手动操作不受此开关限制，仅受 paused 熔断限制）
    "ENABLED": False,
    # 演练模式：开启时不会真正向投稿 Bot 发送确认/完成投稿
    "DRY_RUN": True,
    # 投稿模式：manual 手动审图投稿 / auto 全自动投稿（截屏识图后自动跳过 98T 或入队投稿）
    "SUBMIT_MODE": "manual",
    # 自动识图 VLM（OpenAI 兼容视觉 API，未配置时回退本地 RapidOCR）
    "VLM_API_BASE": "",
    "VLM_API_KEY": "",
    "VLM_MODEL": "",
    # Telegram Userbot 配置
    "TG_API_ID": "",
    "TG_API_HASH": "",
    "TG_BOT_USERNAME": "",
    "PROXY_URL": "",
    # CloudDrive2 配置
    "CD2_BASE": "",
    "CD2_USER": "",
    "CD2_PASS": "",
    "CD2_TOKEN": "",
    "CD2_OFFLINE_DIR": "",
    "AUTO_CLEAN_OFFLINE": True,
    "OFFLINE_WAIT_SECONDS": 180,
    # JavDB 巡检配置
    "JAVDB_BASE": "https://javdb.com",
    "JAVDB_ENTRY_URLS": ["https://javdb.com/search?from_recent=1&q=LTX"],
    "JAVDB_MAX_PAGES": 3,
    "JAVDB_COOKIE": "",
    "JAVDB_CRON": "",
    "EXCLUDE_KEYWORDS": [],
    # 风控与限速
    "STEP_DELAY_MIN": 1.5,
    "STEP_DELAY_MAX": 3.0,
    "SUBMIT_GAP_SEC": 20,
    "DAILY_LIMIT": 30,
}

_lock = threading.RLock()
_cfg: dict | None = None
_state: dict | None = None
_state_loaded_once = False

_sched_thread: threading.Thread | None = None
_sched_stop = threading.Event()
_sched_state: dict = {"running": False, "last_tick": 0.0, "last_fire": ""}


# ---------------------------------------------------------------------------
# 通用：原子读写与脱敏
# ---------------------------------------------------------------------------
def _atomic_write_json(path: str, data, indent: int = 2) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp_path = path + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=indent)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


def _read_json(path: str, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, type(default)) else default
    except Exception as e:  # noqa: BLE001
        backup = f"{path}.broken-{int(time.time())}"
        try:
            with open(path, "r", encoding="utf-8-sig") as src, open(backup, "w", encoding="utf-8") as dst:
                dst.write(src.read())
            logger.warning(f"📮 [投稿] 状态文件解析失败: {e}，已备份为 {os.path.basename(backup)}")
        except OSError:
            logger.warning(f"📮 [投稿] 状态文件解析失败: {e}，本次使用默认值。")
        return default


def mask_secret(value: str) -> str:
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= 4:
        return "*" * len(text)
    return "****" + text[-4:]


def mask_proxy_url(url: str) -> str:
    """脱敏代理 URL 中的用户名与密码，供日志或前端提示使用。"""
    text = str(url or "").strip()
    if not text or "@" not in text or "://" not in text:
        return text
    scheme, rest = text.split("://", 1)
    _creds, host = rest.rsplit("@", 1)
    return f"{scheme}://***:***@{host}"


def _norm_str_list(raw, *, lower: bool = False, split_newline_only: bool = False) -> list[str]:
    if isinstance(raw, str):
        if split_newline_only:
            parts = raw.replace("\r\n", "\n").split("\n")
        else:
            parts = raw.replace("，", ",").replace("、", ",").replace("\n", ",").split(",")
    elif isinstance(raw, (list, tuple)):
        parts = raw
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in parts:
        v = str(item or "").strip()
        if not v:
            continue
        if lower:
            v = v.lower()
        k = v.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(v)
    return out


def _clamp_int(value, default: int, lo: int, hi: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _clamp_float(value, default: float, lo: float, hi: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
def normalize_submit_config(raw: dict) -> dict:
    out = dict(DEFAULT_SUBMIT_CONFIG)
    if isinstance(raw, dict):
        out.update(raw)

    out["ENABLED"] = bool(out.get("ENABLED", False))
    out["DRY_RUN"] = bool(out.get("DRY_RUN", True))
    mode = str(out.get("SUBMIT_MODE") or "manual").strip().lower()
    out["SUBMIT_MODE"] = mode if mode in ("manual", "auto") else "manual"
    out["VLM_API_BASE"] = str(out.get("VLM_API_BASE") or "").strip().rstrip("/")
    out["VLM_API_KEY"] = str(out.get("VLM_API_KEY") or "").strip()
    out["VLM_MODEL"] = str(out.get("VLM_MODEL") or "").strip()

    out["TG_API_ID"] = str(out.get("TG_API_ID") or "").strip()
    out["TG_API_HASH"] = str(out.get("TG_API_HASH") or "").strip()
    out["TG_BOT_USERNAME"] = str(out.get("TG_BOT_USERNAME") or "").strip().lstrip("@")
    out["PROXY_URL"] = str(out.get("PROXY_URL") or "").strip()

    out["CD2_BASE"] = str(out.get("CD2_BASE") or "").strip().rstrip("/")
    out["CD2_USER"] = str(out.get("CD2_USER") or "").strip()
    out["CD2_PASS"] = str(out.get("CD2_PASS") or "")
    out["CD2_TOKEN"] = str(out.get("CD2_TOKEN") or "").strip()
    cd2_dir = str(out.get("CD2_OFFLINE_DIR") or "").strip().replace("\\", "/")
    if cd2_dir and not cd2_dir.startswith("/"):
        cd2_dir = "/" + cd2_dir
    out["CD2_OFFLINE_DIR"] = cd2_dir.rstrip("/") if cd2_dir != "/" else "/"
    out["AUTO_CLEAN_OFFLINE"] = bool(out.get("AUTO_CLEAN_OFFLINE", True))
    out["OFFLINE_WAIT_SECONDS"] = _clamp_int(out.get("OFFLINE_WAIT_SECONDS"), 180, 15, 1800)

    out["JAVDB_BASE"] = (str(out.get("JAVDB_BASE") or "https://javdb.com").strip().rstrip("/")) or "https://javdb.com"
    entries = _norm_str_list(out.get("JAVDB_ENTRY_URLS"), split_newline_only=True)
    out["JAVDB_ENTRY_URLS"] = entries or list(DEFAULT_SUBMIT_CONFIG["JAVDB_ENTRY_URLS"])
    out["JAVDB_MAX_PAGES"] = _clamp_int(out.get("JAVDB_MAX_PAGES"), 3, 1, 20)
    out["JAVDB_COOKIE"] = str(out.get("JAVDB_COOKIE") or "").strip()
    out["JAVDB_CRON"] = str(out.get("JAVDB_CRON") or "").strip()
    out["EXCLUDE_KEYWORDS"] = _norm_str_list(out.get("EXCLUDE_KEYWORDS"), lower=True)

    dmin = _clamp_float(out.get("STEP_DELAY_MIN"), 1.5, 0.0, 30.0)
    dmax = _clamp_float(out.get("STEP_DELAY_MAX"), 3.0, 0.0, 60.0)
    if dmax < dmin:
        dmax = dmin
    out["STEP_DELAY_MIN"] = dmin
    out["STEP_DELAY_MAX"] = dmax
    out["SUBMIT_GAP_SEC"] = _clamp_int(out.get("SUBMIT_GAP_SEC"), 20, 0, 600)
    out["DAILY_LIMIT"] = _clamp_int(out.get("DAILY_LIMIT"), 30, 1, 500)
    return out


def current_submit_config() -> dict:
    global _cfg
    with _lock:
        if _cfg is not None:
            return dict(_cfg)
        raw = _read_json(SUBMIT_CONFIG_FILE, {})
        _cfg = normalize_submit_config(raw)
        return dict(_cfg)


def save_submit_config(raw: dict) -> tuple[bool, dict | str]:
    global _cfg
    with _lock:
        norm = normalize_submit_config(raw)
        cron_expr = norm["JAVDB_CRON"]
        if cron_expr:
            ok, err = ltx_store.cron_valid(cron_expr)
            if not ok:
                return False, f"巡检 Cron 表达式无效: {err}"
        if norm["TG_API_ID"] and not norm["TG_API_ID"].isdigit():
            return False, "TG_API_ID 必须是纯数字"
        try:
            _atomic_write_json(SUBMIT_CONFIG_FILE, norm, indent=2)
        except Exception as e:  # noqa: BLE001
            return False, f"写入配置失败: {e}"
        _cfg = norm
        return True, dict(norm)


def masked_config() -> dict:
    cfg = current_submit_config()
    out = dict(cfg)
    for k in SECRET_KEYS:
        out[k] = mask_secret(cfg.get(k) or "")
    out["has_tg_api_hash"] = bool(cfg.get("TG_API_HASH"))
    out["has_cd2_pass"] = bool(cfg.get("CD2_PASS"))
    out["has_cd2_token"] = bool(cfg.get("CD2_TOKEN"))
    out["has_javdb_cookie"] = bool(cfg.get("JAVDB_COOKIE"))
    out["has_vlm_api_key"] = bool(cfg.get("VLM_API_KEY"))
    return out


# ---------------------------------------------------------------------------
# 状态与队列
# ---------------------------------------------------------------------------
def _empty_state() -> dict:
    return {
        "items": {},
        "seen_javdb": {},
        "daily": {"date": time.strftime("%Y-%m-%d"), "submitted": 0},
        "paused": False,
        "circuit_reason": "",
        "sched": {},
    }


def _recover_interrupted_locked(st: dict) -> bool:
    """进程重启后，复原遗留的中间态，防止重复盲投。"""
    changed = False
    items = st.get("items") or {}
    now = time.time()
    for it in items.values():
        if not isinstance(it, dict):
            continue
        status = it.get("status")
        if status == "checking":
            it["status"] = "collected"
            it["updated_at"] = now
            changed = True
        elif status == "previewing":
            it["status"] = "need_preview"
            it["updated_at"] = now
            changed = True
        elif status == "submitting":
            it["status"] = "failed"
            it["error"] = "进程重启中断，请核对频道状态后重试"
            it["updated_at"] = now
            changed = True
    return changed


def _ensure_state_loaded_locked() -> dict:
    global _state, _state_loaded_once
    if _state is not None:
        return _state
    raw = _read_json(SUBMIT_STATE_FILE, {})
    st = _empty_state()
    if isinstance(raw, dict):
        if isinstance(raw.get("items"), dict):
            st["items"] = raw["items"]
        if isinstance(raw.get("seen_javdb"), dict):
            st["seen_javdb"] = raw["seen_javdb"]
        if isinstance(raw.get("daily"), dict):
            st["daily"] = {
                "date": str(raw["daily"].get("date") or time.strftime("%Y-%m-%d")),
                "submitted": int(raw["daily"].get("submitted") or 0),
            }
        st["paused"] = bool(raw.get("paused", False))
        st["circuit_reason"] = str(raw.get("circuit_reason") or "")
        if isinstance(raw.get("sched"), dict):
            st["sched"] = raw["sched"]

    if not _state_loaded_once:
        _state_loaded_once = True
        if _recover_interrupted_locked(st):
            try:
                _atomic_write_json(SUBMIT_STATE_FILE, st, indent=2)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"📮 [投稿] 恢复中断状态写盘失败: {e}")

    _state = st
    return _state


def _save_state_locked() -> None:
    if _state is None:
        return
    # 淘汰超限的已终结条目，避免状态文件无限膨胀
    items = _state.get("items") or {}
    if len(items) > MAX_STATE_ITEMS:
        terminal = {"skipped_dup", "skipped_98t", "ignored", "submitted"}
        cands = [
            (float(v.get("updated_at") or 0), k)
            for k, v in items.items()
            if isinstance(v, dict) and v.get("status") in terminal
        ]
        cands.sort()
        for _, k in cands[: len(items) - MAX_STATE_ITEMS]:
            items.pop(k, None)
    seen = _state.get("seen_javdb") or {}
    if len(seen) > MAX_SEEN_JAVDB:
        pairs = sorted(((float(ts or 0), k) for k, ts in seen.items()))
        for _, k in pairs[: len(seen) - MAX_SEEN_JAVDB]:
            seen.pop(k, None)
    _atomic_write_json(SUBMIT_STATE_FILE, _state, indent=2)


def _norm_id(item_id: str) -> str:
    return str(item_id or "").strip().upper()


def _default_item(item_id: str) -> dict:
    now = time.time()
    return {
        "id": item_id,
        "ed2k": "",
        "filename": "",
        "raw_filename": "",
        "size": 0,
        "fanhao": "",
        "title": "",
        "javdb_id": "",
        "javdb_url": "",
        "cover_url": "",
        "status": "collected",
        "bot_check_text": "",
        "frames": [],
        "corners": [],
        "probe": {},
        "inspect": {},
        "decision": {
            "watermark": "",
            "custom_watermark": "",
            "is_4k": False,
            "is_60fps": False,
            "is_cn_sub": False,
            "remark": "",
        },
        "error": "",
        "bot_reply": "",
        "created_at": now,
        "updated_at": now,
        "submitted_at": 0.0,
    }


def upsert_item(item_id: str, **fields) -> tuple[dict, bool]:
    """写入或更新队列条目。返回 ``(item_copy, created)``。"""
    key = _norm_id(item_id)
    if not key:
        raise ValueError("item_id 不能为空")
    with _lock:
        st = _ensure_state_loaded_locked()
        items = st.setdefault("items", {})
        created = key not in items
        entry = _default_item(key) if created else dict(items[key])
        for k, v in fields.items():
            if k == "status" and v not in VALID_STATUSES:
                raise ValueError(f"非法状态: {v}")
            if k == "decision" and isinstance(v, dict):
                dec = dict(entry.get("decision") or {})
                dec.update(v)
                entry["decision"] = dec
            else:
                entry[k] = v
        entry["id"] = key
        entry["updated_at"] = time.time()
        items[key] = entry
        _save_state_locked()
        return json.loads(json.dumps(entry, ensure_ascii=False)), created


def get_item(item_id: str) -> dict | None:
    key = _norm_id(item_id)
    if not key:
        return None
    with _lock:
        st = _ensure_state_loaded_locked()
        entry = (st.get("items") or {}).get(key)
        if not isinstance(entry, dict):
            return None
        return json.loads(json.dumps(entry, ensure_ascii=False))


def update_item(item_id: str, **fields) -> dict | None:
    key = _norm_id(item_id)
    if not key:
        return None
    with _lock:
        st = _ensure_state_loaded_locked()
        items = st.get("items") or {}
        if key not in items:
            return None
        entry = dict(items[key])
        for k, v in fields.items():
            if k == "status" and v not in VALID_STATUSES:
                raise ValueError(f"非法状态: {v}")
            if k == "decision" and isinstance(v, dict):
                dec = dict(entry.get("decision") or {})
                dec.update(v)
                entry["decision"] = dec
            else:
                entry[k] = v
        entry["id"] = key
        entry["updated_at"] = time.time()
        items[key] = entry
        _save_state_locked()
        return json.loads(json.dumps(entry, ensure_ascii=False))


def remove_frames_dir(item_id: str) -> None:
    key = _norm_id(item_id)
    if not key or any(c not in "0123456789ABCDEF" for c in key):
        return
    base = os.path.realpath(SUBMIT_FRAMES_DIR)
    target = os.path.realpath(os.path.join(SUBMIT_FRAMES_DIR, key))
    if not target.startswith(base + os.sep):
        return
    shutil.rmtree(target, ignore_errors=True)


def delete_item(item_id: str) -> bool:
    key = _norm_id(item_id)
    if not key:
        return False
    with _lock:
        st = _ensure_state_loaded_locked()
        items = st.get("items") or {}
        if key not in items:
            return False
        items.pop(key, None)
        _save_state_locked()
    remove_frames_dir(key)
    return True


def pop_next_by_status(status: str) -> dict | None:
    """按 created_at 升序取出指定状态的第一条记录（不改变状态）。"""
    with _lock:
        st = _ensure_state_loaded_locked()
        matches = [
            v
            for v in (st.get("items") or {}).values()
            if isinstance(v, dict) and v.get("status") == status
        ]
        if not matches:
            return None
        matches.sort(key=lambda x: float(x.get("created_at") or 0))
        return json.loads(json.dumps(matches[0], ensure_ascii=False))


def _counts_from_items(items: dict) -> dict:
    raw = {s: 0 for s in VALID_STATUSES}
    for v in items.values():
        if not isinstance(v, dict):
            continue
        s = str(v.get("status") or "")
        if s in raw:
            raw[s] += 1
    raw["total"] = sum(raw.values())
    raw["processing"] = raw["collected"] + raw["checking"] + raw["need_preview"] + raw["previewing"]
    raw["skipped"] = raw["skipped_dup"] + raw["skipped_98t"] + raw["ignored"]
    raw["queued"] = raw["queued_submit"] + raw["submitting"]
    return raw


def counts() -> dict:
    with _lock:
        st = _ensure_state_loaded_locked()
        return _counts_from_items(st.get("items") or {})


def list_items(
    status: str = "",
    search: str = "",
    page: int = 1,
    page_size: int = 30,
) -> dict:
    status = str(status or "").strip().lower()
    search = str(search or "").strip().lower()
    page = max(1, int(page or 1))
    page_size = max(1, min(100, int(page_size or 30)))

    group_map = {
        "processing": {"collected", "checking", "need_preview", "previewing"},
        "queued": {"queued_submit", "submitting"},
        "skipped": {"skipped_dup", "skipped_98t", "ignored"},
    }

    with _lock:
        st = _ensure_state_loaded_locked()
        all_items = st.get("items") or {}
        cnt = _counts_from_items(all_items)
        rows = []
        for v in all_items.values():
            if not isinstance(v, dict):
                continue
            if status:
                allowed = group_map.get(status)
                if allowed is not None:
                    if v.get("status") not in allowed:
                        continue
                elif v.get("status") != status:
                    continue
            if search:
                hay = " ".join(
                    [
                        str(v.get("fanhao") or ""),
                        str(v.get("title") or ""),
                        str(v.get("filename") or ""),
                        str(v.get("javdb_id") or ""),
                        str(v.get("id") or ""),
                    ]
                ).lower()
                if search not in hay:
                    continue
            rows.append(v)

        rows.sort(key=lambda x: float(x.get("updated_at") or x.get("created_at") or 0), reverse=True)
        total = len(rows)
        start = (page - 1) * page_size
        sliced = json.loads(json.dumps(rows[start : start + page_size], ensure_ascii=False))
        return {
            "items": sliced,
            "total": total,
            "page": page,
            "page_size": page_size,
            "counts": cnt,
        }


def is_javdb_seen(javdb_id: str) -> bool:
    key = str(javdb_id or "").strip()
    if not key:
        return False
    with _lock:
        st = _ensure_state_loaded_locked()
        return key in (st.get("seen_javdb") or {})


def mark_javdb_seen(javdb_id: str) -> None:
    key = str(javdb_id or "").strip()
    if not key:
        return
    with _lock:
        st = _ensure_state_loaded_locked()
        st.setdefault("seen_javdb", {})[key] = time.time()
        _save_state_locked()


def daily_submitted_count() -> int:
    today = time.strftime("%Y-%m-%d")
    with _lock:
        st = _ensure_state_loaded_locked()
        daily = st.setdefault("daily", {"date": today, "submitted": 0})
        if daily.get("date") != today:
            daily["date"] = today
            daily["submitted"] = 0
            _save_state_locked()
        return int(daily.get("submitted") or 0)


def inc_daily_submitted() -> int:
    today = time.strftime("%Y-%m-%d")
    with _lock:
        st = _ensure_state_loaded_locked()
        daily = st.setdefault("daily", {"date": today, "submitted": 0})
        if daily.get("date") != today:
            daily["date"] = today
            daily["submitted"] = 0
        daily["submitted"] = int(daily.get("submitted") or 0) + 1
        _save_state_locked()
        return daily["submitted"]


def is_paused() -> tuple[bool, str]:
    with _lock:
        st = _ensure_state_loaded_locked()
        return bool(st.get("paused", False)), str(st.get("circuit_reason") or "")


def set_paused(paused: bool, reason: str = "") -> None:
    with _lock:
        st = _ensure_state_loaded_locked()
        st["paused"] = bool(paused)
        st["circuit_reason"] = str(reason or "") if paused else ""
        _save_state_locked()


def reset_store() -> None:
    """只清空内存缓存（测试切换场景用）。"""
    global _cfg, _state, _state_loaded_once
    with _lock:
        _cfg = None
        _state = None
        _state_loaded_once = False


def clear_state() -> None:
    """清空持久化队列与内存缓存（测试用）。"""
    global _state, _state_loaded_once
    with _lock:
        _state = _empty_state()
        _state_loaded_once = True
        try:
            _atomic_write_json(SUBMIT_STATE_FILE, _state, indent=2)
        except OSError:
            pass
    shutil.rmtree(SUBMIT_FRAMES_DIR, ignore_errors=True)


# ---------------------------------------------------------------------------
# 定时巡检调度线程（复用 ltx_store 的 cron 解析器）
# ---------------------------------------------------------------------------
def _sched_tick() -> None:
    cfg = current_submit_config()
    if not cfg.get("ENABLED"):
        return
    paused, _ = is_paused()
    if paused:
        return
    expr = str(cfg.get("JAVDB_CRON") or "").strip()
    if not expr:
        return
    spec, _err = ltx_store.cron_parse(expr)
    if not spec:
        return
    now = time.localtime()
    if not ltx_store._spec_match(spec, now):  # noqa: SLF001
        return
    day = time.strftime("%Y-%m-%d", now)
    minute_key = time.strftime("%Y-%m-%dT%H:%M", now)
    slot = f"javdb|{minute_key}"
    with _lock:
        st = _ensure_state_loaded_locked()
        sched = st.setdefault("sched", {})
        stale = [k for k in sched if not str(sched.get(k) or "").startswith(day)]
        for k in stale:
            sched.pop(k, None)
        if sched.get(slot):
            return
        sched[slot] = day
        _save_state_locked()
        _sched_state["last_fire"] = f"JavDB 巡检 @ {minute_key}"

    logger.info(f"📮 [投稿] 命中 cron「{expr}」，开始执行 JavDB 自动巡检。")
    try:
        from . import ltx_submit_pipeline  # 惰性导入

        ltx_submit_pipeline.trigger_crawl_async(force=False)
    except Exception as e:  # noqa: BLE001
        logger.error(f"📮 [投稿] 定时巡检触发失败: {e}")


def _sched_loop() -> None:
    if os.environ.get("XIBAN_PRINT_BANNER", "1") != "0":
        logger.info("📮 [投稿] 定时巡检线程已启动。")
    while not _sched_stop.is_set():
        try:
            _sched_tick()
        except Exception as e:  # noqa: BLE001
            logger.error(f"📮 [投稿] 定时巡检异常: {e}")
        _sched_state["last_tick"] = time.time()
        _sched_stop.wait(20)
    _sched_state["running"] = False
    if os.environ.get("XIBAN_PRINT_BANNER", "1") != "0":
        logger.info("📮 [投稿] 定时巡检线程已停止。")


def start_scheduler() -> None:
    global _sched_thread
    with _lock:
        if _sched_thread and _sched_thread.is_alive():
            return
        _sched_stop.clear()
        _sched_thread = threading.Thread(target=_sched_loop, name="ltx-submit-sched", daemon=True)
        _sched_thread.start()
        _sched_state["running"] = True


def stop_scheduler() -> None:
    _sched_stop.set()


def scheduler_status() -> dict:
    cfg = current_submit_config()
    expr = str(cfg.get("JAVDB_CRON") or "").strip()
    next_info = {}
    if expr:
        ok, err = ltx_store.cron_valid(expr)
        next_info = {"cron": expr, "valid": ok, "error": err, "next_at": 0, "time": ""}
        if ok:
            ts = ltx_store.cron_next(expr)
            if ts:
                next_info["next_at"] = int(ts)
                next_info["time"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    return {
        "thread_running": bool(_sched_thread and _sched_thread.is_alive()),
        "last_tick": _sched_state.get("last_tick", 0.0),
        "last_fire": _sched_state.get("last_fire", ""),
        "next": next_info,
    }
