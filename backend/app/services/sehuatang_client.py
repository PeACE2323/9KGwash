"""色花堂（98堂 / sehuatang.net）搜索与帖子大小匹配客户端。

用于检出 98Tang.com 水印的资源：按番号在 Discuz! 论坛中搜索，
筛选标题文件大小与 ED2K 一致的最新帖子，供 Telegram Bot 走「色花堂」投稿流程。
"""

from __future__ import annotations

import html as html_lib
import re
import time
from datetime import datetime
from urllib.parse import urljoin

import requests

from ..logging_setup import categorized

logger = categorized("submit")

DEFAULT_SEHUATANG_BASE = "https://www.sehuatang.net"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_GIB = 1024 ** 3
_MIB = 1024 ** 2

_SAFE_ID_RE = re.compile(r"safeid\s*=\s*['\"]([A-Za-z0-9_-]+)['\"]", re.IGNORECASE)
_SAFE_COOKIE_RE = re.compile(r"document\.cookie\s*=\s*['\"]_safe=([A-Za-z0-9_-]+)", re.IGNORECASE)

_FORMHASH_INPUT_RE_1 = re.compile(
    r'<input[^>]*name=["\']formhash["\'][^>]*value=["\']([A-Za-z0-9]+)["\']',
    re.IGNORECASE,
)
_FORMHASH_INPUT_RE_2 = re.compile(
    r'<input[^>]*value=["\']([A-Za-z0-9]+)["\'][^>]*name=["\']formhash["\']',
    re.IGNORECASE,
)
_FORMHASH_PARAM_RE = re.compile(r"formhash=([A-Za-z0-9]{6,16})", re.IGNORECASE)

_SIZE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(GB|GiB|G|MB|MiB|M)(?![A-Za-z0-9])",
    re.IGNORECASE,
)

