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
emby_logger = categorized("emby")

LTX_CONFIG_FILE = os.path.join(app_config.CONFIG_DIR, "ltx.json")
LTX_STATE_FILE = os.path.join(app_config.CONFIG_DIR, "ltx_state.json")

# 状态文件最多保留多少条番号记录（超出按 updated_at 淘汰）。
# 只是防失控的安全阀：曾经设成 3000，媒体库超过 3000 部时会把多出来的
# 番号悄悄淘汰掉（候选「全部」卡在 3000，增量扫描还会反复把它们当新条目）。
# 已从 Emby 删除的条目由「Emby 定时刷新」负责清理，不靠这里淘汰。
MAX_STATE_ITEMS = 200000

MODE_LABELS = {
    "none": "暂无资源扫描",
    "refresh": "Emby 刷新",
}


def item_matches_tab(it: dict, only: str) -> bool:
    """统一判定候选条目是否属于指定筛选标签（供列表、计数与按标签扫描共用）。"""
    tab = str(only or "").strip().lower()
    if not tab:
        return True
    is_ltx = bool(it.get("is_ltx"))
    dl_state = it.get("download_state")
    src_state = it.get("source_state")
    if tab == "todo":
        return (not is_ltx) and dl_state != "submitted" and src_state == "found"
    if tab == "none":
        return (not is_ltx) and dl_state != "submitted" and src_state == "none"
    if tab == "submitted":
        return dl_state in ("submitted", "dry_run")
    if tab == "failed":
        return dl_state == "failed"
    if tab == "already":
        return is_ltx
    # 兼容旧查询参数
    if tab == "pending":
        return not is_ltx
    if tab == "found":
        return src_state == "found"
    return True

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
    # 纯访问令牌模式手动下载目标（留空则走 JWT 按 AVDB 规则下载）
    "AVDB_DOWNLOADER": "",
    "AVDB_SAVE_PATH": "",
    # 取链前最小体积门槛（GB，0 = 不限；定时/批量自动取链跳过低于此值的已知体积原帖）
    "AVDB_EXTRACT_MIN_SIZE_GB": 0.0,
    # 「已经是 LTX 版」的判定关键字（文件名 / Emby 标签 / avdb 来源，不分大小写）
    "MARK_KEYWORDS": ["ltx"],
    # 启用的 avdb 资源板块及下载优先级（顺序即优先级，留空 = 不限板块）
    "SECTIONS": [],
    # 旧版字段（保留无损读写以兼容老配置，主链路已切换为 SECTIONS）
    "SOURCE_SITES": ["ltx", "ltxjav"],
    "SITE_PRIORITY": ["ltx", "ltxjav", "ftav"],
    # 单次最多提交多少个下载（防止一次把 115 打爆）
    "MAX_PER_RUN": 30,
    # 模拟运行：只扫描匹配、不真正提交下载
    "DRY_RUN": True,
    # 默认跳过 Avdb 待提取链接（link_pending），开启后定时补全与批量下载自动调用 Avdb 提取链接
    "AVDB_AUTO_EXTRACT": False,
    # Emby 定时刷新计划（cron，空 = 关闭）：同步媒体库条目 + 海报缓存，不查 avdb、不下载
    "EMBY_REFRESH_CRON": "",
    # LTXLib（ltxlib.dpdns.org）兜底来源（仅在 avdb 无资源时启用，默认关闭）
    "LTXLIB_FALLBACK_ENABLED": False,
    "LTXLIB_BASE": "https://ltxlib.dpdns.org",
    "LTXLIB_PROXY": "",
    "LTXLIB_COOKIE": "",
    "LTXLIB_CD2_OFFLINE_DIR": "",
    "LTXLIB_CD2_BASE": "",
    "LTXLIB_CD2_USER": "",
    "LTXLIB_CD2_PASS": "",
    "LTXLIB_CD2_TOKEN": "",
    "LTXLIB_GAP": 1.0,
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


