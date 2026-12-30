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
import re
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
MAX_FANHAO_RECORDS = 50000

STATUS_GROUP_MAP = {
    "processing": {"collected", "checking", "need_preview", "previewing"},
    "queued": {"queued_submit", "submitting"},
    "skipped": {"skipped_dup", "skipped_98t", "ignored"},
}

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

SECRET_KEYS = ("TG_API_HASH", "CD2_PASS", "CD2_TOKEN", "JAVDB_COOKIE", "VLM_API_KEY", "SEHUATANG_COOKIE")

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
    "BOT_REPLY_TIMEOUT": 90,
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
    "JAVDB_MAX_LINKS": 20,
    "JAVDB_COOKIE": "",
    "JAVDB_CRON": "",
    "EXCLUDE_KEYWORDS": [],
    "MIN_SIZE_GB": 0.0,
    # 色花堂（98T）搜索配置
    "SEHUATANG_BASE": "https://www.sehuatang.net",
    "SEHUATANG_COOKIE": "",
    # 风控与限速
    "STEP_DELAY_MIN": 1.5,
    "STEP_DELAY_MAX": 3.0,
    "SUBMIT_GAP_SEC": 20,
    "DAILY_LIMIT": 30,
    "DAILY_OFFLINE_LIMIT": 0,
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


def _clamp_int_zero_unlimited(value, default: int, min_pos: int, hi: int) -> int:
    """整数校验：<= 0 统一视为 0（不限制），正数限制在 [min_pos, hi]。"""
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    if v <= 0:
        return 0
    return max(min_pos, min(hi, v))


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
    out["BOT_REPLY_TIMEOUT"] = _clamp_int_zero_unlimited(out.get("BOT_REPLY_TIMEOUT"), 90, 10, 600)

    out["CD2_BASE"] = str(out.get("CD2_BASE") or "").strip().rstrip("/")
    out["CD2_USER"] = str(out.get("CD2_USER") or "").strip()
    out["CD2_PASS"] = str(out.get("CD2_PASS") or "")
    out["CD2_TOKEN"] = str(out.get("CD2_TOKEN") or "").strip()
    cd2_dir = str(out.get("CD2_OFFLINE_DIR") or "").strip().replace("\\", "/")
    if cd2_dir and not cd2_dir.startswith("/"):
        cd2_dir = "/" + cd2_dir
    out["CD2_OFFLINE_DIR"] = cd2_dir.rstrip("/") if cd2_dir != "/" else "/"
    out["AUTO_CLEAN_OFFLINE"] = bool(out.get("AUTO_CLEAN_OFFLINE", True))
    out["OFFLINE_WAIT_SECONDS"] = _clamp_int_zero_unlimited(out.get("OFFLINE_WAIT_SECONDS"), 180, 15, 1800)

    out["JAVDB_BASE"] = (str(out.get("JAVDB_BASE") or "https://javdb.com").strip().rstrip("/")) or "https://javdb.com"
    entries = _norm_str_list(out.get("JAVDB_ENTRY_URLS"), split_newline_only=True)
    out["JAVDB_ENTRY_URLS"] = entries or list(DEFAULT_SUBMIT_CONFIG["JAVDB_ENTRY_URLS"])
    out.pop("JAVDB_MAX_PAGES", None)
    out["JAVDB_MAX_LINKS"] = _clamp_int(out.get("JAVDB_MAX_LINKS"), 20, 0, 500)
    out["JAVDB_COOKIE"] = str(out.get("JAVDB_COOKIE") or "").strip()
    out["JAVDB_CRON"] = str(out.get("JAVDB_CRON") or "").strip()
    out["EXCLUDE_KEYWORDS"] = _norm_str_list(out.get("EXCLUDE_KEYWORDS"), lower=True)
    out["MIN_SIZE_GB"] = round(_clamp_float(out.get("MIN_SIZE_GB"), 0.0, 0.0, 200.0), 2)

    out["SEHUATANG_BASE"] = (
        str(out.get("SEHUATANG_BASE") or "https://www.sehuatang.net").strip().rstrip("/")
    ) or "https://www.sehuatang.net"
    out["SEHUATANG_COOKIE"] = str(out.get("SEHUATANG_COOKIE") or "").strip()

    dmin = _clamp_float(out.get("STEP_DELAY_MIN"), 1.5, 0.0, 30.0)
    dmax = _clamp_float(out.get("STEP_DELAY_MAX"), 3.0, 0.0, 60.0)
    if dmax > 0 and dmax < dmin:
        dmax = dmin
    out["STEP_DELAY_MIN"] = dmin
    out["STEP_DELAY_MAX"] = dmax
    out["SUBMIT_GAP_SEC"] = _clamp_int(out.get("SUBMIT_GAP_SEC"), 20, 0, 600)
    out["DAILY_LIMIT"] = _clamp_int(out.get("DAILY_LIMIT"), 30, 0, 500)
    out["DAILY_OFFLINE_LIMIT"] = _clamp_int(out.get("DAILY_OFFLINE_LIMIT"), 0, 0, 1000)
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
    out["has_sehuatang_cookie"] = bool(cfg.get("SEHUATANG_COOKIE"))
    return out


