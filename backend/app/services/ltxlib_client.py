"""LTXLib（ltxlib.dpdns.org）兜底客户端：两阶段探测 + Trawl 会话取链 + CD2 离线提交。

设计原则：
1. **严格两阶段分离**：
   - 阶段 A（``lookup_fanhao``）：直接 GET ``/movie/{CODE}`` 并解析 ``__LTX_INIT__`` JSON，
     仅判断是否存在有效 LTX 资源及体积/标题，**不消耗每日领链配额**。
   - 阶段 B（``claim_link``）：仅在真实下载提交（非 dry_run）时调用 Unraid 上部署的
     ``trawl`` 持久化会话（``keepPage: true``），优先打开详情页 ``/movie/{CODE}``
     （未找到目标时同一会话回退 ``/?q={CODE}&status=ok``），注入用户的
     ``ltx_c`` / ``ltx_pass`` / ``ltx_u`` Cookie，严格匹配目标番号点击复制链接，
     提取 ``ed2k://`` 或 ``magnet:``。
2. **合规与安全边界**：
   - 绝不调用任何 CAPTCHA / Turnstile 自动破解接口（如 ``/solveCaptchas``）。
   - 检测到 Turnstile 门禁、Cookie 过期或 429 每日配额用尽时立即中止并返回明确原因。
   - 绝不访问页面隐藏蜜罐链接 ``/api/export``。
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlparse

import requests

from ..logging_setup import categorized
from . import cd2_client, javdb_crawler

logger = categorized("ltx")

DEFAULT_LTXLIB_BASE = "https://ltxlib.dpdns.org"
DEFAULT_TRAWL_BASE = "http://192.168.6.2:8191"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

HTTP_TIMEOUT = 20
TRAWL_TIMEOUT = 45
# 仅保留 LTXLib 业务需要的 Cookie（忽略 cf_clearance 等与 IP/UA 强绑定的字段）
_COOKIE_WHITELIST = ("ltx_c", "ltx_pass", "ltx_u")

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


# ---------------------------------------------------------------------------
# 基础小工具
# ---------------------------------------------------------------------------
def _ltxlib_base(cfg: dict) -> str:
    return str(cfg.get("LTXLIB_BASE") or "").strip().rstrip("/") or DEFAULT_LTXLIB_BASE


def _trawl_base(cfg: dict) -> str:
    return str(cfg.get("TRAWL_BASE") or "").strip().rstrip("/") or DEFAULT_TRAWL_BASE


def _trawl_headers(cfg: dict) -> dict[str, str]:
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    api_key = str(cfg.get("TRAWL_API_KEY") or "").strip()
    if api_key:
        headers["X-API-Key"] = api_key
    return headers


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


# ---------------------------------------------------------------------------
# Cookie 解析与有效期检测
# ---------------------------------------------------------------------------
def parse_cookie_dict(raw_cookie: str) -> dict[str, str]:
    """从完整 Cookie 字符串提取白名单字段（ltx_c / ltx_pass / ltx_u）。"""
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
        if key in _COOKIE_WHITELIST and v:
            out[key] = v
    return out


def cookie_header(raw_cookie: str) -> str:
    """生成用于直连 HTTP 请求的精简 Cookie 请求头。"""
    ck = parse_cookie_dict(raw_cookie)
    return "; ".join(f"{k}={ck[k]}" for k in _COOKIE_WHITELIST if k in ck)


def trawl_cookies(raw_cookie: str, base_url: str = DEFAULT_LTXLIB_BASE) -> list[dict]:
    """生成用于 trawl ``/scrape`` 注入的 Cookie 对象列表。"""
    ck = parse_cookie_dict(raw_cookie)
    host = (urlparse(base_url).hostname or "ltxlib.dpdns.org").strip()
    return [
        {"name": k, "value": ck[k], "domain": host, "path": "/"}
        for k in _COOKIE_WHITELIST
        if k in ck
    ]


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
# 阶段 A：轻量元数据探测（不消耗每日领链配额）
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


def lookup_fanhao(cfg: dict, fanhao: str) -> dict:
    """阶段 A：访问 ``/movie/{FANHAO}`` 解析 ``__LTX_INIT__`` 判断是否有 LTX 资源。

    此接口只读元数据，**不触发** ``/api/resources/claim``，不消耗每日配额。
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

    detail_url = f"{base}/movie/{quote(code, safe='-_.')}"
    headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Cookie": cookie_header(raw_cookie),
    }
    try:
        r = requests.get(detail_url, headers=headers, timeout=HTTP_TIMEOUT)
    except Exception as e:  # noqa: BLE001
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
        return {
            "ok": False,
            "found": False,
            "code": code,
            "detail_url": detail_url,
            "error": f"LTXLib 拒绝访问（HTTP {r.status_code}），请检查 Cookie 是否有效",
            "error_kind": "cookie_expired",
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

    size_val = matched.get("size") or 0
    try:
        size_bytes = int(size_val)
    except (TypeError, ValueError):
        size_bytes = 0
    title = str(matched.get("title_zh") or matched.get("title") or "").strip()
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
        "detail_url": detail_url,
        "error": "",
        "error_kind": "",
    }


