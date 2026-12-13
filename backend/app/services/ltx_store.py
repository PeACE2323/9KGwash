"""LTX 洗版：配置持久化 + 候选状态 + 定时调度线程。

与投递配置一样，配置独立存于 ``/config/ltx.json``，状态存于
``/config/ltx_state.json``，不污染主 ``config.json``，便于单独备份/迁移。

本模块**不**导入 ``services.ltx``（避免循环依赖），定时任务在需要时
才惰性导入它。
"""

from __future__ import annotations

import json
import os
import threading
import time

from .. import config as app_config
from ..logging_setup import categorized

logger = categorized("ltx")

LTX_CONFIG_FILE = os.path.join(app_config.CONFIG_DIR, "ltx.json")
LTX_STATE_FILE = os.path.join(app_config.CONFIG_DIR, "ltx_state.json")

# 状态文件最多保留多少条番号记录（超出按 updated_at 淘汰）
MAX_STATE_ITEMS = 3000

# 判定策略（决定「这个条目已经是 LTX 版了吗」用哪几级判据）
JUDGE_MODES = ("path", "path+tags", "path+avdb", "all")
DEFAULT_JUDGE = "path+avdb"

DEFAULT_LTX_CONFIG = {
    # Emby 连接
    "EMBY_BASE": "",
    "EMBY_KEY": "",
    # avdb 连接：优先用长期 Token；留空且填了账号密码时自动登录换 Token
    "AVDB_BASE": "",
    "AVDB_TOKEN": "",
    "AVDB_USER": "",
    "AVDB_PASS": "",
    # 「已经是 LTX 版」的判定关键字（文件名 / Emby 标签，不分大小写）
    "MARK_KEYWORDS": ["ltx"],
    # 到 avdb 的哪些资源站里找 LTX 资源（站点枚举：ltx / ltxjav / ftav …）
    "SOURCE_SITES": ["ltx", "ltxjav"],
    # 同一个番号命中多个资源站时的下载优先级（靠前优先，未列出的排最后）
    "SITE_PRIORITY": ["ltx", "ltxjav", "ftav"],
    # 单次最多提交多少个下载（防止一次把 115 打爆）
    "MAX_PER_RUN": 30,
    # 模拟运行：只扫描匹配、不真正提交下载
    "DRY_RUN": True,
    # 每个媒体库一条策略
    "LIBRARIES": [],
}

_lock = threading.RLock()
_cfg: dict | None = None
_state: dict | None = None


# ---------------------------------------------------------------------------
# 通用：原子写
# ---------------------------------------------------------------------------
def _atomic_write_json(path: str, data, indent: int = 4) -> None:
    """临时文件 + fsync + os.replace，避免容器被强杀时留下截断文件。"""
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
        # utf-8-sig：兼容 Windows 工具写出的 BOM
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, type(default)) else default
    except Exception as e:  # noqa: BLE001
        backup = f"{path}.broken-{int(time.time())}"
        try:
            with open(path, "r", encoding="utf-8-sig") as src, open(backup, "w", encoding="utf-8") as dst:
                dst.write(src.read())
            logger.warning(f"🧩 [LTX] 状态文件解析失败: {e}，已备份为 {os.path.basename(backup)}")
        except OSError:
            logger.warning(f"🧩 [LTX] 状态文件解析失败: {e}，本次使用默认值。")
        return default


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
def _norm_keywords(raw) -> list[str]:
    if isinstance(raw, str):
        raw = raw.replace("，", ",").replace("、", ",").replace("\n", ",").split(",")
    if not isinstance(raw, (list, tuple)):
        return list(DEFAULT_LTX_CONFIG["MARK_KEYWORDS"])
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        v = str(item or "").strip()
        if not v:
            continue
        k = v.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(v)
    return out or list(DEFAULT_LTX_CONFIG["MARK_KEYWORDS"])


