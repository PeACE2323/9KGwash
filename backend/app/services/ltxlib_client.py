"""LTXLib（ltxlib.dpdns.org）兜底客户端：直连元数据探测 + 加密会话领链 + CD2 离线提交。

设计原则：
1. **严格两阶段分离**：
   - 阶段 A（``lookup_fanhao``）：直接 GET ``/movie/{CODE}`` 并解析 ``__LTX_INIT__`` JSON，
     仅判断是否存在**已确认**的有效 LTX 资源及体积/标题，**不消耗每日领链配额**。
     严格过滤作品级 ``pending`` 与资源级 ``linkPending`` / ``resources[].pending``。
   - 阶段 B（``claim_link``）：仅在真实下载提交（非 dry_run）时，使用白名单 Cookie
     直连 ``POST /api/crypto/session``（ECDH P-256 + HKDF-SHA256）协商会话密钥，
     再请求 ``POST /api/resources/claim`` 并用 AES-256-GCM 解密（兼容 ``+json`` 与
     ``+bin`` 及 gzip 压缩），提取 ``ed2k://`` 或 ``magnet:``。无需外部 Trawl 容器。
2. **合规与安全边界**：
   - 绝不调用任何 CAPTCHA / Turnstile 自动破解接口。
   - 检测到 Turnstile 门禁（``403 reason=verify`` 或页面特征）、Cookie 过期或
     ``429 dailyQuotaExceeded`` 每日配额用尽时立即中止并返回明确熔断原因。
   - 绝不访问页面隐藏蜜罐链接 ``/api/export``。
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import re
import ssl
import struct
import threading
import time
from datetime import datetime, timedelta, timezone
from http.cookiejar import Cookie
from urllib.parse import quote, urlparse, urlunparse

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from ..logging_setup import categorized
from . import cd2_client, javdb_crawler

logger = categorized("ltx")

DEFAULT_LTXLIB_BASE = "https://ltxlib.dpdns.org"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

HTTP_TIMEOUT = 20
# 瞬时网络/SSL 异常自动重试退避（秒）：最多重试 2 次（共 3 次尝试）
NETWORK_RETRY_DELAYS = (0.8, 2.0)
_DIRECT_PROXY_VALUES = frozenset({"direct", "none", "off", "no"})
# 仅保留 LTXLib 业务需要的 Cookie（忽略 cf_clearance 等与 IP/UA 强绑定的字段）
_COOKIE_WHITELIST = ("ltx_c", "ltx_pass", "ltx_u")
_LTX_EXTRA_COOKIE_RE = re.compile(r"^(?:__Host-|__Secure-)?ltx_[A-Za-z0-9_-]+$")
_SAME_ORIGIN_FETCH_HEADERS = {
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Dest": "empty",
}

_CRYPTO_SESSION_PATH = "/api/crypto/session"
_CLAIM_PATH = "/api/resources/claim"
_AUTH_ME_PATH = "/api/auth/me"
_CRYPTO_DOMAIN = "ltx-api-response-v1"
_SESSION_HEADER = "X-LTX-Session"
_REQUEST_HEADER = "X-LTX-Request"
_SESSION_REFRESH_MARGIN_MS = 15_000
_MAX_ENCRYPTED_BYTES = 64 * 1024 * 1024

_INIT_SCRIPT_RE = re.compile(
    r'<script[^>]*type=["\']application/json["\'][^>]*id=["\']__LTX_INIT__["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
_INIT_SCRIPT_RE_ALT = re.compile(
    r'<script[^>]*id=["\']__LTX_INIT__["\'][^>]*type=["\']application/json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)

# 东八区用于面向用户的到期时间显示
_DISPLAY_TZ = timezone(timedelta(hours=8))

# 需要触发当次运行级熔断的错误类型
CIRCUIT_BREAK_KINDS = frozenset(
    {"cookie_expired", "turnstile", "rate_limited", "quota_exceeded", "cd2_config"}
)

_crypto_lock = threading.Lock()
_crypto_sessions: dict[tuple[str, str, str, bool], dict] = {}
_probe_lock = threading.Lock()
_probe_sessions: dict[tuple[str, str, bool], dict] = {}


# ---------------------------------------------------------------------------
# 基础小工具
# ---------------------------------------------------------------------------
def _ltxlib_base(cfg: dict) -> str:
    return str(cfg.get("LTXLIB_BASE") or "").strip().rstrip("/") or DEFAULT_LTXLIB_BASE


def _format_size(size_bytes: int | float) -> str:
    try:
        n = float(size_bytes or 0)
    except (TypeError, ValueError):
        return ""
    if n < 1024:
        return ""
    for unit, scale in (("TB", 1024**4), ("GB", 1024**3), ("MB", 1024**2), ("KB", 1024)):
        if n >= scale:
            return f"{n / scale:.2f} {unit}"
    return ""


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    raw = str(text or "").strip()
    if not raw or not re.fullmatch(r"[A-Za-z0-9_-]+", raw) or len(raw) % 4 == 1:
        raise ValueError("非法的 base64url 数据")
    pad = "=" * ((4 - len(raw) % 4) % 4)
    return base64.urlsafe_b64decode((raw + pad).encode("ascii"))


def _content_type(resp) -> str:
    headers = getattr(resp, "headers", None) or {}
    raw = headers.get("Content-Type") or headers.get("content-type") or ""
    return str(raw).split(";", 1)[0].strip().lower()


def _safe_json(resp) -> dict | None:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def resolve_proxy_config(cfg: dict) -> tuple[str, str]:
    """解析 LTXLib 生效代理配置，返回 ``(proxy_url, source_label)``。

    优先使用 ``LTXLIB_PROXY`` 独立配置：
    - 值为 ``direct`` / ``none`` / ``off`` / ``no`` 时强制直连（忽略环境变量代理）；
    - 其他非空值视为独立代理 URL；
    - 留空时自动复用「频道投稿」模块配置的 ``PROXY_URL``。
    """
    own = str((cfg or {}).get("LTXLIB_PROXY") or "").strip()
    if own.lower() in _DIRECT_PROXY_VALUES:
        return "", "强制直连"
    if own:
        return own, "独立代理"

    try:
        from . import ltx_submit_store  # 惰性导入避免循环依赖

        sub_cfg = ltx_submit_store.current_submit_config()
    except Exception:  # noqa: BLE001
        sub_cfg = {}

    sub_proxy = str(sub_cfg.get("PROXY_URL") or "").strip()
    if sub_proxy:
        return sub_proxy, "复用频道投稿代理"
    return "", "直连"


def _mask_proxy_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        if parsed.username is not None or parsed.password is not None:
            host = parsed.hostname or ""
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            netloc = f"***@{host}" + (f":{parsed.port}" if parsed.port else "")
            return urlunparse(parsed._replace(netloc=netloc))
    except Exception:  # noqa: BLE001
        pass
    return raw


def _is_retryable_transport_error(exc: Exception) -> bool:
    """判定是否为可恢复的瞬时 TCP/TLS 传输异常（证书校验失败不重试）。"""
    msg = str(exc or "").lower()
    if "certificate verify failed" in msg:
        return False
    if isinstance(exc, (ConnectionResetError, BrokenPipeError, TimeoutError, ssl.SSLError)):
        return True
    req_exc = getattr(requests, "exceptions", None)
    if req_exc is not None:
        retryable_types = tuple(
            t
            for t in (
                getattr(req_exc, "SSLError", None),
                getattr(req_exc, "ConnectionError", None),
                getattr(req_exc, "Timeout", None),
                getattr(req_exc, "ChunkedEncodingError", None),
            )
            if isinstance(t, type)
        )
        if retryable_types and isinstance(exc, retryable_types):
            return True
    return any(
        tok in msg
        for tok in (
            "connection reset",
            "unexpected_eof_while_reading",
            "eof occurred in violation of protocol",
            "connection aborted",
            "remote end closed connection",
            "remotedisconnected",
            "timed out",
            "read timeout",
            "broken pipe",
            "ssl",
        )
    )


def _sleep_interruptible(seconds: float, stop_event: threading.Event | None = None) -> bool:
    """可中断休眠：返回 True 表示收到停止信号。"""
    if stop_event is not None and stop_event.is_set():
        return True
    rem = float(seconds or 0.0)
    if rem <= 0:
        return False
    if stop_event is None:
        time.sleep(rem)
        return False
    while rem > 0:
        if stop_event.is_set():
            return True
        step = min(rem, 0.2)
        time.sleep(step)
        rem -= step
    return stop_event.is_set()


# ---------------------------------------------------------------------------
# Cookie 解析与有效期检测
# ---------------------------------------------------------------------------
def parse_cookie_dict(raw_cookie: str) -> dict[str, str]:
    """从完整 Cookie 字符串提取 LTXLib 业务字段（ltx_c / ltx_pass / ltx_u 及其他 ltx_*）。"""
    out: dict[str, str] = {}
    text = str(raw_cookie or "").strip()
    if not text:
        return out
    # 兼容用户粘贴时自带 "Cookie:" 前缀或换行
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()
    for part in text.replace("\n", ";").split(";"):
        chunk = part.strip()
        if not chunk or "=" not in chunk:
            continue
        name, val = chunk.split("=", 1)
        key = name.strip()
        v = val.strip()
        if v and (key in _COOKIE_WHITELIST or _LTX_EXTRA_COOKIE_RE.match(key)):
            out[key] = v
    return out


def _format_cookie_dict(cookies: dict[str, str]) -> str:
    """按固定顺序序列化 Cookie 字典（优先 _COOKIE_WHITELIST，其余按字母序）。"""
    ordered: list[str] = []
    seen: set[str] = set()
    for k in _COOKIE_WHITELIST:
        v = cookies.get(k)
        if v:
            ordered.append(f"{k}={v}")
            seen.add(k)
    for k in sorted(cookies.keys()):
        if k in seen:
            continue
        v = cookies.get(k)
        if v:
            ordered.append(f"{k}={v}")
    return "; ".join(ordered)


def cookie_header(raw_cookie: str) -> str:
    """生成用于直连 HTTP 请求的精简 Cookie 请求头。"""
    return _format_cookie_dict(parse_cookie_dict(raw_cookie))


def cookie_digest(raw_cookie: str) -> str:
    """计算规范化 Cookie 摘要（sha256 前 16 位），空串返回空。"""
    hdr = cookie_header(raw_cookie)
    if not hdr:
        return ""
    return hashlib.sha256(hdr.encode("utf-8")).hexdigest()[:16]


def cookie_skip_reason(cfg: dict) -> str:
    """若当前 LTXLib Cookie 已过期或运行期被判定失效，返回跳过原因文案；否则返回空串。"""
    raw_cookie = str((cfg or {}).get("LTXLIB_COOKIE") or "")
    ck_info = parse_cookie_info(raw_cookie)
    if ck_info["status"] == "expired":
        return f"LTXLib {ck_info['summary']}，已跳过兜底查询，请更新 Cookie"
    digest = cookie_digest(raw_cookie)
    if digest:
        try:
            from . import ltx_store  # 惰性导入避免循环依赖

            inv = ltx_store.get_ltxlib_cookie_invalid(digest)
        except Exception:  # noqa: BLE001
            inv = {}
        if inv:
            err = str(inv.get("error") or "请重新获取").strip()
            return f"LTXLib Cookie 已失效（{err}），已跳过兜底查询，请更新 Cookie"
    return ""


def cookie_alert_status(cfg: dict) -> dict:
    """返回供容器首页 ``/api/status`` 展示的 LTXLib Cookie 提醒状态。"""
    if not bool((cfg or {}).get("LTXLIB_FALLBACK_ENABLED", False)):
        return {
            "show": False,
            "expired": False,
            "level": "",
            "status": "disabled",
            "summary": "",
            "expires_text": "",
            "message": "",
        }
    raw_cookie = str((cfg or {}).get("LTXLIB_COOKIE") or "")
    ck_info = parse_cookie_info(raw_cookie)
    digest = cookie_digest(raw_cookie)
    inv = {}
    if digest:
        try:
            from . import ltx_store  # 惰性导入避免循环依赖

            inv = ltx_store.get_ltxlib_cookie_invalid(digest)
        except Exception:  # noqa: BLE001
            inv = {}

    if ck_info["status"] == "expired":
        return {
            "show": True,
            "expired": True,
            "level": "danger",
            "status": "expired",
            "summary": ck_info["summary"],
            "expires_text": ck_info.get("expires_text") or "",
            "message": (
                f"LTXLib {ck_info['summary']}，LTX 洗版已自动跳过 LTXLib 兜底查询，"
                "请前往「运行配置 → 连接设置」更新 Cookie。"
            ),
        }
    if inv:
        err = str(inv.get("error") or "服务端拒绝").strip()
        return {
            "show": True,
            "expired": True,
            "level": "danger",
            "status": "invalid",
            "summary": "Cookie 已失效",
            "expires_text": ck_info.get("expires_text") or "",
            "message": (
                f"LTXLib Cookie 已失效（{err}），LTX 洗版已自动跳过 LTXLib 兜底查询，"
                "请前往「运行配置 → 连接设置」更新 Cookie。"
            ),
        }
    if ck_info["status"] == "expiring":
        return {
            "show": True,
            "expired": False,
            "level": "warn",
            "status": "expiring",
            "summary": ck_info["summary"],
            "expires_text": ck_info.get("expires_text") or "",
            "message": (
                f"LTXLib {ck_info['summary']}，请尽快前往「运行配置 → 连接设置」更新 Cookie，"
                "避免到期后跳过兜底查询。"
            ),
        }
    return {
        "show": False,
        "expired": False,
        "level": "",
        "status": ck_info["status"],
        "summary": ck_info["summary"],
        "expires_text": ck_info.get("expires_text") or "",
        "message": "",
    }


def _extract_response_cookies(resp) -> dict[str, str]:
    """从响应 cookies 或 Set-Cookie 头提取 {name: value}（兼容测试 Mock）。"""
    out: dict[str, str] = {}
    jar = getattr(resp, "cookies", None)
    if jar is not None:
        try:
            items = jar.items() if isinstance(jar, dict) else [(c.name, c.value) for c in jar]
            for k, v in items:
                if k and v is not None:
                    out[str(k).strip()] = str(v)
        except Exception:  # noqa: BLE001
            pass

    headers = getattr(resp, "headers", None) or {}
    raw_sc = None
    if isinstance(headers, dict):
        for hk, hv in headers.items():
            if str(hk).lower() == "set-cookie":
                raw_sc = hv
                break
    else:
        get_list = getattr(headers, "get_all", None) or getattr(headers, "getlist", None)
        if callable(get_list):
            vals = get_list("Set-Cookie") or get_list("set-cookie")
            if vals:
                raw_sc = vals
        if raw_sc is None:
            raw_sc = headers.get("Set-Cookie") or headers.get("set-cookie")

    if raw_sc is not None:
        sc_list = raw_sc if isinstance(raw_sc, (list, tuple)) else [str(raw_sc)]
        for entry in sc_list:
            first = str(entry or "").split(";", 1)[0].strip()
            if "=" not in first:
                continue
            k, v = first.split("=", 1)
            k = k.strip()
            if k:
                out[k] = v.strip()
    return out


def _build_http_session(
    base: str,
    initial_cookies: dict[str, str],
    *,
    proxy_url: str = "",
    force_direct: bool = False,
):
    """创建带主机级 CookieJar 的持久化 requests.Session（Mock 无 Session 时返回 None）。"""
    session_cls = getattr(requests, "Session", None)
    if session_cls is None:
        return None
    sess = session_cls()
    if force_direct:
        sess.trust_env = False
    if proxy_url:
        sess.proxies = {"http": proxy_url, "https": proxy_url}
    parsed = urlparse(base)
    host = parsed.hostname or ""
    secure = parsed.scheme.lower() == "https"
    if host:
        for k, v in initial_cookies.items():
            if not k or not v:
                continue
            sess.cookies.set_cookie(
                Cookie(
                    version=0,
                    name=k,
                    value=v,
                    port=None,
                    port_specified=False,
                    domain=host,
                    domain_specified=False,
                    domain_initial_dot=False,
                    path="/",
                    path_specified=True,
                    secure=secure,
                    expires=None,
                    discard=True,
                    comment=None,
                    comment_url=None,
                    rest={"HttpOnly": None},
                    rfc2109=False,
                )
            )
    return sess


def _get_probe_session(base: str, proxy_url: str, force_direct: bool) -> dict | None:
    """获取或创建阶段 A 持久化探测 Session（Keep-Alive 复用 TCP/TLS 连接）。"""
    session_cls = getattr(requests, "Session", None)
    if session_cls is None:
        return None
    key = (base, proxy_url, bool(force_direct))
    with _probe_lock:
        entry = _probe_sessions.get(key)
        if entry is not None:
            return entry
        sess = session_cls()
        if force_direct:
            sess.trust_env = False
        if proxy_url:
            sess.proxies = {"http": proxy_url, "https": proxy_url}
        sess.headers.update(
            {
                "User-Agent": DEFAULT_UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Connection": "keep-alive",
            }
        )
        entry = {"http": sess, "lock": threading.Lock()}
        _probe_sessions[key] = entry
        return entry


def _reset_probe_session(base: str, proxy_url: str, force_direct: bool) -> None:
    key = (base, proxy_url, bool(force_direct))
    with _probe_lock:
        old = _probe_sessions.pop(key, None)
    if old is not None:
        _close_http_session(old)


def clear_probe_sessions() -> None:
    """清空并关闭全部阶段 A 探测 Session。"""
    with _probe_lock:
        old_sessions = list(_probe_sessions.values())
        _probe_sessions.clear()
    for sess in old_sessions:
        _close_http_session(sess)


def _close_http_session(sess: dict | None) -> None:
    if not sess:
        return
    http_sess = sess.get("http")
    if http_sess is not None:
        try:
            http_sess.close()
        except Exception:  # noqa: BLE001
            pass


def parse_cookie_info(raw_cookie: str, now: float | None = None) -> dict:
    """解析 LTXLib Cookie 组成与 ``ltx_pass`` 到期时间。

    返回字段：
        has_cookie, has_pass, has_user, has_client,
        expires_at (秒, 0表示未知), expires_text, remaining_days,
        status ("missing" / "expired" / "expiring" / "ok" / "unknown"),
        summary (可直接展示的中文提示)
    """
    ts_now = float(now if now is not None else time.time())
    ck = parse_cookie_dict(raw_cookie)
    has_pass = "ltx_pass" in ck
    has_user = "ltx_u" in ck
    has_client = "ltx_c" in ck
    has_cookie = bool(ck)

    base = {
        "has_cookie": has_cookie,
        "has_pass": has_pass,
        "has_user": has_user,
        "has_client": has_client,
        "expires_at": 0,
        "expires_text": "",
        "remaining_days": None,
        "status": "missing",
        "summary": "未配置 Cookie",
    }
    if not has_cookie:
        return base

    if not has_pass:
        base["status"] = "unknown"
        base["summary"] = "缺少 ltx_pass，无法计算有效期"
        return base

    parts = ck["ltx_pass"].split(".")
    if len(parts) < 2 or not parts[1].isdigit():
        base["status"] = "unknown"
        base["summary"] = "已配置 Cookie（未能解析到期时间）"
        return base

    exp_raw = int(parts[1])
    exp_sec = exp_raw / 1000.0 if exp_raw > 10**11 else float(exp_raw)
    dt_exp = datetime.fromtimestamp(exp_sec, tz=_DISPLAY_TZ)
    rem_sec = exp_sec - ts_now
    rem_days = round(rem_sec / 86400.0, 1)

    base["expires_at"] = int(exp_sec)
    base["expires_text"] = dt_exp.strftime("%Y-%m-%d %H:%M")
    base["remaining_days"] = rem_days

    if rem_sec <= 0:
        base["status"] = "expired"
        base["summary"] = f"Cookie 已过期（{base['expires_text']}）"
    elif rem_sec < 86400:
        base["status"] = "expiring"
        hours = max(1, int(rem_sec // 3600))
        base["summary"] = f"Cookie 即将过期（剩约 {hours} 小时）"
    else:
        base["status"] = "ok"
        base["summary"] = f"Cookie 有效（剩 {rem_days:.1f} 天）"
    if not has_user and base["status"] == "ok":
        base["summary"] += " · 缺少 ltx_u"
    return base


# ---------------------------------------------------------------------------
# 阶段 A：轻量元数据探测（不消耗每日领链配额，仅保留已确认资源）
# ---------------------------------------------------------------------------
def _extract_init_json(html_text: str) -> dict | None:
    if not html_text:
        return None
    m = _INIT_SCRIPT_RE.search(html_text) or _INIT_SCRIPT_RE_ALT.search(html_text)
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _normalize_size(raw) -> int:
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


def lookup_fanhao(
    cfg: dict,
    fanhao: str,
    *,
    stop_event: threading.Event | None = None,
) -> dict:
    """阶段 A：访问 ``/movie/{FANHAO}`` 解析 ``__LTX_INIT__`` 判断是否有**已确认**的 LTX 资源。

    此接口只读元数据，**不触发** ``/api/resources/claim``，不消耗每日配额。
    作品级 ``pending`` 与资源级 ``linkPending`` / ``resources[].pending`` 均会被过滤。
    """
    code = str(fanhao or "").strip().upper()
    if not code:
        return {"ok": False, "found": False, "code": "", "error": "番号为空", "error_kind": "invalid"}

    base = _ltxlib_base(cfg)
    raw_cookie = str(cfg.get("LTXLIB_COOKIE") or "")
    ck_info = parse_cookie_info(raw_cookie)
    if ck_info["status"] == "missing":
        return {
            "ok": False,
            "found": False,
            "code": code,
            "error": "未配置 LTXLib Cookie",
            "error_kind": "cookie_expired",
        }
    if ck_info["status"] == "expired":
        return {
            "ok": False,
            "found": False,
            "code": code,
            "error": f"LTXLib {ck_info['summary']}，请更新 Cookie",
            "error_kind": "cookie_expired",
        }

    proxy_url, proxy_source = resolve_proxy_config(cfg)
    force_direct = proxy_source == "强制直连"
    detail_url = f"{base}/movie/{quote(code, safe='-_.')}"
    headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Cookie": cookie_header(raw_cookie),
    }

    r = None
    for attempt in range(len(NETWORK_RETRY_DELAYS) + 1):
        if stop_event is not None and stop_event.is_set():
            return {
                "ok": False,
                "found": False,
                "code": code,
                "detail_url": detail_url,
                "error": "用户已停止扫描",
                "error_kind": "stopped",
            }
        try:
            probe_entry = _get_probe_session(base, proxy_url, force_direct)
            if probe_entry is not None:
                with probe_entry["lock"]:
                    r = probe_entry["http"].get(detail_url, headers=headers, timeout=HTTP_TIMEOUT)
            else:
                r = requests.get(detail_url, headers=headers, timeout=HTTP_TIMEOUT)
            break
        except Exception as e:  # noqa: BLE001
            _reset_probe_session(base, proxy_url, force_direct)
            if attempt < len(NETWORK_RETRY_DELAYS) and _is_retryable_transport_error(e):
                if _sleep_interruptible(NETWORK_RETRY_DELAYS[attempt], stop_event):
                    return {
                        "ok": False,
                        "found": False,
                        "code": code,
                        "detail_url": detail_url,
                        "error": "用户已停止扫描",
                        "error_kind": "stopped",
                    }
                continue
            return {
                "ok": False,
                "found": False,
                "code": code,
                "detail_url": detail_url,
                "error": f"LTXLib 连接失败: {e}",
                "error_kind": "network",
            }

    if r.status_code == 429:
        return {
            "ok": False,
            "found": False,
            "code": code,
            "detail_url": detail_url,
            "error": "LTXLib 触发限流（HTTP 429）",
            "error_kind": "rate_limited",
        }
    if r.status_code == 404:
        return {
            "ok": True,
            "found": False,
            "code": code,
            "detail_url": detail_url,
            "error": "",
            "error_kind": "",
        }
    if r.status_code in (401, 403):
        err_msg, err_kind = _classify_http_error(
            r, f"LTXLib 拒绝访问（HTTP {r.status_code}），请检查 Cookie 是否有效"
        )
        return {
            "ok": False,
            "found": False,
            "code": code,
            "detail_url": detail_url,
            "error": err_msg,
            "error_kind": err_kind,
        }
    if r.status_code != 200:
        return {
            "ok": False,
            "found": False,
            "code": code,
            "detail_url": detail_url,
            "error": f"LTXLib 返回状态码 {r.status_code}",
            "error_kind": "http",
        }

    data = _extract_init_json(r.text)
    if data is None:
        low = (r.text or "").lower()
        if "human-check" in low or "challenges.cloudflare.com/turnstile" in low:
            return {
                "ok": False,
                "found": False,
                "code": code,
                "detail_url": detail_url,
                "error": "LTXLib 触发人机验证，请更新 LTXLib Cookie",
                "error_kind": "turnstile",
            }
        return {
            "ok": False,
            "found": False,
            "code": code,
            "detail_url": detail_url,
            "error": "LTXLib 页面未包含 __LTX_INIT__ 数据",
            "error_kind": "parse",
        }

    gated = bool(data.get("gated", False))
    items = (data.get("firstPage") or {}).get("items") or []
    matched = None
    for it in items:
        if isinstance(it, dict) and str(it.get("code") or "").strip().upper() == code:
            matched = it
            break

    if matched is None:
        if gated:
            return {
                "ok": False,
                "found": False,
                "code": code,
                "detail_url": detail_url,
                "error": "LTXLib Cookie 未生效或已过期（页面处于受限模式）",
                "error_kind": "cookie_expired",
            }
        return {
            "ok": True,
            "found": False,
            "code": code,
            "detail_url": detail_url,
            "error": "",
            "error_kind": "",
        }

    if matched.get("missing") or matched.get("waiting"):
        return {
            "ok": True,
            "found": False,
            "code": code,
            "detail_url": detail_url,
            "error": "",
            "error_kind": "",
        }

    # 作品级「待确认」过滤：仅保留 Jasna 已确认收录的作品
    if matched.get("pending"):
        return {
            "ok": True,
            "found": False,
            "code": code,
            "detail_url": detail_url,
            "skipped_pending": True,
            "error": "",
            "error_kind": "",
        }

    title = str(matched.get("title_zh") or matched.get("title") or "").strip()
    resources = matched.get("resources")
    resource_id = ""
    direct_link = ""
    size_bytes = 0
    link_type = ""
    link_name = ""

    if isinstance(resources, list) and len(resources) > 0:
        confirmed = [r for r in resources if isinstance(r, dict) and not r.get("pending")]
        if not confirmed:
            return {
                "ok": True,
                "found": False,
                "code": code,
                "detail_url": detail_url,
                "skipped_pending": True,
                "error": "",
                "error_kind": "",
            }
        chosen = confirmed[0]
        resource_id = str(chosen.get("id") or "").strip()
        direct_link = str(chosen.get("link") or "").strip()
        size_bytes = _normalize_size(chosen.get("size") or matched.get("size"))
        link_type = str(chosen.get("type") or matched.get("linkType") or "").strip().lower()
        link_name = str(chosen.get("name") or matched.get("linkName") or "").strip()
    else:
        if matched.get("linkPending"):
            return {
                "ok": True,
                "found": False,
                "code": code,
                "detail_url": detail_url,
                "skipped_pending": True,
                "error": "",
                "error_kind": "",
            }
        has_link = bool(matched.get("hasLink") or matched.get("link"))
        if not has_link:
            if gated:
                return {
                    "ok": False,
                    "found": False,
                    "code": code,
                    "detail_url": detail_url,
                    "error": "LTXLib Cookie 未生效或已过期（页面处于受限模式）",
                    "error_kind": "cookie_expired",
                }
            return {
                "ok": True,
                "found": False,
                "code": code,
                "detail_url": detail_url,
                "error": "",
                "error_kind": "",
            }
        resource_id = str(matched.get("linkId") or "").strip()
        direct_link = str(matched.get("link") or "").strip()
        size_bytes = _normalize_size(matched.get("size"))
        link_type = str(matched.get("linkType") or "").strip().lower()
        link_name = str(matched.get("linkName") or "").strip()

    return {
        "ok": True,
        "found": True,
        "code": code,
        "title": title,
        "size": size_bytes,
        "size_label": _format_size(size_bytes),
        "link_type": link_type,
        "link_name": link_name,
        "resource_id": resource_id,
        "direct_link": direct_link,
        "skipped_pending": False,
        "detail_url": detail_url,
        "error": "",
        "error_kind": "",
    }


# ---------------------------------------------------------------------------
# 阶段 B：ECDH P-256 + HKDF-SHA256 会话协商与 AES-256-GCM 领链
# ---------------------------------------------------------------------------
def clear_crypto_sessions() -> None:
    """清空内存中的加密会话与探测连接池缓存（供测试或 Cookie/代理变更时使用）。"""
    with _crypto_lock:
        old_sessions = list(_crypto_sessions.values())
        _crypto_sessions.clear()
    for sess in old_sessions:
        _close_http_session(sess)
    clear_probe_sessions()


def _session_cache_key(
    base: str,
    ck_hdr: str,
    proxy_url: str = "",
    force_direct: bool = False,
) -> tuple[str, str, str, bool]:
    digest = hashlib.sha256(ck_hdr.encode("utf-8")).hexdigest()[:16]
    return (base, digest, proxy_url, bool(force_direct))


def _classify_http_error(resp, default_msg: str) -> tuple[str, str]:
    """统一将 LTXLib 的 HTTP 错误响应归类为明确文案与熔断 error_kind。"""
    status = int(getattr(resp, "status_code", 0) or 0)
    payload = _safe_json(resp) or {}
    reason = str(payload.get("reason") or "").strip()
    err_text = str(payload.get("error") or payload.get("message") or "").strip()
    low_body = (getattr(resp, "text", "") or "").lower()

    if status == 429:
        if reason == "dailyQuotaExceeded":
            quota = payload.get("quota") if isinstance(payload.get("quota"), dict) else {}
            limit = quota.get("limit")
            remaining = quota.get("remaining")
            extra = f"（上限 {limit}，剩余 {remaining}）" if limit is not None else ""
            return (err_text or "LTXLib 今日领链配额已用尽") + extra, "quota_exceeded"
        return err_text or "LTXLib 触发限流（HTTP 429）", "rate_limited"

    if status == 403:
        if (
            reason == "verify"
            or "sitekey" in payload
            or "turnstile" in low_body
            or "human-check" in low_body
        ):
            return err_text or "LTXLib 触发人机验证，请更新 LTXLib Cookie", "turnstile"
        return err_text or default_msg, "cookie_expired"

    if status == 401:
        return err_text or default_msg, "cookie_expired"

    return err_text or default_msg, "http"


def _decrypt_encrypted_response(
    resp,
    sid: str,
    rid: str,
    method: str,
    path_and_query: str,
    aes_key: bytes,
) -> dict:
    """解密 ``application/vnd.ltx.encrypted+json`` 或 ``+bin`` 响应。"""
    ct = _content_type(resp)
    if ct == "application/vnd.ltx.encrypted+json":
        env = resp.json()
        if (
            not isinstance(env, dict)
            or env.get("v") != 1
            or env.get("sid") != sid
            or env.get("rid") != rid
            or env.get("encoding") not in ("identity", "gzip")
        ):
            raise ValueError("非法的加密 JSON 响应信封")
        encoding = str(env["encoding"])
        iv = _b64u_decode(str(env.get("iv") or ""))
        if len(iv) != 12:
            raise ValueError("加密响应 IV 长度异常")
        ciphertext = _b64u_decode(str(env.get("body") or ""))
    elif ct == "application/vnd.ltx.encrypted+bin":
        raw = bytes(getattr(resp, "content", b"") or b"")
        if len(raw) < 18 or len(raw) > _MAX_ENCRYPTED_BYTES:
            raise ValueError("加密二进制响应长度异常")
        if raw[0] != 2 or raw[1] not in (0, 1):
            raise ValueError("不支持的加密二进制响应版本或编码")
        encoding = "gzip" if raw[1] == 1 else "identity"
        iv = raw[2:14]
        sid_len, rid_len = struct.unpack(">HH", raw[14:18])
        if sid_len == 0 or sid_len > 128 or rid_len < 16 or rid_len > 128:
            raise ValueError("加密二进制响应头字段长度异常")
        header_end = 18 + sid_len + rid_len
        if header_end + 16 > len(raw):
            raise ValueError("加密二进制响应体被截断")
        resp_sid = raw[18 : 18 + sid_len].decode("utf-8")
        resp_rid = raw[18 + sid_len : header_end].decode("utf-8")
        if resp_sid != sid or resp_rid != rid:
            raise ValueError("加密二进制响应会话或请求 ID 不匹配")
        ciphertext = raw[header_end:]
    elif ct == "application/json" or not ct:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    else:
        raise ValueError(f"非预期的响应 Content-Type: {ct}")

    aad = json.dumps(
        [_CRYPTO_DOMAIN, sid, rid, method.upper(), path_and_query, int(resp.status_code), encoding],
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    plaintext = AESGCM(aes_key).decrypt(iv, ciphertext, aad)
    if encoding == "gzip":
        plaintext = gzip.decompress(plaintext)
    decoded = json.loads(plaintext.decode("utf-8"))
    if not isinstance(decoded, dict):
        raise ValueError("解密后的响应不是 JSON 对象")
    return decoded


def _negotiate_crypto_session(cfg: dict, *, force_refresh: bool = False) -> dict:
    """与 LTXLib 协商 ECDH P-256 + HKDF-SHA256 加密会话并缓存（复用 Session 保留 Set-Cookie）。"""
    base = _ltxlib_base(cfg)
    raw_cookie = str(cfg.get("LTXLIB_COOKIE") or "")
    ck_info = parse_cookie_info(raw_cookie)
    if ck_info["status"] == "missing":
        return {"ok": False, "error": "未配置 LTXLib Cookie", "error_kind": "cookie_expired"}
    if ck_info["status"] == "expired":
        return {
            "ok": False,
            "error": f"LTXLib {ck_info['summary']}，请更新 Cookie",
            "error_kind": "cookie_expired",
        }

    initial_cookies = parse_cookie_dict(raw_cookie)
    ck_hdr = _format_cookie_dict(initial_cookies)
    proxy_url, proxy_source = resolve_proxy_config(cfg)
    force_direct = proxy_source == "强制直连"
    cache_key = _session_cache_key(base, ck_hdr, proxy_url, force_direct)
    now_ms = int(time.time() * 1000)

    if not force_refresh:
        with _crypto_lock:
            cached = _crypto_sessions.get(cache_key)
            if cached and int(cached.get("expires_at_ms") or 0) > now_ms + _SESSION_REFRESH_MARGIN_MS:
                return {"ok": True, "session": cached, "reused": True}

    priv_key = ec.generate_private_key(ec.SECP256R1())
    pub_bytes = priv_key.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    http_sess = None
    r = None
    for attempt in range(len(NETWORK_RETRY_DELAYS) + 1):
        http_sess = _build_http_session(
            base,
            initial_cookies,
            proxy_url=proxy_url,
            force_direct=force_direct,
        )
        headers = {
            "User-Agent": DEFAULT_UA,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": base,
            "Referer": f"{base}/",
            **_SAME_ORIGIN_FETCH_HEADERS,
        }
        # 使用 requests.Session 时严禁传 Cookie 头，否则会跳过 CookieJar 导致 Set-Cookie 失效
        if http_sess is None:
            headers["Cookie"] = ck_hdr

        try:
            if http_sess is not None:
                r = http_sess.post(
                    f"{base}{_CRYPTO_SESSION_PATH}",
                    json={"v": 1, "publicKey": _b64u_encode(pub_bytes)},
                    headers=headers,
                    timeout=HTTP_TIMEOUT,
                )
            else:
                r = requests.post(
                    f"{base}{_CRYPTO_SESSION_PATH}",
                    json={"v": 1, "publicKey": _b64u_encode(pub_bytes)},
                    headers=headers,
                    timeout=HTTP_TIMEOUT,
                )
            break
        except Exception as e:  # noqa: BLE001
            _close_http_session({"http": http_sess})
            http_sess = None
            if attempt < len(NETWORK_RETRY_DELAYS) and _is_retryable_transport_error(e):
                _sleep_interruptible(NETWORK_RETRY_DELAYS[attempt])
                continue
            return {"ok": False, "error": f"LTXLib 加密会话连接失败: {e}", "error_kind": "network"}

    if r.status_code != 200:
        _close_http_session({"http": http_sess})
        err_msg, err_kind = _classify_http_error(r, f"LTXLib 加密会话协商失败（HTTP {r.status_code}）")
        return {"ok": False, "error": err_msg, "error_kind": err_kind}

    payload = _safe_json(r) or {}
    sid = str(payload.get("sid") or "").strip()
    expires_at_ms = payload.get("expiresAt")
    if (
        payload.get("v") != 1
        or not sid
        or not isinstance(expires_at_ms, (int, float))
        or expires_at_ms <= now_ms
    ):
        _close_http_session({"http": http_sess})
        return {"ok": False, "error": "LTXLib 加密会话响应无效", "error_kind": "crypto"}

    try:
        srv_pub_bytes = _b64u_decode(str(payload.get("publicKey") or ""))
        salt_bytes = _b64u_decode(str(payload.get("salt") or ""))
        if len(srv_pub_bytes) != 65 or len(salt_bytes) != 32:
            _close_http_session({"http": http_sess})
            return {"ok": False, "error": "LTXLib 加密会话密钥参数长度异常", "error_kind": "crypto"}
        srv_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), srv_pub_bytes)
        shared_secret = priv_key.exchange(ec.ECDH(), srv_pub)
        aes_key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=salt_bytes,
            info=f"{_CRYPTO_DOMAIN}:{sid}".encode("utf-8"),
        ).derive(shared_secret)
    except Exception as e:  # noqa: BLE001
        _close_http_session({"http": http_sess})
        return {"ok": False, "error": f"LTXLib 会话密钥派生失败: {e}", "error_kind": "crypto"}

    resp_cookies = _extract_response_cookies(r)
    merged_cookies = {**initial_cookies, **resp_cookies}
    resp_headers = getattr(r, "headers", None) or {}
    cf_ray = str(resp_headers.get("CF-RAY") or resp_headers.get("cf-ray") or "").strip()
    sess = {
        "sid": sid,
        "key": aes_key,
        "expires_at_ms": int(expires_at_ms),
        "base": base,
        "http": http_sess,
        "cookies": merged_cookies,
        "set_cookie_names": sorted(resp_cookies.keys()),
        "cf_ray": cf_ray,
        "lock": threading.Lock(),
    }
    with _crypto_lock:
        old = _crypto_sessions.get(cache_key)
        _crypto_sessions[cache_key] = sess
    if old is not None and old is not sess:
        _close_http_session(old)
    return {"ok": True, "session": sess, "reused": False}


def _encrypted_request(
    sess: dict,
    method: str,
    path_and_query: str,
    *,
    json_body: dict | None = None,
):
    """通过指定加密会话发起请求，返回 ``(resp, rid)``。"""
    base = str(sess.get("base") or "").rstrip("/")
    m = method.upper()
    rid = _b64u_encode(os.urandom(16))
    headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "application/json",
        "Origin": base,
        "Referer": f"{base}/",
        **_SAME_ORIGIN_FETCH_HEADERS,
        _SESSION_HEADER: sess["sid"],
        _REQUEST_HEADER: rid,
    }
    if json_body is not None:
        headers["Content-Type"] = "application/json"

    http_sess = sess.get("http")
    sess_lock = sess.get("lock") or threading.Lock()
    url = f"{base}{path_and_query}"
    with sess_lock:
        if http_sess is not None:
            kw: dict = {"headers": headers, "timeout": HTTP_TIMEOUT}
            if json_body is not None:
                kw["json"] = json_body
            resp = http_sess.request(m, url, **kw)
        else:
            headers["Cookie"] = _format_cookie_dict(sess.get("cookies") or {})
            if m == "GET":
                resp = requests.get(url, headers=headers, timeout=HTTP_TIMEOUT)
            else:
                kw = {"headers": headers, "timeout": HTTP_TIMEOUT}
                if json_body is not None:
                    kw["json"] = json_body
                resp = requests.post(url, **kw)
        new_cookies = _extract_response_cookies(resp)
        if new_cookies:
            sess_cookies = sess.setdefault("cookies", {})
            sess_cookies.update(new_cookies)
    return resp, rid


def _evict_crypto_session(cache_key: tuple[str, str], sess: dict) -> None:
    evicted = None
    with _crypto_lock:
        if _crypto_sessions.get(cache_key) is sess:
            evicted = _crypto_sessions.pop(cache_key, None)
    if evicted is not None:
        _close_http_session(evicted)


def _normalize_claimed_link(raw_link: str, title: str = "", quota: dict | None = None) -> dict:
    text = str(raw_link or "").strip()
    if text.lower().startswith("ed2k://"):
        return {
            "ok": True,
            "link": javdb_crawler.optimize_ed2k(text),
            "link_type": "ed2k",
            "title": title,
            "quota": quota,
            "error": "",
            "error_kind": "",
        }
    if text.lower().startswith("magnet:"):
        return {
            "ok": True,
            "link": text,
            "link_type": "magnet",
            "title": title,
            "quota": quota,
            "error": "",
            "error_kind": "",
        }
    return {
        "ok": False,
        "link": "",
        "link_type": "",
        "title": title,
        "quota": quota,
        "error": "LTXLib 返回的链接格式不受支持",
        "error_kind": "invalid_link",
    }


def claim_link(cfg: dict, fanhao: str, resource_id: str = "", direct_link: str = "") -> dict:
    """阶段 B：直连 LTXLib 加密领链接口获取目标番号的 ed2k/magnet 链接。"""
    code = str(fanhao or "").strip().upper()
    if not code:
        return {"ok": False, "link": "", "link_type": "", "title": "", "error": "番号为空", "error_kind": "invalid"}

    if direct_link and re.match(r"^(ed2k://|magnet:)", str(direct_link).strip(), re.IGNORECASE):
        return _normalize_claimed_link(direct_link)

    base = _ltxlib_base(cfg)
    raw_cookie = str(cfg.get("LTXLIB_COOKIE") or "")
    ck_hdr = cookie_header(raw_cookie)
    proxy_url, proxy_source = resolve_proxy_config(cfg)
    force_direct = proxy_source == "强制直连"
    cache_key = _session_cache_key(base, ck_hdr, proxy_url, force_direct)
    res_id = str(resource_id or "").strip()

    item_req = {"code": code}
    if res_id:
        item_req["resourceId"] = res_id

    for attempt in range(2):
        sess_res = _negotiate_crypto_session(cfg, force_refresh=(attempt > 0))
        if not sess_res.get("ok"):
            return {
                "ok": False,
                "link": "",
                "link_type": "",
                "title": "",
                "error": str(sess_res.get("error") or "LTXLib 会话协商失败"),
                "error_kind": str(sess_res.get("error_kind") or "crypto"),
            }
        sess = sess_res["session"]
        try:
            r, rid = _encrypted_request(sess, "POST", _CLAIM_PATH, json_body={"items": [item_req]})
        except Exception as e:  # noqa: BLE001
            _evict_crypto_session(cache_key, sess)
            if attempt == 0 and _is_retryable_transport_error(e):
                _sleep_interruptible(NETWORK_RETRY_DELAYS[0])
                continue
            return {
                "ok": False,
                "link": "",
                "link_type": "",
                "title": "",
                "error": f"LTXLib 领链连接失败: {e}",
                "error_kind": "network",
            }

        if r.status_code == 428:
            body_428 = _safe_json(r) or {}
            if body_428.get("reason") == "cryptoSession":
                _evict_crypto_session(cache_key, sess)
                if attempt == 0:
                    continue
                claim_headers = getattr(r, "headers", None) or {}
                cf_ray_claim = str(claim_headers.get("CF-RAY") or claim_headers.get("cf-ray") or "").strip()
                logger.warning(
                    f"🧩 [LTX] LTXLib 领链连续 428 cryptoSession: code={code}, "
                    f"reused={bool(sess_res.get('reused'))}, "
                    f"set_cookies={sess.get('set_cookie_names') or []}, "
                    f"cf_ray_sess={sess.get('cf_ray') or ''}, "
                    f"cf_ray_claim={cf_ray_claim}"
                )

        if r.status_code != 200:
            err_msg, err_kind = _classify_http_error(r, f"LTXLib 领链失败（HTTP {r.status_code}）")
            return {
                "ok": False,
                "link": "",
                "link_type": "",
                "title": "",
                "error": err_msg,
                "error_kind": err_kind,
            }

        try:
            payload = _decrypt_encrypted_response(r, sess["sid"], rid, "POST", _CLAIM_PATH, sess["key"])
        except Exception as e:  # noqa: BLE001
            return {
                "ok": False,
                "link": "",
                "link_type": "",
                "title": "",
                "error": f"LTXLib 领链响应解密失败: {e}",
                "error_kind": "crypto",
            }

        quota = payload.get("quota") if isinstance(payload.get("quota"), dict) else None
        results = payload.get("results") or []
        picked = None
        if res_id:
            for entry in results:
                if (
                    isinstance(entry, dict)
                    and str(entry.get("code") or "").strip().upper() == code
                    and str(entry.get("resourceId") or "").strip() == res_id
                    and entry.get("link")
                ):
                    picked = entry
                    break
        if picked is None:
            for entry in results:
                if (
                    isinstance(entry, dict)
                    and str(entry.get("code") or "").strip().upper() == code
                    and entry.get("link")
                ):
                    picked = entry
                    break

        if not picked:
            return {
                "ok": False,
                "link": "",
                "link_type": "",
                "title": "",
                "quota": quota,
                "error": str(payload.get("error") or "LTXLib 未返回可用下载链接"),
                "error_kind": "not_found",
            }

        return _normalize_claimed_link(
            str(picked.get("link") or ""),
            title=str(picked.get("name") or "").strip(),
            quota=quota,
        )

    return {
        "ok": False,
        "link": "",
        "link_type": "",
        "title": "",
        "error": "LTXLib 加密会话重试耗尽",
        "error_kind": "crypto",
    }


# ---------------------------------------------------------------------------
# CD2 离线推送与自检
# ---------------------------------------------------------------------------
def resolve_cd2_config(cfg: dict) -> tuple[dict, str]:
    """解析 LTXLib 兜底使用的 CD2 连接配置。

    优先使用 ``LTXLIB_CD2_*`` 独立配置；当 ``LTXLIB_CD2_BASE`` 为空时，
    自动复用「频道投稿」模块已配置的 CloudDrive2 连接。
    离线目标目录始终取 ``LTXLIB_CD2_OFFLINE_DIR``。
    """
    offline_dir = str(cfg.get("LTXLIB_CD2_OFFLINE_DIR") or "").strip()
    own_base = str(cfg.get("LTXLIB_CD2_BASE") or "").strip()
    if own_base:
        return (
            {
                "CD2_BASE": own_base,
                "CD2_USER": str(cfg.get("LTXLIB_CD2_USER") or "").strip(),
                "CD2_PASS": str(cfg.get("LTXLIB_CD2_PASS") or ""),
                "CD2_TOKEN": str(cfg.get("LTXLIB_CD2_TOKEN") or "").strip(),
                "CD2_OFFLINE_DIR": offline_dir,
            },
            "独立配置",
        )

    try:
        from . import ltx_submit_store  # 惰性导入避免循环依赖

        sub_cfg = ltx_submit_store.current_submit_config()
    except Exception:  # noqa: BLE001
        sub_cfg = {}

    if str(sub_cfg.get("CD2_BASE") or "").strip():
        return (
            {
                "CD2_BASE": str(sub_cfg.get("CD2_BASE") or "").strip(),
                "CD2_USER": str(sub_cfg.get("CD2_USER") or "").strip(),
                "CD2_PASS": str(sub_cfg.get("CD2_PASS") or ""),
                "CD2_TOKEN": str(sub_cfg.get("CD2_TOKEN") or "").strip(),
                "CD2_OFFLINE_DIR": offline_dir,
            },
            "复用频道投稿 CD2",
        )

    return (
        {
            "CD2_BASE": "",
            "CD2_USER": "",
            "CD2_PASS": "",
            "CD2_TOKEN": "",
            "CD2_OFFLINE_DIR": offline_dir,
        },
        "未配置",
    )


def submit_to_cd2(cfg: dict, link: str) -> tuple[bool, str, str]:
    """推送磁力/ED2K 链接到 CD2 指定离线目录。

    返回 ``(ok, note, error_kind)``。
    """
    cd2_cfg, source_label = resolve_cd2_config(cfg)
    if not cd2_cfg.get("CD2_BASE"):
        return False, "未配置 CD2 地址（请先在频道投稿或 LTXLib 兜底中配置 CD2）", "cd2_config"
    offline_dir = cd2_cfg.get("CD2_OFFLINE_DIR") or ""
    if not offline_dir:
        return False, "未设置 LTXLib 兜底的 CD2 离线目录", "cd2_config"
    if not str(link or "").strip():
        return False, "待提交的下载链接为空", "invalid_link"

    try:
        cli = cd2_client.client_from_config(cd2_cfg)
        res = cli.add_offline_files(str(link).strip(), offline_dir)
    except Exception as e:  # noqa: BLE001
        return False, f"CD2 离线提交失败: {e}", "cd2_error"

    if not res.get("success"):
        err_msg = str(res.get("error_message") or "CD2 返回失败")
        return False, f"CD2 离线提交失败: {err_msg}", "cd2_error"
    return True, f"已推送至 CD2 {offline_dir}（{source_label}）", ""


def selftest(cfg: dict) -> dict:
    """自检 Cookie 有效期、LTXLib 元数据连通性、加密会话握手（零配额消耗）与 CD2 离线目录。"""
    ck_info = parse_cookie_info(str(cfg.get("LTXLIB_COOKIE") or ""))
    cd2_cfg, cd2_source = resolve_cd2_config(cfg)
    proxy_url, proxy_source = resolve_proxy_config(cfg)
    force_direct = proxy_source == "强制直连"

    out: dict = {
        "enabled": bool(cfg.get("LTXLIB_FALLBACK_ENABLED")),
        "skipped": False,
        "ok": False,
        "cookie": ck_info,
        "proxy": {
            "source": proxy_source,
            "url": _mask_proxy_url(proxy_url) if proxy_url else "",
        },
        "site": {"ok": False, "error": "", "found": False},
        "session": {"ok": False, "error": ""},
        "cd2": {
            "ok": False,
            "error": "",
            "source": cd2_source,
            "offline_dir": cd2_cfg.get("CD2_OFFLINE_DIR") or "",
        },
    }

    # 1. LTXLib 阶段 A 试探（不消耗领链配额）
    probe = lookup_fanhao(cfg, "SNIS-614")
    out["site"] = {
        "ok": bool(probe.get("ok")),
        "found": bool(probe.get("found")),
        "size_label": probe.get("size_label") or "",
        "error": probe.get("error") or "",
    }

    # 2. 加密会话握手 + 零配额加密接口（/api/auth/me）端到端解密验证
    sess_res = _negotiate_crypto_session(cfg, force_refresh=True)
    if not sess_res.get("ok"):
        out["session"] = {
            "ok": False,
            "error": str(sess_res.get("error") or ""),
            "verified": False,
        }
    else:
        sess = sess_res["session"]
        base = _ltxlib_base(cfg)
        ck_hdr = cookie_header(str(cfg.get("LTXLIB_COOKIE") or ""))
        cache_key = _session_cache_key(base, ck_hdr, proxy_url, force_direct)
        try:
            r_me, rid_me = _encrypted_request(sess, "GET", _AUTH_ME_PATH)
            if r_me.status_code != 200:
                _evict_crypto_session(cache_key, sess)
                err_msg, _ = _classify_http_error(
                    r_me, f"LTXLib 安全会话校验失败（HTTP {r_me.status_code}）"
                )
                out["session"] = {"ok": False, "error": err_msg, "verified": False}
            else:
                _decrypt_encrypted_response(r_me, sess["sid"], rid_me, "GET", _AUTH_ME_PATH, sess["key"])
                out["session"] = {"ok": True, "error": "", "verified": True}
        except Exception as e:  # noqa: BLE001
            _evict_crypto_session(cache_key, sess)
            out["session"] = {"ok": False, "error": f"LTXLib 安全会话校验失败: {e}", "verified": False}

    # 3. CD2 离线目录检查（只验 API 与目标目录，不强制容器本地挂载权限）
    if not cd2_cfg.get("CD2_BASE"):
        out["cd2"]["error"] = "未配置 CD2 地址（可在频道投稿或此处展开单独配置）"
    elif not cd2_cfg.get("CD2_OFFLINE_DIR"):
        out["cd2"]["error"] = "未填写 CD2 离线保存目录"
    else:
        try:
            cli = cd2_client.client_from_config(cd2_cfg)
            info = cli.get_system_info()
            lst = cli.list_offline_files(cd2_cfg["CD2_OFFLINE_DIR"])
            out["cd2"].update(
                {
                    "ok": True,
                    "username": info.get("username") or "",
                    "quota": lst.get("quota", 0),
                    "total": lst.get("total", 0),
                }
            )
        except Exception as e:  # noqa: BLE001
            out["cd2"]["error"] = f"CD2 连接失败: {e}"

    out["ok"] = bool(out["site"]["ok"] and out["session"]["ok"] and out["cd2"]["ok"])
    if out["site"]["ok"] and out["session"]["ok"]:
        try:
            from . import ltx_store  # 惰性导入避免循环依赖

            if ltx_store.clear_ltxlib_cookie_invalid():
                ltx_store.save_state()
        except Exception:  # noqa: BLE001
            pass
    return out