def _norm_sections(raw) -> list[str]:
    """规范化板块列表：保留原始大小写、按小写去重、严格保持选择顺序，允许为空。"""
    if isinstance(raw, str):
        raw = raw.replace("，", ",").replace("、", ",").replace("\n", ",").split(",")
    if not isinstance(raw, (list, tuple)):
        return []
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
    return out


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


# ---------------------------------------------------------------------------
# cron 表达式（标准 5 段：分 时 日 月 周）
# ---------------------------------------------------------------------------
# 支持：``*``、``*/n``、``a``、``a-b``、``a-b/n``、逗号列表、月份/星期英文缩写，
# 以及 ``@hourly`` / ``@daily`` / ``@weekly`` / ``@monthly`` / ``@yearly`` 简写。
# 星期：0 与 7 都表示周日；「日」和「周」同时受限时按传统 cron 取「或」。
_CRON_ALIASES = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
}
_CRON_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_CRON_DOWS = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}


def _cron_one(token: str, lo: int, hi: int, names: dict | None) -> tuple[int | None, str]:
    token = (token or "").strip().lower()
    if not token:
        return None, "存在空项"
    if names and token in names:
        return names[token], ""
    if not token.isdigit():
        return None, f"无法识别「{token}」"
    value = int(token)
    if value < lo or value > hi:
        return None, f"{value} 超出 {lo}-{hi}"
    return value, ""


def _cron_field(text: str, lo: int, hi: int, names: dict | None = None) -> tuple[set[int] | None, str]:
    """解析单个 cron 字段，返回 ``(取值集合, 错误)``；出错时集合为 None。"""
    text = (text or "").strip().lower()
    if not text:
        return None, "字段为空"

    values: set[int] = set()
    for part in text.split(","):
        part = part.strip()
        if not part:
            return None, "存在空项"
        step = 1
        if "/" in part:
            part, step_text = part.split("/", 1)
            if not step_text.isdigit() or int(step_text) <= 0:
                return None, f"步长「{step_text}」不合法"
            step = int(step_text)
        if part == "*":
            start, end = lo, hi
        elif "-" in part:
            left, right = part.split("-", 1)
            start, err = _cron_one(left, lo, hi, names)
            if err:
                return None, err
            end, err = _cron_one(right, lo, hi, names)
            if err:
                return None, err
            if start > end:
                return None, f"范围「{part}」起点大于终点"
        else:
            value, err = _cron_one(part, lo, hi, names)
            if err:
                return None, err
            start, end = value, (hi if step > 1 else value)
        values.update(range(start, end + 1, step))

    if not values:
        return None, "没有有效取值"
    return values, ""


def cron_parse(expr: str) -> tuple[dict | None, str]:
    """解析 cron 表达式，返回 ``(规格, 错误)``。"""
    text = str(expr or "").strip()
    if not text:
        return None, "表达式为空"
    text = _CRON_ALIASES.get(text.lower(), text)
    parts = text.split()
    if len(parts) == 6:
        # 兼容 Quartz 风格的「秒 分 时 日 月 周」，秒位直接忽略
        parts = parts[1:]
    if len(parts) != 5:
        return None, f"需要 5 段（分 时 日 月 周），当前 {len(parts)} 段"

    spec: dict = {}
    for name, field, lo, hi, names in (
        ("minute", parts[0], 0, 59, None),
        ("hour", parts[1], 0, 23, None),
        ("dom", parts[2], 1, 31, None),
        ("month", parts[3], 1, 12, _CRON_MONTHS),
        ("dow", parts[4], 0, 7, _CRON_DOWS),
    ):
        values, err = _cron_field(field, lo, hi, names)
        if err:
            return None, f"{name}: {err}"
        spec[name] = values

    if 7 in spec["dow"]:
        spec["dow"].discard(7)
        spec["dow"].add(0)
    spec["dom_any"] = len(spec["dom"]) >= 31
    spec["dow_any"] = len(spec["dow"]) >= 7
    return spec, ""