# ---------------------------------------------------------------------------
# 状态与队列
# ---------------------------------------------------------------------------
def _empty_state() -> dict:
    return {
        "items": {},
        "seen_javdb": {},
        "fanhao_records": {},
        "daily": {"date": time.strftime("%Y-%m-%d"), "submitted": 0, "offlined": 0},
        "paused": False,
        "circuit_reason": "",
        "sched": {},
    }


FANHAO_REASON_LABELS = {
    "submitted": "投稿成功",
    "exists": "已存在资源",
    "manual": "手动标记",
}


def norm_fanhao(code: str) -> str:
    """标准化番号（去空白并转大写），用于持久化索引与跳过比对。"""
    return re.sub(r"\s+", "", str(code or "")).upper()


def _reason_from_status(status: str, error_text: str = "") -> tuple[str, str, str]:
    s = str(status or "").strip().lower()
    if s == "submitted":
        return "submitted", FANHAO_REASON_LABELS["submitted"], "投稿成功"
    if s in ("skipped_dup", "exists"):
        detail = str(error_text or "").strip() or "发送资源链接查重返回已存在"
        return "exists", FANHAO_REASON_LABELS["exists"], detail[:200]
    if s == "manual":
        detail = str(error_text or "").strip() or "用户手动标记"
        return "manual", FANHAO_REASON_LABELS["manual"], detail[:200]
    return "", "", ""


def _sync_fanhao_record_locked(st: dict, entry: dict) -> bool:
    """仅将「投稿成功」与「已存在资源」同步到 ``fanhao_records``；返回是否发生变更。"""
    fh = norm_fanhao(entry.get("fanhao") or "")
    if not fh:
        return False
    new_status = str(entry.get("status") or "")
    if new_status not in ("submitted", "skipped_dup"):
        return False

    reason_type, reason_label, reason_detail = _reason_from_status(new_status, str(entry.get("error") or ""))
    if not reason_type:
        return False

    records = st.setdefault("fanhao_records", {})
    prev = records.get(fh) if isinstance(records.get(fh), dict) else None
    prev_reason = str(prev.get("reason_type") or "") if prev else ""
    if not prev_reason and prev:
        prev_reason, _, _ = _reason_from_status(str(prev.get("status") or ""))
    # 优先级保护：已有「投稿成功」记录不被后续「已存在资源」降级
    if prev_reason == "submitted" and reason_type == "exists":
        return False

    now_ts = float(entry.get("submitted_at") or entry.get("updated_at") or time.time()) if reason_type == "submitted" else float(entry.get("updated_at") or time.time())
    created_at = float(prev.get("created_at") or prev.get("updated_at") or now_ts) if prev else now_ts
    rec = {
        "fanhao": fh,
        "status": new_status,
        "reason_type": reason_type,
        "reason_label": reason_label,
        "reason_detail": reason_detail,
        "has_resource": True,
        "item_id": str(entry.get("id") or ""),
        "javdb_id": str(entry.get("javdb_id") or (prev.get("javdb_id") if prev else "") or ""),
        "javdb_url": str(entry.get("javdb_url") or (prev.get("javdb_url") if prev else "") or ""),
        "created_at": created_at,
        "updated_at": now_ts,
    }
    if prev == rec:
        return False
    records[fh] = rec
    return True


