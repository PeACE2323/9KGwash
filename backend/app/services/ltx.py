"""LTX 洗版：Emby 读库 → 三级判据 → avdb 查 LTX 资源 → 提交下载。

三级判据（可在每个媒体库策略里选择）：
    L1 path        文件名/路径里带关键字（默认 ``ltx``）——最稳，不依赖外部接口
    L2 tags        Emby 条目的 ``Tags`` 里带关键字
    L3 avdb        反查 avdb 的 ``articles/library-status``，看该番号的资源来源站

判定为「已经是 LTX 版」的条目直接跳过；其余进入 avdb 搜索，命中
``SOURCE_SITES``（默认 ``ltx`` / ``ltxjav``）的资源就提交下载，下载完成
后由既有的洗版/投递链路接管。

avdb 的响应体在 OpenAPI 里全部声明为 ``{}``，所以这里所有解析都必须容错：
取不到预期字段时退化为「不确定」，而不是抛异常。
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time

import requests

from .. import config
from ..logging_setup import categorized
from . import emby_cache, fanhao, ltx_store, ltxlib_client, naming, progress

logger = categorized("ltx")
emby_logger = categorized("emby")

# 单次 HTTP 超时（秒）
TIMEOUT = 20
# 两次 avdb 请求之间的间隔，避免把自建服务打满
AVDB_GAP = 0.25
# 触发 Avdb 异步取链后的轮询退避间隔（秒，与 Avdb 前端一致）
AVDB_EXTRACT_POLL_INTERVALS = (2.0, 3.0, 5.0, 8.0, 12.0, 15.0, 20.0)
# Emby 分页大小
EMBY_PAGE = 200
# 单个媒体库最多扫描多少个条目（防跑飞）
MAX_SCAN_ITEMS = 100000
# LTXLib 连续连接失败熔断阈值
LTXLIB_NET_FAIL_THRESHOLD = 8

# 协作式扫描停止信号（供手动「停止扫描」按钮即时中止）
_scan_stop_event = threading.Event()


def request_scan_stop() -> None:
    _scan_stop_event.set()


def clear_scan_stop() -> None:
    _scan_stop_event.clear()


def is_scan_stop_requested() -> bool:
    return _scan_stop_event.is_set()


def _sleep_or_stop(seconds: float) -> bool:
    """可中断休眠：返回 True 表示收到停止信号。"""
    if _scan_stop_event.is_set():
        return True
    rem = float(seconds or 0.0)
    if rem <= 0:
        return False
    while rem > 0:
        if _scan_stop_event.is_set():
            return True
        step = min(rem, 0.2)
        time.sleep(step)
        rem -= step
    return _scan_stop_event.is_set()

# Emby 条目里代表「文件路径」的字段
_PATH_KEYS = ("Path", "path")
# avdb 条目里可能表示资源站的字段名（大小写不一，统一小写比对）
_SITE_KEYS = ("website", "site", "source_site", "from_site", "site_name", "website_name", "source")
# avdb 条目里可能表示资源板块的字段名（保留原始大小写）
_SECTION_KEYS = ("section", "section_name", "category", "board", "forum", "tab")
# avdb 条目里可能表示唯一 id 的字段名
_TID_KEYS = ("tid", "id", "article_id", "Id")
# avdb 列表响应里可能包一层的键
_LIST_KEYS = ("data", "items", "list", "results", "records", "rows")


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------
def _first(d, *keys, default=None):
    if not isinstance(d, dict):
        return default
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    # 大小写不敏感兜底
    low = {str(k).lower(): v for k, v in d.items()}
    for k in keys:
        if k.lower() in low and low[k.lower()] is not None:
            return low[k.lower()]
    return default


def _as_list(payload) -> list:
    """从任意响应里挖出「对象列表」。"""
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for key in _LIST_KEYS:
        v = _first(payload, key)
        if isinstance(v, list):
            return v
    # 再深一层（data: {items: [...]}）
    for key in _LIST_KEYS:
        v = _first(payload, key)
        if isinstance(v, dict):
            for k2 in _LIST_KEYS:
                v2 = _first(v, k2)
                if isinstance(v2, list):
                    return v2
    return []


def _extract_magnet(payload) -> str:
    """从 magnets 响应里挖出第一个磁力链接。"""
    text_keys = ("magnet", "magnet_link", "magnetLink", "link", "url", "uri")

    def walk(node, depth=0):
        if depth > 5:
            return ""
        if isinstance(node, str):
            return node if node.startswith("magnet:") else ""
        if isinstance(node, list):
            for x in node:
                got = walk(x, depth + 1)
                if got:
                    return got
            return ""
        if isinstance(node, dict):
            for k in text_keys:
                v = _first(node, k)
                if isinstance(v, str) and v.startswith("magnet:"):
                    return v
            for v in node.values():
                got = walk(v, depth + 1)
                if got:
                    return got
        return ""

    return walk(payload)


def _num(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _avdb_extract_msg(payload) -> str:
    """从 avdb 响应（含嵌套 data 与 failed_items）中提取首个可读错误消息。"""
    if not isinstance(payload, dict):
        return ""
    msg_keys = ("message", "msg", "detail", "error")
    for k in msg_keys:
        v = _first(payload, k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    data = _first(payload, "data")
    if isinstance(data, dict):
        for k in msg_keys:
            v = _first(data, k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        failed_items = _first(data, "failed_items")
        if isinstance(failed_items, list):
            for it in failed_items:
                if isinstance(it, dict):
                    for k in msg_keys:
                        v = _first(it, k)
                        if isinstance(v, str) and v.strip():
                            return v.strip()
    return ""


def _avdb_check_payload(payload) -> tuple[bool, str]:
    """校验 avdb HTTP 200 JSON 的业务状态码（兼容 code / ok / success 字段）。"""
    if not isinstance(payload, dict):
        return True, ""
    code = _first(payload, "code")
    if code is not None and _num(code) not in (0, 200):
        return False, _avdb_extract_msg(payload) or f"avdb 返回错误码 {code}"
    ok_flag = _first(payload, "ok")
    if ok_flag is False:
        return False, _avdb_extract_msg(payload) or "avdb 返回失败"
    success_flag = _first(payload, "success")
    if success_flag is False:
        return False, _avdb_extract_msg(payload) or "avdb 返回失败"
    return True, ""


# ---------------------------------------------------------------------------
# 文件名 → 番号
# ---------------------------------------------------------------------------
def extract_key(filename: str) -> tuple[str, str]:
    """从文件名（可带路径）提取番号键与类型。

    返回 ``(key, kind)``：``kind`` 为 ``"jav"`` / ``"western"`` / ``""``。

    JAV 用 ``fanhao.parse_fanhao_info()`` 的**规范化番号**（与洗板用的是同一套：
    ``katu00118hhb`` -> ``KATU-118``、``MDSR-0006-2`` 保留分部号），
    欧美用 ``naming.find_western()`` 的「厂牌.日期」。
    """
    base = os.path.splitext(os.path.basename(filename or ""))[0]
    if not base:
        return "", ""

    canonical = fanhao.parse_fanhao_info(base)
    if isinstance(canonical, tuple) and canonical and canonical[0]:
        return str(canonical[0]).upper(), "jav"

    winfo = naming.find_western(base)
    if winfo and winfo.get("date"):
        key = (str(winfo.get("prefix") or "") + str(winfo["date"])).strip(" ._-")
        if key:
            return key, "western"
    return "", ""


def _item_path(item: dict) -> str:
    for key in _PATH_KEYS:
        v = _first(item, key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    # MediaSources[0].Path（部分条目顶层没有 Path）
    sources = _first(item, "MediaSources", "media_sources")
    if isinstance(sources, list) and sources:
        v = _first(sources[0], *_PATH_KEYS)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _item_tags(item: dict) -> list[str]:
    tags = _first(item, "Tags", "tags")
    if isinstance(tags, list):
        return [str(t) for t in tags if str(t).strip()]
    if isinstance(tags, str) and tags.strip():
        return [tags.strip()]
    return []


def _match_keywords(texts, keywords) -> str:
    """返回命中的关键字（不分大小写），没命中返回空串。"""
    lows = [str(k).lower() for k in keywords if str(k).strip()]
    for text in texts:
        low = str(text or "").lower()
        if not low:
            continue
        for kw in lows:
            if kw in low:
                return kw
    return ""


# ---------------------------------------------------------------------------
# Emby
# ---------------------------------------------------------------------------
def _emby_headers(cfg: dict) -> dict:
    return {"X-Emby-Token": cfg.get("EMBY_KEY", ""), "Accept": "application/json"}


def emby_libraries(cfg: dict) -> tuple[list[dict], str]:
    """列出 Emby 全部媒体库。返回 ``(libraries, error)``。"""
    base = str(cfg.get("EMBY_BASE") or "").rstrip("/")
    if not base:
        return [], "未填写 Emby 地址"
    if not cfg.get("EMBY_KEY"):
        return [], "未填写 Emby API Key"
    try:
        r = requests.get(f"{base}/Library/MediaFolders", headers=_emby_headers(cfg), timeout=TIMEOUT)
    except Exception as e:  # noqa: BLE001
        return [], f"连接失败: {e}"
    if r.status_code == 401:
        return [], "Emby API Key 无效或已过期"
    if r.status_code != 200:
        return [], f"Emby 返回状态码 {r.status_code}"
    try:
        payload = r.json()
    except Exception:  # noqa: BLE001
        return [], "Emby 返回的不是 JSON"

    out = []
    for item in _as_list(payload):
        lib_id = str(_first(item, "Id", "id") or "").strip()
        if not lib_id:
            continue
        out.append(
            {
                "id": lib_id,
                "name": str(_first(item, "Name", "name") or lib_id),
                "type": str(_first(item, "CollectionType", "collection_type") or ""),
                "locations": _first(item, "Locations", "locations") or [],
            }
        )
    out.sort(key=lambda x: x["name"])
    return out, ""


def emby_items(cfg: dict, lib_id: str) -> tuple[list[dict], str]:
    """分页拉取某个媒体库的全部影片条目。"""
    base = str(cfg.get("EMBY_BASE") or "").rstrip("/")
    fields = "Path,MediaSources,Tags,ProviderIds,ProductionYear,ParentId"
    items: list[dict] = []
    start = 0
    while start < MAX_SCAN_ITEMS:
        if _scan_stop_event.is_set():
            break
        params = {
            "ParentId": lib_id,
            "Recursive": "true",
            "IncludeItemTypes": "Movie,Video,Episode",
            "Fields": fields,
            "Limit": EMBY_PAGE,
            "StartIndex": start,
            "SortBy": "SortName",
            "SortOrder": "Ascending",
        }
        try:
            r = requests.get(f"{base}/Items", headers=_emby_headers(cfg), params=params, timeout=TIMEOUT)
        except Exception as e:  # noqa: BLE001
            return items, f"读取媒体库失败: {e}"
        if r.status_code == 401:
            return items, "Emby API Key 无效或已过期"
        if r.status_code != 200:
            return items, f"Emby 返回状态码 {r.status_code}"
        try:
            payload = r.json()
        except Exception:  # noqa: BLE001
            return items, "Emby 返回的不是 JSON"

        batch = _as_list(payload)
        if not batch:
            break
        items.extend(batch)
        if len(batch) < EMBY_PAGE:
            break
        start += EMBY_PAGE
    return items, ""


# ---------------------------------------------------------------------------
# avdb
# ---------------------------------------------------------------------------
def _avdb_base(cfg: dict) -> str:
    return str(cfg.get("AVDB_BASE") or "").rstrip("/")


_JWT_RE = re.compile(r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")


def looks_like_jwt(text: str) -> bool:
    """avdb 的 JWT 是三段式（header.payload.signature）；访问令牌不是。"""
    return bool(_JWT_RE.match(str(text or "").strip()))


def _avdb_login(base: str, user: str, pwd: str) -> tuple[bool, str, str]:
    """form 登录换 JWT。返回 (成功, token, 错误)。"""
    try:
        r = requests.post(
            f"{base}/api/v1/users/login",
            data={"username": user, "password": pwd},
            timeout=TIMEOUT,
        )
    except Exception as e:  # noqa: BLE001
        return False, "", f"avdb 登录失败: {e}"
    if r.status_code != 200:
        return False, "", f"avdb 登录返回状态码 {r.status_code}"
    try:
        payload = r.json()
    except Exception:  # noqa: BLE001
        return False, "", "avdb 登录返回的不是 JSON"

    if _num(_first(payload, "code", default=0)) not in (0, 200):
        return False, "", str(_first(payload, "message", "detail", default="avdb 登录失败"))

    data = _first(payload, "data", default=payload)
    if isinstance(data, dict) and data.get("otp_token") and not data.get("access_token"):
        return False, "", "avdb 账号开了两步验证：先在 avdb 关闭，或用浏览器登录后把 JWT 粘到 Token 框"
    token = str(
        _first(data, "access_token", "token", "accessToken", default="")
        or _first(payload, "access_token", "token", default="")
        or ""
    )
    if not token:
        return False, "", "avdb 登录成功但没拿到 access_token"
    return True, token, ""


def avdb_token(cfg: dict, force_login: bool = False) -> tuple[str, str]:
    """取 avdb 凭据（可能是 JWT，也可能是访问令牌）。

    ``/api/v1/articles/*`` 那些搜库与下载端点**只认 JWT**，访问令牌打不通，
    所以有账号密码时优先登录；登录失败或没填账号时才退回长期 Token。
    """
    base = _avdb_base(cfg)
    tok = str(cfg.get("AVDB_TOKEN") or "").strip()
    user = str(cfg.get("AVDB_USER") or "").strip()
    pwd = str(cfg.get("AVDB_PASS") or "")

    can_login = bool(base and user and pwd)
    if can_login:
        if not force_login:
            cached = ltx_store.get_cached_token()
            if cached:
                return cached, ""
        ok, token, err = _avdb_login(base, user, pwd)
        if ok:
            ltx_store.set_cached_token(token)
            logger.info("🧩 [LTX] avdb 账号登录成功，JWT 已缓存（6 小时自动续期）。")
            return token, ""
        if tok:
            logger.warning("🧩 [LTX] avdb 账号登录失败（%s），改用长期 Token。", err)
            return tok, ""
        return "", err

    if tok:
        return tok, ""
    return "", "未配置 avdb Token，也没有可用的账号密码"


def _avdb_headers(token: str) -> dict:
    token = str(token or "").strip()
    headers = {"Accept": "application/json"}
    if not token:
        return headers
    if looks_like_jwt(token):
        headers["Authorization"] = f"Bearer {token}"
        return headers
    # 访问令牌：两种标记都带上，能过哪种算哪种
    headers["X-API-Key"] = token
    headers["Authorization"] = f"Bearer {token}"
    return headers


def _avdb_api_key_headers(token: str) -> dict:
    """开放接口（含仅 X-API-Key 入口）专用单头。"""
    headers = {"Accept": "application/json"}
    tok = str(token or "").strip()
    if tok:
        headers["X-API-Key"] = tok
    return headers


def _avdb_open_headers(token: str) -> dict:
    """兼容访问令牌或 JWT 的开放接口请求头（严格单头，避免混合鉴权头干扰）。"""
    tok = str(token or "").strip()
    if not tok:
        return {"Accept": "application/json"}
    if looks_like_jwt(tok):
        return _avdb_headers(tok)
    return _avdb_api_key_headers(tok)


_SECTION_TOP_ORDER = ("LTX破解", "LTXJAV", "LTX")


def _parse_sections_payload(payload) -> list[dict]:
    """容错解析 ``GET /api/v1/articles/categories`` 响应，统一为 ``[{"name": str, "count": int | None}]``。

    对齐 avdb 前端聚合逻辑：同名板块（忽略大小写与首尾空白）累加 ``count``；
    若返回带有效计数，则按 ``LTX破解 / LTXJAV / LTX`` 置顶、其余按数量降序排列。
    """
    node = payload
    if isinstance(node, dict) and "data" in node and node["data"] is not None:
        node = node["data"]

    # 若解包后是 dict，尝试找内部的列表键
    sec_list = None
    if isinstance(node, list):
        sec_list = node
    elif isinstance(node, dict):
        for k in ("sections", "items", "list", "results", "records", "rows", "categories"):
            v = _first(node, k)
            if isinstance(v, list):
                sec_list = v
                break

    out: list[dict] = []
    by_low: dict[str, dict] = {}
    name_keys = ("section", "name", "title", "label", "value", "category", "board", "key")
    count_keys = ("count", "total", "article_count", "articles_count", "num", "size")

    def _add(name: str, count_val=None) -> None:
        n = str(name or "").strip()
        if not n:
            return
        cnt = None
        if count_val is not None and not isinstance(count_val, bool):
            try:
                cnt = int(count_val)
            except (TypeError, ValueError):
                cnt = None
        low = n.lower()
        existing = by_low.get(low)
        if existing is not None:
            if cnt is not None:
                existing["count"] = (existing["count"] + cnt) if existing["count"] is not None else cnt
            return
        entry = {"name": n, "count": cnt}
        by_low[low] = entry
        out.append(entry)

    if sec_list is not None:
        for item in sec_list:
            if isinstance(item, str):
                _add(item, None)
            elif isinstance(item, dict):
                nm = ""
                for k in name_keys:
                    v = _first(item, k)
                    if isinstance(v, str) and v.strip():
                        nm = v.strip()
                        break
                cv = None
                for k in count_keys:
                    v = _first(item, k)
                    if v is not None:
                        cv = v
                        break
                _add(nm, cv)
    elif isinstance(node, dict):
        # 情况 C：解包后是 dict 映射，如 {"LTX破解": 10185, "LTXJAV": 10120}
        skip_meta = {"code", "ok", "success", "message", "msg", "detail", "error", "total", "page", "page_size"}
        for k, v in node.items():
            ks = str(k or "").strip()
            if not ks or ks.lower() in skip_meta:
                continue
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                _add(ks, v)
            elif isinstance(v, str) and v.strip().isdigit():
                _add(ks, int(v.strip()))
            elif isinstance(v, dict):
                cv = None
                for ck in count_keys:
                    vv = _first(v, ck)
                    if vv is not None:
                        cv = vv
                        break
                if cv is not None:
                    _add(ks, cv)

    if any(x["count"] is not None for x in out):
        top_low = [s.lower() for s in _SECTION_TOP_ORDER]

        def _sort_key(entry: dict) -> tuple[int, int]:
            low = entry["name"].lower()
            pos = top_low.index(low) if low in top_low else len(top_low)
            cnt = entry["count"] if entry["count"] is not None else -1
            return (pos, -cnt)

        out.sort(key=_sort_key)

    return out


def avdb_sections(cfg: dict, token: str = "") -> tuple[list[dict], str]:
    """拉取 avdb 的全部资源板块列表（``GET /api/v1/articles/categories``）。"""
    base = _avdb_base(cfg)
    if not base:
        return [], "未填写 avdb 地址"
    if not token:
        token, tok_err = avdb_token(cfg)
        if not token:
            return [], tok_err

    can_relogin = bool(cfg.get("AVDB_USER") and cfg.get("AVDB_PASS"))
    r = None
    for attempt in range(2):
        try:
            r = requests.get(
                f"{base}/api/v1/articles/categories",
                headers=_avdb_headers(token),
                timeout=TIMEOUT,
            )
        except Exception as e:  # noqa: BLE001
            return [], f"读取板块失败: {e}"
        if r.status_code in (401, 403) and attempt == 0 and can_relogin:
            new_tok, _err = avdb_token(cfg, force_login=True)
            if new_tok and new_tok != token:
                token = new_tok
                continue
        break

    if r is None:
        return [], "读取板块失败"
    if r.status_code in (401, 403):
        if not looks_like_jwt(token):
            return [], (
                "当前为纯访问令牌模式，avdb 板块列表接口仅支持登录 JWT："
                "可直接手动输入板块名（如 LTX破解、LTXJAV），或填写 avdb 账号密码"
            )
        return [], "avdb 凭据无效或已过期（JWT 会过期，请重新登录或填账号密码）"
    if r.status_code != 200:
        return [], f"avdb 读取板块返回状态码 {r.status_code}"
    try:
        payload = r.json()
    except Exception:  # noqa: BLE001
        return [], "avdb 返回的不是 JSON"
    ok_biz, biz_err = _avdb_check_payload(payload)
    if not ok_biz:
        return [], biz_err
    return _parse_sections_payload(payload), ""


def avdb_post_torrents(
    cfg: dict, token: str, post_tid: int
) -> tuple[list[dict], str]:
    """按原帖 ID（``post_tid``）精准查询取链进度与已导出的文件列表。

    ``post_tid`` 必须单独传入，严禁与 ``num`` 或 ``keyword`` 混传。
    """
    base = _avdb_base(cfg)
    ptid = _num(post_tid)
    if not base:
        return [], "未填写 avdb 地址"
    if ptid <= 0:
        return [], "无效的 post_tid"

    can_relogin = bool(cfg.get("AVDB_USER") and cfg.get("AVDB_PASS"))
    cur_token = token
    r = None
    for attempt in range(2):
        try:
            r = requests.get(
                f"{base}/api/v1/articles/torrents",
                params={"post_tid": ptid},
                headers=_avdb_open_headers(cur_token),
                timeout=TIMEOUT,
            )
        except Exception as e:  # noqa: BLE001
            return [], f"查询 post_tid 失败: {e}"
        if r.status_code in (401, 403) and attempt == 0 and can_relogin:
            new_tok, _err = avdb_token(cfg, force_login=True)
            if new_tok and new_tok != cur_token:
                cur_token = new_tok
                continue
        break

    if r is None:
        return [], "查询 post_tid 失败"
    if r.status_code in (401, 403):
        return [], "avdb 凭据无效或已过期"
    if r.status_code != 200:
        msg = ""
        try:
            msg = _avdb_extract_msg(r.json())
        except Exception:  # noqa: BLE001
            msg = ""
        return [], (f"torrents(post_tid) 返回 {r.status_code}: {msg}" if msg else f"torrents(post_tid) 返回 {r.status_code}")
    try:
        payload = r.json()
    except Exception:  # noqa: BLE001
        return [], "avdb 返回的不是 JSON"
    ok_biz, biz_err = _avdb_check_payload(payload)
    if not ok_biz:
        return [], biz_err
    return _as_list(payload), ""


def avdb_search(
    cfg: dict,
    token: str,
    number: str,
    lib: dict | None = None,
    section: str | None = None,
) -> tuple[list[dict], str]:
    """按番号搜索 avdb，返回条目列表。

    纯访问令牌优先走开放接口 ``GET /api/v1/articles/torrents?num=...&include_pending=true``；
    若遇旧版 AVDB（404/405/501）或使用 JWT，则走 ``POST /api/v1/articles/search``。
    """
    base = _avdb_base(cfg)
    if not base:
        return [], "未填写 avdb 地址"
    sec = str(section if section is not None else ((lib or {}).get("section") or "")).strip()

    if not looks_like_jwt(token):
        try:
            rt = requests.get(
                f"{base}/api/v1/articles/torrents",
                params={"num": number, "include_pending": "true"},
                headers=_avdb_api_key_headers(token),
                timeout=TIMEOUT,
            )
        except Exception:  # noqa: BLE001
            rt = None
        if rt is not None:
            if rt.status_code in (401, 403):
                return [], "avdb 访问令牌无效或已过期"
            if rt.status_code == 200:
                try:
                    t_payload = rt.json()
                except Exception:  # noqa: BLE001
                    return [], "avdb 返回的不是 JSON"
                ok_biz, biz_err = _avdb_check_payload(t_payload)
                if not ok_biz:
                    return [], biz_err
                t_rows = _as_list(t_payload)
                if sec and any(bool(_section_of(it)) for it in t_rows):
                    sec_low = sec.lower()
                    t_rows = [it for it in t_rows if _section_of(it).lower() == sec_low]
                return t_rows, ""
            if rt.status_code not in (404, 405, 501):
                msg = ""
                try:
                    msg = _avdb_extract_msg(rt.json())
                except Exception:  # noqa: BLE001
                    msg = ""
                return [], (f"avdb 查询返回状态码 {rt.status_code}: {msg}" if msg else f"avdb 查询返回状态码 {rt.status_code}")

    body = {
        "page": 1,
        "page_size": 50,
        "number": number,
        "search_mode": "number",
        "include_resource_groups": False,
    }
    if sec:
        body["section"] = sec
    try:
        r = requests.post(
            f"{base}/api/v1/articles/search",
            json=body,
            headers=_avdb_headers(token),
            timeout=TIMEOUT,
        )
    except Exception as e:  # noqa: BLE001
        return [], f"搜索失败: {e}"
    if r.status_code in (401, 403):
        if not looks_like_jwt(token):
            return [], (
                "avdb 的 /api/v1/articles/* 只认 JWT，访问令牌不够："
                "请填 avdb 账号密码（自动登录），或浏览器登录后把 JWT 粘到 Token 框"
            )
        return [], "avdb 凭据无效或已过期（JWT 会过期，请重新登录或填账号密码）"
    if r.status_code != 200:
        return [], f"avdb 搜索返回状态码 {r.status_code}"
    try:
        payload = r.json()
    except Exception:  # noqa: BLE001
        return [], "avdb 返回的不是 JSON"
    ok_biz, biz_err = _avdb_check_payload(payload)
    if not ok_biz:
        return [], biz_err
    return _as_list(payload), ""


def _site_of(item: dict) -> str:
    """取一条 avdb 结果里的资源站名（小写）。"""
    site = ""
    for key in _SITE_KEYS:
        v = _first(item, key)
        if isinstance(v, str) and v.strip():
            site = v.strip().lower()
            break
    if not site:
        # 可能是嵌套结构 {source: {site: "ltx"}}
        src = _first(item, "resource_source", "source_info")
        if isinstance(src, dict):
            v = _first(src, *_SITE_KEYS)
            if isinstance(v, str) and v.strip():
                site = v.strip().lower()
    return site


def _section_of(item: dict) -> str:
    """取一条 avdb 结果里的资源板块名（保留原始大小写）。"""
    sec = ""
    for key in _SECTION_KEYS:
        v = _first(item, key)
        if isinstance(v, str) and v.strip():
            sec = v.strip()
            break
    if not sec:
        src = _first(item, "resource_source", "source_info")
        if isinstance(src, dict):
            v = _first(src, *_SECTION_KEYS)
            if isinstance(v, str) and v.strip():
                sec = v.strip()
    return sec


def _section_rank(section: str, sections: list[str]) -> float:
    """板块优先级排序名次：精确匹配（忽略大小写），靠前优先，未命中排最后。"""
    s = str(section or "").strip().lower()
    if not s:
        return len(sections) + 1
    for idx, target in enumerate(sections):
        if s == str(target or "").strip().lower():
            return float(idx)
    return len(sections) + 1


# avdb 条目里可能表示资源体积的字段名（大小写不一，按顺序探测）
_SIZE_KEYS = (
    "size",
    "file_size",
    "filesize",
    "fileSize",
    "size_bytes",
    "sizeBytes",
    "bytes",
    "byte_size",
    "total_size",
    "totalSize",
    "total_size_bytes",
    "totalSizeBytes",
    "total_size_gb",
    "totalSizeGB",
    "announced_size",
    "announcedSize",
    "announced_size_bytes",
    "announcedSizeBytes",
    "announced_size_gb",
    "announcedSizeGB",
    "jasna_size",
    "jasnaSize",
    "jasna_size_bytes",
    "jasnaSizeBytes",
    "display_size",
    "displaySize",
    "video_size",
    "videoSize",
    "torrent_size",
    "torrentSize",
    "size_str",
    "sizeStr",
    "size_text",
    "sizeText",
    "formatted_size",
    "size_gb",
    "sizeGB",
    "size_mb",
    "sizeMB",
    "size_kb",
    "sizeKB",
)
_SIZE_NESTED_KEYS = ("resource_source", "source_info", "detail", "meta", "file_info", "magnet_info")
_SIZE_UNIT_MULT = {
    "t": 1024**4,
    "tb": 1024**4,
    "tib": 1024**4,
    "g": 1024**3,
    "gb": 1024**3,
    "gib": 1024**3,
    "m": 1024**2,
    "mb": 1024**2,
    "mib": 1024**2,
    "k": 1024,
    "kb": 1024,
    "kib": 1024,
    "b": 1,
    "byte": 1,
    "bytes": 1,
}
_SIZE_FULL_RE = re.compile(
    r"^\s*(\d[\d,]*(?:\.\d+)?)\s*(tib|tb|t|gib|gb|g|mib|mb|m|kib|kb|k|bytes|byte|b)?\s*$",
    re.IGNORECASE,
)
_SIZE_IN_FIELD_RE = re.compile(
    r"(\d[\d,]*(?:\.\d+)?)\s*(tib|tb|gib|gb|mib|mb|kib|kb|bytes|byte|[tgmkb])(?![a-z0-9])",
    re.IGNORECASE,
)
# 标题兜底只认双/三字母单位，避免把 4K / 5G / 1080p 误判成体积
_SIZE_IN_TITLE_RE = re.compile(
    r"(?<![a-z0-9])(\d+(?:\.\d+)?)\s*(tib|tb|gib|gb|mib|mb|kib|kb)(?![a-z0-9])",
    re.IGNORECASE,
)


def _size_unit_hint(key: str) -> str:
    low = str(key or "").strip().lower()
    for unit in ("tb", "gb", "mb", "kb"):
        if low.endswith("_" + unit) or low.endswith(unit):
            return unit
    return ""


def _parse_size_bytes(raw, unit_hint: str = "") -> float:
    """将体积字段或文本解析为字节数；无法识别或 <= 0 时返回 ``-1.0``。"""
    if raw is None or isinstance(raw, bool):
        return -1.0
    if isinstance(raw, (int, float)):
        if raw <= 0:
            return -1.0
        return float(raw) * _SIZE_UNIT_MULT.get(unit_hint.lower(), 1)
    if not isinstance(raw, str):
        return -1.0
    text = raw.strip()
    if not text:
        return -1.0
    m = _SIZE_FULL_RE.match(text)
    if not m:
        m = _SIZE_IN_FIELD_RE.search(text)
    if not m:
        return -1.0
    try:
        val = float(m.group(1).replace(",", ""))
    except ValueError:
        return -1.0
    if val <= 0:
        return -1.0
    unit = (m.group(2) or unit_hint or "").lower()
    return val * _SIZE_UNIT_MULT.get(unit, 1)


def _extract_size_info(item: dict) -> tuple[float, str]:
    """提取条目的 ``(字节数, 原始带单位文本)``；识别不到返回 ``(-1.0, "")``。"""
    if not isinstance(item, dict):
        return -1.0, ""
    containers = [item]
    for nkey in _SIZE_NESTED_KEYS:
        sub = _first(item, nkey)
        if isinstance(sub, dict):
            containers.append(sub)

    for box in containers:
        for key in _SIZE_KEYS:
            val = _first(box, key)
            if val is None or isinstance(val, (bool, dict, list)):
                continue
            hint = _size_unit_hint(key)
            parsed = _parse_size_bytes(val, unit_hint=hint)
            if parsed > 0:
                raw_label = ""
                if isinstance(val, str):
                    m = _SIZE_FULL_RE.match(val.strip())
                    if m and m.group(2):
                        raw_label = val.strip()
                return parsed, raw_label

    # 兜底：从 title / name 中提取双/三字母单位的体积（取最大命中值）
    best_bytes = -1.0
    best_label = ""
    for tkey in ("title", "name"):
        txt = _first(item, tkey)
        if not isinstance(txt, str) or not txt.strip():
            continue
        for m in _SIZE_IN_TITLE_RE.finditer(txt):
            try:
                num = float(m.group(1))
            except ValueError:
                continue
            if num <= 0:
                continue
            unit = m.group(2).lower()
            b = num * _SIZE_UNIT_MULT.get(unit, 1)
            if b > best_bytes:
                best_bytes = b
                best_label = f"{m.group(1)} {unit.upper()}"
    return best_bytes, best_label


def _size_bytes_of(item: dict) -> float:
    """取条目的体积（字节）；未知返回 ``-1.0``。"""
    size_bytes, _raw = _extract_size_info(item)
    return size_bytes


def _format_size(size_bytes: float) -> str:
    """将字节数格式化为可读体积（TB/GB/MB/KB）；小于 1024 返回空串。"""
    if size_bytes < 1024:
        return ""
    for unit, scale in (("TB", 1024**4), ("GB", 1024**3), ("MB", 1024**2), ("KB", 1024)):
        if size_bytes >= scale:
            val = size_bytes / scale
            return f"{val:.2f} {unit}"
    return ""


def _size_label_of(item: dict) -> str:
    """返回条目可读体积标签；未知或无单位小值返回空串。"""
    size_bytes, raw_label = _extract_size_info(item)
    if raw_label:
        return raw_label
    return _format_size(size_bytes)


def _sort_by_size_desc(items: list[dict]) -> list[dict]:
    """稳定排序：已有现成链接严格优先于待提取链接，同组内体积从大到小（未知体积排最后）。"""
    out = list(items)
    out.sort(key=lambda it: (1 if _is_link_pending(it) else 0, -_size_bytes_of(it)))
    return out


def _is_link_pending(item: dict) -> bool:
    """判断 avdb 搜索结果条目是否处于「待提取链接」状态（link_pending / link_status）。"""
    if not isinstance(item, dict):
        return False
    status = _link_status_of(item)
    if status == "ready":
        return False
    val = _first(item, "link_pending", "linkPending", default=False)
    if isinstance(val, bool) and val:
        return True
    if isinstance(val, str) and val.strip().lower() in ("true", "1", "yes"):
        return True
    if val and not isinstance(val, (bool, str)):
        return True
    if status in ("pending", "resolving", "failed"):
        return True
    return False


def _post_tid_of(item: dict) -> int:
    """读取条目的原帖 ID（``post_tid``）；若缺失且为待提取原帖，则回落自身 ``id/tid``。"""
    if not isinstance(item, dict):
        return 0
    val = _num(_first(item, "post_tid", "postTid", default=0))
    if val > 0:
        return val
    if _is_link_pending(item):
        return _num(_first(item, *_TID_KEYS))
    return 0


def _file_count_of(item: dict) -> int:
    """读取条目的文件/分集数量；识别不到返回 0。"""
    if not isinstance(item, dict):
        return 0
    for k in ("file_count", "files_count", "fileCount", "part_count", "parts_count", "total_files", "totalFiles"):
        v = _num(_first(item, k, default=0))
        if v > 0:
            return v
    rlinks = _first(item, "resource_links", "resourceLinks")
    if isinstance(rlinks, list) and rlinks:
        return len(rlinks)
    return 0


def _download_url_of(item: dict) -> str:
    """提取条目的原始下载链接（magnet: 或 ed2k://）。"""
    if not isinstance(item, dict):
        return ""
    for k in ("download_url", "downloadUrl", "magnet", "magnet_link", "link"):
        v = _first(item, k)
        if isinstance(v, str):
            s = v.strip()
            low = s.lower()
            if low.startswith("magnet:") or low.startswith("ed2k://"):
                return s
    return ""


def _item_size_bytes(item: dict) -> int:
    """从 Emby 条目读取本地视频文件大小（字节）；识别不到返回 0。"""
    if not isinstance(item, dict):
        return 0
    sources = _first(item, "MediaSources", "media_sources")
    if isinstance(sources, list) and sources and isinstance(sources[0], dict):
        sz = _num(_first(sources[0], "Size", "size", default=0))
        if sz > 0:
            return sz
    return max(0, _num(_first(item, "Size", "size", default=0)))


def _is_post_converted_error(err: str) -> bool:
    """判断错误文案是否提示「原帖已换成文件 ID，请改用 post_tid 查询文件 ID」。"""
    msg = str(err or "")
    low = msg.lower()
    return (
        "post_tid" in low
        or "文件 id" in low
        or "文件id" in low
        or "已换成文件" in msg
        or "改用文件" in msg
    )


def _extract_min_size_skip_reason(cfg: dict, item: dict) -> str:
    """若配置了 ``AVDB_EXTRACT_MIN_SIZE_GB`` 且待提取条目已知体积低于门槛，返回跳过说明。"""
    try:
        min_gb = float(cfg.get("AVDB_EXTRACT_MIN_SIZE_GB") or 0.0)
    except (TypeError, ValueError):
        min_gb = 0.0
    if min_gb <= 0:
        return ""
    sb = _size_bytes_of(item)
    if sb <= 0:
        return ""
    threshold = min_gb * (1024**3)
    if sb < threshold:
        return f"待提取资源体积 {_format_size(sb)} 低于设定门槛 {min_gb:g} GB，已跳过自动取链"
    return ""


def _avdb_source_fields(row: dict, picked_section: str = "") -> dict:
    """提取需落盘的 AVDB 资源元信息字段（体积、分集数、原帖 ID）。"""
    sb = _size_bytes_of(row)
    return {
        "source_size": _size_label_of(row),
        "source_size_bytes": int(sb) if sb > 0 else 0,
        "source_file_count": _file_count_of(row),
        "source_post_tid": _post_tid_of(row),
    }


def _link_status_of(item: dict) -> str:
    """读取待提取条目的状态：resolving / failed / 其它为空或待提取。"""
    if not isinstance(item, dict):
        return ""
    val = _first(item, "link_status", "linkStatus", default="")
    return str(val or "").strip().lower()


def _link_source_key_of(item: dict) -> str:
    """读取触发 Avdb 提取链接必填的校验键 link_source_key。"""
    if not isinstance(item, dict):
        return ""
    val = _first(item, "link_source_key", "linkSourceKey", default="")
    return str(val or "").strip()


def _link_error_of(item: dict) -> str:
    """读取待提取条目上次提取失败的错误信息 link_error。"""
    if not isinstance(item, dict):
        return ""
    val = _first(item, "link_error", "linkError", default="")
    return str(val or "").strip()


def _is_already_attempted_error(err: str) -> bool:
    """判断 Avdb 返回的错误文案是否为「此前已尝试取链」防重拦截。"""
    msg = str(err or "")
    return ("已尝试取链" in msg) or ("尝试取链" in msg and "手动重试" in msg)


def _pending_summary(item: dict) -> str:
    """按待提取状态生成简洁中文提示（提及可能消耗 Jasna 额度）。"""
    status = _link_status_of(item)
    if status == "resolving":
        return "Avdb 正在提取链接（TG 机器人处理中），请稍后刷新或重试，避免重复扣费"
    if status == "failed":
        err = _link_error_of(item)
        head = f"Avdb 上次提取链接失败（{err}）" if err else "Avdb 上次提取链接失败"
        return f"{head}；重新提取可能消耗 Jasna 额度"
    return "该资源尚未提取链接，需先通过 Avdb 提取（可能消耗 Jasna 额度）"


def filter_by_section(items: list[dict], sections: list[str]) -> tuple[list[dict], bool]:
    """按已选资源板块过滤并按「现成链接优先 → 板块优先级 → 同板块体积从大到小」稳定排序。

    返回 ``(命中条目, 是否识别到了板块字段)``。
    """
    order = [str(s or "").strip() for s in (sections or []) if str(s or "").strip()]
    order_low = [s.lower() for s in order]
    known = any(bool(_section_of(it)) for it in items)
    if not order:
        return _sort_by_size_desc(items), known
    if not known:
        return _sort_by_size_desc(items), False
    wanted_set = set(order_low)
    hits = [it for it in items if _section_of(it).lower() in wanted_set]
    hits.sort(
        key=lambda it: (
            1 if _is_link_pending(it) else 0,
            _section_rank(_section_of(it), order_low),
            -_size_bytes_of(it),
        )
    )
    return hits, True


def effective_sections(cfg: dict, lib: dict | None = None) -> list[str]:
    """计算某个媒体库生效的板块优先级列表（媒体库非空则覆盖全局，否则继承全局）。"""
    if isinstance(lib, dict):
        lib_secs = lib.get("sections")
        if isinstance(lib_secs, (list, tuple)) and any(str(x or "").strip() for x in lib_secs):
            return [str(x).strip() for x in lib_secs if str(x or "").strip()]
        legacy_sec = str(lib.get("section") or "").strip()
        if legacy_sec:
            return [legacy_sec]
    return [str(x).strip() for x in (cfg.get("SECTIONS") or []) if str(x or "").strip()]


def search_and_pick(
    cfg: dict, token: str, number: str, lib: dict | None = None
) -> tuple[list[dict], str, str]:
    """按有效板块与优先级查询 avdb 并按「板块优先级 → 体积大到小」排序返回 ``(rows, picked_section, error)``。"""
    wanted = effective_sections(cfg, lib)
    if not wanted:
        rows, err = avdb_search(cfg, token, number, lib, section="")
        if err:
            return [], "", err
        sorted_rows = _sort_by_size_desc(rows)
        return sorted_rows, (_section_of(sorted_rows[0]) if sorted_rows else ""), ""

    if len(wanted) == 1:
        sec = wanted[0]
        rows, err = avdb_search(cfg, token, number, lib, section=sec)
        if err:
            return [], "", err
        if not rows:
            return [], "", ""
        filtered, known = filter_by_section(rows, wanted)
        if known:
            return filtered, (_section_of(filtered[0]) if filtered else ""), ""
        return filtered, sec, ""

    # 多个板块：先一次不带 section 查全；若响应无板块字段则按优先级逐板块回退查询
    rows, err = avdb_search(cfg, token, number, lib, section="")
    if err:
        return [], "", err
    if not rows:
        return [], "", ""
    filtered, known = filter_by_section(rows, wanted)
    if known:
        return filtered, (_section_of(filtered[0]) if filtered else ""), ""

    first_pending_rows: list[dict] = []
    first_pending_sec = ""
    for idx, sec in enumerate(wanted):
        if idx > 0 and AVDB_GAP > 0:
            time.sleep(AVDB_GAP)
        sub_rows, sub_err = avdb_search(cfg, token, number, lib, section=sec)
        if sub_err:
            return [], "", sub_err
        if not sub_rows:
            continue
        sorted_sub = _sort_by_size_desc(sub_rows)
        has_ready = any(not _is_link_pending(r) for r in sorted_sub)
        if has_ready:
            return sorted_sub, (_section_of(sorted_sub[0]) or sec), ""
        if not first_pending_rows:
            first_pending_rows = sorted_sub
            first_pending_sec = _section_of(sorted_sub[0]) or sec
    if first_pending_rows:
        return first_pending_rows, first_pending_sec, ""
    return [], "", ""


def _priority_rank(site: str, priority: list[str]) -> float:
    """优先级排序用的名次：靠前优先，未列出（含空）排最后。

    先比完全相等，再退回子串匹配（``ltxjav`` 不该被 ``ltx`` 抢走名次）。
    """
    if not site:
        return len(priority) + 1
    for idx, name in enumerate(priority):
        if name and site == name:
            return float(idx)
    for idx, name in enumerate(priority):
        if name and name in site:
            return idx + 0.5
    return len(priority) + 1


def filter_by_site(
    items: list[dict], sites: list[str], priority: list[str] | None = None
) -> tuple[list[dict], bool]:
    """按资源站过滤并按优先级排序。返回 ``(命中条目, 是否识别到了站点字段)``。

    识别不到任何站点字段时**不**过滤（fail-open），由调用方给出提示。
    ``priority`` 决定同一番号命中多个站点时谁排第一（调用方取 ``rows[0]``）。
    """
    wanted = [s.lower() for s in sites if s]
    order = [str(s).strip().lower() for s in (priority or []) if str(s or "").strip()]
    known = False
    hits: list[dict] = []
    for item in items:
        site = _site_of(item)
        if site:
            known = True
            if not wanted or any(w in site for w in wanted):
                hits.append(item)
        else:
            # 单条没站点信息时先留着，最后看整体是否 known
            hits.append(item)
    if not known:
        return list(items), False
    if order:
        hits.sort(key=lambda it: _priority_rank(_site_of(it), order))
    return hits, True


def avdb_library_status(cfg: dict, token: str, numbers: list[str]) -> tuple[dict, str]:
    """L3 判据：反查一批番号在 avdb 里的收录/来源情况。

    返回 ``{number: {"in_library": bool, "sites": [str]}}``。
    """
    base = _avdb_base(cfg)
    if not base or not numbers:
        return {}, ""
    try:
        r = requests.post(
            f"{base}/api/v1/articles/library-status",
            json={"numbers": list(numbers)},
            headers=_avdb_headers(token),
            timeout=TIMEOUT,
        )
    except Exception as e:  # noqa: BLE001
        return {}, f"查询失败: {e}"
    if r.status_code != 200:
        return {}, f"avdb 返回状态码 {r.status_code}"
    try:
        payload = r.json()
    except Exception:  # noqa: BLE001
        return {}, "avdb 返回的不是 JSON"
    ok_biz, biz_err = _avdb_check_payload(payload)
    if not ok_biz:
        return {}, biz_err

    out: dict = {}
    for row in _as_list(payload):
        number = str(_first(row, "number", "fanhao", "code", default="") or "").strip()
        if not number:
            continue
        in_lib = bool(_first(row, "in_library", "inLibrary", "exists", default=False))
        sites: list[str] = []
        raw_sites = _first(row, "sites", "site", "source", default=None)
        if isinstance(raw_sites, str):
            sites = [raw_sites]
        elif isinstance(raw_sites, list):
            for s in raw_sites:
                if isinstance(s, str):
                    sites.append(s)
                elif isinstance(s, dict):
                    v = _first(s, *_SITE_KEYS)
                    if isinstance(v, str):
                        sites.append(v)
        sections: list[str] = []
        raw_secs = _first(row, "sections", "section", "section_name", default=None)
        if isinstance(raw_secs, str) and raw_secs.strip():
            sections = [raw_secs.strip()]
        elif isinstance(raw_secs, list):
            for s in raw_secs:
                if isinstance(s, str) and s.strip():
                    sections.append(s.strip())
                elif isinstance(s, dict):
                    v = _first(s, *_SECTION_KEYS)
                    if isinstance(v, str) and v.strip():
                        sections.append(v.strip())
        out[number.upper()] = {"in_library": in_lib, "sites": sites, "sections": sections}
    return out, ""


def _avdb_submit_manual(
    cfg: dict, token: str, tid: int, download_url: str = ""
) -> tuple[bool, str]:
    """纯访问令牌模式下调用开放手动下载接口（优先 ``manual``，兼容旧 ``manul``，失败回退 ``raw/manual``）。"""
    base = _avdb_base(cfg)
    dl = str(cfg.get("AVDB_DOWNLOADER") or "").strip()
    save_path = str(cfg.get("AVDB_SAVE_PATH") or "").strip()
    headers = _avdb_api_key_headers(token)
    first_err = ""

    for suffix in ("manual", "manul"):
        try:
            r = requests.get(
                f"{base}/api/v1/articles/download/{suffix}",
                params={"tid": tid, "downloader": dl, "save_path": save_path},
                headers=headers,
                timeout=TIMEOUT,
            )
        except Exception as e:  # noqa: BLE001
            first_err = f"download/{suffix} 异常: {e}"
            break
        if r.status_code in (404, 405, 501) and suffix == "manual":
            first_err = f"download/{suffix} 返回 {r.status_code}"
            continue
        if r.status_code == 200:
            payload = None
            try:
                payload = r.json()
            except Exception:  # noqa: BLE001
                payload = None
            if payload is None:
                return True, f"已提交（download/{suffix}）"
            ok_biz, biz_err = _avdb_check_payload(payload)
            if ok_biz:
                return True, f"已提交（download/{suffix}）"
            first_err = biz_err
            break
        msg = ""
        try:
            msg = _avdb_extract_msg(r.json())
        except Exception:  # noqa: BLE001
            msg = ""
        first_err = (
            f"download/{suffix} 返回 {r.status_code}: {msg}"
            if msg
            else f"download/{suffix} 返回 {r.status_code}"
        )
        break

    if download_url and not _is_post_converted_error(first_err):
        for suffix in ("manual", "manul"):
            try:
                r2 = requests.post(
                    f"{base}/api/v1/articles/download/raw/{suffix}",
                    json={"magnet": download_url, "downloader": dl, "save_path": save_path},
                    headers=headers,
                    timeout=TIMEOUT,
                )
            except Exception as e:  # noqa: BLE001
                link_err = f"download/raw/{suffix} 异常: {e}"
                return False, f"{first_err}（raw 回退失败: {link_err}）" if first_err else link_err
            if r2.status_code in (404, 405, 501) and suffix == "manual":
                continue
            if r2.status_code == 200:
                p2 = None
                try:
                    p2 = r2.json()
                except Exception:  # noqa: BLE001
                    p2 = None
                if p2 is None:
                    return True, f"已提交（download/raw/{suffix}）"
                ok_raw, raw_err = _avdb_check_payload(p2)
                if ok_raw:
                    return True, f"已提交（download/raw/{suffix}）"
                return False, f"{first_err}（raw 回退失败: {raw_err}）" if first_err else raw_err
            msg2 = ""
            try:
                msg2 = _avdb_extract_msg(r2.json())
            except Exception:  # noqa: BLE001
                msg2 = ""
            link_err = (
                f"download/raw/{suffix} 返回 {r2.status_code}: {msg2}"
                if msg2
                else f"download/raw/{suffix} 返回 {r2.status_code}"
            )
            return False, f"{first_err}（raw 回退失败: {link_err}）" if first_err else link_err

    return False, first_err or "手动下载提交失败"


def avdb_submit(
    cfg: dict, token: str, tid: int, *, download_url: str = ""
) -> tuple[bool, str]:
    """提交一个下载任务。

    - 纯访问令牌且已配置 ``AVDB_DOWNLOADER`` + ``AVDB_SAVE_PATH``：走开放接口 ``download/manual``（兼容 ``manul`` 与 ``raw/manual``）；
    - 其他情况：走 ``GET /articles/download?tid=``，失败再走 magnets + ``download/link``。
    """
    base = _avdb_base(cfg)
    if not base or not tid:
        return False, "缺少 tid"

    is_api_key = not looks_like_jwt(token)
    has_manual_target = bool(
        str(cfg.get("AVDB_DOWNLOADER") or "").strip()
        and str(cfg.get("AVDB_SAVE_PATH") or "").strip()
    )
    if is_api_key and has_manual_target:
        return _avdb_submit_manual(cfg, token, tid, download_url=download_url)

    try:
        r = requests.get(
            f"{base}/api/v1/articles/download",
            params={"tid": tid},
            headers=_avdb_headers(token),
            timeout=TIMEOUT,
        )
        if r.status_code == 200:
            payload = None
            try:
                payload = r.json()
            except Exception:  # noqa: BLE001
                payload = None
            if payload is None:
                return True, "已提交（download）"
            ok_biz, biz_err = _avdb_check_payload(payload)
            if ok_biz:
                return True, "已提交（download）"
            first_err = biz_err
        elif r.status_code in (401, 403) and is_api_key:
            first_err = (
                "纯访问令牌下载需在连接设置中填写 avdb 下载器与保存路径"
                "（或填写 avdb 账号密码以按 AVDB 规则自动下载）"
            )
            return False, first_err
        else:
            msg = ""
            try:
                msg = _avdb_extract_msg(r.json())
            except Exception:  # noqa: BLE001
                msg = ""
            first_err = f"download 返回 {r.status_code}: {msg}" if msg else f"download 返回 {r.status_code}"
    except Exception as e:  # noqa: BLE001
        first_err = f"download 异常: {e}"

    if _is_post_converted_error(first_err):
        return False, first_err

    # 兜底：先取磁力链，再用 link 接口提交
    magnet = download_url or ""
    if not magnet:
        try:
            r2 = requests.post(
                f"{base}/api/v1/articles/magnets",
                json={"tids": [tid], "include_resource_groups": False},
                headers=_avdb_headers(token),
                timeout=TIMEOUT,
            )
            if r2.status_code == 200:
                p2 = r2.json()
                ok_m, _ = _avdb_check_payload(p2)
                if ok_m:
                    magnet = _extract_magnet(p2)
        except Exception:  # noqa: BLE001
            pass
    if not magnet:
        return False, first_err

    try:
        r3 = requests.post(
            f"{base}/api/v1/articles/download/link",
            json={"tid": tid, "link": magnet, "downloader": "", "save_path": ""},
            headers=_avdb_headers(token),
            timeout=TIMEOUT,
        )
        if r3.status_code == 200:
            p3 = None
            try:
                p3 = r3.json()
            except Exception:  # noqa: BLE001
                p3 = None
            if p3 is None:
                return True, "已提交（download/link）"
            ok_l, link_err = _avdb_check_payload(p3)
            if ok_l:
                return True, "已提交（download/link）"
        else:
            msg3 = ""
            try:
                msg3 = _avdb_extract_msg(r3.json())
            except Exception:  # noqa: BLE001
                msg3 = ""
            link_err = f"download/link 返回 {r3.status_code}: {msg3}" if msg3 else f"download/link 返回 {r3.status_code}"
        if first_err and first_err != link_err:
            return False, f"{first_err}（link 回退失败: {link_err}）"
        return False, link_err
    except Exception as e:  # noqa: BLE001
        link_err = f"download/link 异常: {e}"
        if first_err and first_err != link_err:
            return False, f"{first_err}（link 回退失败: {link_err}）"
        return False, link_err


def _avdb_extract_link_detail(
    cfg: dict, token: str, tid: int, source_key: str, retry: bool = False
) -> tuple[bool, bool, int, str]:
    """触发 Avdb 为待提取条目取链，返回 ``(ok, queued, post_tid, error)``。

    纯访问令牌优先走开放接口 ``POST /api/v1/articles/{tid}/extract``（严格仅带 ``X-API-Key``）；
    遇旧版 AVDB（404/405/501）或使用 JWT 时走 ``POST /api/v1/telegram-monitor/articles/{tid}/extract``。
    """
    base = _avdb_base(cfg)
    src_key = str(source_key or "").strip()
    if not base:
        return False, False, 0, "未填写 avdb 地址"
    if not tid or not src_key:
        return False, False, 0, "缺少 tid 或 link_source_key，无法触发提取"

    body = {"confirmed": True, "source_key": src_key, "retry": bool(retry)}
    cur_token = token
    r = None

    if not looks_like_jwt(cur_token):
        try:
            ro = requests.post(
                f"{base}/api/v1/articles/{tid}/extract",
                json=body,
                headers=_avdb_api_key_headers(cur_token),
                timeout=TIMEOUT,
            )
        except Exception as e:  # noqa: BLE001
            return False, False, 0, f"触发提取链接异常: {e}"
        if ro.status_code not in (404, 405, 501):
            r = ro

    if r is None:
        can_relogin = bool(cfg.get("AVDB_USER") and cfg.get("AVDB_PASS"))
        for attempt in range(2):
            try:
                r = requests.post(
                    f"{base}/api/v1/telegram-monitor/articles/{tid}/extract",
                    json=body,
                    headers=_avdb_headers(cur_token),
                    timeout=TIMEOUT,
                )
            except Exception as e:  # noqa: BLE001
                return False, False, 0, f"触发提取链接异常: {e}"
            if r.status_code in (401, 403) and attempt == 0 and can_relogin:
                new_tok, _err = avdb_token(cfg, force_login=True)
                if new_tok and new_tok != cur_token:
                    cur_token = new_tok
                    continue
            break

    if r is None:
        return False, False, 0, "触发提取链接失败"
    if r.status_code in (401, 403):
        if not looks_like_jwt(cur_token):
            return False, False, 0, (
                "avdb 的提取链接接口未接受当前访问令牌："
                "请确认 AVDB 已升级至 20270101-1846+ 且令牌有效，或改填 avdb 账号密码"
            )
        return False, False, 0, "avdb 凭据无效或已过期（JWT 会过期，请重新登录或填账号密码）"
    if r.status_code != 200:
        msg = ""
        try:
            msg = _avdb_extract_msg(r.json())
        except Exception:  # noqa: BLE001
            msg = ""
        return False, False, 0, (f"extract 返回 {r.status_code}: {msg}" if msg else f"extract 返回 {r.status_code}")

    try:
        payload = r.json()
    except Exception:  # noqa: BLE001
        return False, False, 0, "avdb 提取链接接口返回的不是 JSON"
    ok_biz, biz_err = _avdb_check_payload(payload)
    if not ok_biz:
        return False, False, 0, biz_err

    data = _first(payload, "data", default=payload)
    queued = True
    post_tid = tid
    if isinstance(data, dict):
        queued = bool(_first(data, "queued", default=True))
        pt = _num(_first(data, "post_tid", "postTid", default=0))
        if pt > 0:
            post_tid = pt
    return True, queued, post_tid, ""


def avdb_extract_link(
    cfg: dict, token: str, tid: int, source_key: str, retry: bool = False
) -> tuple[bool, bool, str]:
    """触发 Avdb 为待提取条目取链，返回 ``(ok, queued, error)``。"""
    ok, queued, _post_tid, err = _avdb_extract_link_detail(
        cfg, token, tid, source_key, retry=retry
    )
    return ok, queued, err


def avdb_extract_and_wait(
    cfg: dict,
    token: str,
    key: str,
    lib: dict | None,
    pending_row: dict,
    *,
    retry_on_attempted: bool = False,
) -> tuple[list[dict], str, str, dict]:
    """为单个待提取条目触发取链并按退避策略轮询重查，直到出链、失败或超时。

    优先使用 ``GET /api/v1/articles/torrents?post_tid=...`` 精准查进度与全部导出分集；
    若遇旧版 AVDB 或返回空列表，自动回退按番号 ``search_and_pick()`` 轮询。
    返回 ``(ready_rows, picked_section, error, meta)``。
    若原状态已是 ``resolving``，严禁重复调用 ``/extract``（防止重复扣费），直接进入轮询等待。
    """
    tid = _num(_first(pending_row, *_TID_KEYS))
    post_tid = _post_tid_of(pending_row) or tid
    source_key = _link_source_key_of(pending_row)
    status = _link_status_of(pending_row)
    use_retry = status == "failed"

    if status == "resolving":
        queued = True
        extracted = False
        intervals = tuple(AVDB_EXTRACT_POLL_INTERVALS)
        logger.info(f"   [-] ⏳ [提取中] {key} (tid={tid}, post_tid={post_tid}) Avdb 已在取链中，直接轮询等待回复（不重复触发）")
    else:
        ok, queued, ret_post_tid, err = _avdb_extract_link_detail(
            cfg, token, tid, source_key, retry=use_retry
        )
        if not ok:
            return (
                [],
                "",
                err,
                {"extracted": False, "queued": False, "status": "error", "tid": tid, "post_tid": post_tid},
            )
        if ret_post_tid > 0:
            post_tid = ret_post_tid
        extracted = True
        if queued:
            intervals = tuple(AVDB_EXTRACT_POLL_INTERVALS)
            logger.info(
                f"   [-] ⏳ [提取排队] {key} (tid={tid}, post_tid={post_tid}, status={status or 'pending'}, retry={use_retry}) "
                f"已加入 Avdb 提取队列，开始轮询等待出链"
            )
        else:
            intervals = (0.0,) + tuple(AVDB_EXTRACT_POLL_INTERVALS[:2])
            logger.info(
                f"   [-] 🔗 [即时提取] {key} (tid={tid}, post_tid={post_tid}, status={status or 'pending'}, retry={use_retry}) "
                f"Avdb 已取得链接，刷新检索结果"
            )

    def _poll_once(
        poll_intervals: tuple[float, ...],
        sent_retry: bool,
        prev_error: str,
        is_queued: bool,
    ) -> tuple[list[dict], str, str, dict]:
        seen_non_failed = False
        stale_grace = min(2, max(0, len(poll_intervals) - 1)) if (sent_retry and is_queued) else 0
        for poll_idx, wait_s in enumerate(poll_intervals):
            if wait_s > 0:
                time.sleep(wait_s)

            # 1) 优先按 post_tid 精准查进度与已导出的分集文件
            if post_tid > 0:
                p_rows, p_err = avdb_post_torrents(cfg, token, post_tid)
                if not p_err and p_rows:
                    p_ready = _sort_by_size_desc([r for r in p_rows if not _is_link_pending(r)])
                    if p_ready:
                        p_sec = _section_of(p_ready[0]) or _section_of(pending_row)
                        return (
                            p_ready,
                            p_sec,
                            "",
                            {
                                "extracted": extracted,
                                "queued": is_queued,
                                "status": "ready",
                                "tid": tid,
                                "post_tid": post_tid,
                                "from_post_tid": True,
                            },
                        )
                    p_failed = None
                    for r in p_rows:
                        if _link_status_of(r) == "failed":
                            p_failed = r
                            break
                    if p_failed is not None:
                        err_msg = _link_error_of(p_failed) or "Avdb 提取链接失败"
                        if (
                            not seen_non_failed
                            and prev_error
                            and err_msg == prev_error
                            and poll_idx < stale_grace
                        ):
                            logger.info(
                                f"   [-] ⏳ [等待刷新] {key} (post_tid={post_tid}) 重试后仍读到旧 failed 状态，继续等待队列更新"
                            )
                            continue
                        return (
                            [],
                            _section_of(p_failed) or _section_of(pending_row),
                            err_msg,
                            {
                                "extracted": extracted,
                                "queued": is_queued,
                                "status": "failed",
                                "tid": tid,
                                "post_tid": post_tid,
                                "from_post_tid": True,
                            },
                        )
                    seen_non_failed = True
                    continue

            # 2) 旧版 AVDB 或 post_tid 暂无可见条目时，回退按番号重搜
            rows, picked_sec, s_err = search_and_pick(cfg, token, key, lib)
            if s_err:
                continue
            ready_rows = [r for r in rows if not _is_link_pending(r)]
            if ready_rows:
                return (
                    ready_rows,
                    picked_sec,
                    "",
                    {
                        "extracted": extracted,
                        "queued": is_queued,
                        "status": "ready",
                        "tid": tid,
                        "post_tid": post_tid,
                        "from_post_tid": False,
                    },
                )
            for r in rows:
                if not _is_link_pending(r):
                    continue
                r_src = _link_source_key_of(r)
                r_tid = _num(_first(r, *_TID_KEYS))
                if (source_key and r_src == source_key) or (tid and r_tid == tid):
                    r_status = _link_status_of(r)
                    if r_status == "failed":
                        err_msg = _link_error_of(r) or "Avdb 提取链接失败"
                        if (
                            not seen_non_failed
                            and prev_error
                            and err_msg == prev_error
                            and poll_idx < stale_grace
                        ):
                            logger.info(
                                f"   [-] ⏳ [等待刷新] {key} (tid={tid}) 重试后仍读到旧 failed 状态，继续等待队列更新"
                            )
                            break
                        return (
                            [],
                            picked_sec,
                            err_msg,
                            {
                                "extracted": extracted,
                                "queued": is_queued,
                                "status": "failed",
                                "tid": tid,
                                "post_tid": post_tid,
                                "from_post_tid": False,
                            },
                        )
                    seen_non_failed = True
                    break

        return (
            [],
            "",
            "已触发 Avdb 提取链接，正在等待 TG 机器人回复，请稍后重试下载",
            {
                "extracted": extracted,
                "queued": True,
                "status": "resolving",
                "tid": tid,
                "post_tid": post_tid,
            },
        )

    res_rows, res_sec, res_err, res_meta = _poll_once(
        intervals,
        sent_retry=use_retry,
        prev_error=_link_error_of(pending_row) if use_retry else "",
        is_queued=queued,
    )
    if (
        not res_rows
        and res_meta.get("status") == "failed"
        and retry_on_attempted
        and not use_retry
        and status != "resolving"
        and _is_already_attempted_error(res_err)
    ):
        logger.info(
            f"   [-] 🔁 [重试提取] {key} (tid={tid}) Avdb 提示此前已尝试取链，携带 retry=True 重试一次"
        )
        ok2, queued2, ret_pt2, err2 = _avdb_extract_link_detail(
            cfg, token, tid, source_key, retry=True
        )
        if not ok2:
            return (
                [],
                "",
                err2,
                {"extracted": extracted, "queued": False, "status": "error", "tid": tid, "post_tid": post_tid},
            )
        if ret_pt2 > 0:
            post_tid = ret_pt2
        extracted = True
        intervals2 = (
            tuple(AVDB_EXTRACT_POLL_INTERVALS)
            if queued2
            else (0.0,) + tuple(AVDB_EXTRACT_POLL_INTERVALS[:2])
        )
        return _poll_once(intervals2, sent_retry=True, prev_error=res_err, is_queued=queued2)

    return res_rows, res_sec, res_err, res_meta


def _cand_label(section: str, size_label: str, tid: int) -> str:
    head = "/".join(p for p in (section, size_label) if p)
    if tid:
        return f"{head}(tid={tid})" if head else f"tid={tid}"
    return head or "未知候选"


def submit_with_fallback(
    cfg: dict,
    token: str,
    key: str,
    lib: dict | None,
    rows: list[dict],
    picked_section: str = "",
    allow_extract: bool = False,
    retry_on_attempted: bool = False,
    selected_tids: list[int] | None = None,
) -> dict:
    """按「现成链接优先 → 板块优先级 → 同板块体积从大到小」逐个尝试提交下载。

    支持：
    - 同一 ``post_tid`` 拆出的多个分集文件自动一并提交（可由 ``selected_tids`` 指定子集）；
    - 原帖已换成文件 ID 时自动通过 ``post_tid`` 查询最新文件 ID 并提交；
    - 全部现成链接失败或不存在且存在 ``link_pending`` 候选时，按 ``allow_extract`` 分流。
    """
    tried_tids: set[int] = set()
    failures: list[dict] = []
    tried: list[dict] = []
    attempt_idx = 0
    total_seen = len(rows)
    rows_have_section = any(bool(_section_of(r)) for r in rows)
    ready_rows = [r for r in rows if not _is_link_pending(r)]
    pending_rows = [r for r in rows if _is_link_pending(r)]
    wanted_tids = {int(t) for t in (selected_tids or []) if _num(t) > 0}

    def _submit_episode_group(
        group_rows: list[dict], fallback_sec: str, extracted_flag: bool, group_post_tid: int
    ) -> dict | None:
        nonlocal attempt_idx
        targets = [r for r in group_rows if not _is_link_pending(r) and _num(_first(r, *_TID_KEYS)) > 0]
        if wanted_tids:
            picked = [r for r in targets if _num(_first(r, *_TID_KEYS)) in wanted_tids]
            if picked:
                targets = picked
        if not targets:
            return None

        # 按 tid 去重保留顺序
        dedup_targets: list[dict] = []
        seen_local: set[int] = set()
        for r in targets:
            t_id = _num(_first(r, *_TID_KEYS))
            if t_id in seen_local or t_id in tried_tids:
                continue
            seen_local.add(t_id)
            dedup_targets.append(r)
        if not dedup_targets:
            return None

        parts: list[dict] = []
        ok_parts = 0
        fail_parts = 0
        for p_row in dedup_targets:
            f_tid = _num(_first(p_row, *_TID_KEYS))
            f_title = str(_first(p_row, "title", "name", default="") or "")
            f_sec = _section_of(p_row) or fallback_sec
            f_size = _size_label_of(p_row)
            f_url = _download_url_of(p_row)
            tried_tids.add(f_tid)
            if attempt_idx > 0 and AVDB_GAP > 0:
                time.sleep(AVDB_GAP)
            attempt_idx += 1
            p_ok, p_note = avdb_submit(cfg, token, f_tid, download_url=f_url)
            parts.append(
                {
                    "tid": f_tid,
                    "title": f_title,
                    "size": f_size,
                    "ok": p_ok,
                    "note": p_note if p_ok else "",
                    "error": "" if p_ok else p_note,
                }
            )
            tried.append(
                {
                    "tid": f_tid,
                    "section": f_sec,
                    "size": f_size,
                    "ok": p_ok,
                    "note": p_note if p_ok else "",
                    "error": "" if p_ok else p_note,
                }
            )
            if p_ok:
                ok_parts += 1
            else:
                fail_parts += 1

        first_row = dedup_targets[0]
        sec0 = _section_of(first_row) or fallback_sec
        site0 = sec0 or _site_of(first_row)
        total_group = len(dedup_targets)
        if ok_parts > 0:
            ok_first = next((p for p in parts if p["ok"]), parts[0])
            if total_group > 1:
                if fail_parts == 0:
                    note = f"已提交全部分集（{ok_parts}/{total_group}）"
                else:
                    note = f"已提交部分分集（{ok_parts}/{total_group}，失败 {fail_parts}）"
            else:
                note = ok_first.get("note") or "已提交"
            if extracted_flag:
                note = f"{note}（已提取链接）"
            return {
                "ok": True,
                "tid": ok_first["tid"],
                "post_tid": group_post_tid,
                "title": ok_first["title"] or str(_first(first_row, "title", "name", default="") or ""),
                "section": sec0,
                "site": site0,
                "size": _size_label_of(first_row),
                "size_bytes": max(0, int(_size_bytes_of(first_row))),
                "file_count": total_group,
                "parts": parts,
                "note": note,
                "error": "",
                "fallback": len(failures) > 0,
                "extracted": extracted_flag,
                "link_pending": False,
                "link_status": "",
                "needs_extract_confirm": False,
                "tried": tried,
                "count": total_seen,
            }

        err_join = "；".join(f"tid={p['tid']}: {p['error']}" for p in parts if p.get("error"))
        label = _cand_label(sec0, _size_label_of(first_row), _num(_first(first_row, *_TID_KEYS)))
        failures.append(
            {"tid": _num(_first(first_row, *_TID_KEYS)), "section": sec0, "size": _size_label_of(first_row), "label": label, "error": err_join or "分集提交失败"}
        )
        return None

    def _try_rows(
        cand_rows: list[dict],
        fallback_sec: str,
        extracted_flag: bool = False,
        from_post_tid: bool = False,
        group_post_tid: int = 0,
    ) -> dict | None:
        nonlocal attempt_idx
        ready_cands = [r for r in cand_rows if not _is_link_pending(r)]
        if not ready_cands:
            return None

        # 情况 1：明确来自同一 post_tid 的多文件分集，整组提交
        if from_post_tid and len(ready_cands) > 1:
            return _submit_episode_group(
                ready_cands, fallback_sec, extracted_flag, group_post_tid or _post_tid_of(ready_cands[0])
            )

        for row in ready_cands:
            tid = _num(_first(row, *_TID_KEYS))
            title = str(_first(row, "title", "name", default="") or "")
            sec = _section_of(row) or fallback_sec
            site = sec or _site_of(row)
            size_label = _size_label_of(row)
            size_b = _size_bytes_of(row)
            f_url = _download_url_of(row)
            r_post_tid = _post_tid_of(row)
            label = _cand_label(sec, size_label, tid)
            if not tid:
                if failures:
                    logger.warning(f"   [-] ↪️ [回退] {key} {failures[-1]['label']} 失败，跳过无 tid 候选 {label}")
                err_msg = "搜索结果里没有 tid"
                failures.append({"tid": 0, "section": sec, "size": size_label, "label": label, "error": err_msg})
                tried.append({"tid": 0, "section": sec, "size": size_label, "ok": False, "error": err_msg})
                continue
            if tid in tried_tids:
                continue

            # 若同 post_tid 下存在多个不同 tid 的现成文件，视为分集组一并提交
            if r_post_tid > 0:
                siblings = [
                    x
                    for x in ready_cands
                    if _post_tid_of(x) == r_post_tid and _num(_first(x, *_TID_KEYS)) > 0
                ]
                distinct_tids = {_num(_first(x, *_TID_KEYS)) for x in siblings}
                if len(distinct_tids) > 1:
                    hit_grp = _submit_episode_group(siblings, fallback_sec, extracted_flag, r_post_tid)
                    if hit_grp is not None:
                        return hit_grp
                    continue

            tried_tids.add(tid)
            if failures:
                prev = failures[-1]
                logger.warning(
                    f"   [-] ↪️ [回退] {key} {prev['label']} 失败（{prev['error']}），改试 {label}"
                )
            if attempt_idx > 0 and AVDB_GAP > 0:
                time.sleep(AVDB_GAP)
            attempt_idx += 1
            ok, submit_note = avdb_submit(cfg, token, tid, download_url=f_url)

            # 原帖已换成文件 ID 时，自动通过 post_tid 转译并接续提交
            if not ok and _is_post_converted_error(submit_note):
                lookup_pt = r_post_tid or tid
                p_rows, p_err = avdb_post_torrents(cfg, token, lookup_pt)
                if not p_err and p_rows:
                    p_ready = _sort_by_size_desc(
                        [x for x in p_rows if not _is_link_pending(x) and _num(_first(x, *_TID_KEYS)) != tid]
                    )
                    if p_ready:
                        logger.info(
                            f"   [-] 🔀 [原帖转译] {key} 原帖 tid={tid} 已拆出 {len(p_ready)} 个文件 ID，自动改用新文件 ID 提交"
                        )
                        hit_conv = _submit_episode_group(p_ready, sec, extracted_flag, lookup_pt)
                        if hit_conv is not None:
                            return hit_conv
                        continue

            if ok:
                tried.append({"tid": tid, "section": sec, "size": size_label, "ok": True, "note": submit_note})
                is_fallback = len(failures) > 0
                note = submit_note
                if extracted_flag:
                    note = f"{note}（已提取链接）"
                if is_fallback:
                    first_sec = failures[0]["section"]
                    if sec and first_sec and sec.lower() != first_sec.lower():
                        note = f"{note} [回退自 {first_sec} → {sec}]"
                    elif sec != first_sec:
                        note = f"{note} [回退自 {first_sec or '首选项'} → {sec or label}]"
                    else:
                        note = f"{note} [同板块回退至 {label}]"
                return {
                    "ok": True,
                    "tid": tid,
                    "post_tid": r_post_tid,
                    "title": title,
                    "section": sec,
                    "site": site,
                    "size": size_label,
                    "size_bytes": max(0, int(size_b)) if size_b > 0 else 0,
                    "file_count": 1,
                    "parts": [{"tid": tid, "title": title, "size": size_label, "ok": True, "note": submit_note, "error": ""}],
                    "note": note,
                    "error": "",
                    "fallback": is_fallback,
                    "extracted": extracted_flag,
                    "link_pending": False,
                    "link_status": "",
                    "needs_extract_confirm": False,
                    "tried": tried,
                    "count": total_seen,
                }
            failures.append({"tid": tid, "section": sec, "size": size_label, "label": label, "error": submit_note})
            tried.append({"tid": tid, "section": sec, "size": size_label, "ok": False, "error": submit_note})
        return None

    # 第一阶段：按当前现成候选队列顺序尝试（已按板块优先级 → 体积从大到小排序）
    if ready_rows:
        hit = _try_rows(ready_rows, "" if rows_have_section else picked_section)
        if hit is not None:
            return hit

    # 第二阶段：响应不含板块字段时，懒加载继续查询后续优先级板块的现成链接
    if not rows_have_section:
        wanted = effective_sections(cfg, lib)
        if len(wanted) > 1:
            start_idx = -1
            cur_low = str(picked_section or "").strip().lower()
            if cur_low:
                for i, s in enumerate(wanted):
                    if s.lower() == cur_low:
                        start_idx = i
                        break
            for next_sec in wanted[start_idx + 1 :]:
                if cur_low and next_sec.lower() == cur_low:
                    continue
                if AVDB_GAP > 0:
                    time.sleep(AVDB_GAP)
                sub_rows, sub_err = avdb_search(cfg, token, key, lib, section=next_sec)
                if sub_err:
                    err_msg = f"搜索失败: {sub_err}"
                    failures.append({"tid": 0, "section": next_sec, "size": "", "label": next_sec, "error": err_msg})
                    tried.append({"tid": 0, "section": next_sec, "size": "", "ok": False, "error": err_msg})
                    continue
                if not sub_rows:
                    continue
                sorted_sub = _sort_by_size_desc(sub_rows)
                total_seen += len(sorted_sub)
                sub_ready = [r for r in sorted_sub if not _is_link_pending(r)]
                sub_pending = [r for r in sorted_sub if _is_link_pending(r)]
                if sub_pending:
                    pending_rows.extend(sub_pending)
                if sub_ready:
                    hit = _try_rows(sub_ready, next_sec)
                    if hit is not None:
                        return hit

    # 第三阶段：无可用现成链接，若存在待提取候选则按 allow_extract 分流
    if pending_rows:
        target = pending_rows[0]
        p_tid = _num(_first(target, *_TID_KEYS))
        p_post_tid = _post_tid_of(target) or p_tid
        p_title = str(_first(target, "title", "name", default="") or "")
        p_sec = _section_of(target) or picked_section
        p_site = p_sec or _site_of(target)
        p_status = _link_status_of(target)
        if not allow_extract:
            msg = _pending_summary(target)
            return {
                "ok": False,
                "tid": p_tid,
                "post_tid": p_post_tid,
                "title": p_title,
                "section": p_sec,
                "site": p_site,
                "note": msg,
                "error": msg,
                "fallback": False,
                "extracted": False,
                "link_pending": True,
                "link_status": p_status,
                "needs_extract_confirm": True,
                "tried": tried,
                "count": total_seen,
            }

        ext_rows, ext_sec, ext_err, ext_meta = avdb_extract_and_wait(
            cfg, token, key, lib, target, retry_on_attempted=retry_on_attempted
        )
        res_post_tid = _num(ext_meta.get("post_tid")) or p_post_tid
        if ext_rows:
            hit = _try_rows(
                ext_rows,
                ext_sec or p_sec,
                extracted_flag=True,
                from_post_tid=bool(ext_meta.get("from_post_tid")),
                group_post_tid=res_post_tid,
            )
            if hit is not None:
                return hit
            if failures:
                summary = failures[-1]["error"]
            else:
                summary = "提取链接成功，但未找到可提交的有效资源"
            return {
                "ok": False,
                "tid": p_tid,
                "post_tid": res_post_tid,
                "title": p_title,
                "section": ext_sec or p_sec,
                "site": p_site,
                "note": summary,
                "error": summary,
                "fallback": False,
                "extracted": True,
                "link_pending": False,
                "link_status": "",
                "needs_extract_confirm": False,
                "tried": tried,
                "count": total_seen,
            }

        return {
            "ok": False,
            "tid": p_tid,
            "post_tid": res_post_tid,
            "title": p_title,
            "section": ext_sec or p_sec,
            "site": p_site,
            "note": ext_err,
            "error": ext_err,
            "fallback": False,
            "extracted": bool(ext_meta.get("extracted")),
            "link_pending": True,
            "link_status": str(ext_meta.get("status") or p_status),
            "needs_extract_confirm": False,
            "tried": tried,
            "count": total_seen,
        }

    # 全部候选与板块均提交失败
    tid0 = _num(_first(rows[0], *_TID_KEYS)) if rows else 0
    post_tid0 = _post_tid_of(rows[0]) if rows else 0
    title0 = str(_first(rows[0], "title", "name", default="") or "") if rows else ""
    sec0 = (picked_section or _section_of(rows[0])) if rows else ""
    site0 = (sec0 or _site_of(rows[0])) if rows else ""
    if len(failures) == 1:
        summary = failures[0]["error"]
    elif failures:
        summary = f"全部 {len(failures)} 个候选均提交失败：" + "；".join(
            f"{f['label']}: {f['error']}" for f in failures
        )
    else:
        summary = "搜索结果里没有 tid"
    return {
        "ok": False,
        "tid": tid0,
        "post_tid": post_tid0,
        "title": title0,
        "section": sec0,
        "site": site0,
        "note": summary,
        "error": summary,
        "fallback": False,
        "extracted": False,
        "link_pending": False,
        "link_status": "",
        "needs_extract_confirm": False,
        "tried": tried,
        "count": total_seen,
    }


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------
def judge_item(cfg: dict, lib: dict, item: dict, status_map: dict | None = None) -> dict:
    """对单个 Emby 条目做三级判定。

    返回 ``{key, kind, path, tags, is_ltx, hits:[...], title, emby_id}``。
    """
    path = _item_path(item)
    title = str(_first(item, "Name", "name", default="") or "")
    emby_id = str(_first(item, "Id", "id", default="") or "")
    key, kind = extract_key(path or title)
    tags = _item_tags(item)
    keywords = cfg.get("MARK_KEYWORDS") or ["ltx"]
    mode = lib.get("judge") or ltx_store.DEFAULT_JUDGE

    hits: list[str] = []
    # L1：文件名/路径
    if mode in ("path", "path+tags", "path+avdb", "all"):
        hit = _match_keywords([path, os.path.basename(path or "")], keywords)
        if hit:
            hits.append(f"path:{hit}")
    # L2：Emby 标签
    if mode in ("path+tags", "all"):
        hit = _match_keywords(tags, keywords)
        if hit:
            hits.append(f"tag:{hit}")
    # L3：avdb 来源（沿用 MARK_KEYWORDS 匹配 sites 与 sections）
    if mode in ("path+avdb", "all") and status_map and key:
        st = status_map.get(key.upper()) or {}
        source_tokens = [str(s) for s in (st.get("sites") or [])] + [str(s) for s in (st.get("sections") or [])]
        source_text = " ".join(source_tokens)
        hit = _match_keywords([source_text], keywords)
        if hit:
            hits.append(f"avdb:{hit}")

    local_size_bytes = _item_size_bytes(item)
    return {
        "key": key,
        "kind": kind,
        "path": path,
        "title": title,
        "emby_id": emby_id,
        "tags": tags,
        "is_ltx": bool(hits),
        "hits": hits,
        "local_size_bytes": local_size_bytes,
        "local_size": _format_size(local_size_bytes),
    }


# ---------------------------------------------------------------------------
# LTXLib 兜底判定与提交辅助
# ---------------------------------------------------------------------------
def is_ltxlib_enabled(cfg: dict, lib: dict | None = None) -> bool:
    """仅当全局总开关与当前媒体库独立开关同时开启时返回 True。"""
    if not bool(cfg.get("LTXLIB_FALLBACK_ENABLED", False)):
        return False
    if isinstance(lib, dict):
        return bool(lib.get("ltxlib_fallback", True))
    return True


def _submit_ltxlib_candidate(
    cfg: dict,
    key: str,
    *,
    resource_id: str = "",
    direct_link: str = "",
) -> dict:
    """阶段 B：直连 LTXLib 加密接口取链并推送到 CD2 指定离线目录。"""
    claim = ltxlib_client.claim_link(cfg, key, resource_id=resource_id, direct_link=direct_link)
    if not claim.get("ok"):
        err = str(claim.get("error") or "LTXLib 取链失败")
        return {
            "ok": False,
            "link": "",
            "link_type": "",
            "title": "",
            "note": err,
            "error": err,
            "error_kind": str(claim.get("error_kind") or "claim_failed"),
        }
    link = str(claim.get("link") or "").strip()
    link_type = str(claim.get("link_type") or "").strip()
    title = str(claim.get("title") or "").strip()
    ok, cd2_note, cd2_kind = ltxlib_client.submit_to_cd2(cfg, link)
    if not ok:
        return {
            "ok": False,
            "link": link,
            "link_type": link_type,
            "title": title,
            "note": cd2_note,
            "error": cd2_note,
            "error_kind": cd2_kind,
        }
    note = f"{cd2_note}（LTXLib {link_type or 'link'}）"
    return {
        "ok": True,
        "link": link,
        "link_type": link_type,
        "title": title,
        "note": note,
        "error": "",
        "error_kind": "",
    }


def _ltxlib_note(probe: dict) -> str:
    parts = ["LTXLib 兜底"]
    if probe.get("link_type"):
        parts.append(str(probe["link_type"]))
    if probe.get("size_label"):
        parts.append(str(probe["size_label"]))
    return " · ".join(parts)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
# LTX 扫描与补全专用锁（Emby 刷新使用独立 _refresh_lock，互不阻塞）
_task_lock = threading.RLock()
_refresh_lock = threading.RLock()


def run_library_task(
    lib_id: str,
    trigger: str = "manual",
    dry_run: bool | None = None,
    mode: str = "full",
    auto_submit: bool | None = None,
) -> dict:
    """扫描一个媒体库：判定 → 查 avdb →（仅补全任务）提交下载。

    ``mode``：``full`` 全量（重扫整库）或 ``incr`` 增量（只看状态里还没记录过的
    新条目，已记录过的直接跳过，适合高频定时）。

    ``auto_submit``：是否自动提交下载。留空时按触发来源决定——
    手动扫描（``manual``）只扫描不下载；定时补全（``schedule``）自动下载，
    仍受「模拟运行」与「单次上限」约束。

    返回摘要 dict，异常情况放在 ``error`` 里，不抛给调用方。
    """
    if auto_submit is None:
        auto_submit = trigger == "schedule"
    with _task_lock:
        return _run_library_task(lib_id, trigger, dry_run, mode, bool(auto_submit))


def _run_library_task(lib_id: str, trigger: str, dry_run: bool | None, mode: str, auto: bool) -> dict:
    mode = "incr" if str(mode or "").lower() in ("incr", "incremental", "delta") else "full"
    started = time.time()
    lib = ltx_store.find_library(lib_id)
    if not lib:
        return {"ok": False, "error": f"媒体库 {lib_id} 不存在", "library_id": lib_id}

    cfg = ltx_store.current_ltx_config()
    lib_name = lib.get("name") or lib_id
    if dry_run is None:
        dry_run = bool(cfg.get("DRY_RUN", True))
    tag = "定时" if trigger == "schedule" else "手动"
    mode_label = "全量" if mode == "full" else "增量"
    action_label = "补全" if auto else "扫描"
    dry_hint = "（模拟运行）" if (auto and dry_run) else ""
    logger.info(
        f"🧩 [LTX] [{tag}·{mode_label}{action_label}] 开始处理媒体库「{lib_name}」"
        f"{dry_hint}..."
    )
    progress.begin("ltx", 0, phase=f"读取媒体库「{lib_name}」")

    items, err = emby_items(cfg, lib_id)
    if err:
        logger.error(f"🧩 [LTX] [{tag}] 媒体库「{lib_name}」读取失败: {err}")
        progress.finish("ltx", ok=False, message=f"读取媒体库失败：{err}")
        ltx_store.set_scan_result(lib_id, ok=False, error=err, trigger=trigger, scanned=0, candidates=0, submitted=0)
        ltx_store.save_state()
        return {"ok": False, "error": err, "library_id": lib_id, "library_name": lib_name}

    if _scan_stop_event.is_set():
        elapsed = round(time.time() - started, 1)
        logger.info(f"🧩 [LTX] [{tag}·{mode_label}{action_label}] 媒体库「{lib_name}」扫描已手动停止（读取阶段），用时 {elapsed}s。")
        ltx_store.set_scan_result(
            lib_id,
            ok=True,
            stopped=True,
            error="",
            trigger=trigger,
            mode=mode,
            auto_submit=auto,
            scanned=0,
            total=len(items),
            skipped=0,
            already=0,
            candidates=0,
            unrecognized=0,
            found=0,
            submitted=0,
            elapsed=elapsed,
            details=[],
        )
        ltx_store.save_state()
        progress.finish("ltx", ok=True, message=f"「{lib_name}」扫描已手动停止", current=0, total=len(items))
        return {
            "ok": True,
            "stopped": True,
            "library_id": lib_id,
            "library_name": lib_name,
            "mode": mode,
            "auto_submit": auto,
            "scanned": 0,
            "total": len(items),
            "skipped": 0,
            "already": 0,
            "candidates": 0,
            "unrecognized": 0,
            "found": 0,
            "submitted": 0,
            "elapsed": elapsed,
            "details": [],
        }

    # 增量：只处理状态里还没出现过的番号，已记录的一律跳过
    total_items = len(items)
    progress.update(
        "ltx",
        total=total_items,
        current=0,
        phase="判定是否已是 LTX",
        detail=f"媒体库「{lib_name}」共 {total_items} 个条目",
    )
    skipped_known = 0
    if mode == "incr":
        known = {str(k).upper() for k in (ltx_store.all_items() or {})}
        fresh: list[dict] = []
        for it in items:
            key, _kind = extract_key(_item_path(it) or str(_first(it, "Name", default="") or ""))
            if key and key.upper() in known:
                continue
            fresh.append(it)
        skipped_known = total_items - len(fresh)
        items = fresh
        logger.info(
            f"🧩 [LTX] [{tag}·{mode_label}] 增量模式：全库 {total_items} 个条目，"
            f"跳过已记录 {skipped_known} 个，本次处理 {len(items)} 个。"
        )
        if not items:
            logger.info(f"🧩 [LTX] [{tag}·{mode_label}] 媒体库「{lib_name}」没有新增条目，本次结束。")
            ltx_store.set_scan_result(
                lib_id,
                ok=True,
                error="",
                trigger=trigger,
                mode=mode,
                scanned=0,
                total=total_items,
                skipped=skipped_known,
                already=0,
                candidates=0,
                unrecognized=0,
                found=0,
                submitted=0,
                elapsed=0.0,
                details=[],
            )
            ltx_store.save_state()
            progress.finish(
                "ltx",
                ok=True,
                message=f"没有新增条目（全库 {total_items} 个，跳过已记录 {skipped_known} 个）",
                current=total_items,
                total=total_items,
            )
            return {
                "ok": True,
                "library_id": lib_id,
                "library_name": lib_name,
                "mode": mode,
                "scanned": 0,
                "total": total_items,
                "skipped": skipped_known,
                "already": 0,
                "candidates": 0,
                "unrecognized": 0,
                "found": 0,
                "submitted": 0,
                "elapsed": 0.0,
                "details": [],
            }

    # L3 需要先把番号批量喂给 avdb
    status_map: dict = {}
    token, tok_err = avdb_token(cfg)
    if lib.get("judge") in ("path+avdb", "all") and token:
        keys: list[str] = []
        for it in items:
            k, _kind = extract_key(_item_path(it) or str(_first(it, "Name", default="") or ""))
            if k and k.upper() not in keys:
                keys.append(k.upper())
        # 分批反查，每批 100 个
        for i in range(0, len(keys), 100):
            if _scan_stop_event.is_set():
                break
            chunk = keys[i : i + 100]
            got, st_err = avdb_library_status(cfg, token, chunk)
            if st_err:
                if not looks_like_jwt(token) and ("401" in st_err or "403" in st_err):
                    logger.info("🧩 [LTX] 当前为纯访问令牌模式，跳过 L3 avdb 来源反查（仅使用路径/标签判定）。")
                else:
                    logger.warning(f"🧩 [LTX] avdb 来源反查失败（已降级为只靠路径/标签）: {st_err}")
                break
            status_map.update(got)
            if _sleep_or_stop(AVDB_GAP):
                break
        logger.info(f"🧩 [LTX] avdb 来源反查完成：{len(status_map)} 个番号有结果。")
    elif lib.get("judge") in ("path+avdb", "all") and tok_err:
        logger.warning(f"🧩 [LTX] avdb 未就绪（{tok_err}），本次只用路径/标签判定。")

    judged: list[dict] = []
    stopped = _scan_stop_event.is_set()
    if not stopped:
        for idx, it in enumerate(items, 1):
            if _scan_stop_event.is_set():
                stopped = True
                break
            info = judge_item(cfg, lib, it, status_map)
            judged.append(info)
            if info["key"]:
                ltx_store.upsert_item(
                    info["key"],
                    title=info["title"],
                    path=info["path"],
                    kind=info["kind"],
                    emby_id=info["emby_id"],
                    library_id=lib_id,
                    library_name=lib_name,
                    is_ltx=info["is_ltx"],
                    judge_hits=info["hits"],
                    tags=info["tags"][:12],
                    cover_sig=_cover_sig(it),
                    local_size=info.get("local_size") or "",
                    local_size_bytes=int(info.get("local_size_bytes") or 0),
                )
            if idx % 25 == 0 or idx == len(items):
                already_n = sum(1 for j in judged if j["is_ltx"])
                progress.update(
                    "ltx",
                    current=idx,
                    detail=f"已判定 {idx}/{len(items)} 个条目 · 已是 LTX {already_n} 个",
                )

    already = [j for j in judged if j["is_ltx"]]
    candidates = [j for j in judged if j["key"] and not j["is_ltx"]]
    unrecognized = [j for j in judged if not j["key"]]
    if stopped:
        elapsed = round(time.time() - started, 1)
        logger.info(
            f"🧩 [LTX] [{tag}·{mode_label}{action_label}] 媒体库「{lib_name}」扫描已手动停止"
            f"（已判定 {len(judged)}/{len(items)}），用时 {elapsed}s。"
        )
        ltx_store.set_scan_result(
            lib_id,
            ok=True,
            stopped=True,
            error="",
            trigger=trigger,
            mode=mode,
            auto_submit=auto,
            scanned=len(judged),
            total=total_items,
            skipped=skipped_known,
            already=len(already),
            candidates=len(candidates),
            unrecognized=len(unrecognized),
            found=0,
            submitted=0,
            elapsed=elapsed,
            details=[],
        )
        ltx_store.save_state()
        progress.finish(
            "ltx",
            ok=True,
            message=f"「{lib_name}」扫描已手动停止（已判定 {len(judged)}/{len(items)}）",
            current=len(judged),
            total=len(items),
        )
        return {
            "ok": True,
            "stopped": True,
            "library_id": lib_id,
            "library_name": lib_name,
            "mode": mode,
            "auto_submit": auto,
            "scanned": len(judged),
            "total": total_items,
            "skipped": skipped_known,
            "already": len(already),
            "candidates": len(candidates),
            "unrecognized": len(unrecognized),
            "found": 0,
            "submitted": 0,
            "elapsed": elapsed,
            "details": [],
        }
    logger.info(
        f"🧩 [LTX] 媒体库「{lib_name}」共 {len(items)} 个条目："
        f"已是 LTX {len(already)} 个，待补 {len(candidates)} 个，认不出番号 {len(unrecognized)} 个。"
    )

    # 查 avdb 是否有 LTX 资源（avdb 无资源时才按开关走 LTXLib 兜底）
    per_run = int(lib.get("max_per_run") or 0) or int(cfg.get("MAX_PER_RUN") or 30)
    submitted = 0
    found = 0
    details: list[dict] = []
    ltxlib_on = is_ltxlib_enabled(cfg, lib)
    if ltxlib_on:
        ck_skip = ltxlib_client.cookie_skip_reason(cfg)
        if ck_skip:
            logger.warning(f"🧩 [LTX] [LTXLib] {ck_skip}")
            ltxlib_on = False
    ltxlib_circuit_err = ""
    ltxlib_net_fails = 0
    ltxlib_queried = 0
    ltxlib_gap = float(cfg.get("LTXLIB_GAP") if cfg.get("LTXLIB_GAP") is not None else 1.0)
    checked = 0
    stopped = False
    search_token = token
    if candidates and not search_token:
        search_token, tok_err = avdb_token(cfg, force_login=True)
        if not search_token:
            logger.error(f"🧩 [LTX] avdb 不可用: {tok_err}")
            ltx_store.set_scan_result(
                lib_id,
                ok=False,
                error=tok_err,
                trigger=trigger,
                scanned=len(items),
                candidates=len(candidates),
                submitted=0,
            )
            ltx_store.save_state()
            progress.finish("ltx", ok=False, message=f"avdb 不可用：{tok_err}")
            return {
                "ok": False,
                "error": tok_err,
                "library_id": lib_id,
                "library_name": lib_name,
                "scanned": len(items),
                "candidates": len(candidates),
            }

    progress.update(
        "ltx",
        total=len(candidates),
        current=0,
        phase="查 avdb 资源",
        detail=f"{len(candidates)} 个待补番号要去 avdb 找 LTX 资源",
    )

    for idx, cand in enumerate(candidates, 1):
        if _scan_stop_event.is_set():
            stopped = True
            break
        key = cand["key"]
        progress.update(
            "ltx",
            current=idx - 1,
            detail=(
                f"正在查「{key}」（{idx}/{len(candidates)}）"
                f" · 已找到 {found} · 已提交 {submitted}"
            ),
        )
        rows, picked_section, err = search_and_pick(cfg, search_token, key, lib)
        checked = idx
        if _sleep_or_stop(AVDB_GAP):
            stopped = True
            break
        if err:
            logger.warning(f"🧩 [LTX] 搜索「{key}」失败: {err}")
            details.append({"fanhao": key, "title": cand["title"], "state": "搜索失败", "note": err})
            ltx_store.upsert_item(key, source_state="error", source_note=err)
            continue

        if not rows:
            if not ltxlib_on:
                details.append({"fanhao": key, "title": cand["title"], "state": "无匹配资源", "note": ""})
                ltx_store.upsert_item(
                    key,
                    source_state="none",
                    source_provider="",
                    source_count=0,
                    source_note="",
                )
                continue

            if ltxlib_circuit_err:
                note = f"LTXLib 已熔断跳过：{ltxlib_circuit_err}"
                details.append({"fanhao": key, "title": cand["title"], "state": "无匹配资源", "note": note})
                prev_it = ltx_store.get_item(key)
                if prev_it.get("source_state") == "found":
                    ltx_store.upsert_item(key, source_note=note)
                else:
                    ltx_store.upsert_item(
                        key,
                        source_state="none",
                        source_provider="",
                        source_count=0,
                        source_note=note,
                    )
                continue

            if ltxlib_queried > 0 and ltxlib_gap > 0:
                if _sleep_or_stop(ltxlib_gap):
                    stopped = True
                    break
            ltxlib_queried += 1
            probe = ltxlib_client.lookup_fanhao(cfg, key, stop_event=_scan_stop_event)
            if not probe.get("ok"):
                p_kind = str(probe.get("error_kind") or "")
                if p_kind == "stopped" or _scan_stop_event.is_set():
                    stopped = True
                    break
                p_err = str(probe.get("error") or "LTXLib 查询失败")
                logger.warning(f"🧩 [LTX] [LTXLib] 探测「{key}」失败: {p_err}")
                if p_kind == "network":
                    ltxlib_net_fails += 1
                    if ltxlib_net_fails >= LTXLIB_NET_FAIL_THRESHOLD:
                        ltxlib_circuit_err = (
                            f"连续 {ltxlib_net_fails} 次连接失败，已熔断暂停兜底（最近错误：{p_err}）"
                        )
                        logger.warning(f"🧩 [LTX] [LTXLib] {ltxlib_circuit_err}")
                elif p_kind in ltxlib_client.CIRCUIT_BREAK_KINDS:
                    ltxlib_circuit_err = p_err
                    if p_kind == "cookie_expired":
                        ltx_store.set_ltxlib_cookie_invalid(
                            ltxlib_client.cookie_digest(str(cfg.get("LTXLIB_COOKIE") or "")),
                            p_err,
                        )
                    logger.warning(f"🧩 [LTX] [LTXLib] 触发本轮熔断，后续番号跳过兜底查询：{p_err}")
                details.append({"fanhao": key, "title": cand["title"], "state": "无匹配资源", "note": p_err})
                prev_it = ltx_store.get_item(key)
                if prev_it.get("source_state") == "found":
                    ltx_store.upsert_item(key, source_note=p_err)
                else:
                    ltx_store.upsert_item(
                        key,
                        source_state="none",
                        source_provider="",
                        source_count=0,
                        source_note=p_err,
                    )
                continue

            ltxlib_net_fails = 0
            if ltx_store.clear_ltxlib_cookie_invalid():
                ltx_store.save_state()
            if not probe.get("found"):
                details.append({"fanhao": key, "title": cand["title"], "state": "无匹配资源", "note": ""})
                ltx_store.upsert_item(
                    key,
                    source_state="none",
                    source_provider="",
                    source_count=0,
                    source_note="",
                )
                continue

            found += 1
            lb_title = str(probe.get("title") or "")
            lb_size = str(probe.get("size_label") or "")
            lb_note = _ltxlib_note(probe)
            ltx_store.upsert_item(
                key,
                source_state="found",
                source_provider="ltxlib",
                source_count=1,
                source_tid=0,
                source_title=lb_title,
                source_site="ltxlib",
                source_section="LTXLib",
                source_size=lb_size,
                source_note=lb_note,
            )
            logger.info(f"   [-] 🛟 [LTXLib 兜底] {key} 命中资源（{lb_note}）{lb_title}")

            if not auto:
                details.append({"fanhao": key, "title": cand["title"], "state": "找到资源（LTXLib 兜底，仅扫描）", "note": lb_title})
                continue
            if not dry_run and (ltx_store.get_item(key).get("download_state") == "submitted"):
                details.append({"fanhao": key, "title": cand["title"], "state": "已提交过（跳过）", "note": lb_title})
                continue
            if submitted >= per_run:
                details.append({"fanhao": key, "title": cand["title"], "state": "找到资源（超出单次上限）", "note": lb_title})
                continue
            if dry_run:
                logger.info(f"   [-] 🧪 [模拟] [LTXLib] 将从 LTXLib 取链并推送 CD2: {key} {lb_title}")
                details.append({"fanhao": key, "title": cand["title"], "state": "模拟提交（LTXLib）", "note": lb_title})
                ltx_store.upsert_item(key, download_state="dry_run", download_note=f"模拟 · {lb_note}")
                continue

            sub = _submit_ltxlib_candidate(
                cfg,
                key,
                resource_id=str(probe.get("resource_id") or ""),
                direct_link=str(probe.get("direct_link") or ""),
            )
            if sub["ok"]:
                submitted += 1
                logger.info(f"   [-] ✅ [下载·LTXLib] {key} {sub['note']} {sub['title'] or lb_title}")
                ltx_store.upsert_item(
                    key,
                    source_provider="ltxlib",
                    source_site="ltxlib",
                    source_section="LTXLib",
                    download_state="submitted",
                    download_note=sub["note"],
                    submitted_at=time.time(),
                )
                details.append({"fanhao": key, "title": cand["title"], "state": "已提交下载（LTXLib）", "note": sub["note"]})
            else:
                logger.warning(f"   [-] ❌ [下载·LTXLib] {key} 提交失败: {sub['error']}")
                if sub.get("error_kind") in ltxlib_client.CIRCUIT_BREAK_KINDS:
                    ltxlib_circuit_err = sub["error"]
                    if sub.get("error_kind") == "cookie_expired":
                        ltx_store.set_ltxlib_cookie_invalid(
                            ltxlib_client.cookie_digest(str(cfg.get("LTXLIB_COOKIE") or "")),
                            sub["error"],
                        )
                    logger.warning(f"🧩 [LTX] [LTXLib] 触发本轮熔断，后续番号跳过兜底提交：{sub['error']}")
                ltx_store.upsert_item(
                    key,
                    download_state="failed",
                    download_note=sub["error"],
                )
                details.append({"fanhao": key, "title": cand["title"], "state": "提交失败（LTXLib）", "note": sub["error"]})
            continue

        found += 1
        tid = _num(_first(rows[0], *_TID_KEYS))
        title = str(_first(rows[0], "title", "name", default="") or "")
        site = picked_section or _site_of(rows[0])
        all_pending = all(_is_link_pending(r) for r in rows)
        pending_status = _link_status_of(rows[0]) if all_pending else ""
        pending_note = _pending_summary(rows[0]) if all_pending else ""
        src_meta = _avdb_source_fields(rows[0], picked_section)
        ltx_store.upsert_item(
            key,
            source_state="found",
            source_provider="avdb",
            source_count=len(rows),
            source_tid=tid,
            source_title=title,
            source_site=site,
            source_section=picked_section,
            source_link_pending=all_pending,
            source_link_status=pending_status,
            source_note=pending_note,
            **src_meta,
        )
        if len(rows) > 1:
            logger.info(
                f"   [-] 🧭 [板块序] {key} 命中 {len(rows)} 个资源，"
                f"按优先级选「{picked_section or _site_of(rows[0]) or '未知板块'}」"
            )

        if not auto:
            state_label = "找到待提取资源（仅扫描，不自动提取）" if all_pending else "找到资源（仅扫描，不自动下载）"
            details.append({"fanhao": key, "title": cand["title"], "state": state_label, "note": pending_note or title})
            continue
        if not dry_run and (ltx_store.get_item(key).get("download_state") == "submitted"):
            details.append({"fanhao": key, "title": cand["title"], "state": "已提交过（跳过）", "note": title})
            continue
        if submitted >= per_run:
            details.append({"fanhao": key, "title": cand["title"], "state": "找到资源（超出单次上限）", "note": title})
            continue
        allow_extract = bool(cfg.get("AVDB_AUTO_EXTRACT", False))
        if all_pending and not allow_extract:
            logger.info(f"   [-] ⏭️ [跳过待提取] {key} {pending_note}")
            details.append({"fanhao": key, "title": cand["title"], "state": "跳过待提取链接", "note": pending_note})
            continue
        if all_pending and allow_extract:
            min_skip = _extract_min_size_skip_reason(cfg, rows[0])
            if min_skip:
                logger.info(f"   [-] ⏭️ [体积过滤] {key} {min_skip}")
                ltx_store.upsert_item(key, source_note=min_skip)
                details.append({"fanhao": key, "title": cand["title"], "state": "跳过待提取（体积偏小）", "note": min_skip})
                continue
        if dry_run:
            if all_pending:
                logger.info(f"   [-] 🧪 [模拟] 将先通过 Avdb 提取链接再提交下载: {key} (tid={tid}) {title}")
                details.append({"fanhao": key, "title": cand["title"], "state": "模拟提取并提交", "note": pending_note or title})
            else:
                logger.info(f"   [-] 🧪 [模拟] 将提交下载: {key} (tid={tid}) {title}")
                details.append({"fanhao": key, "title": cand["title"], "state": "模拟提交", "note": title})
            ltx_store.upsert_item(key, download_state="dry_run")
            continue

        sub = submit_with_fallback(
            cfg, search_token, key, lib, rows, picked_section, allow_extract=allow_extract
        )
        time.sleep(AVDB_GAP)
        if sub["ok"]:
            submitted += 1
            if sub.get("extracted"):
                logger.info(
                    f"   [-] ✅ [下载·已提取] {key} 已提交 (tid={sub['tid']}, 板块={sub['section'] or '未知'}) "
                    f"{sub['note']} {sub['title']}"
                )
            elif sub["fallback"]:
                logger.info(
                    f"   [-] ✅ [下载·回退] {key} 已提交 (tid={sub['tid']}, 板块={sub['section'] or '未知'}) "
                    f"{sub['note']} {sub['title']}"
                )
            else:
                logger.info(f"   [-] ✅ [下载] {key} 已提交 (tid={sub['tid']}) {sub['title']}")
            sub_size_updates = {}
            if sub.get("size"):
                sub_size_updates["source_size"] = sub["size"]
            if sub.get("size_bytes"):
                sub_size_updates["source_size_bytes"] = int(sub["size_bytes"])
            if sub.get("file_count"):
                sub_size_updates["source_file_count"] = int(sub["file_count"])
            if sub.get("post_tid"):
                sub_size_updates["source_post_tid"] = int(sub["post_tid"])
            ltx_store.upsert_item(
                key,
                source_count=sub["count"],
                source_tid=sub["tid"],
                source_title=sub["title"],
                source_site=sub["site"],
                source_section=sub["section"],
                source_link_pending=False,
                source_link_status="",
                source_note="",
                download_state="submitted",
                download_note=sub["note"],
                submitted_at=time.time(),
                **sub_size_updates,
            )
            details.append({"fanhao": key, "title": cand["title"], "state": "已提交下载", "note": sub["title"]})
        elif sub.get("link_pending") and sub.get("link_status") == "resolving":
            logger.info(f"   [-] ⏳ [等待取链] {key}: {sub['error']}")
            ltx_store.upsert_item(
                key,
                source_count=sub["count"],
                source_link_pending=True,
                source_link_status="resolving",
                source_post_tid=int(sub.get("post_tid") or 0) or None,
                source_note=sub["error"],
                download_note=sub["error"],
            )
            details.append({"fanhao": key, "title": cand["title"], "state": "等待提取链接", "note": sub["error"]})
        else:
            logger.warning(f"   [-] ❌ [下载] {key} 提交失败: {sub['error']}")
            ltx_store.upsert_item(
                key,
                source_count=sub["count"],
                source_link_pending=bool(sub.get("link_pending")),
                source_link_status=str(sub.get("link_status") or ""),
                source_post_tid=int(sub.get("post_tid") or 0) or None,
                source_note=sub["error"] if sub.get("link_pending") else "",
                download_state="failed",
                download_note=sub["error"],
            )
            details.append({"fanhao": key, "title": cand["title"], "state": "提交失败", "note": sub["error"]})

    elapsed = round(time.time() - started, 1)
    if stopped:
        progress.update("ltx", current=checked, detail=f"已停止（已查 {checked}/{len(candidates)}）")
        logger.info(
            f"🧩 [LTX] [{tag}·{mode_label}{action_label}] 媒体库「{lib_name}」已手动停止："
            f"已查 {checked}/{len(candidates)} 个候选，找到资源 {found} 个，提交下载 {submitted} 个，用时 {elapsed}s。"
        )
    else:
        progress.update("ltx", current=len(candidates), detail=f"已查完 {len(candidates)} 个番号")
        logger.info(
            f"🧩 [LTX] [{tag}·{mode_label}{action_label}] 媒体库「{lib_name}」结束："
            f"处理 {len(items)} 个条目，找到资源 {found} 个，提交下载 {submitted} 个，用时 {elapsed}s。"
        )
    ltx_store.set_scan_result(
        lib_id,
        ok=True,
        stopped=stopped,
        error="",
        trigger=trigger,
        mode=mode,
        auto_submit=auto,
        scanned=len(items),
        total=total_items,
        skipped=skipped_known,
        already=len(already),
        candidates=len(candidates),
        unrecognized=len(unrecognized),
        found=found,
        submitted=submitted,
        elapsed=elapsed,
        details=details[:200],
    )
    ltx_store.save_state()
    if stopped:
        progress.finish(
            "ltx",
            ok=True,
            message=f"「{lib_name}」扫描已手动停止（已查 {checked}/{len(candidates)}，找到资源 {found} 个）",
            current=checked,
            total=len(candidates),
        )
    else:
        tail_msg = f"，提交 {submitted} 个" if auto else ""
        progress.finish(
            "ltx",
            ok=True,
            message=(
                f"「{lib_name}」处理 {len(items)} 个条目：已是 LTX {len(already)} 个，"
                f"待补 {len(candidates)} 个，找到资源 {found} 个{tail_msg}"
            ),
            current=len(candidates),
            total=len(candidates),
        )
    return {
        "ok": True,
        "stopped": stopped,
        "library_id": lib_id,
        "library_name": lib_name,
        "mode": mode,
        "auto_submit": auto,
        "scanned": len(items),
        "total": total_items,
        "skipped": skipped_known,
        "already": len(already),
        "candidates": len(candidates),
        "unrecognized": len(unrecognized),
        "found": found,
        "submitted": submitted,
        "elapsed": elapsed,
        "details": details[:200],
    }


TAB_LABELS = {
    "": "全部",
    "todo": "可补",
    "none": "暂无资源",
    "submitted": "已提交",
    "failed": "提交失败",
    "already": "已是 LTX",
}


def run_tab_scan(
    only: str,
    library_id: str = "",
    trigger: str = "manual",
    dry_run: bool | None = None,
) -> dict:
    """对指定筛选标签（及可选媒体库）下的影片执行一次 LTX 资源扫描。

    仅查询 avdb（及按开关启用的 LTXLib 兜底）并更新资源状态，不自动提交下载；
    不修改 ``is_ltx`` 与 ``download_state``（原处于「暂无资源」的影片新命中资源后会进入「可补」）。
    """
    with _task_lock:
        return _run_tab_scan(only, library_id=library_id, trigger=trigger, dry_run=dry_run)


def _run_tab_scan(
    only: str,
    library_id: str = "",
    trigger: str = "manual",
    dry_run: bool | None = None,
) -> dict:
    started = time.time()
    only_norm = str(only or "").strip().lower()
    tab_label = TAB_LABELS.get(only_norm, only_norm or "全部")
    lib_id = str(library_id or "").strip()
    lib_meta = ltx_store.find_library(lib_id) if lib_id else None
    scope_name = (lib_meta.get("name") or lib_id) if lib_id else "全部媒体库"
    tag = "定时" if trigger == "schedule" else "手动"

    cfg = ltx_store.current_ltx_config()
    targets: list[tuple[str, dict]] = []
    for key, it in ltx_store.all_items().items():
        if lib_id and it.get("library_id") != lib_id:
            continue
        if ltx_store.item_matches_tab(it, only_norm):
            targets.append((key, it))
    targets.sort(key=lambda kv: (kv[1].get("updated_at") or 0), reverse=True)

    logger.info(
        f"🧩 [LTX] [{tag}·{tab_label}扫描] 开始扫描「{scope_name}」"
        f"的「{tab_label}」标签影片（共 {len(targets)} 部）..."
    )

    if not targets:
        logger.info(f"🧩 [LTX] [{tag}·{tab_label}扫描] 「{scope_name}」在「{tab_label}」标签下没有可扫描的影片，本次结束。")
        progress.begin("ltx", 0, phase=f"扫描「{tab_label}」资源")
        progress.finish(
            "ltx",
            ok=True,
            message=f"「{scope_name}」的「{tab_label}」标签下没有可扫描的影片",
            current=0,
            total=0,
        )
        if lib_id:
            ltx_store.set_scan_result(
                lib_id,
                ok=True,
                error="",
                trigger=trigger,
                mode=f"tab:{only_norm}",
                scanned=0,
                candidates=0,
                found=0,
                still_none=0,
                submitted=0,
                elapsed=0.0,
                details=[],
            )
            ltx_store.save_state()
        return {
            "ok": True,
            "scan_scope": "tab",
            "only": only_norm,
            "tab_label": tab_label,
            "library_id": lib_id,
            "library_name": scope_name,
            "scanned": 0,
            "candidates": 0,
            "already": 0,
            "found": 0,
            "still_none": 0,
            "errors": 0,
            "submitted": 0,
            "elapsed": 0.0,
            "details": [],
        }

    search_token, tok_err = avdb_token(cfg)
    if not search_token:
        search_token, tok_err = avdb_token(cfg, force_login=True)
    if not search_token:
        logger.error(f"🧩 [LTX] [{tag}·{tab_label}扫描] avdb 不可用: {tok_err}")
        if lib_id:
            ltx_store.set_scan_result(
                lib_id,
                ok=False,
                error=tok_err,
                trigger=trigger,
                mode=f"tab:{only_norm}",
                scanned=0,
                candidates=len(targets),
                submitted=0,
            )
            ltx_store.save_state()
        progress.begin("ltx", len(targets), phase=f"扫描「{tab_label}」资源")
        progress.finish("ltx", ok=False, message=f"avdb 不可用：{tok_err}")
        return {
            "ok": False,
            "error": tok_err,
            "scan_scope": "tab",
            "only": only_norm,
            "tab_label": tab_label,
            "library_id": lib_id,
            "library_name": scope_name,
            "scanned": 0,
            "candidates": len(targets),
            "already": 0,
            "found": 0,
            "still_none": 0,
            "errors": 0,
            "submitted": 0,
        }

    progress.begin(
        "ltx",
        len(targets),
        phase=f"扫描「{tab_label}」资源",
        detail=f"「{scope_name}」共 {len(targets)} 部影片待查 LTX 资源",
    )

    found = 0
    still_none = 0
    errors = 0
    details: list[dict] = []
    ltxlib_cookie_skip = (
        ltxlib_client.cookie_skip_reason(cfg)
        if bool(cfg.get("LTXLIB_FALLBACK_ENABLED", False))
        else ""
    )
    if ltxlib_cookie_skip:
        logger.warning(f"🧩 [LTX] [LTXLib] {ltxlib_cookie_skip}")
    ltxlib_circuit_err = ""
    ltxlib_net_fails = 0
    ltxlib_queried = 0
    ltxlib_gap = float(cfg.get("LTXLIB_GAP") if cfg.get("LTXLIB_GAP") is not None else 1.0)
    processed = 0
    stopped = False

    for idx, (key, it) in enumerate(targets, 1):
        if _scan_stop_event.is_set():
            stopped = True
            break
        title_hint = str(it.get("title") or "")
        progress.update(
            "ltx",
            current=idx - 1,
            detail=(
                f"正在查「{key}」（{idx}/{len(targets)}）"
                f" · 找到资源 {found} · 暂无资源 {still_none}"
            ),
        )
        lib = ltx_store.find_library(it.get("library_id") or "") or _default_lib(cfg)
        ltxlib_on = is_ltxlib_enabled(cfg, lib) and not bool(ltxlib_cookie_skip)

        rows, picked_section, err = search_and_pick(cfg, search_token, key, lib)
        processed = idx
        if _sleep_or_stop(AVDB_GAP):
            stopped = True
            break
        if err:
            errors += 1
            logger.warning(f"🧩 [LTX] 搜索「{key}」失败: {err}")
            details.append({"fanhao": key, "title": title_hint, "state": "搜索失败", "note": err})
            ltx_store.upsert_item(key, source_state="error", source_note=err)
            continue

        if not rows:
            if not ltxlib_on:
                still_none += 1
                details.append({"fanhao": key, "title": title_hint, "state": "暂无资源", "note": ""})
                ltx_store.upsert_item(
                    key,
                    source_state="none",
                    source_provider="",
                    source_count=0,
                    source_link_pending=False,
                    source_link_status="",
                    source_note="",
                )
                continue

            if ltxlib_circuit_err:
                still_none += 1
                note = f"LTXLib 已熔断跳过：{ltxlib_circuit_err}"
                details.append({"fanhao": key, "title": title_hint, "state": "暂无资源", "note": note})
                prev_it = ltx_store.get_item(key)
                if prev_it.get("source_state") == "found":
                    ltx_store.upsert_item(key, source_note=note)
                else:
                    ltx_store.upsert_item(
                        key,
                        source_state="none",
                        source_provider="",
                        source_count=0,
                        source_link_pending=False,
                        source_link_status="",
                        source_note=note,
                    )
                continue

            if ltxlib_queried > 0 and ltxlib_gap > 0:
                if _sleep_or_stop(ltxlib_gap):
                    stopped = True
                    break
            ltxlib_queried += 1
            probe = ltxlib_client.lookup_fanhao(cfg, key, stop_event=_scan_stop_event)
            if not probe.get("ok"):
                p_kind = str(probe.get("error_kind") or "")
                if p_kind == "stopped" or _scan_stop_event.is_set():
                    stopped = True
                    break
                still_none += 1
                p_err = str(probe.get("error") or "LTXLib 查询失败")
                logger.warning(f"🧩 [LTX] [LTXLib] 探测「{key}」失败: {p_err}")
                if p_kind == "network":
                    ltxlib_net_fails += 1
                    if ltxlib_net_fails >= LTXLIB_NET_FAIL_THRESHOLD:
                        ltxlib_circuit_err = (
                            f"连续 {ltxlib_net_fails} 次连接失败，已熔断暂停兜底（最近错误：{p_err}）"
                        )
                        logger.warning(f"🧩 [LTX] [LTXLib] {ltxlib_circuit_err}")
                elif p_kind in ltxlib_client.CIRCUIT_BREAK_KINDS:
                    ltxlib_circuit_err = p_err
                    if p_kind == "cookie_expired":
                        ltx_store.set_ltxlib_cookie_invalid(
                            ltxlib_client.cookie_digest(str(cfg.get("LTXLIB_COOKIE") or "")),
                            p_err,
                        )
                    logger.warning(f"🧩 [LTX] [LTXLib] 触发本轮熔断，后续番号跳过兜底查询：{p_err}")
                details.append({"fanhao": key, "title": title_hint, "state": "暂无资源", "note": p_err})
                prev_it = ltx_store.get_item(key)
                if prev_it.get("source_state") == "found":
                    ltx_store.upsert_item(key, source_note=p_err)
                else:
                    ltx_store.upsert_item(
                        key,
                        source_state="none",
                        source_provider="",
                        source_count=0,
                        source_link_pending=False,
                        source_link_status="",
                        source_note=p_err,
                    )
                continue

            ltxlib_net_fails = 0
            if ltx_store.clear_ltxlib_cookie_invalid():
                ltx_store.save_state()
            if not probe.get("found"):
                still_none += 1
                details.append({"fanhao": key, "title": title_hint, "state": "暂无资源", "note": ""})
                ltx_store.upsert_item(
                    key,
                    source_state="none",
                    source_provider="",
                    source_count=0,
                    source_link_pending=False,
                    source_link_status="",
                    source_note="",
                )
                continue

            found += 1
            lb_title = str(probe.get("title") or "")
            lb_size = str(probe.get("size_label") or "")
            lb_note = _ltxlib_note(probe)
            ltx_store.upsert_item(
                key,
                source_state="found",
                source_provider="ltxlib",
                source_count=1,
                source_tid=0,
                source_title=lb_title,
                source_site="ltxlib",
                source_section="LTXLib",
                source_size=lb_size,
                source_link_pending=False,
                source_link_status="",
                source_note=lb_note,
            )
            logger.info(f"   [-] 🛟 [LTXLib 兜底] {key} 命中资源（{lb_note}）{lb_title}")
            details.append({"fanhao": key, "title": title_hint, "state": "找到资源（LTXLib 兜底，仅扫描）", "note": lb_title})
            continue

        found += 1
        tid = _num(_first(rows[0], *_TID_KEYS))
        title = str(_first(rows[0], "title", "name", default="") or "")
        site = picked_section or _site_of(rows[0])
        all_pending = all(_is_link_pending(r) for r in rows)
        pending_status = _link_status_of(rows[0]) if all_pending else ""
        pending_note = _pending_summary(rows[0]) if all_pending else ""
        src_meta = _avdb_source_fields(rows[0], picked_section)
        ltx_store.upsert_item(
            key,
            source_state="found",
            source_provider="avdb",
            source_count=len(rows),
            source_tid=tid,
            source_title=title,
            source_site=site,
            source_section=picked_section,
            source_link_pending=all_pending,
            source_link_status=pending_status,
            source_note=pending_note,
            **src_meta,
        )
        state_label = "找到待提取资源（仅扫描，不自动提取）" if all_pending else "找到资源（仅扫描，不自动下载）"
        details.append({"fanhao": key, "title": title_hint, "state": state_label, "note": pending_note or title})

    elapsed = round(time.time() - started, 1)
    err_tail = f"，失败 {errors} 部" if errors else ""
    if stopped:
        progress.update("ltx", current=processed, detail=f"已停止（已查 {processed}/{len(targets)}）")
        logger.info(
            f"🧩 [LTX] [{tag}·{tab_label}扫描] 「{scope_name}」已手动停止："
            f"已查 {processed}/{len(targets)} 部，找到资源 {found} 部，暂无资源 {still_none} 部{err_tail}，用时 {elapsed}s。"
        )
    else:
        progress.update("ltx", current=len(targets), detail=f"已查完 {len(targets)} 部影片")
        logger.info(
            f"🧩 [LTX] [{tag}·{tab_label}扫描] 「{scope_name}」结束："
            f"共 {len(targets)} 部，找到资源 {found} 部，暂无资源 {still_none} 部{err_tail}，用时 {elapsed}s。"
        )
    if lib_id:
        ltx_store.set_scan_result(
            lib_id,
            ok=True,
            stopped=stopped,
            error="",
            trigger=trigger,
            mode=f"tab:{only_norm}",
            auto_submit=False,
            scanned=processed,
            candidates=len(targets),
            found=found,
            still_none=still_none,
            errors=errors,
            submitted=0,
            elapsed=elapsed,
            details=details[:200],
        )
    ltx_store.save_state()
    if stopped:
        progress.finish(
            "ltx",
            ok=True,
            message=(
                f"「{scope_name}」·「{tab_label}」扫描已手动停止："
                f"已查 {processed}/{len(targets)} 部，找到资源 {found} 部，暂无资源 {still_none} 部{err_tail}"
            ),
            current=processed,
            total=len(targets),
        )
    else:
        progress.finish(
            "ltx",
            ok=True,
            message=(
                f"「{scope_name}」·「{tab_label}」扫描完成："
                f"共 {len(targets)} 部，找到资源 {found} 部，暂无资源 {still_none} 部{err_tail}"
            ),
            current=len(targets),
            total=len(targets),
        )
    return {
        "ok": True,
        "stopped": stopped,
        "scan_scope": "tab",
        "only": only_norm,
        "tab_label": tab_label,
        "library_id": lib_id,
        "library_name": scope_name,
        "scanned": processed,
        "candidates": len(targets),
        "already": 0,
        "found": found,
        "still_none": still_none,
        "errors": errors,
        "submitted": 0,
        "elapsed": elapsed,
        "details": details[:200],
    }


def _default_lib(cfg: dict) -> dict:
    """手动下载时若找不到所属媒体库，用一个中性策略兜底。"""
    return {
        "id": "",
        "name": "",
        "enabled": True,
        "judge": ltx_store.DEFAULT_JUDGE,
        "sites": list(cfg.get("SOURCE_SITES") or []),
        "sections": list(cfg.get("SECTIONS") or []),
        "section": "",
        "max_per_run": 0,
        "cron_none": "",
        "ltxlib_fallback": True,
    }


def download_by_fanhao(
    fanhao: str,
    dry_run: bool | None = None,
    allow_extract: bool | None = None,
    selected_tids: list[int] | None = None,
) -> dict:
    """手动为单个番号找 LTX 资源并提交下载（严格优先 avdb，无资源时按开关走 LTXLib 兜底）。

    ``allow_extract`` 为 None 时跟随 ``AVDB_AUTO_EXTRACT`` 配置；
    显式传入 True 时允许为 ``link_pending`` 条目触发 Avdb 提取链接并轮询等待提交。
    ``selected_tids`` 可选，用于在多文件分集时指定只下载某几个文件 ID。
    """
    key = str(fanhao or "").strip().upper()
    if not key:
        return {"ok": False, "error": "番号为空"}

    cfg = ltx_store.current_ltx_config()
    item = ltx_store.get_item(key)
    lib = ltx_store.find_library(item.get("library_id") or "") or _default_lib(cfg)
    if dry_run is None:
        dry_run = bool(cfg.get("DRY_RUN", True))
    eff_allow_extract = (
        bool(cfg.get("AVDB_AUTO_EXTRACT", False)) if allow_extract is None else bool(allow_extract)
    )

    token, tok_err = avdb_token(cfg)
    if not token:
        return {"ok": False, "error": tok_err, "fanhao": key}

    rows, picked_section, err = search_and_pick(cfg, token, key, lib)
    if err:
        return {"ok": False, "error": err, "fanhao": key}

    # 断续恢复：若上次已记录 source_post_tid 且本次未查到现成链接，先只读查一次 post_tid 是否已出链
    prev_post_tid = _num(item.get("source_post_tid"))
    has_ready = any(not _is_link_pending(r) for r in rows) if rows else False
    if prev_post_tid > 0 and not has_ready:
        p_rows, p_err = avdb_post_torrents(cfg, token, prev_post_tid)
        if not p_err and p_rows:
            p_ready = _sort_by_size_desc([r for r in p_rows if not _is_link_pending(r)])
            if p_ready:
                logger.info(
                    f"🧩 [LTX] 🔄 [断点续查] {key} 通过历史 post_tid={prev_post_tid} 找到 {len(p_ready)} 个已导出文件，直接复用提交"
                )
                rows = p_ready
                picked_section = _section_of(p_ready[0]) or picked_section or str(item.get("source_section") or "")

    if not rows:
        if not is_ltxlib_enabled(cfg, lib):
            ltx_store.upsert_item(key, source_state="none", source_provider="", source_count=0, source_note="")
            ltx_store.save_state()
            return {"ok": False, "error": "avdb 没找到匹配资源", "fanhao": key}

        ck_skip = ltxlib_client.cookie_skip_reason(cfg)
        if ck_skip:
            logger.warning(f"🧩 [LTX] [LTXLib] {ck_skip}")
            return {
                "ok": False,
                "error": f"avdb 没找到匹配资源（{ck_skip}）",
                "fanhao": key,
                "provider": "ltxlib",
                "cookie_expired": True,
            }

        # 阶段 A：先确认 LTXLib 是否收录有效资源（避免白白消耗每日领链配额）
        probe = ltxlib_client.lookup_fanhao(cfg, key)
        if not probe.get("ok"):
            p_err = str(probe.get("error") or "LTXLib 查询失败")
            if probe.get("error_kind") == "cookie_expired":
                ltx_store.set_ltxlib_cookie_invalid(
                    ltxlib_client.cookie_digest(str(cfg.get("LTXLIB_COOKIE") or "")),
                    p_err,
                )
            ltx_store.upsert_item(key, source_state="none", source_provider="", source_count=0, source_note=p_err)
            ltx_store.save_state()
            return {"ok": False, "error": p_err, "fanhao": key, "provider": "ltxlib"}
        if not probe.get("found"):
            ltx_store.upsert_item(key, source_state="none", source_provider="", source_count=0, source_note="")
            ltx_store.save_state()
            return {"ok": False, "error": "avdb 与 LTXLib 均未找到匹配资源", "fanhao": key}

        lb_title = str(probe.get("title") or "")
        lb_size = str(probe.get("size_label") or "")
        lb_note = _ltxlib_note(probe)
        if dry_run:
            ltx_store.upsert_item(
                key,
                source_state="found",
                source_provider="ltxlib",
                source_count=1,
                source_tid=0,
                source_title=lb_title,
                source_site="ltxlib",
                source_section="LTXLib",
                source_size=lb_size,
                source_note=lb_note,
                download_state="dry_run",
                download_note=f"模拟 · {lb_note}",
            )
            ltx_store.save_state()
            logger.info(f"🧩 [LTX] 🧪 [模拟] [LTXLib] 手动提交 {key} {lb_title}")
            return {
                "ok": True,
                "fanhao": key,
                "dry_run": True,
                "provider": "ltxlib",
                "section": "LTXLib",
                "title": lb_title,
                "size": lb_size,
                "count": 1,
                "note": f"模拟 · {lb_note}",
            }

        sub = _submit_ltxlib_candidate(
            cfg,
            key,
            resource_id=str(probe.get("resource_id") or ""),
            direct_link=str(probe.get("direct_link") or ""),
        )
        ok = bool(sub["ok"])
        if not ok and sub.get("error_kind") == "cookie_expired":
            ltx_store.set_ltxlib_cookie_invalid(
                ltxlib_client.cookie_digest(str(cfg.get("LTXLIB_COOKIE") or "")),
                sub["error"],
            )
        ltx_store.upsert_item(
            key,
            source_state="found",
            source_provider="ltxlib",
            source_count=1,
            source_tid=0,
            source_title=sub["title"] or lb_title,
            source_site="ltxlib",
            source_section="LTXLib",
            source_size=lb_size,
            source_note=lb_note,
            download_state="submitted" if ok else "failed",
            download_note=sub["note"] if ok else sub["error"],
            submitted_at=time.time() if ok else None,
        )
        ltx_store.save_state()
        if ok:
            logger.info(f"🧩 [LTX] ✅ 手动提交下载（LTXLib 兜底）{key} {sub['note']} {sub['title'] or lb_title}")
        else:
            logger.warning(f"🧩 [LTX] ❌ 手动提交下载（LTXLib 兜底）{key} 失败: {sub['error']}")
        return {
            "ok": ok,
            "fanhao": key,
            "provider": "ltxlib",
            "section": "LTXLib",
            "title": sub["title"] or lb_title,
            "size": lb_size,
            "link_type": sub.get("link_type") or "",
            "count": 1,
            "note": sub["note"],
            "error": sub["error"],
            "error_kind": sub.get("error_kind") or "",
            "fallback": True,
        }

    tid = _num(_first(rows[0], *_TID_KEYS))
    title = str(_first(rows[0], "title", "name", default="") or "")
    site = picked_section or _site_of(rows[0])
    all_pending = all(_is_link_pending(r) for r in rows)
    pending_status = _link_status_of(rows[0]) if all_pending else ""
    pending_note = _pending_summary(rows[0]) if all_pending else ""
    src_meta = _avdb_source_fields(rows[0], picked_section)

    if dry_run:
        if not tid:
            return {"ok": False, "error": "搜索结果里没有 tid", "fanhao": key}
        ltx_store.upsert_item(
            key,
            source_state="found",
            source_provider="avdb",
            source_count=len(rows),
            source_tid=tid,
            source_title=title,
            source_site=site,
            source_section=picked_section,
            source_link_pending=all_pending,
            source_link_status=pending_status,
            source_note=pending_note,
            download_state="dry_run",
            **src_meta,
        )
        ltx_store.save_state()
        if all_pending:
            logger.info(f"🧩 [LTX] 🧪 [模拟] 手动提取并提交 {key} (tid={tid}) {title}")
        else:
            logger.info(f"🧩 [LTX] 🧪 [模拟] 手动提交 {key} (tid={tid}) {title}")
        return {
            "ok": True,
            "fanhao": key,
            "dry_run": True,
            "provider": "avdb",
            "tid": tid,
            "title": title,
            "section": picked_section,
            "count": len(rows),
            "link_pending": all_pending,
            "link_status": pending_status,
            "size": src_meta["source_size"],
            "size_bytes": src_meta["source_size_bytes"],
            "file_count": src_meta["source_file_count"],
            "post_tid": src_meta["source_post_tid"],
        }

    if all_pending and not eff_allow_extract:
        ltx_store.upsert_item(
            key,
            source_state="found",
            source_provider="avdb",
            source_count=len(rows),
            source_tid=tid,
            source_title=title,
            source_site=site,
            source_section=picked_section,
            source_link_pending=True,
            source_link_status=pending_status,
            source_note=pending_note,
            **src_meta,
        )
        ltx_store.save_state()
        logger.info(f"🧩 [LTX] ⏸️ {key} 仅命中待提取链接，等待确认提取: {pending_note}")
        return {
            "ok": False,
            "fanhao": key,
            "tid": tid,
            "title": title,
            "section": picked_section,
            "count": len(rows),
            "link_pending": True,
            "link_status": pending_status,
            "needs_extract_confirm": True,
            "error": pending_note,
            "note": pending_note,
            "size": src_meta["source_size"],
            "size_bytes": src_meta["source_size_bytes"],
            "file_count": src_meta["source_file_count"],
            "post_tid": src_meta["source_post_tid"],
        }

    sub = submit_with_fallback(
        cfg,
        token,
        key,
        lib,
        rows,
        picked_section,
        allow_extract=eff_allow_extract,
        retry_on_attempted=True,
        selected_tids=selected_tids,
    )
    ok = bool(sub["ok"])
    still_pending = bool(sub.get("link_pending"))
    sub_status = str(sub.get("link_status") or "")
    if ok:
        dl_state = "submitted"
    elif still_pending and sub_status == "resolving":
        dl_state = None
    else:
        dl_state = "failed"
    sub_meta = {
        "source_size": sub.get("size") or src_meta["source_size"],
        "source_size_bytes": int(sub.get("size_bytes") or src_meta["source_size_bytes"]),
        "source_file_count": int(sub.get("file_count") or src_meta["source_file_count"]),
        "source_post_tid": int(sub.get("post_tid") or src_meta["source_post_tid"]),
    }
    ltx_store.upsert_item(
        key,
        source_state="found",
        source_provider="avdb",
        source_count=sub["count"],
        source_tid=sub["tid"],
        source_title=sub["title"],
        source_site=sub["site"],
        source_section=sub["section"],
        source_link_pending=False if ok else still_pending,
        source_link_status="" if ok else sub_status,
        source_note="" if ok else (sub["error"] if still_pending else ""),
        download_state=dl_state,
        download_note=sub["note"] if ok else sub["error"],
        submitted_at=time.time() if ok else None,
        **sub_meta,
    )
    ltx_store.save_state()
    if ok:
        if sub.get("extracted"):
            logger.info(
                f"🧩 [LTX] ✅ 手动提取并提交下载 {key} (tid={sub['tid']}, 板块={sub['section'] or '未知'}) "
                f"{sub['note']} {sub['title']}"
            )
        elif sub["fallback"]:
            logger.info(
                f"🧩 [LTX] ✅ 手动提交下载（回退）{key} (tid={sub['tid']}, 板块={sub['section'] or '未知'}) "
                f"{sub['note']} {sub['title']}"
            )
        else:
            logger.info(f"🧩 [LTX] ✅ 手动提交下载 {key} (tid={sub['tid']}) {sub['title']}")
    elif still_pending and sub_status == "resolving":
        logger.info(f"🧩 [LTX] ⏳ 手动提取 {key} 已触发，等待 TG 机器人回复: {sub['error']}")
    else:
        logger.warning(f"🧩 [LTX] ❌ 手动提交下载 {key} 失败: {sub['error']}")
    return {
        "ok": ok,
        "fanhao": key,
        "tid": sub["tid"],
        "post_tid": sub_meta["source_post_tid"],
        "title": sub["title"],
        "section": sub["section"],
        "count": sub["count"],
        "size": sub_meta["source_size"],
        "size_bytes": sub_meta["source_size_bytes"],
        "file_count": sub_meta["source_file_count"],
        "parts": sub.get("parts") or [],
        "note": sub["note"],
        "error": sub["error"],
        "fallback": sub["fallback"],
        "extracted": bool(sub.get("extracted")),
        "link_pending": still_pending,
        "link_status": sub_status,
        "needs_extract_confirm": bool(sub.get("needs_extract_confirm")),
        "tried": sub["tried"],
    }


_EMBY_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_COVER_MAX_BYTES = 10 * 1024 * 1024
_COVER_MIME_BY_EXT = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


def _read_local_meta_cover(item_path: str) -> tuple[bytes, str] | None:
    """仅从 METADATA_BASE_PATH 内的影片目录读取本地封面，绝不触碰网盘挂载目录。"""
    if not item_path:
        return None
    meta_root = config.metadata_base_path()
    if not meta_root or not os.path.isdir(meta_root):
        return None
    try:
        real_meta = os.path.realpath(meta_root)
        real_dir = os.path.realpath(os.path.dirname(item_path))
        if os.path.commonpath([real_dir, real_meta]) != real_meta:
            return None
    except ValueError:
        return None
    if not os.path.isdir(real_dir):
        return None

    stem = os.path.splitext(os.path.basename(item_path))[0]
    candidates = [
        "fanart.jpg",
        "fanart.png",
        "fanart.webp",
        "landscape.jpg",
        "backdrop.jpg",
        "thumb.jpg",
        f"{stem}-fanart.jpg",
        f"{stem}-thumb.jpg",
        "poster.jpg",
        "folder.jpg",
        f"{stem}-poster.jpg",
    ]
    for name in candidates:
        fp = os.path.join(real_dir, name)
        if not os.path.isfile(fp):
            continue
        try:
            size = os.path.getsize(fp)
            if size <= 0 or size > _COVER_MAX_BYTES:
                continue
            with open(fp, "rb") as f:
                data = f.read()
            ext = os.path.splitext(name)[1].lower()
            return data, _COVER_MIME_BY_EXT.get(ext, "image/jpeg")
        except OSError:
            continue
    return None


# ---------------------------------------------------------------------------
# 海报本地缓存（/config/emby_covers/，兼容读取旧 /config/ltx_covers/；绝不读写网盘挂载目录）
# ---------------------------------------------------------------------------
def cover_cache_dir() -> str:
    return os.path.join(config.CONFIG_DIR, "emby_covers")


def _legacy_cover_cache_dir() -> str:
    return os.path.join(config.CONFIG_DIR, "ltx_covers")


def emby_cover_cache_path(emby_id: str) -> str:
    """Emby Item Id → 缓存文件名（供 Emby 同步与 LTX 单向复用）。"""
    eid = str(emby_id or "").strip()
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", eid)[:80] or "X"
    return os.path.join(cover_cache_dir(), f"id-{safe}.img")


def cover_cache_path(key: str) -> str:
    """番号 → 缓存文件名：可读前缀 + 短哈希，避免特殊字符与大小写冲突。"""
    k = str(key or "").strip().upper()
    safe = re.sub(r"[^A-Z0-9._-]", "_", k)[:80] or "X"
    digest = hashlib.md5(k.encode("utf-8")).hexdigest()[:8]
    return os.path.join(cover_cache_dir(), f"{safe}-{digest}.img")


def _legacy_cover_cache_path(key: str) -> str:
    k = str(key or "").strip().upper()
    safe = re.sub(r"[^A-Z0-9._-]", "_", k)[:80] or "X"
    digest = hashlib.md5(k.encode("utf-8")).hexdigest()[:8]
    return os.path.join(_legacy_cover_cache_dir(), f"{safe}-{digest}.img")


def _sniff_mime(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] == b"GIF8":
        return "image/gif"
    return "image/jpeg"


def _read_cover_file(fp: str) -> tuple[bytes, str] | None:
    try:
        if not fp or not os.path.isfile(fp):
            return None
        size = os.path.getsize(fp)
        if size <= 0 or size > _COVER_MAX_BYTES:
            return None
        with open(fp, "rb") as f:
            data = f.read()
        return data, _sniff_mime(data)
    except OSError:
        return None


def _read_cover_cache(key: str, emby_id: str = "") -> tuple[bytes, str] | None:
    candidates = []
    if emby_id and _EMBY_ID_RE.match(emby_id):
        candidates.append(emby_cover_cache_path(emby_id))
    if key:
        candidates.append(cover_cache_path(key))
        candidates.append(_legacy_cover_cache_path(key))
    for fp in candidates:
        got = _read_cover_file(fp)
        if got is not None:
            return got
    return None


def _write_cover_file(fp: str, data: bytes) -> bool:
    if not fp or not data or len(data) > _COVER_MAX_BYTES:
        return False
    tmp = fp + ".tmp"
    try:
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, fp)
        return True
    except OSError:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return False


def _write_cover_cache(key: str, data: bytes, emby_id: str = "") -> bool:
    fp = emby_cover_cache_path(emby_id) if (emby_id and _EMBY_ID_RE.match(emby_id)) else cover_cache_path(key)
    return _write_cover_file(fp, data)


def _remove_file(fp: str) -> bool:
    try:
        if fp and os.path.isfile(fp):
            os.remove(fp)
            return True
    except OSError:
        pass
    return False


def _remove_cover_cache(key: str, emby_id: str = "") -> bool:
    removed = False
    if emby_id and _EMBY_ID_RE.match(emby_id):
        removed = _remove_file(emby_cover_cache_path(emby_id)) or removed
    if key:
        removed = _remove_file(cover_cache_path(key)) or removed
        removed = _remove_file(_legacy_cover_cache_path(key)) or removed
    return removed


def clear_cover_cache() -> int:
    """清空 /config/emby_covers/ 与旧 /config/ltx_covers/ 下的全部缓存图片。"""
    removed = 0
    for cdir in (cover_cache_dir(), _legacy_cover_cache_dir()):
        if not os.path.isdir(cdir):
            continue
        try:
            for name in os.listdir(cdir):
                if not name.endswith(".img"):
                    continue
                try:
                    os.remove(os.path.join(cdir, name))
                    removed += 1
                except OSError:
                    pass
        except OSError:
            pass
    return removed


def _cover_sig(item: dict) -> str:
    """根据 Emby 图片标签生成轻量签名，用于增量判断是否需要重新拉取海报。"""
    emby_id = str(_first(item, "Id", "id", default="") or "").strip()
    if not emby_id:
        return ""
    parts = [emby_id]
    btags = _first(item, "BackdropImageTags", "backdrop_image_tags")
    if isinstance(btags, list) and btags:
        parts.append(f"b:{btags[0]}")
    itags = _first(item, "ImageTags", "image_tags")
    if isinstance(itags, dict):
        for k in ("Thumb", "Primary"):
            v = itags.get(k)
            if v:
                parts.append(f"{k[0].lower()}:{v}")
    return hashlib.md5("|".join(parts).encode("utf-8")).hexdigest()[:12]


def _download_emby_cover(cfg: dict, emby_id: str) -> tuple[bytes, str] | None:
    base = str(cfg.get("EMBY_BASE") or "").rstrip("/")
    emby_key = str(cfg.get("EMBY_KEY") or "").strip()
    if not (base and emby_key and _EMBY_ID_RE.match(str(emby_id or ""))):
        return None
    headers = {"X-Emby-Token": emby_key}
    endpoints = (
        f"{base}/Items/{emby_id}/Images/Backdrop/0?maxWidth=640&quality=82",
        f"{base}/Items/{emby_id}/Images/Thumb/0?maxWidth=640&quality=82",
        f"{base}/Items/{emby_id}/Images/Primary?maxWidth=640&quality=82",
    )
    for url in endpoints:
        try:
            r = requests.get(url, headers=headers, timeout=6)
        except Exception:  # noqa: BLE001
            break
        if r.status_code != 200 or not r.content:
            continue
        ctype = (r.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if not ctype.startswith("image/"):
            continue
        return r.content, ctype
    return None


def fetch_cover(fanhao_key: str) -> tuple[bytes, str] | None:
    """获取影片封面：优先读本地缓存（含 Emby 同步缓存）→ Emby 代理并落盘 → 本地元数据目录。"""
    key = str(fanhao_key or "").strip()
    if not key:
        return None
    item = ltx_store.get_item(key) or ltx_store.get_item(key.upper())
    cached_meta = emby_cache.find_by_fanhao(key)
    if not item and not cached_meta:
        return None
    canon_key = str((item or cached_meta).get("fanhao") or key).strip().upper()
    emby_id = str((item or {}).get("emby_id") or (cached_meta or {}).get("emby_id") or "").strip()
    item_path = str((item or {}).get("path") or (cached_meta or {}).get("path") or "")

    cached = _read_cover_cache(canon_key, emby_id=emby_id)
    if cached is not None:
        return cached

    cfg = ltx_store.current_ltx_config()
    got = _download_emby_cover(cfg, emby_id)
    if got is not None:
        _write_cover_cache(canon_key, got[0], emby_id=emby_id)
        return got

    return _read_local_meta_cover(item_path)


# ---------------------------------------------------------------------------
# Emby 媒体库同步 + 海报缓存刷新（完全独立于 LTX 洗版）
# ---------------------------------------------------------------------------
def _emit_refresh_progress(on_progress, **info) -> None:
    if not on_progress:
        return
    try:
        on_progress(**info)
    except Exception:  # noqa: BLE001
        pass


def refresh_emby(trigger: str = "manual", on_progress=None) -> dict:
    """同步 Emby 全部媒体库的影片信息与海报缓存。

    完全独立于 LTX 洗版：不依赖 LTX ``LIBRARIES``、不调用 ``judge_item``、
    不查 avdb、不写 ``ltx_state.json``、不触碰 ``progress("ltx")``。
    """
    with _refresh_lock:
        return _refresh_emby(trigger, on_progress=on_progress)


def _refresh_emby(trigger: str, on_progress=None) -> dict:
    started = time.time()
    tag = "定时" if trigger == "schedule" else "手动"
    cfg = ltx_store.current_ltx_config()
    base = str(cfg.get("EMBY_BASE") or "").strip()
    emby_key = str(cfg.get("EMBY_KEY") or "").strip()
    if not base or not emby_key:
        err = "未填写 Emby 地址" if not base else "未填写 Emby API Key"
        emby_logger.warning(f"📺 [Emby 同步] [{tag}] 跳过：{err}。")
        emby_cache.set_refresh_result(
            ok=False, error=err, trigger=trigger, libraries=0, items=0, covers_updated=0, covers_cached=0, removed=0
        )
        emby_cache.save_cache()
        return {"ok": False, "error": err, "libraries": 0, "items": 0, "covers_updated": 0, "covers_cached": 0, "removed": 0}

    _emit_refresh_progress(on_progress, phase="读取 Emby 媒体库", current=0, total=0, detail="正在获取媒体库列表…")
    targets, lib_err = emby_libraries(cfg)
    if lib_err:
        emby_logger.error(f"📺 [Emby 同步] [{tag}] 读取媒体库列表失败: {lib_err}")
        emby_cache.set_refresh_result(
            ok=False, error=lib_err, trigger=trigger, libraries=0, items=0, covers_updated=0, covers_cached=0, removed=0
        )
        emby_cache.save_cache()
        return {"ok": False, "error": lib_err, "libraries": 0, "items": 0, "covers_updated": 0, "covers_cached": 0, "removed": 0}

    if not targets:
        err = "Emby 未返回任何媒体库"
        emby_logger.warning(f"📺 [Emby 同步] [{tag}] 跳过：{err}。")
        emby_cache.set_refresh_result(
            ok=False, error=err, trigger=trigger, libraries=0, items=0, covers_updated=0, covers_cached=0, removed=0
        )
        emby_cache.save_cache()
        return {"ok": False, "error": err, "libraries": 0, "items": 0, "covers_updated": 0, "covers_cached": 0, "removed": 0}

    emby_logger.info(f"📺 [Emby 同步] [{tag}] 开始同步 {len(targets)} 个媒体库的影片与海报缓存...")

    existing = emby_cache.all_items()
    seen_all: set[str] = set()
    ok_libs: list[tuple[str, str]] = []
    errors: list[str] = []
    all_libs_ok = True
    summary = {
        "libraries": len(targets),
        "items": 0,
        "covers_updated": 0,
        "covers_cached": 0,
        "removed": 0,
    }

    for lib_idx, lib in enumerate(targets, 1):
        lib_id = str(lib.get("id") or "").strip()
        lib_name = str(lib.get("name") or lib_id).strip()
        if not lib_id:
            continue
        emby_cache.upsert_library(lib_id, name=lib_name, type=str(lib.get("type") or ""))

        emby_list, err = emby_items(cfg, lib_id)
        if err:
            all_libs_ok = False
            errors.append(f"「{lib_name}」{err}")
            emby_logger.error(f"📺 [Emby 同步] [{tag}] 读取媒体库「{lib_name}」失败: {err}")
            continue

        _emit_refresh_progress(
            on_progress,
            phase=f"同步「{lib_name}」（{lib_idx}/{len(targets)}）",
            current=0,
            total=len(emby_list),
            detail=f"共 {len(emby_list)} 个条目，同步影片与海报缓存…",
        )

        seen_lib: set[str] = set()
        for idx, it in enumerate(emby_list, 1):
            emby_id = str(_first(it, "Id", "id", default="") or "").strip()
            if not emby_id:
                continue
            path = _item_path(it)
            title = str(_first(it, "Name", "name", default="") or "").strip()
            fh_key, fh_kind = extract_key(path or title)
            tags = _item_tags(it)
            sig = _cover_sig(it)
            old = existing.get(emby_id) or {}
            old_sig = str(old.get("cover_sig") or "")

            emby_cache.upsert_item(
                emby_id,
                fanhao=fh_key,
                kind=fh_kind,
                title=title,
                path=path,
                library_id=lib_id,
                library_name=lib_name,
                tags=tags[:12],
                cover_sig=sig,
            )
            seen_lib.add(emby_id)

            # 海报缓存增量同步：仅当本地缓存不存在或 Emby 图片签名变化时重新拉取
            if _EMBY_ID_RE.match(emby_id):
                fp = emby_cover_cache_path(emby_id)
                cache_exists = os.path.isfile(fp)
                if not cache_exists or (sig and sig != old_sig):
                    got = _download_emby_cover(cfg, emby_id)
                    if got is not None and _write_cover_file(fp, got[0]):
                        summary["covers_updated"] += 1
                elif cache_exists:
                    summary["covers_cached"] += 1

            if idx % 25 == 0 or idx == len(emby_list):
                _emit_refresh_progress(
                    on_progress,
                    current=idx,
                    total=len(emby_list),
                    detail=(
                        f"「{lib_name}」已同步 {idx}/{len(emby_list)}"
                        f" · 新缓存海报 {summary['covers_updated']} 张"
                    ),
                )

        summary["items"] += len(seen_lib)
        seen_all.update(seen_lib)
        ok_libs.append((lib_id, lib_name))

    # 统一在所有库读完之后再清理已删除条目，避免条目从 A 库挪到 B 库时被误删
    current = emby_cache.all_items()
    for lib_id, lib_name in ok_libs:
        gone = [eid for eid, v in current.items() if v.get("library_id") == lib_id and eid not in seen_all]
        if gone:
            summary["removed"] += emby_cache.remove_items(gone)
            for eid in gone:
                _remove_file(emby_cover_cache_path(eid))
            emby_logger.info(
                f"📺 [Emby 同步] [{tag}] 媒体库「{lib_name}」移除 {len(gone)} 个已不在 Emby 的条目。"
            )

    # 所有库都读取成功时，顺手清理 emby_covers 目录下残留的孤儿 id-*.img 文件
    if all_libs_ok:
        cdir = cover_cache_dir()
        if os.path.isdir(cdir):
            valid_files = {
                os.path.basename(emby_cover_cache_path(eid))
                for eid in emby_cache.all_items()
                if _EMBY_ID_RE.match(eid)
            }
            try:
                for name in os.listdir(cdir):
                    if name.startswith("id-") and name.endswith(".img") and name not in valid_files:
                        try:
                            os.remove(os.path.join(cdir, name))
                        except OSError:
                            pass
            except OSError:
                pass

    elapsed = round(time.time() - started, 1)
    err_text = "；".join(errors)
    emby_cache.set_refresh_result(
        ok=all_libs_ok,
        error=err_text,
        trigger=trigger,
        elapsed=elapsed,
        **summary,
    )
    emby_cache.save_cache()

    msg = (
        f"Emby 刷新完成：同步 {summary['items']} 个条目，"
        f"更新海报 {summary['covers_updated']} 张，"
        f"移除已删 {summary['removed']} 个"
        f"（{elapsed}s）"
    )
    if not all_libs_ok:
        msg = f"Emby 刷新部分失败：{err_text}（已同步 {summary['items']} 个条目）"
    emby_logger.info(f"📺 [Emby 同步] [{tag}] {msg}")
    return {"ok": all_libs_ok, "error": err_text, "elapsed": elapsed, **summary}


# ---------------------------------------------------------------------------
# 连接自检
# ---------------------------------------------------------------------------
def selftest(cfg: dict) -> dict:
    """逐项探测 Emby / avdb，返回给前端展示。"""
    out: dict = {"emby": {}, "avdb": {}}

    libs, err = emby_libraries(cfg)
    out["emby"] = {"ok": not err, "error": err, "libraries": libs}

    base = _avdb_base(cfg)
    info = {"ok": False, "error": "", "token_source": "", "sample": {}}
    if not base:
        info["error"] = "未填写 avdb 地址"
    else:
        token, tok_err = avdb_token(cfg, force_login=True)
        if not token:
            info["error"] = tok_err
        else:
            is_jwt = looks_like_jwt(token)
            info["auth_mode"] = "jwt" if is_jwt else "api_key"
            info["token_source"] = "长期 Token" if cfg.get("AVDB_TOKEN") else "账号密码换取"
            info["manual_target_ready"] = bool(
                str(cfg.get("AVDB_DOWNLOADER") or "").strip()
                and str(cfg.get("AVDB_SAVE_PATH") or "").strip()
            )
            # 用一个已知存在的番号探一次搜索，验证权限与响应结构
            rows, s_err = avdb_search(cfg, token, "ABP-123", {"section": ""})
            if s_err:
                info["error"] = s_err
            else:
                info["ok"] = True
                info["sample"] = {
                    "count": len(rows),
                    "keys": sorted(list(rows[0].keys()))[:40] if rows else [],
                }
    out["avdb"] = info

    want_ltxlib = bool(
        cfg.get("LTXLIB_FALLBACK_ENABLED")
        or cfg.get("LTXLIB_COOKIE")
        or cfg.get("LTXLIB_CD2_OFFLINE_DIR")
        or cfg.get("LTXLIB_PROXY")
    )
    if want_ltxlib:
        out["ltxlib"] = ltxlib_client.selftest(cfg)
    else:
        out["ltxlib"] = {"enabled": False, "skipped": True}
    return out