# ---------------------------------------------------------------------------
# 阶段 B：通过 Trawl 会话按需取链（仅在真正提交下载时调用）
# ---------------------------------------------------------------------------
_CLAIM_EVAL_JS = r"""(async () => {
  const TARGET = __TARGET_CODE__;
  const norm = (s) => String(s || "").trim().toUpperCase();
  const escRe = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const tokenRe = new RegExp("(^|[^A-Z0-9])" + escRe(TARGET) + "($|[^A-Z0-9])");
  const hasCodeToken = (s) => {
    const t = norm(s);
    return t === TARGET || tokenRe.test(t);
  };

  window.__ltx_captured = [];
  window.__ltx_last_toast = "";

  try {
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: {
        writeText: async (t) => {
          if (t) window.__ltx_captured.push(String(t));
          return undefined;
        }
      }
    });
  } catch (e) {
    if (navigator.clipboard) {
      navigator.clipboard.writeText = async (t) => {
        if (t) window.__ltx_captured.push(String(t));
      };
    }
  }
  window.prompt = (msg, val) => {
    if (val) window.__ltx_captured.push(String(val));
    return val;
  };

  const makeDiag = () => {
    const cards = Array.from(document.querySelectorAll("article.card[data-code]"));
    const codes = [];
    for (const c of cards.slice(0, 5)) {
      const dc = norm(c.getAttribute("data-code"));
      if (dc) codes.push(dc);
    }
    if (codes.length === 0) {
      const codeEls = Array.from(document.querySelectorAll("button.code-pill, button.code"));
      for (const el of codeEls.slice(0, 5)) {
        const txt = norm(el.textContent);
        if (txt) codes.push(txt);
      }
    }
    return {
      url: String(location.href || ""),
      gate: !!document.querySelector("dialog.gate[open]"),
      guide: !!document.querySelector(".guide-root"),
      loading: !!document.querySelector(".sk-page, .sk-grid, .hero-sk"),
      cards: cards.length,
      codes,
      empty: !!document.querySelector(".empty-stage, .state-stage, .resource-empty"),
      boot: String(document.querySelector(".boot[role=alert]")?.innerText || "").trim().slice(0, 120),
    };
  };

  // 查找目标的复制按钮：同时支持详情页（MovieDetailPage）与列表卡片（MovieCard）
  const findTargetCopyBtn = () => {
    // 1. 详情页结构：button.code-pill + .action-dock button.copy-btn
    const pills = Array.from(document.querySelectorAll("button.code-pill"));
    const hitPill = pills.find((b) => hasCodeToken(b.textContent) || hasCodeToken(b.getAttribute("aria-label")));
    if (hitPill) {
      const detailCopy = document.querySelector(
        ".action-dock button.copy-btn, .detail-hero button.copy-btn, button.res-btn.copy-btn"
      );
      if (detailCopy) return { found: true, copyBtn: detailCopy };
      if (document.querySelector(".resource-empty")) {
        return { found: true, copyBtn: null, missingReason: "详情页存在目标作品但无可用复制链接按钮" };
      }
      return { found: false, copyBtn: null };
    }

    // 2. 列表卡片结构：优先 article.card[data-code]
    const cards = Array.from(document.querySelectorAll("article.card[data-code]"));
    const hitCard = cards.find((c) => norm(c.getAttribute("data-code")) === TARGET);
    if (hitCard) {
      const cardCopy = hitCard.querySelector("button.copy-btn");
      return { found: true, copyBtn: cardCopy || null };
    }

    // 3. 兼容旧列表卡片：button.code 逐层向上寻找 button.copy-btn
    const btns = Array.from(document.querySelectorAll("button.code"));
    const codeBtn = btns.find((b) => hasCodeToken(b.textContent) || hasCodeToken(b.getAttribute("aria-label")));
    if (codeBtn) {
      let card = codeBtn.parentElement;
      let copyBtn = null;
      for (let depth = 0; depth < 8 && card && card !== document.body; depth++) {
        copyBtn = card.querySelector("button.copy-btn");
        if (copyBtn) break;
        card = card.parentElement;
      }
      return { found: true, copyBtn: copyBtn || null };
    }
    return { found: false, copyBtn: null };
  };

  // 等待卡片或详情页渲染（最多 15 秒）
  let matched = { found: false, copyBtn: null };
  for (let i = 0; i < 50; i++) {
    if (document.querySelector(".hc-widget, iframe[src*=turnstile]")) {
      return JSON.stringify({ ok: false, error_kind: "turnstile", error: "LTXLib 触发人机验证" });
    }
    const gateDlg = document.querySelector("dialog.gate[open]");
    if (gateDlg) {
      try { localStorage.setItem("ltx.disclaimer", "1"); } catch (e) {}
      const gateBtn = gateDlg.querySelector("button.btn.primary");
      if (gateBtn) gateBtn.click();
      await new Promise((r) => setTimeout(r, 300));
      continue;
    }
    const guideRoot = document.querySelector(".guide-root");
    if (guideRoot) {
      const skipBtn = guideRoot.querySelector("button.guide-skip");
      if (skipBtn) {
        skipBtn.click();
      } else {
        window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
      }
      await new Promise((r) => setTimeout(r, 300));
      continue;
    }
    const bootAlert = document.querySelector(".boot[role=alert]");
    if (bootAlert) {
      const msg = String(bootAlert.innerText || bootAlert.textContent || "").trim().slice(0, 160) || "LTXLib 页面加载失败";
      if (/429|限流|rate/i.test(msg)) {
        return JSON.stringify({ ok: false, error_kind: "rate_limited", error: msg, diag: makeDiag() });
      }
      if (/401|403|未登录|请先登录|登录已过期|unauthorized/i.test(msg)) {
        return JSON.stringify({ ok: false, error_kind: "cookie_expired", error: msg, diag: makeDiag() });
      }
      return JSON.stringify({ ok: false, error_kind: "site_error", error: msg, diag: makeDiag() });
    }
    matched = findTargetCopyBtn();
    if (matched.found && matched.copyBtn) break;
    if (matched.found && !matched.copyBtn && matched.missingReason) break;
    if (i >= 5 && !document.querySelector(".sk-page, .sk-grid, .hero-sk") && document.querySelector(".empty-stage, .state-stage, .resource-empty")) {
      break;
    }
    await new Promise((r) => setTimeout(r, 300));
  }
  if (!matched.found) {
    return JSON.stringify({ ok: false, error_kind: "not_found", error: "页面未找到目标番号卡片", diag: makeDiag() });
  }
  if (!matched.copyBtn) {
    return JSON.stringify({
      ok: false,
      error_kind: "not_found",
      error: matched.missingReason || "目标卡片缺少可用复制链接按钮",
      diag: makeDiag(),
    });
  }

  const copyBtn = matched.copyBtn;
  const btnTitle = String(copyBtn.getAttribute("title") || "").trim();
  copyBtn.click();

  // 轮询等待加密领链完成并写入剪贴板（最多 12 秒）
  for (let i = 0; i < 40; i++) {
    if (window.__ltx_captured.length > 0) {
      const link = String(window.__ltx_captured[0] || "").trim();
      if (/^(ed2k:\/\/|magnet:)/i.test(link)) {
        return JSON.stringify({ ok: true, link, title: btnTitle });
      }
    }
    if (document.querySelector(".hc-widget, iframe[src*=turnstile]")) {
      return JSON.stringify({ ok: false, error_kind: "turnstile", error: "LTXLib 领链触发人机验证" });
    }
    const bodyText = Array.from(document.querySelectorAll(".toast, [role=alert], .hc-err, .quota-dialog, dialog[open]"))
      .map((el) => String(el.innerText || el.textContent || "").trim())
      .join(" ");
    if (/429|dailyquota|quota|配额|今日.*上限|已达上限|次数已用完/i.test(bodyText)) {
      return JSON.stringify({ ok: false, error_kind: "quota_exceeded", error: bodyText.slice(0, 160) || "LTXLib 今日领链配额已用尽" });
    }
    if (/未登录|请先登录|登录已过期|session.*expired|unauthorized/i.test(bodyText)) {
      return JSON.stringify({ ok: false, error_kind: "cookie_expired", error: bodyText.slice(0, 160) || "LTXLib 登录态已失效" });
    }
    await new Promise((r) => setTimeout(r, 300));
  }
  return JSON.stringify({ ok: false, error_kind: "timeout", error: "等待 LTXLib 返回链接超时", diag: makeDiag() });
})()"""