_PBW_BLOCK_RE = re.compile(
    r'<li[^>]*class=["\'][^"\']*\bpbw\b[^"\']*["\'][^>]*>(.*?)</li>',
    re.IGNORECASE | re.DOTALL,
)
_ANCHOR_RE = re.compile(r'<a[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
_TID_ATTR_RE = re.compile(r'\bid=["\'](\d+)["\']', re.IGNORECASE)
_TID_HREF_RE = re.compile(r"(?:[?&]tid=|thread-)(\d+)", re.IGNORECASE)
_DATE_TIME_RE = re.compile(r"(\d{4}-\d{1,2}-\d{1,2}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)")
_TAG_RE = re.compile(r"<[^>]+>")
_COOLDOWN_RE_1 = re.compile(r"抱歉，您在\s*(\d+)\s*秒内只能进行一次搜索")
_COOLDOWN_RE_2 = re.compile(r"两次搜索间隔不能少于\s*(\d+)\s*秒")


def _strip_tags(fragment: str) -> str:
    return re.sub(r"\s+", " ", html_lib.unescape(_TAG_RE.sub(" ", fragment or ""))).strip()


def _base_url(cfg: dict | None) -> str:
    raw = str((cfg or {}).get("SEHUATANG_BASE") or DEFAULT_SEHUATANG_BASE).strip().rstrip("/")
    return raw or DEFAULT_SEHUATANG_BASE


def _build_session(cfg: dict | None) -> requests.Session:
    cfg = cfg or {}
    sess = requests.Session()
    sess.headers.update(
        {
            "User-Agent": DEFAULT_UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
    )
    proxy_url = str(cfg.get("PROXY_URL") or "").strip()
    if proxy_url:
        sess.proxies = {"http": proxy_url, "https": proxy_url}

    raw_cookie = str(cfg.get("SEHUATANG_COOKIE") or "").strip()
    if raw_cookie:
        for pair in raw_cookie.split(";"):
            if "=" in pair:
                k, v = pair.split("=", 1)
                k = k.strip()
                if k:
                    sess.cookies.set(k, v.strip())
    return sess


def _extract_safeid(html_text: str) -> str:
    body = str(html_text or "")
    m = _SAFE_ID_RE.search(body)
    if m:
        return m.group(1).strip()
    m2 = _SAFE_COOKIE_RE.search(body)
    if m2:
        return m2.group(1).strip()
    return ""


def _detect_block(html_text: str, status_code: int = 200) -> tuple[str, int]:
    """检测 Cloudflare、搜索冷却、未登录/无权限等拦截状态。

    返回 ``(error_msg, cooldown_sec)``。
    """
    body = str(html_text or "")
    low = body.lower()

    if status_code in (403, 503) and (
        "cf-challenge" in low
        or "just a moment" in low
        or "cloudflare" in low
        or "challenge-platform" in low
        or "attention required" in low
    ):
        return f"色花堂触发 Cloudflare 防护（HTTP {status_code}），请检查代理或补充色花堂 Cookie", 0

    has_normal_forum = any(
        marker in low for marker in ("pbw", "formhash", "viewthread", "search.php", "forum.php")
    )
    if (
        ("just a moment..." in low and ("cf-browser-verification" in low or "_cf_chl_opt" in low or "challenge-platform" in low))
        or "challenge-running" in low
        or 'id="challenge-form"' in low
        or "_cf_chl_opt" in low
        or ("/cdn-cgi/challenge-platform" in low and not has_normal_forum)
    ):
        return "色花堂触发 Cloudflare 质询，请检查代理节点或补充色花堂 Cookie", 0

    m_cd = _COOLDOWN_RE_1.search(body) or _COOLDOWN_RE_2.search(body)
    if m_cd:
        sec = int(m_cd.group(1))
        return f"色花堂搜索频率受限，请 {sec} 秒后重试", sec

    if "抱歉，本站点暂时关闭" in body:
        return "色花堂站点暂时关闭", 0
    if "您所在的用户组无法进行搜索" in body:
        return "色花堂提示当前用户组无法进行搜索，请填写已登录的 SEHUATANG_COOKIE", 0
    if "您无权进行当前操作" in body or "请先登录" in body or "需要登录" in body:
        if "pbw" not in low and "没有找到匹配结果" not in body:
            return "色花堂需要登录或无权限搜索，请在投稿配置中填写 SEHUATANG_COOKIE", 0

    return "", 0


def _decode_response_text(resp) -> str:
    raw_text = getattr(resp, "text", None)
    encoding = str(getattr(resp, "encoding", "") or "").lower()
    content = getattr(resp, "content", None)
    if content is not None and isinstance(content, (bytes, bytearray)):
        if encoding in ("", "iso-8859-1", "latin-1"):
            try:
                return content.decode("utf-8")
            except UnicodeDecodeError:
                return content.decode("utf-8", errors="replace")
    return str(raw_text or "")


def _fetch_with_safe_gate(
    sess,
    method: str,
    url: str,
    *,
    data: dict | None = None,
    headers: dict | None = None,
    timeout: float = 25.0,
) -> tuple[str, int, str]:
    """发起请求并在遇到 18+ safeid 年龄门时自动写入 ``_safe`` Cookie 重试（最多 2 次）。"""
    for attempt in range(3):
        try:
            if method.upper() == "POST":
                resp = sess.post(url, data=data, headers=headers, timeout=timeout)
            else:
                resp = sess.get(url, headers=headers, timeout=timeout)
        except Exception as e:  # noqa: BLE001
            return "", 0, f"请求色花堂失败: {e}"

        status = int(getattr(resp, "status_code", 200) or 200)
        text = _decode_response_text(resp)
        low = text.lower()
        has_content = any(m in low for m in ("formhash", "pbw", "viewthread"))
        safeid = _extract_safeid(text) if not has_content else ""
        if safeid and attempt < 2:
            if hasattr(sess, "cookies") and hasattr(sess.cookies, "set"):
                try:
                    sess.cookies.set("_safe", safeid)
                except Exception:  # noqa: BLE001
                    pass
            logger.info("📮 [投稿] 检测到色花堂年龄校验门，自动携带 _safe Cookie 重试。")
            continue
        return text, status, ""
    return "", 0, "色花堂年龄校验重试次数耗尽"


def extract_formhash(html_text: str) -> str:
    body = str(html_text or "")
    for pat in (_FORMHASH_INPUT_RE_1, _FORMHASH_INPUT_RE_2, _FORMHASH_PARAM_RE):
        m = pat.search(body)
        if m:
            return m.group(1).strip()
    return ""


def parse_size_tokens_from_title(title: str) -> list[dict]:
    """从色花堂帖子标题中提取所有文件大小 token（如 ``5.97G`` / ``850MB``）。"""
    tokens: list[dict] = []
    for m in _SIZE_TOKEN_RE.finditer(str(title or "")):
        num_str = m.group(1)
        unit_raw = m.group(2).upper()
        try:
            val = float(num_str)
        except ValueError:
            continue
        decimals = len(num_str.split(".", 1)[1]) if "." in num_str else 0
        if unit_raw.startswith("G"):
            unit = "G"
            size_bytes = int(round(val * _GIB))
        else:
            unit = "M"
            size_bytes = int(round(val * _MIB))
        tokens.append(
            {
                "raw": m.group(0).strip(),
                "value": val,
                "unit": unit,
                "decimals": decimals,
                "bytes": size_bytes,
            }
        )
    return tokens


def match_title_size(title: str, expected_size_bytes: int) -> tuple[int, str]:
    """判断帖子标题中的文件大小是否与 ``expected_size_bytes`` 一致。

    返回 ``(tier, matched_raw)``：
    - ``tier = 2``：按 token 单位与小数位四舍五入或截断精确一致；
    - ``tier = 1``：极小舍入/封面误差兜底；
    - ``tier = 0``：不匹配。
    """
    exp = int(expected_size_bytes or 0)
    if exp <= 0:
        return 0, ""

    best_tier = 0
    best_raw = ""
    for tok in parse_size_tokens_from_title(title):
        val = float(tok["value"])
        d = int(tok["decimals"])
        unit = tok["unit"]
        scale = 10 ** d

        if unit == "G":
            actual = exp / _GIB
            tol = max(16 * _MIB, int(exp * 0.005))
        else:
            actual = exp / _MIB
            tol = 2 * _MIB

        rounded = round(actual, d)
        truncated = int(actual * scale) / scale
        tier = 0
        if abs(rounded - val) < 1e-9 or abs(truncated - val) < 1e-9:
            tier = 2
        elif abs(int(tok["bytes"]) - exp) <= tol:
            tier = 1

        if tier > best_tier:
            best_tier = tier
            best_raw = tok["raw"]
            if best_tier == 2:
                break

    return best_tier, best_raw


def _parse_post_time(block_html: str) -> tuple[str, float]:
    m = _DATE_TIME_RE.search(block_html or "")
    if not m:
        return "", 0.0
    raw = re.sub(r"\s+", " ", m.group(1)).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(raw, fmt)
            return raw, float(dt.timestamp())
        except ValueError:
            continue
    return raw, 0.0


def _extract_tid(block_html: str, href: str) -> int:
    m = _TID_ATTR_RE.search(block_html or "")
    if m:
        return int(m.group(1))
    m2 = _TID_HREF_RE.search(href or "")
    if m2:
        return int(m2.group(1))
    return 0


def parse_search_results(html_text: str, base_url: str = DEFAULT_SEHUATANG_BASE) -> list[dict]:
    """解析 Discuz! 搜索结果页，返回帖子列表。"""
    body = str(html_text or "")
    base = (str(base_url or DEFAULT_SEHUATANG_BASE).strip().rstrip("/") or DEFAULT_SEHUATANG_BASE) + "/"
    results: list[dict] = []
    seen_tids: set[int] = set()

    for m in _PBW_BLOCK_RE.finditer(body):
        block = m.group(1) or ""
        link_m = None
        for am in _ANCHOR_RE.finditer(block):
            href_cand = html_lib.unescape(am.group(1) or "")
            if "viewthread" in href_cand.lower() or "thread-" in href_cand.lower():
                link_m = am
                break
        if link_m is None:
            continue
        href = html_lib.unescape(link_m.group(1) or "").strip()
        title = _strip_tags(link_m.group(2) or "")
        if not href or not title:
            continue
        tid = _extract_tid(m.group(0), href)
        if tid and tid in seen_tids:
            continue
        if tid:
            seen_tids.add(tid)
        post_time, post_ts = _parse_post_time(block)
        full_url = urljoin(base, href)
        results.append(
            {
                "tid": tid,
                "url": full_url,
                "title": title,
                "post_time": post_time,
                "post_ts": post_ts,
            }
        )

    if results:
        return results

    # 兜底解析：非 pbw 结构的搜索结果
    for am in _ANCHOR_RE.finditer(body):
        href = html_lib.unescape(am.group(1) or "").strip()
        hlow = href.lower()
        if not ("mod=viewthread" in hlow and "tid=" in hlow) and not re.search(r"thread-\d+-", hlow):
            continue
        title = _strip_tags(am.group(2) or "")
        if not title:
            continue
        tid = _extract_tid("", href)
        if tid and tid in seen_tids:
            continue
        if tid:
            seen_tids.add(tid)
        full_url = urljoin(base, href)
        results.append(
            {
                "tid": tid,
                "url": full_url,
                "title": title,
                "post_time": "",
                "post_ts": 0.0,
            }
        )
    return results


def select_best_thread(results: list[dict], expected_size_bytes: int, fanhao: str = "") -> dict | None:
    """从搜索结果中选择标题文件大小匹配的最新帖子。"""
    matched_rows: list[tuple[int, float, int, dict]] = []
    for row in results or []:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or "")
        tier, matched_raw = match_title_size(title, expected_size_bytes)
        if tier <= 0:
            continue
        enriched = dict(row)
        enriched["matched_size"] = matched_raw
        enriched["match_tier"] = tier
        post_ts = float(row.get("post_ts") or 0.0)
        tid = int(row.get("tid") or 0)
        matched_rows.append((tier, post_ts, tid, enriched))

    if not matched_rows:
        return None
    matched_rows.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    return matched_rows[0][3]


def search_threads(
    fanhao: str,
    cfg: dict | None = None,
    *,
    session=None,
    timeout: float = 25.0,
) -> dict:
    """在色花堂搜索指定番号，返回 ``{"ok": bool, "results": list, "error": str}``。"""
    kw = str(fanhao or "").strip()
    if not kw:
        return {"ok": False, "results": [], "error": "缺少搜索番号"}

    base = _base_url(cfg)
    search_url = f"{base}/search.php?mod=forum"
    sess = session or _build_session(cfg)

    # 1) 获取 formhash
    page_html, status, err = _fetch_with_safe_gate(sess, "GET", search_url, timeout=timeout)
    if err:
        return {"ok": False, "results": [], "error": err}
    blk_err, _cd = _detect_block(page_html, status_code=status)
    if blk_err:
        return {"ok": False, "results": [], "error": blk_err}
    if status != 200:
        return {"ok": False, "results": [], "error": f"访问色花堂搜索页失败（HTTP {status}）"}

    formhash = extract_formhash(page_html)
    if not formhash:
        forum_html, f_status, f_err = _fetch_with_safe_gate(sess, "GET", f"{base}/forum.php", timeout=timeout)
        if not f_err and f_status == 200:
            formhash = extract_formhash(forum_html)
    if not formhash:
        return {
            "ok": False,
            "results": [],
            "error": "未从色花堂获取到 formhash（可能需要填写 SEHUATANG_COOKIE 或检查网络/代理）",
        }

    # 2) 提交搜索表单（若命中短冷却且非外部注入 session，自动等待重试一次）
    post_data = {
        "formhash": formhash,
        "srchtxt": kw,
        "searchsubmit": "yes",
    }
    headers = {"Referer": search_url}
    for attempt in range(2):
        res_html, res_status, res_err = _fetch_with_safe_gate(
            sess,
            "POST",
            search_url,
            data=post_data,
            headers=headers,
            timeout=timeout,
        )
        if res_err:
            return {"ok": False, "results": [], "error": res_err}
        blk_err, cooldown = _detect_block(res_html, status_code=res_status)
        if blk_err:
            if 0 < cooldown <= 15 and session is None and attempt == 0:
                logger.info(f"📮 [投稿] 色花堂搜索触发短冷却，等待 {cooldown + 1}s 后重试。")
                time.sleep(cooldown + 1)
                continue
            return {"ok": False, "results": [], "error": blk_err}
        if res_status != 200:
            return {"ok": False, "results": [], "error": f"色花堂搜索返回 HTTP {res_status}"}
        if "没有找到匹配结果" in res_html:
            logger.info(f"📮 [投稿] 色花堂搜索「{kw}」无匹配结果。")
            return {"ok": True, "results": [], "error": ""}
        results = parse_search_results(res_html, base_url=base)
        logger.info(f"📮 [投稿] 色花堂搜索「{kw}」命中 {len(results)} 条候选帖子。")
        return {"ok": True, "results": results, "error": ""}

    return {"ok": False, "results": [], "error": "色花堂搜索重试失败"}


def find_matching_thread(
    fanhao: str,
    expected_size_bytes: int,
    cfg: dict | None = None,
    *,
    session=None,
    timeout: float = 25.0,
) -> dict:
    """按番号搜索色花堂并选取标题文件大小一致的最新帖子。"""
    sr = search_threads(fanhao, cfg, session=session, timeout=timeout)
    if not sr.get("ok"):
        return {
            "ok": False,
            "matched": False,
            "url": "",
            "title": "",
            "tid": 0,
            "post_time": "",
            "matched_size": "",
            "candidates": [],
            "error": str(sr.get("error") or "色花堂搜索失败"),
        }

    results = list(sr.get("results") or [])
    cands = [
        {
            "tid": int(r.get("tid") or 0),
            "url": str(r.get("url") or ""),
            "title": str(r.get("title") or "")[:120],
            "post_time": str(r.get("post_time") or ""),
        }
        for r in results[:5]
    ]
    best = select_best_thread(results, expected_size_bytes, fanhao=fanhao)
    if not best:
        err = (
            f"色花堂未找到番号 {fanhao} 的相关帖子"
            if not results
            else f"色花堂搜到 {len(results)} 条 {fanhao} 帖子，但未匹配到同文件大小"
        )
        return {
            "ok": True,
            "matched": False,
            "url": "",
            "title": "",
            "tid": 0,
            "post_time": "",
            "matched_size": "",
            "candidates": cands,
            "error": err,
        }

    return {
        "ok": True,
        "matched": True,
        "url": str(best.get("url") or ""),
        "title": str(best.get("title") or ""),
        "tid": int(best.get("tid") or 0),
        "post_time": str(best.get("post_time") or ""),
        "matched_size": str(best.get("matched_size") or ""),
        "candidates": cands,
        "error": "",
    }


def test_sehuatang(
    cfg: dict | None = None,
    *,
    keyword: str = "SSIS-559",
    session=None,
) -> dict:
    """自检色花堂连通性与搜索结果解析。"""
    sr = search_threads(keyword, cfg, session=session, timeout=20.0)
    results = list(sr.get("results") or [])
    return {
        "ok": bool(sr.get("ok")),
        "keyword": keyword,
        "count": len(results),
        "sample_title": str(results[0].get("title") or "")[:100] if results else "",
        "sample_url": str(results[0].get("url") or "") if results else "",
        "error": str(sr.get("error") or ""),
    }