def _backfill_fanhao_records_locked(st: dict) -> bool:
    """启动时迁移并清理旧 ``fanhao_records``（仅保留投稿成功/已存在资源/手动标记），并回填缺失记录。"""
    changed = False
    records = st.setdefault("fanhao_records", {})

    # 1) 清理非法历史记录并补全 reason_* 字段
    for key, rec in list(records.items()):
        if not isinstance(rec, dict):
            records.pop(key, None)
            changed = True
            continue
        fh = norm_fanhao(rec.get("fanhao") or key)
        rt = str(rec.get("reason_type") or "").strip().lower()
        st_val = str(rec.get("status") or "").strip().lower()
        if rt not in FANHAO_REASON_LABELS:
            rt, rl, rd = _reason_from_status(st_val, str(rec.get("reason_detail") or rec.get("error") or ""))
        else:
            rl = FANHAO_REASON_LABELS[rt]
            rd = str(rec.get("reason_detail") or "").strip() or (
                "投稿成功" if rt == "submitted" else ("发送资源链接查重返回已存在" if rt == "exists" else "用户手动标记")
            )
        if not fh or rt not in FANHAO_REASON_LABELS:
            records.pop(key, None)
            changed = True
            continue
        mapped_status = "submitted" if rt == "submitted" else ("skipped_dup" if rt == "exists" else "manual")
        ts = float(rec.get("updated_at") or time.time())
        norm_rec = {
            "fanhao": fh,
            "status": mapped_status,
            "reason_type": rt,
            "reason_label": rl,
            "reason_detail": rd[:200],
            "has_resource": True,
            "item_id": str(rec.get("item_id") or ""),
            "javdb_id": str(rec.get("javdb_id") or ""),
            "javdb_url": str(rec.get("javdb_url") or ""),
            "created_at": float(rec.get("created_at") or ts),
            "updated_at": ts,
        }
        if key != fh:
            records.pop(key, None)
            changed = True
        if records.get(fh) != norm_rec:
            records[fh] = norm_rec
            changed = True

    # 2) 从现有 items 回填仅「投稿成功」与「已存在资源」
    for it in (st.get("items") or {}).values():
        if not isinstance(it, dict):
            continue
        if it.get("status") not in ("submitted", "skipped_dup"):
            continue
        fh = norm_fanhao(it.get("fanhao") or "")
        if not fh:
            continue
        prev = records.get(fh)
        if prev is None or (it.get("status") == "submitted" and prev.get("reason_type") != "submitted"):
            if _sync_fanhao_record_locked(st, it):
                changed = True
    return changed