def _build_claim_js(code: str) -> str:
    return _CLAIM_EVAL_JS.replace("__TARGET_CODE__", json.dumps(code.upper()))


def _trawl_eval_json(trawl_base: str, sid: str, expression: str, headers: dict) -> dict:
    r = requests.post(
        f"{trawl_base}/sessions/{sid}/eval",
        json={"expression": expression},
        headers=headers,
        timeout=TRAWL_TIMEOUT,
    )
    if r.status_code != 200:
        raise RuntimeError(f"trawl eval 返回 HTTP {r.status_code}: {r.text[:200]}")
    payload = r.json()
    val = payload.get("value")
    if isinstance(val, dict):
        return val
    if isinstance(val, str) and val.strip():
        return json.loads(val)
    return {}


def _scrape_and_claim(
    trawl_base: str,
    sid: str,
    target_url: str,
    code: str,
    cookies: list[dict],
    headers: dict,
) -> dict:
    """在指定 trawl 会话中打开目标页面并尝试提取下载链接。"""
    r_nav = requests.post(
        f"{trawl_base}/scrape",
        json={
            "url": target_url,
            "sessionId": sid,
            "skipHttp": True,
            "cookies": cookies,
            "maxTimeout": 30000,
        },
        headers=headers,
        timeout=TRAWL_TIMEOUT,
    )
    if r_nav.status_code != 200:
        return {
            "ok": False,
            "link": "",
            "link_type": "",
            "title": "",
            "error": f"trawl 打开页面失败（HTTP {r_nav.status_code}）",
            "error_kind": "trawl",
        }

    state = _trawl_eval_json(
        trawl_base,
        sid,
        "JSON.stringify({hasGate: !!document.querySelector('dialog.gate[open]'), hasTurnstile: !!document.querySelector('.hc-widget, iframe[src*=turnstile]')})",
        headers,
    )
    if state.get("hasTurnstile"):
        return {
            "ok": False,
            "link": "",
            "link_type": "",
            "title": "",
            "error": "LTXLib 触发人机验证，请更新 LTXLib Cookie",
            "error_kind": "turnstile",
        }
    if state.get("hasGate"):
        r_clk = requests.post(
            f"{trawl_base}/sessions/{sid}/click",
            json={"selector": "dialog.gate button.btn.primary"},
            headers=headers,
            timeout=TRAWL_TIMEOUT,
        )
        if r_clk.status_code != 200:
            return {
                "ok": False,
                "link": "",
                "link_type": "",
                "title": "",
                "error": f"trawl 确认免责声明失败（HTTP {r_clk.status_code}）",
                "error_kind": "trawl",
            }
        time.sleep(1.0)

    res = _trawl_eval_json(trawl_base, sid, _build_claim_js(code), headers)
    if not res.get("ok"):
        diag = res.get("diag")
        if diag:
            logger.warning(f"🧩 [LTXLib] {code} 页面取链诊断 ({target_url}): {diag}")
        return {
            "ok": False,
            "link": "",
            "link_type": "",
            "title": "",
            "error": str(res.get("error") or "LTXLib 取链失败"),
            "error_kind": str(res.get("error_kind") or "claim_failed"),
        }
    return {
        "ok": True,
        "link": str(res.get("link") or "").strip(),
        "title": str(res.get("title") or "").strip(),
    }


