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
            "skipped_fanhao": 1,
            "fanhao": detail_fh,
            "message": f"番号 {detail_fh} 已获取过资源，自动跳过",
            "items": [],
        }

    excludes = cfg.get("EXCLUDE_KEYWORDS") or []
    added_ids: list[str] = []
    skipped_existing = 0
    skipped_excluded = 0
    for ed in detail.get("ed2k_items") or []:
        raw_name = ed.get("raw_filename") or ed["filename"]
        if _is_excluded(raw_name, excludes) or _is_excluded(ed["filename"], excludes):
            skipped_excluded += 1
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
            "fanhao": detail.get("fanhao") or "",
            "message": hint,
            "items": [],
        }
    return {
        "ok": True,
        "added": len(added_ids),
        "skipped_existing": skipped_existing,
        "skipped_excluded": skipped_excluded,
        "fanhao": detail.get("fanhao") or "",
        "message": f"导入完成：新增 {len(added_ids)} 条，已存在 {skipped_existing} 条",
        "items": added_ids,
    }


def crawl_entries(cfg: dict | None = None, *, force: bool = False, max_pages: int | None = None, session=None) -> dict:
    """按配置的 JavDB 入口页增量巡检采集 LTX ED2K 资源。"""
    cfg = cfg or ltx_submit_store.current_submit_config()
    entries = cfg.get("JAVDB_ENTRY_URLS") or []
    pages = int(max_pages or cfg.get("JAVDB_MAX_PAGES") or 3)
    pages = max(1, min(20, pages))
    javdb_base = cfg.get("JAVDB_BASE") or "https://javdb.com"
    excludes = cfg.get("EXCLUDE_KEYWORDS") or []

    sess = session or _build_session(cfg)
    added = 0
    scanned_pages = 0
    visited_details = 0
    skipped_seen = 0
    skipped_fanhao = 0
    errors: list[str] = []

    logger.info(f"📮 [投稿] 开始 JavDB 巡检：入口 {len(entries)} 个，最多翻页 {pages} 页。")

    for entry_url in entries:
        base_entry = _rewrite_base(entry_url, javdb_base)
        start_page = _extract_start_page(base_entry)
        prev_page_jids: tuple[str, ...] | None = None
        for offset in range(pages):
            p = start_page + offset
            page_url = _with_page_param(base_entry, p)
            html_text, err = _fetch_html(sess, page_url)
            if err:
                msg = f"列表页 {page_url} 失败: {err}"
                errors.append(msg)
                logger.warning(f"📮 [投稿] {msg}")
                break
            rows, perr = parse_search_page(html_text, base_url=javdb_base)
            if perr:
                msg = f"解析列表页 {page_url} 失败: {perr}"
                errors.append(msg)
                logger.warning(f"📮 [投稿] {msg}")
                break
            if not rows:
                break

            page_jids = tuple(r["javdb_id"] for r in rows)
            if prev_page_jids is not None and page_jids == prev_page_jids:
                break
            prev_page_jids = page_jids
            scanned_pages += 1

            visited_on_page = 0
            for row in rows:
                jid = row["javdb_id"]
                if not force and ltx_submit_store.is_javdb_seen(jid):
                    skipped_seen += 1
                    continue
                row_fh = ltx_submit_store.norm_fanhao(row.get("fanhao") or "")
                if not force and row_fh and ltx_submit_store.is_fanhao_acquired(row_fh):
                    skipped_fanhao += 1
                    continue
                visited_details += 1
                visited_on_page += 1
                if session is None:
                    time.sleep(random.uniform(1.2, 2.8))
                d_res = crawl_single_url(
                    cfg,
                    row["javdb_url"],
                    session=sess,
                    skip_acquired_fanhao=not force,
                )
                if not d_res.get("ok"):
                    msg = f"详情页 {jid} 失败: {d_res.get('error')}"
                    errors.append(msg)
                    logger.warning(f"📮 [投稿] {msg}")
                    # 遇到 Cloudflare/登录墙立即终止，避免持续撞墙
                    if "Cloudflare" in str(d_res.get("error")) or "登录" in str(d_res.get("error")):
                        logger.info(
                            f"📮 [投稿] JavDB 巡检中止：扫描列表 {scanned_pages} 页，访问详情 {visited_details} 部，"
                            f"新增 ED2K {added} 条，跳过已看 {skipped_seen} 部，跳过已获取番号 {skipped_fanhao} 部，"
                            f"错误 {len(errors)} 个（原因：{d_res.get('error')}）。"
                        )
                        return {
                            "ok": False,
                            "added": added,
                            "scanned_pages": scanned_pages,
                            "visited_details": visited_details,
                            "skipped_seen": skipped_seen,
                            "skipped_fanhao": skipped_fanhao,
                            "errors": errors,
                            "error": d_res.get("error"),
                        }
                    continue
                skipped_fanhao += int(d_res.get("skipped_fanhao") or 0)
                added += int(d_res.get("added") or 0)
            if offset + 1 < pages and session is None:
                if visited_on_page == 0:
                    time.sleep(random.uniform(1.0, 2.0))
                else:
                    time.sleep(random.uniform(1.5, 3.0))

    err_suffix = f"（首个错误：{errors[0]}）" if errors else ""
    logger.info(
        f"📮 [投稿] JavDB 巡检结束：扫描列表 {scanned_pages} 页，访问详情 {visited_details} 部，"
        f"新增 ED2K {added} 条，跳过已看 {skipped_seen} 部，跳过已获取番号 {skipped_fanhao} 部，"
        f"错误 {len(errors)} 个{err_suffix}。"
    )
    return {
        "ok": len(errors) == 0 or added > 0,
        "added": added,
        "scanned_pages": scanned_pages,
        "visited_details": visited_details,
        "skipped_seen": skipped_seen,
        "skipped_fanhao": skipped_fanhao,
        "errors": errors[:10],
        "error": errors[0] if errors and added == 0 else "",
    }