def _cleanup_non_review_frames_locked(st: dict) -> bool:
    """启动时清理所有非 ``ready_review`` 条目的抽帧引用及磁盘目录（含孤儿目录）。"""
    changed = False
    keep_ids: set[str] = set()
    to_remove: list[str] = []
    for k, it in (st.get("items") or {}).items():
        if not isinstance(it, dict):
            continue
        if it.get("status") == "ready_review":
            keep_ids.add(_norm_id(k))
            continue
        if it.get("frames") or it.get("corners"):
            it["frames"] = []
            it["corners"] = []
            changed = True
        to_remove.append(_norm_id(k))
    for k in to_remove:
        remove_frames_dir(k)
    if os.path.isdir(SUBMIT_FRAMES_DIR):
        try:
            for name in os.listdir(SUBMIT_FRAMES_DIR):
                norm_name = _norm_id(name)
                if norm_name in keep_ids:
                    continue
                if norm_name and all(c in "0123456789ABCDEF" for c in norm_name):
                    remove_frames_dir(norm_name)
        except OSError:
            pass
    return changed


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
        if isinstance(raw.get("fanhao_records"), dict):
            st["fanhao_records"] = raw["fanhao_records"]
        if isinstance(raw.get("daily"), dict):
            st["daily"] = {
                "date": str(raw["daily"].get("date") or time.strftime("%Y-%m-%d")),
                "submitted": int(raw["daily"].get("submitted") or 0),
                "offlined": int(raw["daily"].get("offlined") or 0),
            }
        st["paused"] = bool(raw.get("paused", False))
        st["circuit_reason"] = str(raw.get("circuit_reason") or "")
        if isinstance(raw.get("sched"), dict):
            st["sched"] = raw["sched"]

    if not _state_loaded_once:
        _state_loaded_once = True
        dirty = _recover_interrupted_locked(st)
        if _backfill_fanhao_records_locked(st):
            dirty = True
        if _cleanup_non_review_frames_locked(st):
            dirty = True
        if dirty:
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
    fh_recs = _state.get("fanhao_records") or {}
    if len(fh_recs) > MAX_FANHAO_RECORDS:
        pairs = sorted(
            ((float(v.get("updated_at") or 0) if isinstance(v, dict) else 0.0, k) for k, v in fh_recs.items())
        )
        for _, k in pairs[: len(fh_recs) - MAX_FANHAO_RECORDS]:
            fh_recs.pop(k, None)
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
        "sehuatang_url": "",
        "sehuatang_title": "",
        "sehuatang_info": {},
        "status": "collected",
        "bot_check_text": "",
        "bot_check_msg_id": 0,
        "bot_check_submit_btn": "",
        "frames": [],
        "corners": [],
        "probe": {},
        "inspect": {},
        "decision": {
            "source": "repost",
            "watermark": "",
            "custom_watermark": "",
            "sub_type": "none",
            "sehuatang_url": "",
            "is_4k": False,
            "is_60fps": False,
            "is_cn_sub": False,
            "remark": "",
        },
        "error": "",
        "bot_reply": "",
        "priority": 0,
        "manual_override": False,
        "queued_at": 0.0,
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
        _sync_fanhao_record_locked(st, entry)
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
        _sync_fanhao_record_locked(st, entry)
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


def _match_filter(entry: dict, status: str, search: str) -> bool:
    if status:
        allowed = STATUS_GROUP_MAP.get(status)
        if allowed is not None:
            if entry.get("status") not in allowed:
                return False
        elif entry.get("status") != status:
            return False
    if search:
        hay = " ".join(
            [
                str(entry.get("fanhao") or ""),
                str(entry.get("title") or ""),
                str(entry.get("filename") or ""),
                str(entry.get("javdb_id") or ""),
                str(entry.get("id") or ""),
            ]
        ).lower()
        if search not in hay:
            return False
    return True


def _reconcile_fanhao_from_survivors_locked(
    st: dict,
    candidate_fanhaos: set[str],
    candidate_jids: set[str],
) -> int:
    """清理指定番号/javdb_id 的持久化记录；若仍有未删存活条目则保留并重算状态。"""
    if not candidate_fanhaos and not candidate_jids:
        return 0
    items = st.get("items") or {}
    survivor_by_fh: dict[str, list[dict]] = {}
    survivor_jids: set[str] = set()
    for it in items.values():
        if not isinstance(it, dict):
            continue
        fh = norm_fanhao(it.get("fanhao") or "")
        if fh and fh in candidate_fanhaos:
            survivor_by_fh.setdefault(fh, []).append(it)
        jid = str(it.get("javdb_id") or "").strip()
        if jid and jid in candidate_jids:
            survivor_jids.add(jid)

    records = st.setdefault("fanhao_records", {})
    seen = st.setdefault("seen_javdb", {})
    cleared = 0
    for fh in candidate_fanhaos:
        survivors = survivor_by_fh.get(fh)
        if survivors:
            survivors.sort(key=lambda x: float(x.get("updated_at") or x.get("created_at") or 0))
            records.pop(fh, None)
            for s in survivors:
                _sync_fanhao_record_locked(st, s)
        else:
            if fh in records:
                records.pop(fh, None)
                cleared += 1
    for jid in candidate_jids:
        if jid not in survivor_jids:
            seen.pop(jid, None)
    return cleared


def delete_item(item_id: str, *, clear_fanhao: bool = False) -> bool:
    key = _norm_id(item_id)
    if not key:
        return False
    with _lock:
        st = _ensure_state_loaded_locked()
        items = st.get("items") or {}
        removed = items.pop(key, None)
        if removed is None:
            return False
        if clear_fanhao and isinstance(removed, dict):
            fh = norm_fanhao(removed.get("fanhao") or "")
            jid = str(removed.get("javdb_id") or "").strip()
            _reconcile_fanhao_from_survivors_locked(
                st,
                {fh} if fh else set(),
                {jid} if jid else set(),
            )
        _save_state_locked()
    remove_frames_dir(key)
    return True