def _norm_sites(raw, default_key: str = "SOURCE_SITES") -> list[str]:
    if isinstance(raw, str):
        raw = raw.replace("，", ",").replace("、", ",").replace("\n", ",").split(",")
    if not isinstance(raw, (list, tuple)):
        return list(DEFAULT_LTX_CONFIG[default_key])
    out: list[str] = []
    for item in raw:
        v = str(item or "").strip().lower()
        if v and v not in out:
            out.append(v)
    return out or list(DEFAULT_LTX_CONFIG[default_key])


def _norm_times(raw) -> list[str]:
    """把定时时间归一成 ``HH:MM`` 列表（去重 + 排序）。"""
    if isinstance(raw, str):
        raw = raw.replace("，", ",").replace("、", ",").replace("\n", ",").split(",")
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    for item in raw:
        v = str(item or "").strip()
        if not v:
            continue
        parts = v.replace("：", ":").split(":")
        try:
            hh = int(parts[0])
            mm = int(parts[1]) if len(parts) > 1 else 0
        except (ValueError, IndexError):
            continue
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            continue
        t = f"{hh:02d}:{mm:02d}"
        if t not in out:
            out.append(t)
    out.sort()
    return out


def normalize_library(raw: dict, idx: int = 0) -> dict | None:
    """规范化单个媒体库策略。没有 id 的条目直接丢弃。"""
    if not isinstance(raw, dict):
        return None
    lib_id = str(raw.get("id") or raw.get("Id") or "").strip()
    if not lib_id:
        return None

    judge = str(raw.get("judge") or DEFAULT_JUDGE).strip().lower()
    if judge not in JUDGE_MODES:
        judge = DEFAULT_JUDGE

    try:
        max_per_run = int(raw.get("max_per_run") or 0)
    except (TypeError, ValueError):
        max_per_run = 0

    return {
        "id": lib_id,
        "name": str(raw.get("name") or lib_id).strip(),
        "enabled": bool(raw.get("enabled", True)),
        "judge": judge,
        "sites": _norm_sites(raw.get("sites")),
        "section": str(raw.get("section") or "").strip(),
        "auto_download": bool(raw.get("auto_download", True)),
        "max_per_run": max_per_run,
        "schedule_enabled": bool(raw.get("schedule_enabled", False)),
        "schedule_times": _norm_times(raw.get("schedule_times")),
    }


def normalize_ltx_config(raw: dict) -> dict:
    out = dict(DEFAULT_LTX_CONFIG)
    out.update(raw or {})

    out["EMBY_BASE"] = str(out.get("EMBY_BASE") or "").strip().rstrip("/")
    out["EMBY_KEY"] = str(out.get("EMBY_KEY") or "").strip()
    out["AVDB_BASE"] = str(out.get("AVDB_BASE") or "").strip().rstrip("/")
    out["AVDB_TOKEN"] = str(out.get("AVDB_TOKEN") or "").strip()
    out["AVDB_USER"] = str(out.get("AVDB_USER") or "").strip()
    out["AVDB_PASS"] = str(out.get("AVDB_PASS") or "")

    out["MARK_KEYWORDS"] = _norm_keywords(out.get("MARK_KEYWORDS"))
    out["SOURCE_SITES"] = _norm_sites(out.get("SOURCE_SITES"))
    out["SITE_PRIORITY"] = _norm_sites(out.get("SITE_PRIORITY"), "SITE_PRIORITY")

    try:
        out["MAX_PER_RUN"] = max(1, min(500, int(out.get("MAX_PER_RUN") or 30)))
    except (TypeError, ValueError):
        out["MAX_PER_RUN"] = 30
    out["DRY_RUN"] = bool(out.get("DRY_RUN", True))

    libs: list[dict] = []
    seen: set[str] = set()
    raw_libs = out.get("LIBRARIES")
    if isinstance(raw_libs, (list, tuple)):
        for idx, item in enumerate(raw_libs):
            norm = normalize_library(item, idx)
            if not norm or norm["id"] in seen:
                continue
            seen.add(norm["id"])
            libs.append(norm)
    out["LIBRARIES"] = libs
    return out


