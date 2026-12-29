"""频道投稿：JavDB 列表巡检与详情页 LTX ED2K 提取（纯 Python，无第三方 HTML 解析依赖）。

关键处理：
- 自动还原 Cloudflare Email Obfuscation（``data-cfemail``），解决
  ``avfan09.com@SSIS-985-LTX.mp4`` 被误混淆为 ``avfan09.com@[email protected]`` 的问题。
- 同时从 ``href="ed2k://..."`` 与 ``data-clipboard-text="ed2k://..."`` 以及纯文本中提取 ED2K。
- 识别 Cloudflare 质询 / 登录墙并返回清晰错误提示。
"""

from __future__ import annotations

import html as html_lib
import random
import re
import time
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlparse, urlunparse

import requests

from ..logging_setup import categorized
from . import fanhao, ltx_submit_store

logger = categorized("submit")

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_CF_EMAIL_RE = re.compile(
    r'<(?:a|span)[^>]*class="[^"]*__cf_email__[^"]*"[^>]*data-cfemail="([0-9a-fA-F]+)"[^>]*>.*?</(?:a|span)>',
    re.IGNORECASE | re.DOTALL,
)
_CF_EMAIL_ATTR_RE = re.compile(
    r'<(?:a|span)[^>]*data-cfemail="([0-9a-fA-F]+)"[^>]*class="[^"]*__cf_email__[^"]*"[^>]*>.*?</(?:a|span)>',
    re.IGNORECASE | re.DOTALL,
)
_ED2K_LINE_RE = re.compile(r"ed2k://\|file\|[^|]+\|\d+\|[0-9a-fA-F]{32}\|/?", re.IGNORECASE)
_ED2K_ATTR_RE = re.compile(
    r'(?:href|data-clipboard-text)=["\'](ed2k://[^"\']+)["\']',
    re.IGNORECASE,
)
_DETAIL_LINK_RE = re.compile(r'<a[^>]*href=["\'](/v/[A-Za-z0-9]+)["\'][^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")


def decode_cf_email(hex_str: str) -> str:
    """解码 Cloudflare ``data-cfemail`` 十六进制 XOR 字符串。"""
    s = str(hex_str or "").strip()
    if len(s) < 4 or len(s) % 2 != 0:
        return ""
    try:
        key = int(s[:2], 16)
        return "".join(chr(int(s[i : i + 2], 16) ^ key) for i in range(2, len(s), 2))
    except ValueError:
        return ""


def unobfuscate_cf_emails(html_text: str) -> str:
    """将 HTML 中所有 Cloudflare 混淆的 ``__cf_email__`` 标签还原为明文。"""
    if not html_text or "data-cfemail" not in html_text:
        return html_text

    def _repl(match: re.Match) -> str:
        return decode_cf_email(match.group(1))

    out = _CF_EMAIL_RE.sub(_repl, html_text)
    out = _CF_EMAIL_ATTR_RE.sub(_repl, out)
    return out


_VIDEO_EXT_RE = re.compile(
    r"\.(mp4|mkv|avi|wmv|mov|ts|m2ts|flv|m4v|webm)(?=$|[\s._\-\[\]()（）【】])",
    re.IGNORECASE,
)


def optimize_ed2k_filename(raw_name: str) -> str:
    """规范化 ED2K 文件名，确保以合法视频扩展名结尾。

    示例：
    - ``DANDY-806.mp4 LTX`` -> ``DANDY-806.mp4``
    - ``DANDY-806 .MKV [LTX]`` -> ``DANDY-806.mkv``
    - ``DANDY-806-LTX`` -> ``DANDY-806-LTX.mp4``
    """
    name = str(raw_name or "")
    name = name.replace("\r", " ").replace("\n", " ").replace("|", " ")
    name = re.sub(r"\s+", " ", name).strip()
    if not name:
        return name

    # 找到最后一个合法视频扩展名，截断其后的多余尾缀（如 " LTX" / "_LTX" / " [4K]"）
    matches = list(_VIDEO_EXT_RE.finditer(name))
    if matches:
        last = matches[-1]
        ext = last.group(1).lower()
        stem = name[: last.start()].rstrip(" ._")
        if stem:
            return f"{stem}.{ext}"
        return f"{name[: last.start()]}.{ext}"

    # 没有任何可识别的视频扩展名，自动补 .mp4
    stem = name.rstrip(" .")
    return f"{stem}.mp4" if stem else name


def optimize_ed2k(uri: str) -> str:
    """幂等优化 ED2K 链接，非合法 ED2K 原样返回去首尾空白文本。"""
    raw = str(uri or "").strip()
    if not raw:
        return ""
    parsed = parse_ed2k(raw)
    return parsed["ed2k"] if parsed else raw


def parse_ed2k(uri: str) -> dict | None:
    """解析并优化 ``ed2k://|file|<name>|<size>|<hash>|/``。失败返回 None。"""
    raw = html_lib.unescape(str(uri or "").strip())
    if not raw.lower().startswith("ed2k://|file|"):
        return None
    parts = raw.split("|")
    if len(parts) < 5:
        return None
    raw_filename = unquote(parts[2]).strip()
    filename = optimize_ed2k_filename(raw_filename)
    try:
        size = int(parts[3])
    except ValueError:
        return None
    h = parts[4].strip().upper()
    if not re.fullmatch(r"[0-9A-F]{32}", h):
        return None
    canonical = f"ed2k://|file|{filename}|{size}|{h}|/"
    return {
        "ed2k": canonical,
        "filename": filename,
        "raw_filename": raw_filename,
        "size": size,
        "hash": h,
    }


_CF_NORMAL_PAGE_MARKERS = (
    "movie-list",
    "video-title",
    "magnets-content",
    "magnet-links",
    "grid-item",
    "panel-block",
    "navbar-item",
    "empty-message",
)
_LOGIN_EXEMPT_MARKERS = (
    "movie-list",
    "video-title",
    "magnets-content",
    "magnet-links",
    "grid-item",
    "panel-block",
)


def detect_block_page(html_text: str, status_code: int = 200) -> str:
    """检测 Cloudflare 质询或 JavDB 登录墙，命中返回说明，否则空串。"""
    body = str(html_text or "")
    low = body.lower()
    if status_code in (403, 503) and (
        "cf-challenge" in low
        or "just a moment" in low
        or "cloudflare" in low
        or "challenge-platform" in low
        or "attention required" in low
    ):
        return f"触发 Cloudflare 防护（HTTP {status_code}），请检查代理节点或补充 Cookie"
    if "just a moment..." in low and (
        "cf-browser-verification" in low
        or "challenge-platform" in low
        or "_cf_chl_opt" in low
        or "cf-challenge" in low
    ):
        return "触发 Cloudflare 浏览器验证，请更换代理节点"
    # Cloudflare 会在正常 HTTP 200 页面底部注入被动 JS 检测脚本 (/cdn-cgi/challenge-platform/scripts/jsd/main.js)，
    # 仅在没有正常 JavDB 页面特征或出现明确质询表单/标记时才判定为质询拦截。
    has_normal_page = any(marker in low for marker in _CF_NORMAL_PAGE_MARKERS)
    if (
        "challenge-running" in low
        or 'id="challenge-form"' in low
        or "_cf_chl_opt" in low
        or ("/cdn-cgi/challenge-platform" in low and not has_normal_page)
    ):
        return "触发 Cloudflare 质询，请更换代理节点或稍后重试"
    has_content_page = any(marker in low for marker in _LOGIN_EXEMPT_MARKERS)
    if "登入" in body and "/login" in low and not has_content_page:
        if "需要登入" in body or "請先登入" in body or "please sign in" in low:
            return "JavDB 要求登录，请在投稿配置中填写 JavDB Cookie"
    return ""


def _strip_tags(fragment: str) -> str:
    return re.sub(r"\s+", " ", html_lib.unescape(_TAG_RE.sub(" ", fragment or ""))).strip()


def _extract_javdb_id(url: str) -> str:
    m = re.search(r"/v/([A-Za-z0-9]+)", str(url or ""))
    return m.group(1) if m else ""


def parse_search_page(html_text: str, base_url: str = "https://javdb.com") -> tuple[list[dict], str]:
    """解析 JavDB 搜索/列表页，返回 ``(entries, error)``。"""
    block = detect_block_page(html_text)
    if block:
        return [], block
    cleaned = unobfuscate_cf_emails(html_text or "")
    entries: list[dict] = []
    seen: set[str] = set()
    for m in _DETAIL_LINK_RE.finditer(cleaned):
        rel = m.group(1)
        jid = rel.rsplit("/", 1)[-1]
        if jid in seen:
            continue
        inner = m.group(2) or ""
        # 提取封面
        cov_m = re.search(r'(?:data-src|src)=["\'](https?://[^"\']+)["\']', inner, re.IGNORECASE)
        cover_url = html_lib.unescape(cov_m.group(1)) if cov_m else ""
        # 提取标题与番号
        title_m = re.search(r'class=["\'][^"\']*video-title[^"\']*["\'][^>]*>(.*?)</div>', inner, re.IGNORECASE | re.DOTALL)
        full_title = _strip_tags(title_m.group(1)) if title_m else _strip_tags(inner)
        code = ""
        code_m = re.search(r"<strong>([^<]+)</strong>", inner, re.IGNORECASE)
        if code_m:
            code = _strip_tags(code_m.group(1)).upper()
        if not code:
            parsed_fh = fanhao.parse_fanhao_info(full_title)
            if isinstance(parsed_fh, tuple) and parsed_fh and parsed_fh[0]:
                code = str(parsed_fh[0]).upper()
        seen.add(jid)
        entries.append(
            {
                "javdb_id": jid,
                "javdb_url": urljoin(base_url.rstrip("/") + "/", rel.lstrip("/")),
                "fanhao": code,
                "title": full_title,
                "cover_url": cover_url,
            }
        )
    return entries, ""


def parse_detail_page(html_text: str, javdb_url: str, *, keyword: str = "ltx") -> tuple[dict, str]:
    """解析 JavDB 详情页，提取番号/标题/封面与文件名含 ``keyword`` 的全部 ED2K。"""
    block = detect_block_page(html_text)
    if block:
        return {}, block

    cleaned = unobfuscate_cf_emails(html_text or "")
    jid = _extract_javdb_id(javdb_url)

    # 番号：优先从 panel-block 的 番號 行提取，其次从 <title> 兜底
    code = ""
    m_code = re.search(
        r"(?:番號|番号)[^<]*</strong>(?:&nbsp;|\s)*<span[^>]*class=[\"'][^\"']*value[^\"']*[\"'][^>]*>(.*?)</span>",
        cleaned,
        re.IGNORECASE | re.DOTALL,
    )
    if m_code:
        code = re.sub(r"\s+", "", html_lib.unescape(_TAG_RE.sub("", m_code.group(1)))).upper()
    title = ""
    m_h2 = re.search(r'<strong[^>]*class=["\']current-title["\'][^>]*>(.*?)</strong>', cleaned, re.IGNORECASE | re.DOTALL)
    if m_h2:
        title = _strip_tags(m_h2.group(1))
    if not title:
        m_title = re.search(r"<title[^>]*>(.*?)</title>", cleaned, re.IGNORECASE | re.DOTALL)
        if m_title:
            title = _strip_tags(m_title.group(1)).replace("| JavDB", "").strip()
    if not code:
        parsed_fh = fanhao.parse_fanhao_info(title)
        if isinstance(parsed_fh, tuple) and parsed_fh and parsed_fh[0]:
            code = str(parsed_fh[0]).upper()

    # 封面图
    cover_url = ""
    m_cov = re.search(r'<img[^>]*class=["\'][^"\']*video-cover[^"\']*["\'][^>]*src=["\'](https?://[^"\']+)["\']', cleaned, re.IGNORECASE)
    if not m_cov:
        m_cov = re.search(r'<img[^>]*src=["\'](https?://[^"\']+)["\'][^>]*class=["\'][^"\']*video-cover[^"\']*["\']', cleaned, re.IGNORECASE)
    if m_cov:
        cover_url = html_lib.unescape(m_cov.group(1))

    # 仅限定在「磁链」区（若能定位到 magnets-content）提取，否则退回全文提取
    scope = cleaned
    m_mag = re.search(r'id=["\']magnets-content["\'][^>]*>(.*)', cleaned, re.IGNORECASE | re.DOTALL)
    if m_mag:
        # 截断到短评或页脚区前，避免误捞评论里的无关链接
        sub = m_mag.group(1)
        m_end = re.search(r'id=["\'](?:reviews|footer)["\']|class=["\'][^"\']*review-list', sub, re.IGNORECASE)
        scope = sub[: m_end.start()] if m_end else sub

    raw_uris: list[str] = []
    for m in _ED2K_ATTR_RE.finditer(scope):
        raw_uris.append(m.group(1))
    for m in _ED2K_LINE_RE.finditer(scope):
        raw_uris.append(m.group(0))

    kw_low = str(keyword or "ltx").strip().lower()
    ed2k_items: list[dict] = []
    seen_hashes: set[str] = set()
    for uri in raw_uris:
        parsed = parse_ed2k(uri)
        if not parsed:
            continue
        if parsed["hash"] in seen_hashes:
            continue
        if kw_low and kw_low not in parsed["raw_filename"].lower() and kw_low not in parsed["filename"].lower():
            continue
        seen_hashes.add(parsed["hash"])
        ed2k_items.append(parsed)

    # 检测磁链区是否存在被登录墙锁住的 ED2K 条目（未登录或 Cookie 失效）
    ed2k_locked = bool(
        re.search(r'data-type=["\']ed2k["\']', scope, re.IGNORECASE)
        and (
            "ED2K 鏈接需登入" in scope
            or "ED2K 链接需登录" in scope
            or "magnet-locked-button" in scope
            or 'data-auth-open="signin"' in scope
            or "data-auth-open='signin'" in scope
        )
    )

    # 若详情页标题未拿到番号，从首个命中 ED2K 文件名提取
    if not code and ed2k_items:
        parsed_fh = fanhao.parse_fanhao_info(ed2k_items[0]["filename"])
        if isinstance(parsed_fh, tuple) and parsed_fh and parsed_fh[0]:
            code = str(parsed_fh[0]).upper()

    return (
        {
            "javdb_id": jid,
            "javdb_url": javdb_url,
            "fanhao": code,
            "title": title,
            "cover_url": cover_url,
            "ed2k_items": ed2k_items,
            "has_magnets_section": bool(m_mag),
            "ed2k_locked": ed2k_locked,
        },
        "",
    )


def _extract_start_page(url: str) -> int:
    qs = dict(parse_qsl(urlparse(url).query, keep_blank_values=True))
    raw = str(qs.get("page") or "").strip()
    if not raw:
        return 1
    try:
        return max(1, int(raw))
    except ValueError:
        return 1


def _with_page_param(url: str, page: int) -> str:
    parsed = urlparse(url)
    qs = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if page > 1:
        qs["page"] = str(page)
    else:
        qs.pop("page", None)
    return urlunparse(parsed._replace(query=urlencode(qs)))


def _rewrite_base(url: str, javdb_base: str) -> str:
    """若用户配置了镜像域名且入口链接仍指向 javdb.com，自动替换 host。"""
    base = str(javdb_base or "").strip().rstrip("/")
    if not base:
        return url
    bp = urlparse(base)
    up = urlparse(url)
    if bp.scheme and bp.netloc and up.netloc.lower().endswith("javdb.com") and up.netloc.lower() != bp.netloc.lower():
        return urlunparse(up._replace(scheme=bp.scheme, netloc=bp.netloc))
    return url


def _build_session(cfg: dict) -> requests.Session:
    sess = requests.Session()
    sess.headers.update(
        {
            "User-Agent": DEFAULT_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
        }
    )
    proxy_url = str(cfg.get("PROXY_URL") or "").strip()
    if proxy_url:
        sess.proxies = {"http": proxy_url, "https": proxy_url}

    raw_cookie = str(cfg.get("JAVDB_COOKIE") or "").strip()
    if raw_cookie:
        for pair in raw_cookie.split(";"):
            if "=" in pair:
                k, v = pair.split("=", 1)
                sess.cookies.set(k.strip(), v.strip())
    if "over18" not in sess.cookies:
        sess.cookies.set("over18", "1")
    return sess


def _fetch_html(sess: requests.Session, url: str, timeout: float = 25.0) -> tuple[str, str]:
    try:
        r = sess.get(url, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        return "", f"请求失败: {e}"
    block = detect_block_page(r.text, status_code=r.status_code)
    if block:
        return "", block
    if r.status_code != 200:
        return "", f"HTTP {r.status_code}"
    return r.text, ""


_GIB = 1024 ** 3


def _min_size_bytes(min_size_gb) -> int:
    try:
        val = float(min_size_gb or 0.0)
    except (TypeError, ValueError):
        return 0
    if val <= 0:
        return 0
    return int(round(val * _GIB))


def _is_too_small(size_bytes: int, min_size_gb) -> bool:
    limit = _min_size_bytes(min_size_gb)
    if limit <= 0:
        return False
    return int(size_bytes or 0) < limit


def _fmt_size_brief(size_bytes: int) -> str:
    n = int(size_bytes or 0)
    if n >= _GIB:
        return f"{n / _GIB:.2f} GB"
    if n >= 1024 ** 2:
        return f"{n / (1024 ** 2):.1f} MB"
    return f"{n} B"


def _is_excluded(filename: str, exclude_keywords: list[str]) -> bool:
    if not exclude_keywords:
        return False
    low = str(filename or "").lower()
    return any(kw and kw.lower() in low for kw in exclude_keywords)


def crawl_single_url(
    cfg: dict | None,
    url: str,
    *,
    session=None,
    skip_acquired_fanhao: bool = False,
) -> dict:
    """抓取单条 JavDB 详情页并入队。"""
    cfg = cfg or ltx_submit_store.current_submit_config()
    raw_url = _rewrite_base(str(url or "").strip(), cfg.get("JAVDB_BASE") or "")
    if not _extract_javdb_id(raw_url):
        return {"ok": False, "error": "请输入有效的 JavDB 详情页链接（形如 https://javdb.com/v/xxxxx）", "added": 0, "items": []}

    sess = session or _build_session(cfg)
    html_text, err = _fetch_html(sess, raw_url)
    if err:
        return {"ok": False, "error": err, "added": 0, "items": []}

    detail, derr = parse_detail_page(html_text, raw_url)
    if derr:
        return {"ok": False, "error": derr, "added": 0, "items": []}

    detail_fh = ltx_submit_store.norm_fanhao(detail.get("fanhao") or "")
    if skip_acquired_fanhao and detail_fh and ltx_submit_store.is_fanhao_acquired(detail_fh):
        if detail.get("javdb_id"):
            ltx_submit_store.mark_javdb_seen(detail["javdb_id"])
        return {
            "ok": True,
            "added": 0,
            "skipped_existing": 0,
            "skipped_excluded": 0,
            "skipped_small": 0,
            "skipped_fanhao": 1,
            "fanhao": detail_fh,
            "message": f"番号 {detail_fh} 已获取过资源，自动跳过",
            "items": [],
        }

    excludes = cfg.get("EXCLUDE_KEYWORDS") or []
    min_size_gb = float(cfg.get("MIN_SIZE_GB") or 0.0)
    added_ids: list[str] = []
    skipped_existing = 0
    skipped_excluded = 0
    skipped_small = 0
    for ed in detail.get("ed2k_items") or []:
        raw_name = ed.get("raw_filename") or ed["filename"]
        if _is_excluded(raw_name, excludes) or _is_excluded(ed["filename"], excludes):
            skipped_excluded += 1
            continue
        if _is_too_small(ed.get("size", 0), min_size_gb):
            skipped_small += 1
            logger.info(
                f"📮 [投稿] 跳过过小链接 {detail.get('fanhao') or ed['hash'][:8]}（{ed['filename']}，{_fmt_size_brief(ed.get('size', 0))} < {min_size_gb:g} GB）。"
            )
            continue
        existing = ltx_submit_store.get_item(ed["hash"])
        if existing:
            skipped_existing += 1
            continue
        item, created = ltx_submit_store.upsert_item(
            ed["hash"],
            ed2k=ed["ed2k"],
            filename=ed["filename"],
            raw_filename=raw_name,
            size=ed["size"],
            fanhao=detail.get("fanhao") or "",
            title=detail.get("title") or "",
            javdb_id=detail.get("javdb_id") or "",
            javdb_url=raw_url,
            cover_url=detail.get("cover_url") or "",
            status="collected",
        )
        if created:
            added_ids.append(item["id"])

    # 未登录或 Cookie 失效时 ED2K 会被锁住：不标记 seen，方便补 Cookie 后重抓
    if not detail.get("ed2k_items") and detail.get("ed2k_locked"):
        return {
            "ok": False,
            "error": "JavDB ED2K 链接需登录后查看（Cookie 未填写或已失效，请在投稿配置中更新 JavDB Cookie）",
            "added": 0,
            "items": [],
        }

    if detail.get("javdb_id"):
        ltx_submit_store.mark_javdb_seen(detail["javdb_id"])

    if not detail.get("ed2k_items"):
        hint = "详情页磁链区未发现文件名含 LTX 的 ED2K 链接"
        if not cfg.get("JAVDB_COOKIE"):
            hint += "（若未登录可能看不到 ED2K，可在配置中填入 JavDB Cookie）"
        return {
            "ok": True,
            "added": 0,
            "skipped_existing": skipped_existing,
            "skipped_excluded": skipped_excluded,
            "skipped_small": skipped_small,
            "fanhao": detail.get("fanhao") or "",
            "message": hint,
            "items": [],
        }
    msg = f"导入完成：新增 {len(added_ids)} 条，已存在 {skipped_existing} 条"
    if skipped_small > 0:
        msg += f"，过小跳过 {skipped_small} 条"
    return {
        "ok": True,
        "added": len(added_ids),
        "skipped_existing": skipped_existing,
        "skipped_excluded": skipped_excluded,
        "skipped_small": skipped_small,
        "fanhao": detail.get("fanhao") or "",
        "message": msg,
        "items": added_ids,
    }


MAX_SAFE_PAGES_PER_ENTRY = 200


class JavDBCrawlSession:
    """有状态单步 JavDB 巡检游标：每次 ``fetch_one()`` 最多获取并入队 1 条 ED2K。"""

    def __init__(
        self,
        cfg: dict | None = None,
        *,
        force: bool = False,
        max_links: int | None = None,
        session=None,
    ) -> None:
        base_cfg = dict(cfg or ltx_submit_store.current_submit_config())
        self.cfg = base_cfg
        self.force = bool(force)
        raw_links = max_links if max_links is not None else base_cfg.get("JAVDB_MAX_LINKS")
        links = 20 if raw_links is None else int(raw_links)
        self.max_links = max(0, min(500, links))
        self.entries = list(base_cfg.get("JAVDB_ENTRY_URLS") or [])
        self.javdb_base = base_cfg.get("JAVDB_BASE") or "https://javdb.com"
        self.excludes = list(base_cfg.get("EXCLUDE_KEYWORDS") or [])
        self.min_size_gb = float(base_cfg.get("MIN_SIZE_GB") or 0.0)
        self._external_session = session is not None
        self.session = session or _build_session(base_cfg)

        self._entry_idx = 0
        self._page_offset = 0
        self._prev_page_jids: tuple[str, ...] | None = None
        self._current_rows: list[dict] = []
        self._row_idx = 0
        self._visited_on_page = 0
        self._page_loaded = False
        self._started_logged = False
        self._finished_logged = False

        # 同详情页剩余 ED2K 缓冲：{javdb_id, javdb_url, fanhao, title, cover_url, ed2ks, last_item_id}
        self._pending_detail: dict | None = None

        self.added = 0
        self.scanned_pages = 0
        self.visited_details = 0
        self.skipped_seen = 0
        self.skipped_fanhao = 0
        self.skipped_small = 0
        self.errors: list[str] = []
        self.aborted_error = ""
        self.done = False
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True
        self.done = True

    def summary(self) -> dict:
        ok = (not self.aborted_error) and (len(self.errors) == 0 or self.added > 0)
        error = self.aborted_error or (self.errors[0] if self.errors and self.added == 0 else "")
        return {
            "ok": ok,
            "added": self.added,
            "scanned_pages": self.scanned_pages,
            "visited_details": self.visited_details,
            "skipped_seen": self.skipped_seen,
            "skipped_fanhao": self.skipped_fanhao,
            "skipped_small": self.skipped_small,
            "errors": self.errors[:10],
            "error": error,
            "done": self.done,
        }

    def _log_finish(self) -> None:
        if self._finished_logged:
            return
        self._finished_logged = True
        small_suffix = f"，跳过过小 {self.skipped_small} 条" if self.skipped_small else ""
        if self.aborted_error:
            logger.info(
                f"📮 [投稿] JavDB 巡检中止：扫描列表 {self.scanned_pages} 页，访问详情 {self.visited_details} 部，"
                f"新增 ED2K {self.added} 条，跳过已看 {self.skipped_seen} 部，跳过已获取番号 {self.skipped_fanhao} 部{small_suffix}，"
                f"错误 {len(self.errors)} 个（原因：{self.aborted_error}）。"
            )
            return
        err_suffix = f"（首个错误：{self.errors[0]}）" if self.errors else ""
        logger.info(
            f"📮 [投稿] JavDB 巡检结束：扫描列表 {self.scanned_pages} 页，访问详情 {self.visited_details} 部，"
            f"新增 ED2K {self.added} 条，跳过已看 {self.skipped_seen} 部，跳过已获取番号 {self.skipped_fanhao} 部{small_suffix}，"
            f"错误 {len(self.errors)} 个{err_suffix}。"
        )

    def _step_result(self, *, step_added: int = 0, item_id: str = "", item_fanhao: str = "") -> dict:
        return {
            **self.summary(),
            "step_added": step_added,
            "item_id": item_id,
            "fanhao": item_fanhao,
        }

    def _advance_to_next_entry(self) -> None:
        self._entry_idx += 1
        self._page_offset = 0
        self._prev_page_jids = None
        self._current_rows = []
        self._row_idx = 0
        self._visited_on_page = 0
        self._page_loaded = False

    def _consume_pending_detail(self) -> dict | None:
        pending = self._pending_detail
        if not pending:
            return None
        last_item_id = str(pending.get("last_item_id") or "")
        if last_item_id:
            last_item = ltx_submit_store.get_item(last_item_id)
            if last_item and last_item.get("status") == "skipped_dup":
                rem = len(pending.get("ed2ks") or [])
                fh = pending.get("fanhao") or last_item_id[:8]
                logger.info(f"📮 [投稿] {fh} 机器人回复已收录，跳过同影片其余 {rem} 条 LTX 链接。")
                if pending.get("javdb_id"):
                    ltx_submit_store.mark_javdb_seen(pending["javdb_id"])
                self._pending_detail = None
                return None

        ed2ks: list[dict] = pending.get("ed2ks") or []
        while ed2ks and not self._cancelled:
            ed = ed2ks.pop(0)
            raw_name = ed.get("raw_filename") or ed["filename"]
            if _is_excluded(raw_name, self.excludes) or _is_excluded(ed["filename"], self.excludes):
                continue
            if _is_too_small(ed.get("size", 0), self.min_size_gb):
                self.skipped_small += 1
                logger.info(
                    f"📮 [投稿] 跳过过小链接 {pending.get('fanhao') or ed['hash'][:8]}（{ed['filename']}，{_fmt_size_brief(ed.get('size', 0))} < {self.min_size_gb:g} GB）。"
                )
                continue
            if ltx_submit_store.get_item(ed["hash"]):
                continue
            if self._cancelled:
                break
            item, created = ltx_submit_store.upsert_item(
                ed["hash"],
                ed2k=ed["ed2k"],
                filename=ed["filename"],
                raw_filename=raw_name,
                size=ed["size"],
                fanhao=pending.get("fanhao") or "",
                title=pending.get("title") or "",
                javdb_id=pending.get("javdb_id") or "",
                javdb_url=pending.get("javdb_url") or "",
                cover_url=pending.get("cover_url") or "",
                status="collected",
            )
            if created:
                self.added += 1
                pending["last_item_id"] = item["id"]
                reached = self.max_links > 0 and self.added >= self.max_links
                if reached or not ed2ks:
                    if pending.get("javdb_id"):
                        ltx_submit_store.mark_javdb_seen(pending["javdb_id"])
                    self._pending_detail = None
                if reached:
                    self.done = True
                    self._log_finish()
                fh = item.get("fanhao") or item["id"][:8]
                logger.info(f"📮 [投稿] 已从同详情页缓冲获取 1 条待投链接 {fh}（{ed['filename']}），暂停获取后续链接。")
                return self._step_result(step_added=1, item_id=item["id"], item_fanhao=item.get("fanhao") or "")

        if pending.get("javdb_id") and not self._cancelled:
            ltx_submit_store.mark_javdb_seen(pending["javdb_id"])
        self._pending_detail = None
        return None

    def fetch_one(self, cfg: dict | None = None) -> dict:
        if self.done or self._cancelled:
            self.done = True
            return self._step_result()

        if self.max_links > 0 and self.added >= self.max_links:
            self.done = True
            self._log_finish()
            return self._step_result()

        if isinstance(cfg, dict):
            self.excludes = list(cfg.get("EXCLUDE_KEYWORDS") or [])
            self.min_size_gb = float(cfg.get("MIN_SIZE_GB") or 0.0)

        if not self._started_logged:
            self._started_logged = True
            lim_txt = "不限" if self.max_links <= 0 else f"{self.max_links} 条"
            logger.info(f"📮 [投稿] 开始 JavDB 巡检：入口 {len(self.entries)} 个，从第 1 页开始，最大获取链接数 {lim_txt}。")

        # 1) 优先消费同一详情页尚未尝试的剩余 LTX ED2K
        pending_res = self._consume_pending_detail()
        if pending_res is not None:
            return pending_res

        # 2) 按入口 -> 页码 -> 列表行单步推进（始终从第 1 页开始）
        while not self._cancelled and self._entry_idx < len(self.entries):
            if self._page_offset >= MAX_SAFE_PAGES_PER_ENTRY:
                self._advance_to_next_entry()
                continue

            entry_url = self.entries[self._entry_idx]
            base_entry = _rewrite_base(entry_url, self.javdb_base)

            if not self._page_loaded:
                p = 1 + self._page_offset
                page_url = _with_page_param(base_entry, p)
                html_text, err = _fetch_html(self.session, page_url)
                if err:
                    msg = f"列表页 {page_url} 失败: {err}"
                    self.errors.append(msg)
                    logger.warning(f"📮 [投稿] {msg}")
                    self._advance_to_next_entry()
                    continue
                rows, perr = parse_search_page(html_text, base_url=self.javdb_base)
                if perr:
                    msg = f"解析列表页 {page_url} 失败: {perr}"
                    self.errors.append(msg)
                    logger.warning(f"📮 [投稿] {msg}")
                    self._advance_to_next_entry()
                    continue
                if not rows:
                    self._advance_to_next_entry()
                    continue
                page_jids = tuple(r["javdb_id"] for r in rows)
                if self._prev_page_jids is not None and page_jids == self._prev_page_jids:
                    self._advance_to_next_entry()
                    continue
                self._prev_page_jids = page_jids
                self.scanned_pages += 1
                self._current_rows = rows
                self._row_idx = 0
                self._visited_on_page = 0
                self._page_loaded = True
                logger.info(f"📮 [投稿] JavDB 列表页 {page_url} 解析到 {len(rows)} 部影片。")

            while not self._cancelled and self._row_idx < len(self._current_rows):
                row = self._current_rows[self._row_idx]
                self._row_idx += 1
                jid = row["javdb_id"]
                if not self.force and ltx_submit_store.is_javdb_seen(jid):
                    self.skipped_seen += 1
                    continue
                row_fh = ltx_submit_store.norm_fanhao(row.get("fanhao") or "")
                if not self.force and row_fh and ltx_submit_store.is_fanhao_acquired(row_fh):
                    self.skipped_fanhao += 1
                    continue

                self.visited_details += 1
                self._visited_on_page += 1
                if not self._external_session:
                    time.sleep(random.uniform(1.2, 2.8))
                if self._cancelled:
                    break

                raw_url = _rewrite_base(str(row["javdb_url"] or "").strip(), self.javdb_base)
                html_text, err = _fetch_html(self.session, raw_url)
                if not err:
                    detail, derr = parse_detail_page(html_text, raw_url)
                    if derr:
                        err = derr
                else:
                    detail = {}

                if err:
                    msg = f"详情页 {jid} 失败: {err}"
                    self.errors.append(msg)
                    logger.warning(f"📮 [投稿] {msg}")
                    if "Cloudflare" in str(err) or "登录" in str(err):
                        self.aborted_error = str(err)
                        self.done = True
                        self._log_finish()
                        return self._step_result()
                    continue

                detail_fh = ltx_submit_store.norm_fanhao(detail.get("fanhao") or "")
                if not self.force and detail_fh and ltx_submit_store.is_fanhao_acquired(detail_fh):
                    if detail.get("javdb_id"):
                        ltx_submit_store.mark_javdb_seen(detail["javdb_id"])
                    self.skipped_fanhao += 1
                    continue

                ed2k_items = detail.get("ed2k_items") or []
                if not ed2k_items and detail.get("ed2k_locked"):
                    lock_err = "JavDB ED2K 链接需登录后查看（Cookie 未填写或已失效，请在投稿配置中更新 JavDB Cookie）"
                    msg = f"详情页 {jid} 失败: {lock_err}"
                    self.errors.append(msg)
                    logger.warning(f"📮 [投稿] {msg}")
                    self.aborted_error = lock_err
                    self.done = True
                    self._log_finish()
                    return self._step_result()

                valid_ed2ks: list[dict] = []
                for ed in ed2k_items:
                    raw_name = ed.get("raw_filename") or ed["filename"]
                    if _is_excluded(raw_name, self.excludes) or _is_excluded(ed["filename"], self.excludes):
                        continue
                    if _is_too_small(ed.get("size", 0), self.min_size_gb):
                        self.skipped_small += 1
                        logger.info(
                            f"📮 [投稿] 跳过过小链接 {detail.get('fanhao') or ed['hash'][:8]}（{ed['filename']}，{_fmt_size_brief(ed.get('size', 0))} < {self.min_size_gb:g} GB）。"
                        )
                        continue
                    if ltx_submit_store.get_item(ed["hash"]):
                        continue
                    valid_ed2ks.append(ed)

                if not valid_ed2ks:
                    if detail.get("javdb_id"):
                        ltx_submit_store.mark_javdb_seen(detail["javdb_id"])
                    continue

                if self._cancelled:
                    break

                # 仅先入队第 1 条，其余暂存内存缓冲；待本条处理完再决定是否尝试剩余链接
                for idx, first in enumerate(valid_ed2ks):
                    raw_name = first.get("raw_filename") or first["filename"]
                    item, created = ltx_submit_store.upsert_item(
                        first["hash"],
                        ed2k=first["ed2k"],
                        filename=first["filename"],
                        raw_filename=raw_name,
                        size=first["size"],
                        fanhao=detail.get("fanhao") or "",
                        title=detail.get("title") or "",
                        javdb_id=detail.get("javdb_id") or "",
                        javdb_url=raw_url,
                        cover_url=detail.get("cover_url") or "",
                        status="collected",
                    )
                    if not created:
                        continue
                    self.added += 1
                    reached = self.max_links > 0 and self.added >= self.max_links
                    rest = valid_ed2ks[idx + 1 :]
                    if rest and not reached:
                        self._pending_detail = {
                            "javdb_id": detail.get("javdb_id") or "",
                            "javdb_url": raw_url,
                            "fanhao": detail.get("fanhao") or "",
                            "title": detail.get("title") or "",
                            "cover_url": detail.get("cover_url") or "",
                            "ed2ks": rest,
                            "last_item_id": item["id"],
                        }
                    elif detail.get("javdb_id"):
                        ltx_submit_store.mark_javdb_seen(detail["javdb_id"])
                    if reached:
                        self._pending_detail = None
                        self.done = True
                        self._log_finish()
                    fh = item.get("fanhao") or item["id"][:8]
                    logger.info(
                        f"📮 [投稿] 已获取 1 条待投链接 {fh}（{first['filename']}），暂停获取后续链接，等待本条处理完成。"
                    )
                    return self._step_result(step_added=1, item_id=item["id"], item_fanhao=item.get("fanhao") or "")

                if detail.get("javdb_id"):
                    ltx_submit_store.mark_javdb_seen(detail["javdb_id"])

            if self._cancelled:
                break

            if self._page_offset + 1 < MAX_SAFE_PAGES_PER_ENTRY and not self._external_session:
                if self._visited_on_page == 0:
                    time.sleep(random.uniform(1.0, 2.0))
                else:
                    time.sleep(random.uniform(1.5, 3.0))
            self._page_offset += 1
            self._page_loaded = False
            self._current_rows = []
            self._row_idx = 0
            self._visited_on_page = 0

        self.done = True
        if not self._cancelled:
            self._log_finish()
        return self._step_result()


def crawl_entries(
    cfg: dict | None = None,
    *,
    force: bool = False,
    max_links: int | None = None,
    session=None,
    max_items: int | None = None,
) -> dict:
    """按配置的 JavDB 入口页增量巡检采集 LTX ED2K 资源（内部复用 ``JavDBCrawlSession``）。"""
    effective_links = max_links if max_links is not None else max_items
    cursor = JavDBCrawlSession(cfg, force=force, max_links=effective_links, session=session)
    while not cursor.done:
        cursor.fetch_one(cfg)
    return cursor.summary()