def _fanhao_stats_from_records(records: dict) -> dict:
    total = 0
    submitted = 0
    exists = 0
    manual = 0
    for v in (records or {}).values():
        if not isinstance(v, dict):
            continue
        rt = str(v.get("reason_type") or "").strip().lower()
        if rt not in FANHAO_REASON_LABELS:
            rt, _, _ = _reason_from_status(str(v.get("status") or ""))
        if rt == "submitted":
            submitted += 1
            total += 1
        elif rt == "exists":
            exists += 1
            total += 1
        elif rt == "manual":
            manual += 1
            total += 1
    return {
        "total": total,
        "submitted": submitted,
        "exists": exists,
        "manual": manual,
    }


def clear_items(status: str = "", search: str = "", *, clear_fanhao: bool = False) -> dict:
    """按筛选条件批量清空队列条目；``clear_fanhao=True`` 时同步清理对应番号记录与 seen_javdb。"""
    status_q = str(status or "").strip().lower()
    search_q = str(search or "").strip().lower()
    deleted_ids: list[str] = []
    cleared_fanhao = 0

    with _lock:
        st = _ensure_state_loaded_locked()
        items = st.get("items") or {}
        affected_fanhaos: set[str] = set()
        affected_jids: set[str] = set()
        for k, v in list(items.items()):
            if not isinstance(v, dict):
                continue
            if not _match_filter(v, status_q, search_q):
                continue
            deleted_ids.append(k)
            fh = norm_fanhao(v.get("fanhao") or "")
            if fh:
                affected_fanhaos.add(fh)
            jid = str(v.get("javdb_id") or "").strip()
            if jid:
                affected_jids.add(jid)
            items.pop(k, None)

        if clear_fanhao:
            records = st.setdefault("fanhao_records", {})
            seen = st.setdefault("seen_javdb", {})
            if not status_q and not search_q:
                cleared_fanhao = len(records)
                records.clear()
                seen.clear()
            else:
                for fh, rec in list(records.items()):
                    if not isinstance(rec, dict):
                        continue
                    rec_status = str(rec.get("status") or "")
                    rec_rt = str(rec.get("reason_type") or "")
                    rec_fh = str(rec.get("fanhao") or fh)
                    rec_jid = str(rec.get("javdb_id") or "").strip()
                    if status_q:
                        allowed = STATUS_GROUP_MAP.get(status_q)
                        if allowed is not None:
                            if rec_status not in allowed and not (status_q == "skipped" and rec_rt == "exists"):
                                continue
                        elif rec_status != status_q and rec_rt != status_q:
                            continue
                    if search_q:
                        hay = f"{rec_fh} {rec_jid} {rec.get('item_id') or ''} {rec.get('reason_label') or ''} {rec.get('reason_detail') or ''}".lower()
                        if search_q not in hay:
                            continue
                    affected_fanhaos.add(norm_fanhao(rec_fh))
                    if rec_jid:
                        affected_jids.add(rec_jid)
                cleared_fanhao = _reconcile_fanhao_from_survivors_locked(
                    st,
                    affected_fanhaos,
                    affected_jids,
                )

        _save_state_locked()
        cnt = _counts_from_items(items)
        fstats = _fanhao_stats_from_records(st.get("fanhao_records") or {})
        has_review_left = any(
            isinstance(v, dict) and v.get("status") == "ready_review" for v in items.values()
        )

    for k in deleted_ids:
        remove_frames_dir(k)
    if not has_review_left and os.path.isdir(SUBMIT_FRAMES_DIR):
        shutil.rmtree(SUBMIT_FRAMES_DIR, ignore_errors=True)

    return {
        "deleted": len(deleted_ids),
        "cleared_fanhao": cleared_fanhao,
        "counts": cnt,
        "fanhao_stats": fstats,
    }