def load_ltx_config() -> dict:
    global _cfg
    with _lock:
        if _cfg is not None:
            return _cfg
        raw = _read_json(LTX_CONFIG_FILE, {})
        _cfg = normalize_ltx_config(raw)
        return _cfg


def save_ltx_config(raw: dict) -> tuple[bool, dict | str]:
    global _cfg
    with _lock:
        cfg = normalize_ltx_config(raw)
        try:
            _atomic_write_json(LTX_CONFIG_FILE, cfg)
        except Exception as e:  # noqa: BLE001
            return False, str(e)
        _cfg = cfg
        return True, cfg


def current_ltx_config() -> dict:
    return load_ltx_config()


def find_library(lib_id: str) -> dict | None:
    for lib in load_ltx_config().get("LIBRARIES") or []:
        if lib["id"] == str(lib_id):
            return dict(lib)
    return None


def masked_config() -> dict:
    """返回给前端的配置：凭据只回显尾部，避免明文回传。"""
    cfg = dict(load_ltx_config())
    for key in ("EMBY_KEY", "AVDB_TOKEN", "AVDB_PASS"):
        v = str(cfg.get(key) or "")
        cfg[key] = "" if not v else ("*" * max(0, len(v) - 4) + v[-4:] if len(v) > 8 else "****")
    return cfg


# ---------------------------------------------------------------------------
# 状态（候选 / 历史 / 定时去重）
# ---------------------------------------------------------------------------
def _empty_state() -> dict:
    return {"items": {}, "scans": {}, "sched": {}, "token": {"value": "", "at": 0}}


def load_state() -> dict:
    global _state
    with _lock:
        if _state is not None:
            return _state
        raw = _read_json(LTX_STATE_FILE, {})
        st = _empty_state()
        for key in st:
            if isinstance(raw.get(key), type(st[key])):
                st[key] = raw[key]
        _state = st
        return _state


def save_state() -> None:
    with _lock:
        st = _state or _empty_state()
        items = st.get("items") or {}
        if len(items) > MAX_STATE_ITEMS:
            keep = sorted(items.items(), key=lambda kv: kv[1].get("updated_at", 0), reverse=True)
            st["items"] = dict(keep[:MAX_STATE_ITEMS])
        try:
            _atomic_write_json(LTX_STATE_FILE, st)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"🧩 [LTX] 状态写入失败: {e}")


def upsert_item(key: str, **fields) -> dict:
    """写入/更新一条番号记录，返回最新内容。"""
    key = str(key or "").strip()
    if not key:
        return {}
    with _lock:
        st = load_state()
        items = st.setdefault("items", {})
        cur = dict(items.get(key) or {})
        cur.update({k: v for k, v in fields.items() if v is not None})
        cur["fanhao"] = key
        cur["updated_at"] = time.time()
        cur.setdefault("created_at", cur["updated_at"])
        items[key] = cur
        return dict(cur)


def get_item(key: str) -> dict:
    with _lock:
        return dict((load_state().get("items") or {}).get(str(key or "").strip()) or {})


def all_items() -> dict:
    with _lock:
        return {k: dict(v) for k, v in (load_state().get("items") or {}).items()}


def set_scan_result(lib_id: str, **fields) -> None:
    with _lock:
        st = load_state()
        cur = dict((st.get("scans") or {}).get(str(lib_id)) or {})
        cur.update(fields)
        cur["at"] = time.time()
        st.setdefault("scans", {})[str(lib_id)] = cur


def scan_result(lib_id: str) -> dict:
    with _lock:
        return dict((load_state().get("scans") or {}).get(str(lib_id)) or {})


def clear_state() -> None:
    """清空候选与扫描结果，保留 Token 缓存与定时去重记录。"""
    with _lock:
        st = load_state()
        st["items"] = {}
        st["scans"] = {}
        save_state()