def cron_valid(expr: str) -> tuple[bool, str]:
    spec, err = cron_parse(expr)
    return (spec is not None), err


def _cron_day_ok(spec: dict, w: time.struct_time) -> bool:
    if w.tm_mon not in spec["month"]:
        return False
    if spec["dom_any"] and spec["dow_any"]:
        return True
    dom_ok = w.tm_mday in spec["dom"]
    dow_ok = ((w.tm_wday + 1) % 7) in spec["dow"]
    if spec["dom_any"]:
        return dow_ok
    if spec["dow_any"]:
        return dom_ok
    return dom_ok or dow_ok


def _spec_match(spec: dict, when: time.struct_time) -> bool:
    if when.tm_min not in spec["minute"] or when.tm_hour not in spec["hour"]:
        return False
    return _cron_day_ok(spec, when)


def cron_match(expr: str, when: time.struct_time | None = None) -> bool:
    """判断某个时刻是否命中表达式。"""
    spec, _err = cron_parse(expr)
    if not spec:
        return False
    return _spec_match(spec, when or time.localtime())


def cron_next(expr: str, after: float | None = None, limit_days: int = 400) -> float:
    """返回下一次命中的时间戳；400 天内都不命中返回 0。"""
    spec, _err = cron_parse(expr)
    if not spec:
        return 0.0
    base = int((after if after is not None else time.time()) // 60) * 60 + 60
    now = time.localtime(base)
    day0 = base - (now.tm_hour * 3600 + now.tm_min * 60 + now.tm_sec)
    hours = sorted(spec["hour"])
    minutes = sorted(spec["minute"])
    for day in range(limit_days + 1):
        ts_day = day0 + day * 86400
        if not _cron_day_ok(spec, time.localtime(ts_day)):
            continue
        for hh in hours:
            for mm in minutes:
                ts = ts_day + hh * 3600 + mm * 60
                if ts >= base:
                    return float(ts)
    return 0.0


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

    cron_none = str(raw.get("cron_none") or "").strip()

    if "sections" in raw and raw.get("sections") is not None:
        sections = _norm_sections(raw.get("sections"))
    elif str(raw.get("section") or "").strip():
        sections = _norm_sections(raw.get("section"))
    else:
        sections = []

    return {
        "id": lib_id,
        "name": str(raw.get("name") or lib_id).strip(),
        "enabled": bool(raw.get("enabled", True)),
        "judge": judge,
        "sites": _norm_sites(raw.get("sites")),
        "sections": sections,
        "section": sections[0] if len(sections) == 1 else "",
        "max_per_run": max_per_run,
        # 暂无资源扫描 cron（空 = 关闭）。
        # 老配置里的 cron_full / cron_incr 不自动迁入，避免升级后按旧高频 cron 误扫整批暂无资源影片。
        "cron_none": cron_none,
        # 单媒体库 LTXLib 兜底开关（默认 True，需与全局总开关同时开启才生效）
        "ltxlib_fallback": bool(raw.get("ltxlib_fallback", True)),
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
    out["AVDB_DOWNLOADER"] = str(out.get("AVDB_DOWNLOADER") or "").strip()
    out["AVDB_SAVE_PATH"] = str(out.get("AVDB_SAVE_PATH") or "").strip()
    try:
        min_gb_raw = out.get("AVDB_EXTRACT_MIN_SIZE_GB")
        min_gb_val = 0.0 if min_gb_raw is None or str(min_gb_raw).strip() == "" else float(min_gb_raw)
        out["AVDB_EXTRACT_MIN_SIZE_GB"] = max(0.0, min(200.0, round(min_gb_val, 3)))
    except (TypeError, ValueError):
        out["AVDB_EXTRACT_MIN_SIZE_GB"] = 0.0

    out["MARK_KEYWORDS"] = _norm_keywords(out.get("MARK_KEYWORDS"))
    out["SECTIONS"] = _norm_sections(out.get("SECTIONS"))
    out["SOURCE_SITES"] = _norm_sites(out.get("SOURCE_SITES"))
    out["SITE_PRIORITY"] = _norm_sites(out.get("SITE_PRIORITY"), "SITE_PRIORITY")

    try:
        out["MAX_PER_RUN"] = max(1, min(500, int(out.get("MAX_PER_RUN") or 30)))
    except (TypeError, ValueError):
        out["MAX_PER_RUN"] = 30
    out["DRY_RUN"] = bool(out.get("DRY_RUN", True))
    out["AVDB_AUTO_EXTRACT"] = bool(out.get("AVDB_AUTO_EXTRACT", False))
    out["EMBY_REFRESH_CRON"] = str(out.get("EMBY_REFRESH_CRON") or "").strip()

    # LTXLib 兜底配置规范化
    out["LTXLIB_FALLBACK_ENABLED"] = bool(out.get("LTXLIB_FALLBACK_ENABLED", False))
    out["LTXLIB_BASE"] = (
        str(out.get("LTXLIB_BASE") or "").strip().rstrip("/")
        or DEFAULT_LTX_CONFIG["LTXLIB_BASE"]
    )
    out["LTXLIB_PROXY"] = str(out.get("LTXLIB_PROXY") or "").strip()
    out["LTXLIB_COOKIE"] = str(out.get("LTXLIB_COOKIE") or "").strip()
    # 兼容老配置：已精简移除 Trawl，显式丢弃残留字段
    out.pop("TRAWL_BASE", None)
    out.pop("TRAWL_API_KEY", None)
    out["LTXLIB_CD2_OFFLINE_DIR"] = str(out.get("LTXLIB_CD2_OFFLINE_DIR") or "").strip()
    out["LTXLIB_CD2_BASE"] = str(out.get("LTXLIB_CD2_BASE") or "").strip().rstrip("/")
    out["LTXLIB_CD2_USER"] = str(out.get("LTXLIB_CD2_USER") or "").strip()
    out["LTXLIB_CD2_PASS"] = str(out.get("LTXLIB_CD2_PASS") or "")
    out["LTXLIB_CD2_TOKEN"] = str(out.get("LTXLIB_CD2_TOKEN") or "").strip()
    try:
        gap_raw = out.get("LTXLIB_GAP")
        gap_val = 1.0 if gap_raw is None or str(gap_raw).strip() == "" else float(gap_raw)
        out["LTXLIB_GAP"] = max(0.0, min(10.0, gap_val))
    except (TypeError, ValueError):
        out["LTXLIB_GAP"] = 1.0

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
        old_cookie = str((_cfg or {}).get("LTXLIB_COOKIE") or "")
        cfg = normalize_ltx_config(raw)
        # cron 写错就整体拒绝：存进去只会让定时静默失效，不如当场报错
        refresh_expr = cfg.get("EMBY_REFRESH_CRON") or ""
        if refresh_expr:
            ok, err = cron_valid(refresh_expr)
            if not ok:
                return False, (
                    f"Emby 定时刷新计划 cron 无效：{err}"
                    f"（写法示例：0 4 * * * 表示每天 04:00）"
                )
        for lib in cfg.get("LIBRARIES") or []:
            expr = lib.get("cron_none") or ""
            if not expr:
                continue
            ok, err = cron_valid(expr)
            if not ok:
                return False, (
                    f"媒体库「{lib.get('name') or lib['id']}」暂无资源扫描 cron 无效：{err}"
                    f"（写法示例：0 3 * * * 表示每天 03:00）"
                )
        try:
            _atomic_write_json(LTX_CONFIG_FILE, cfg)
        except Exception as e:  # noqa: BLE001
            return False, str(e)
        _cfg = cfg
        new_cookie = str(cfg.get("LTXLIB_COOKIE") or "")
        if new_cookie != old_cookie or not new_cookie:
            st = load_state()
            if st.get("ltxlib_cookie_invalid"):
                st["ltxlib_cookie_invalid"] = {}
                save_state()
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
    for key in (
        "EMBY_KEY",
        "AVDB_TOKEN",
        "AVDB_PASS",
        "LTXLIB_COOKIE",
        "LTXLIB_CD2_PASS",
        "LTXLIB_CD2_TOKEN",
    ):
        v = str(cfg.get(key) or "")
        cfg[key] = "" if not v else ("*" * max(0, len(v) - 4) + v[-4:] if len(v) > 8 else "****")
    return cfg


# ---------------------------------------------------------------------------
# 状态（候选 / 历史 / 定时去重）
# ---------------------------------------------------------------------------
def _empty_state() -> dict:
    return {
        "items": {},
        "scans": {},
        "sched": {},
        "token": {"value": "", "at": 0},
        "refresh": {},
        "ltxlib_cookie_invalid": {},
    }


def set_ltxlib_cookie_invalid(digest: str, error: str = "") -> None:
    """记录当前 LTXLib Cookie 的运行期失效状态（按摘要绑定，避免误伤新 Cookie）。"""
    d = str(digest or "").strip()
    if not d:
        return
    with _lock:
        st = load_state()
        st["ltxlib_cookie_invalid"] = {
            "digest": d,
            "error": str(error or "").strip(),
            "at": time.time(),
        }


def clear_ltxlib_cookie_invalid() -> bool:
    """清除 LTXLib Cookie 的运行期失效状态；若此前确有记录则返回 True。"""
    with _lock:
        st = load_state()
        had = bool(st.get("ltxlib_cookie_invalid"))
        st["ltxlib_cookie_invalid"] = {}
        return had


def get_ltxlib_cookie_invalid(digest: str) -> dict:
    """若传入摘要与已记录的失效 Cookie 一致，返回该记录的浅拷贝；否则返回空字典。"""
    d = str(digest or "").strip()
    if not d:
        return {}
    with _lock:
        rec = load_state().get("ltxlib_cookie_invalid") or {}
        if isinstance(rec, dict) and str(rec.get("digest") or "") == d:
            return dict(rec)
        return {}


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


def remove_items(keys: list[str]) -> int:
    """从状态中移除指定番号，返回实际移除条数。"""
    removed = 0
    with _lock:
        items = load_state().get("items") or {}
        for k in keys:
            kk = str(k or "").strip()
            if kk and kk in items:
                items.pop(kk, None)
                removed += 1
    return removed


def set_refresh_result(**fields) -> None:
    """记录最近一次 Emby 刷新的结果（已迁至独立 emby_cache 模块）。"""
    from . import emby_cache

    emby_cache.set_refresh_result(**fields)


def refresh_result() -> dict:
    from . import emby_cache

    res = emby_cache.refresh_result()
    if res:
        return res
    # 兼容读取旧版保存在 ltx_state.json 中的 refresh 摘要
    with _lock:
        return dict(load_state().get("refresh") or {})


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


def _sched_fire(lib: dict, expr: str) -> None:
    """到点后在独立线程里跑，避免一个库跑十几分钟把调度线程堵死。"""
    name = lib.get("name") or lib.get("id")
    logger.info(f"🧩 [LTX 定时] 命中 cron「{expr}」，对媒体库「{name}」执行暂无资源扫描。")
    try:
        from . import ltx  # 惰性导入，避免循环依赖

        ltx.run_tab_scan(only="none", library_id=lib["id"], trigger="schedule")
    except Exception as e:  # noqa: BLE001
        logger.error(f"🧩 [LTX 定时] 媒体库「{name}」暂无资源扫描失败: {e}")


def _sched_fire_refresh(expr: str) -> None:
    """到点后在独立线程里同步 Emby 媒体库条目与海报缓存（不涉及 LTX 洗版）。"""
    emby_logger.info(f"📺 [Emby 定时] 命中 cron「{expr}」，开始同步媒体库影片与海报缓存。")
    try:
        from . import ltx  # 惰性导入，避免循环依赖

        ltx.refresh_emby(trigger="schedule")
    except Exception as e:  # noqa: BLE001
        emby_logger.error(f"📺 [Emby 定时] 同步失败: {e}")


def _sched_tick() -> None:
    cfg = load_ltx_config()
    libs = cfg.get("LIBRARIES") or []
    refresh_expr = str(cfg.get("EMBY_REFRESH_CRON") or "").strip()
    if not libs and not refresh_expr:
        return
    now = time.localtime()
    day = time.strftime("%Y-%m-%d", now)
    minute_key = time.strftime("%Y-%m-%dT%H:%M", now)

    st = load_state()
    sched = st.setdefault("sched", {})
    # 只保留今天的触发记录，避免状态文件无限增长
    stale = [k for k in sched if not str(sched.get(k) or "").startswith(day)]
    for k in stale:
        sched.pop(k, None)
    dirty = bool(stale)

    if refresh_expr and cfg.get("EMBY_BASE") and cfg.get("EMBY_KEY"):
        spec, _err = cron_parse(refresh_expr)
        if spec and _spec_match(spec, now):
            slot = f"__emby__|refresh|{minute_key}"
            if not sched.get(slot):
                sched[slot] = day
                dirty = True
                _sched_state["last_fire"] = f"Emby 刷新 @ {minute_key}"
                threading.Thread(
                    target=_sched_fire_refresh,
                    args=(refresh_expr,),
                    name="emby-cron-refresh",
                    daemon=True,
                ).start()

    enabled_libs = [lib for lib in libs if lib.get("enabled")]

    for lib in enabled_libs:
        expr = str(lib.get("cron_none") or "").strip()
        if not expr:
            continue
        spec, _err = cron_parse(expr)
        if not spec or not _spec_match(spec, now):
            continue
        slot = f"{lib['id']}|none|{minute_key}"
        if sched.get(slot):
            continue
        # 先占位再起线程，避免同一分钟被 tick 重复触发
        sched[slot] = day
        dirty = True
        _sched_state["last_fire"] = f"{lib.get('name') or lib['id']} none @ {minute_key}"
        threading.Thread(
            target=_sched_fire,
            args=(dict(lib), expr),
            name="ltx-cron-none",
            daemon=True,
        ).start()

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
    plans: list[tuple[str, str, str, str]] = []
    refresh_expr = str(cfg.get("EMBY_REFRESH_CRON") or "").strip()
    if refresh_expr:
        plans.append(("__emby__", "Emby 媒体库", "refresh", refresh_expr))
    for lib in cfg.get("LIBRARIES") or []:
        if not lib.get("enabled"):
            continue
        expr = str(lib.get("cron_none") or "").strip()
        if expr:
            plans.append((lib["id"], lib.get("name") or lib["id"], "none", expr))

    nexts = []
    now = time.time()
    for lib_id, lib_name, mode, expr in plans:
        ok, err = cron_valid(expr)
        item = {
            "library_id": lib_id,
            "library_name": lib_name,
            "mode": mode,
            "mode_label": MODE_LABELS.get(mode, mode),
            "cron": expr,
            "valid": ok,
            "error": err,
            "next_at": 0,
            "time": "",
            "in_minutes": 0,
        }
        if ok:
            ts = cron_next(expr, now)
            if ts:
                item["next_at"] = int(ts)
                item["time"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
                item["in_minutes"] = int(round((ts - now) / 60))
        nexts.append(item)
    # 写错的表达式排在最前面，方便一眼看到
    nexts.sort(key=lambda x: (x["valid"], x["next_at"] or 10 ** 12))
    return {
        "thread_running": bool(_sched_thread and _sched_thread.is_alive()),
        "last_tick": _sched_state.get("last_tick", 0),
        "last_fire": _sched_state.get("last_fire", ""),
        "next": nexts[:8],
    }