def pop_next_by_status(status: str, *, manual_only: bool = False) -> dict | None:
    """取出指定状态的第一条记录（不改变状态）。

    ``queued_submit`` 按 ``(-manual_override, -priority, queued_at, created_at)`` 排序：
    手动直通（``manual_override=True``）与人工待审核插队（``priority=1``）优先于自动入队，
    同优先级先进先出。``manual_only=True`` 时仅筛选 ``manual_override=True`` 条目。
    """
    with _lock:
        st = _ensure_state_loaded_locked()
        matches = [
            v
            for v in (st.get("items") or {}).values()
            if isinstance(v, dict)
            and v.get("status") == status
            and (not manual_only or bool(v.get("manual_override")))
        ]
        if not matches:
            return None
        if status == "queued_submit":
            matches.sort(
                key=lambda x: (
                    -int(bool(x.get("manual_override"))),
                    -int(x.get("priority") or 0),
                    float(x.get("queued_at") or x.get("created_at") or 0),
                    float(x.get("created_at") or 0),
                )
            )
        else:
            matches.sort(
                key=lambda x: (
                    -int(bool(x.get("manual_override"))),
                    -int(x.get("priority") or 0),
                    float(x.get("created_at") or 0),
                )
            )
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

    with _lock:
        st = _ensure_state_loaded_locked()
        all_items = st.get("items") or {}
        cnt = _counts_from_items(all_items)
        rows = []
        for v in all_items.values():
            if not isinstance(v, dict):
                continue
            if not _match_filter(v, status, search):
                continue
            rows.append(v)

        if status == "queued":
            rows.sort(
                key=lambda x: (
                    0 if x.get("status") == "submitting" else 1,
                    -int(x.get("priority") or 0),
                    float(x.get("queued_at") or x.get("created_at") or 0),
                    float(x.get("created_at") or 0),
                )
            )
        else:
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


def get_fanhao_record(fanhao: str) -> dict | None:
    fh = norm_fanhao(fanhao)
    if not fh:
        return None
    with _lock:
        st = _ensure_state_loaded_locked()
        rec = (st.get("fanhao_records") or {}).get(fh)
        if not isinstance(rec, dict):
            return None
        return json.loads(json.dumps(rec, ensure_ascii=False))


def is_fanhao_acquired(fanhao: str) -> bool:
    """判断指定番号是否已获取过资源（用于 JavDB 自动跳过）。"""
    fh = norm_fanhao(fanhao)
    if not fh:
        return False
    with _lock:
        st = _ensure_state_loaded_locked()
        rec = (st.get("fanhao_records") or {}).get(fh)
        return bool(isinstance(rec, dict) and rec.get("has_resource", True))


def fanhao_stats() -> dict:
    with _lock:
        st = _ensure_state_loaded_locked()
        return _fanhao_stats_from_records(st.get("fanhao_records") or {})


def list_fanhao_records(
    search: str = "",
    reason_type: str = "",
    page: int = 1,
    page_size: int = 50,
) -> dict:
    """分页查询已记录番号（支持按番号/原因/详情搜索与原因类型筛选）。"""
    q = str(search or "").strip().lower()
    rt_filter = str(reason_type or "").strip().lower()
    page = max(1, int(page or 1))
    page_size = max(1, min(200, int(page_size or 50)))

    with _lock:
        st = _ensure_state_loaded_locked()
        records = st.get("fanhao_records") or {}
        stats = _fanhao_stats_from_records(records)
        rows = []
        for k, v in records.items():
            if not isinstance(v, dict):
                continue
            rt = str(v.get("reason_type") or "").strip().lower()
            if rt not in FANHAO_REASON_LABELS:
                rt, rl, rd = _reason_from_status(str(v.get("status") or ""))
            else:
                rl = str(v.get("reason_label") or FANHAO_REASON_LABELS[rt])
                rd = str(v.get("reason_detail") or "")
            if rt not in FANHAO_REASON_LABELS:
                continue
            if rt_filter and rt != rt_filter:
                continue
            fh = str(v.get("fanhao") or k)
            if q:
                hay = f"{fh} {rl} {rd} {v.get('javdb_id') or ''}".lower()
                if q not in hay:
                    continue
            row = dict(v)
            row["fanhao"] = fh
            row["reason_type"] = rt
            row["reason_label"] = rl
            row["reason_detail"] = rd
            rows.append(row)

        rows.sort(key=lambda x: float(x.get("updated_at") or x.get("created_at") or 0), reverse=True)
        total = len(rows)
        start = (page - 1) * page_size
        sliced = json.loads(json.dumps(rows[start : start + page_size], ensure_ascii=False))
        return {
            "records": sliced,
            "total": total,
            "page": page,
            "page_size": page_size,
            "stats": stats,
        }