def get_cached_token() -> str:
    with _lock:
        tok = load_state().get("token") or {}
        # Token 缓存 6 小时，过期后重新登录
        if tok.get("value") and (time.time() - float(tok.get("at") or 0)) < 6 * 3600:
            return str(tok["value"])
        return ""


def set_cached_token(value: str) -> None:
    with _lock:
        load_state()["token"] = {"value": str(value or ""), "at": time.time()}


# ---------------------------------------------------------------------------
# 定时调度
# ---------------------------------------------------------------------------
_sched_thread: threading.Thread | None = None
_sched_stop = threading.Event()
_sched_state = {"running": False, "last_tick": 0, "last_fire": ""}


def _sched_loop() -> None:
    logger.info("🧩 [LTX 定时] 调度线程已启动。")
    while not _sched_stop.is_set():
        try:
            _sched_tick()
        except Exception as e:  # noqa: BLE001
            logger.error(f"🧩 [LTX 定时] 调度异常: {e}")
        _sched_state["last_tick"] = time.time()
        _sched_stop.wait(20)
    _sched_state["running"] = False
    logger.info("🧩 [LTX 定时] 调度线程已停止。")


def _sched_tick() -> None:
    cfg = load_ltx_config()
    if not cfg.get("LIBRARIES"):
        return
    now = time.localtime()
    today = time.strftime("%Y-%m-%d", now)
    hhmm = time.strftime("%H:%M", now)

    st = load_state()
    sched = st.setdefault("sched", {})
    dirty = False

    for lib in cfg["LIBRARIES"]:
        if not lib.get("enabled") or not lib.get("schedule_enabled"):
            continue
        if hhmm not in (lib.get("schedule_times") or []):
            continue
        slot = f"{lib['id']}|{hhmm}"
        if sched.get(slot) == today:
            continue
        # 先占位再执行，避免 tick 重叠时重复触发
        sched[slot] = today
        dirty = True
        _sched_state["last_fire"] = f"{lib.get('name') or lib['id']} @ {hhmm}"
        logger.info(f"🧩 [LTX 定时] 触发媒体库「{lib.get('name') or lib['id']}」的定时任务（{hhmm}）。")
        try:
            from . import ltx  # 惰性导入，避免循环依赖

            ltx.run_library_task(lib["id"], trigger="schedule")
        except Exception as e:  # noqa: BLE001
            logger.error(f"🧩 [LTX 定时] 媒体库「{lib.get('name') or lib['id']}」执行失败: {e}")

    if dirty:
        save_state()


def start_scheduler() -> None:
    global _sched_thread
    with _lock:
        if _sched_thread and _sched_thread.is_alive():
            return
        _sched_stop.clear()
        _sched_thread = threading.Thread(target=_sched_loop, name="ltx-scheduler", daemon=True)
        _sched_thread.start()
        _sched_state["running"] = True


def stop_scheduler() -> None:
    _sched_stop.set()


def scheduler_status() -> dict:
    cfg = load_ltx_config()
    nexts = []
    now = time.localtime()
    today = time.strftime("%Y-%m-%d", now)
    cur_min = now.tm_hour * 60 + now.tm_min
    for lib in cfg.get("LIBRARIES") or []:
        if not lib.get("enabled") or not lib.get("schedule_enabled"):
            continue
        for t in lib.get("schedule_times") or []:
            hh, mm = t.split(":")
            mins = int(hh) * 60 + int(mm)
            # 今天还没到就今天，否则明天
            delta = mins - cur_min
            if delta <= 0:
                delta += 24 * 60
            nexts.append(
                {
                    "library_id": lib["id"],
                    "library_name": lib.get("name") or lib["id"],
                    "time": t,
                    "in_minutes": delta,
                    "today": today if mins > cur_min else "",
                }
            )
    nexts.sort(key=lambda x: x["in_minutes"])
    return {
        "thread_running": bool(_sched_thread and _sched_thread.is_alive()),
        "last_tick": _sched_state.get("last_tick", 0),
        "last_fire": _sched_state.get("last_fire", ""),
        "next": nexts[:6],
    }