def claim_link(cfg: dict, fanhao: str) -> dict:
    """阶段 B：通过 Unraid ``trawl`` 会话从 LTXLib 获取目标番号的 ed2k/magnet 链接。"""
    code = str(fanhao or "").strip().upper()
    if not code:
        return {"ok": False, "link": "", "link_type": "", "title": "", "error": "番号为空", "error_kind": "invalid"}

    base = _ltxlib_base(cfg)
    trawl_base = _trawl_base(cfg)
    raw_cookie = str(cfg.get("LTXLIB_COOKIE") or "")
    ck_info = parse_cookie_info(raw_cookie)
    if ck_info["status"] == "missing":
        return {
            "ok": False,
            "link": "",
            "link_type": "",
            "title": "",
            "error": "未配置 LTXLib Cookie",
            "error_kind": "cookie_expired",
        }
    if ck_info["status"] == "expired":
        return {
            "ok": False,
            "link": "",
            "link_type": "",
            "title": "",
            "error": f"LTXLib {ck_info['summary']}，请更新 Cookie",
            "error_kind": "cookie_expired",
        }

    headers = _trawl_headers(cfg)
    cookies = trawl_cookies(raw_cookie, base)
    sid = ""
    try:
        rs = requests.post(
            f"{trawl_base}/sessions",
            json={"keepPage": True},
            headers=headers,
            timeout=TRAWL_TIMEOUT,
        )
        if rs.status_code not in (200, 201):
            return {
                "ok": False,
                "link": "",
                "link_type": "",
                "title": "",
                "error": f"trawl 创建会话失败（HTTP {rs.status_code}）",
                "error_kind": "trawl",
            }
        sid = str((rs.json() or {}).get("id") or "").strip()
        if not sid:
            return {
                "ok": False,
                "link": "",
                "link_type": "",
                "title": "",
                "error": "trawl 未返回会话 ID",
                "error_kind": "trawl",
            }

        encoded = quote(code, safe="-_.")
        detail_url = f"{base}/movie/{encoded}"
        res = _scrape_and_claim(trawl_base, sid, detail_url, code, cookies, headers)
        if not res.get("ok") and res.get("error_kind") == "not_found":
            search_url = f"{base}/?q={encoded}&status=ok"
            logger.info(f"🧩 [LTXLib] {code} 详情页未定位到复制按钮，回退搜索页重试：{search_url}")
            res = _scrape_and_claim(trawl_base, sid, search_url, code, cookies, headers)

        if not res.get("ok"):
            return res

        raw_link = str(res.get("link") or "").strip()
        if raw_link.lower().startswith("ed2k://"):
            link = javdb_crawler.optimize_ed2k(raw_link)
            link_type = "ed2k"
        elif raw_link.lower().startswith("magnet:"):
            link = raw_link
            link_type = "magnet"
        else:
            return {
                "ok": False,
                "link": "",
                "link_type": "",
                "title": "",
                "error": "LTXLib 返回的链接格式不受支持",
                "error_kind": "invalid_link",
            }

        return {
            "ok": True,
            "link": link,
            "link_type": link_type,
            "title": str(res.get("title") or "").strip(),
            "error": "",
            "error_kind": "",
        }
    except Exception as e:  # noqa: BLE001
        return {
            "ok": False,
            "link": "",
            "link_type": "",
            "title": "",
            "error": f"LTXLib 取链异常: {e}",
            "error_kind": "trawl",
        }
    finally:
        if sid:
            try:
                requests.delete(f"{trawl_base}/sessions/{sid}", headers=headers, timeout=10)
            except Exception:  # noqa: BLE001
                logger.warning(f"🧩 [LTXLib] 清理 trawl 会话 {sid} 失败（已忽略）")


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
    """自检 Trawl、Cookie 有效期、LTXLib 元数据连通性与 CD2 离线目录。"""
    trawl_base = _trawl_base(cfg)
    ck_info = parse_cookie_info(str(cfg.get("LTXLIB_COOKIE") or ""))
    cd2_cfg, cd2_source = resolve_cd2_config(cfg)

    out: dict = {
        "enabled": bool(cfg.get("LTXLIB_FALLBACK_ENABLED")),
        "skipped": False,
        "ok": False,
        "cookie": ck_info,
        "trawl": {"ok": False, "error": "", "base": trawl_base},
        "site": {"ok": False, "error": "", "found": False},
        "cd2": {
            "ok": False,
            "error": "",
            "source": cd2_source,
            "offline_dir": cd2_cfg.get("CD2_OFFLINE_DIR") or "",
        },
    }

    # 1. Trawl /health
    try:
        rt = requests.get(f"{trawl_base}/health", headers=_trawl_headers(cfg), timeout=10)
        if rt.status_code == 200:
            data = rt.json() if "json" in (rt.headers.get("Content-Type") or "").lower() else {}
            pool = data.get("pool") or {}
            out["trawl"].update(
                {
                    "ok": True,
                    "status": data.get("status") or "ok",
                    "available": pool.get("available"),
                    "total": pool.get("total"),
                }
            )
        else:
            out["trawl"]["error"] = f"HTTP {rt.status_code}"
    except Exception as e:  # noqa: BLE001
        out["trawl"]["error"] = f"连接失败: {e}"

    # 2. LTXLib 阶段 A 试探（不消耗领链配额）
    probe = lookup_fanhao(cfg, "SNIS-614")
    out["site"] = {
        "ok": bool(probe.get("ok")),
        "found": bool(probe.get("found")),
        "size_label": probe.get("size_label") or "",
        "error": probe.get("error") or "",
    }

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

    out["ok"] = bool(out["trawl"]["ok"] and out["site"]["ok"] and out["cd2"]["ok"])
    return out