def add_manual_fanhao_records(raw_codes, detail: str = "") -> dict:
    """手动新增一个或多个番号（支持逗号/中文逗号/换行/空格分隔）。"""
    if isinstance(raw_codes, str):
        parts = re.split(r"[\s,，、;；]+", raw_codes)
    elif isinstance(raw_codes, (list, tuple)):
        parts = []
        for item in raw_codes:
            parts.extend(re.split(r"[\s,，、;；]+", str(item or "")))
    else:
        parts = []

    codes: list[str] = []
    seen: set[str] = set()
    for p in parts:
        fh = norm_fanhao(p)
        if not fh or fh in seen:
            continue
        seen.add(fh)
        codes.append(fh)

    note = str(detail or "").strip()[:200] or "用户手动标记"
    added: list[str] = []
    updated: list[str] = []
    now = time.time()

    with _lock:
        st = _ensure_state_loaded_locked()
        records = st.setdefault("fanhao_records", {})
        for fh in codes:
            prev = records.get(fh) if isinstance(records.get(fh), dict) else None
            rec = {
                "fanhao": fh,
                "status": "manual",
                "reason_type": "manual",
                "reason_label": FANHAO_REASON_LABELS["manual"],
                "reason_detail": note,
                "has_resource": True,
                "item_id": str(prev.get("item_id") or "") if prev else "",
                "javdb_id": str(prev.get("javdb_id") or "") if prev else "",
                "javdb_url": str(prev.get("javdb_url") or "") if prev else "",
                "created_at": float(prev.get("created_at") or now) if prev else now,
                "updated_at": now,
            }
            records[fh] = rec
            if prev is None:
                added.append(fh)
            else:
                updated.append(fh)
        if codes:
            _save_state_locked()
        stats = _fanhao_stats_from_records(records)

    return {
        "added": added,
        "updated": updated,
        "count": len(added) + len(updated),
        "stats": stats,
    }


def delete_fanhao_record(fanhao: str) -> tuple[bool, dict]:
    """手动剔除指定番号记录，并清理关联的 ``seen_javdb`` 以便巡检可重新抓取。"""
    fh = norm_fanhao(fanhao)
    if not fh:
        return False, fanhao_stats()
    with _lock:
        st = _ensure_state_loaded_locked()
        records = st.get("fanhao_records") or {}
        removed = records.pop(fh, None)
        if removed is None:
            return False, _fanhao_stats_from_records(records)
        seen = st.setdefault("seen_javdb", {})
        jids: set[str] = set()
        if isinstance(removed, dict) and removed.get("javdb_id"):
            jids.add(str(removed.get("javdb_id") or "").strip())
        for it in (st.get("items") or {}).values():
            if not isinstance(it, dict):
                continue
            if norm_fanhao(it.get("fanhao") or "") == fh:
                jid = str(it.get("javdb_id") or "").strip()
                if jid:
                    jids.add(jid)
        for jid in jids:
            seen.pop(jid, None)
        _save_state_locked()
        return True, _fanhao_stats_from_records(records)


def _ensure_daily_today_locked(st: dict) -> tuple[dict, bool]:
    """确保 ``daily`` 计数器对应当天；跨天时同步清零 submitted 与 offlined。"""
    today = time.strftime("%Y-%m-%d")
    daily = st.setdefault("daily", {"date": today, "submitted": 0, "offlined": 0})
    if daily.get("date") != today:
        daily["date"] = today
        daily["submitted"] = 0
        daily["offlined"] = 0
        return daily, True
    if "offlined" not in daily:
        daily["offlined"] = 0
    if "submitted" not in daily:
        daily["submitted"] = 0
    return daily, False


def is_daily_limit_reached(cfg: dict | None = None) -> tuple[bool, int, int]:
    """返回 ``(reached, submitted_today, daily_limit)``；``daily_limit == 0`` 表示不限，跨天自动清零。"""
    conf = cfg if isinstance(cfg, dict) else current_submit_config()
    limit = _clamp_int(conf.get("DAILY_LIMIT"), 30, 0, 500)
    submitted = daily_submitted_count()
    return ((limit > 0 and submitted >= limit), submitted, limit)


def is_daily_offline_limit_reached(cfg: dict | None = None) -> tuple[bool, int, int]:
    """返回 ``(reached, offlined_today, offline_limit)``；``offline_limit == 0`` 表示不限。"""
    conf = cfg if isinstance(cfg, dict) else current_submit_config()
    limit = _clamp_int(conf.get("DAILY_OFFLINE_LIMIT"), 0, 0, 1000)
    offlined = daily_offlined_count()
    return ((limit > 0 and offlined >= limit), offlined, limit)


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


def skip_sibling_collected_by_javdb(javdb_id: str, exclude_id: str = "", reason: str = "") -> int:
    """当某部影片的首个链接确认已收录时，将同 ``javdb_id`` 的其余 ``collected`` 条目标为 ``skipped_dup``。"""
    jid = str(javdb_id or "").strip()
    if not jid:
        return 0
    excl = _norm_id(exclude_id)
    now = time.time()
    skip_reason = str(reason or "同影片首个链接已收录，自动跳过").strip()
    skipped = 0
    with _lock:
        st = _ensure_state_loaded_locked()
        items = st.get("items") or {}
        for k, entry in items.items():
            if not isinstance(entry, dict):
                continue
            if _norm_id(k) == excl:
                continue
            if str(entry.get("javdb_id") or "").strip() != jid:
                continue
            if entry.get("status") != "collected":
                continue
            entry["status"] = "skipped_dup"
            entry["error"] = skip_reason
            entry["updated_at"] = now
            _sync_fanhao_record_locked(st, entry)
            skipped += 1
        if skipped:
            _save_state_locked()
    return skipped


def daily_submitted_count() -> int:
    with _lock:
        st = _ensure_state_loaded_locked()
        daily, reset = _ensure_daily_today_locked(st)
        if reset:
            _save_state_locked()
        return int(daily.get("submitted") or 0)


def inc_daily_submitted() -> int:
    with _lock:
        st = _ensure_state_loaded_locked()
        daily, _reset = _ensure_daily_today_locked(st)
        daily["submitted"] = int(daily.get("submitted") or 0) + 1
        _save_state_locked()
        return daily["submitted"]


def daily_offlined_count() -> int:
    with _lock:
        st = _ensure_state_loaded_locked()
        daily, reset = _ensure_daily_today_locked(st)
        if reset:
            _save_state_locked()
        return int(daily.get("offlined") or 0)


def inc_daily_offlined() -> int:
    with _lock:
        st = _ensure_state_loaded_locked()
        daily, _reset = _ensure_daily_today_locked(st)
        daily["offlined"] = int(daily.get("offlined") or 0) + 1
        _save_state_locked()
        return daily["offlined"]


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

    offline_hit, offlined_cnt, offline_limit = is_daily_offline_limit_reached(cfg)
    if offline_hit:
        logger.info(
            f"📮 [投稿] 命中 cron「{expr}」，但已达今日离线上限（{offlined_cnt}/{offline_limit}），跳过本轮定时巡检。"
        )
        return
    if str(cfg.get("SUBMIT_MODE") or "manual").strip().lower() == "auto":
        limit_hit, submitted_cnt, daily_limit = is_daily_limit_reached(cfg)
        if limit_hit:
            logger.info(
                f"📮 [投稿] 命中 cron「{expr}」，但已达今日投稿上限（{submitted_cnt}/{daily_limit}），跳过本轮定时巡检。"
            )
            return

    with _lock:
        _sched_state["last_fire"] = f"JavDB 巡检 @ {minute_key}"

    logger.info(f"📮 [投稿] 命中 cron「{expr}」，开始执行 JavDB 自动巡检。")
    try:
        from . import ltx_submit_pipeline  # 惰性导入

        ltx_submit_pipeline.trigger_crawl_async(force=False, restart=True)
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
