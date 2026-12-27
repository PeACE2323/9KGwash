"""LTXLib（ltxlib.dpdns.org）兜底来源单元测试。

全程 Mock HTTP / trawl / CD2，不包含真实 Cookie，不访问外网或内网服务。
覆盖：
  A. Cookie 白名单提取与 ltx_pass 到期时间/剩余天数解析
  B. 阶段 A 轻量探测（命中/未收录/待补/gated 过期/429/Turnstile）
  C. 阶段 B trawl 会话取链（成功 ed2k 优化 / 磁力 / 遇 Turnstile 不绕过 / 429 配额熔断 / finally 释放会话）
  D. CD2 配置解析（自动复用频道投稿 CD2 / 独立覆盖）与离线提交
  E. 开关组合（全局总开关 × 单媒体库开关）与严格 avdb 优先原则
  F. 扫描阶段与模拟运行绝不调 trawl；自动补全与手动下载走完整兜底闭环与熔断
  G. API 脱敏保存、自检接口、老配置无损兼容与前端 DOM 存在性检查
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = os.environ.get("XIBAN_TEST_TMP") or os.path.join(BASE, "tests", "_tmp_ltxlib")
CFG = os.path.join(TMP, "cfg")

shutil.rmtree(TMP, ignore_errors=True)
os.makedirs(CFG, exist_ok=True)

os.environ["XIBAN_CONFIG_DIR"] = CFG
os.environ["XIBAN_PRINT_BANNER"] = "0"
os.environ["XIBAN_DISABLE_WATCHER"] = "1"
os.environ["XIBAN_DISABLE_LTX_SCHEDULER"] = "1"

from app.factory import create_app  # noqa: E402
from app.services import cd2_client, emby_cache, ltx, ltx_store, ltx_submit_store, ltxlib_client  # noqa: E402

_ok = 0
_fail = 0


def check(name: str, cond: bool, detail="") -> None:
    global _ok, _fail
    if cond:
        _ok += 1
    else:
        _fail += 1
        print(f"  FAIL {name}: {detail}")


# 构造假 Cookie（完全虚构，非真实凭据）
def make_cookie(exp_sec: float | None = None, with_user: bool = True, extra: str = "cf_clearance=SHOULD_DROP") -> str:
    ts_ms = int((exp_sec if exp_sec is not None else time.time() + 5 * 86400) * 1000)
    parts = [f"ltx_c=fakeclient123", f"ltx_pass=fakeid.{ts_ms}.fakesig"]
    if extra:
        parts.append(extra)
    if with_user:
        parts.append("ltx_u=fakeuser.fakesig")
    return "; ".join(parts)


class Resp:
    def __init__(self, status=200, payload=None, text="", headers=None):
        self.status_code = status
        self._p = payload
        self.text = text if text else (json.dumps(payload, ensure_ascii=False) if payload is not None else "")
        self.headers = headers or ({"Content-Type": "application/json"} if payload is not None else {"Content-Type": "text/html"})

    def json(self):
        if self._p is None:
            return json.loads(self.text)
        return self._p


class FakeHTTP:
    def __init__(self):
        self.rules = []
        self.calls = []

    def reset(self):
        self.rules = []
        self.calls = []

    def add(self, method, needle, fn):
        self.rules.append((method.upper(), needle, fn))

    def _do(self, method, url, kw):
        self.calls.append({"method": method, "url": url, **kw})
        for m, needle, fn in self.rules:
            if m == method and needle in url:
                return fn(url, kw)
        return Resp(404, {"error": f"no mock route for {method} {url}"})

    def get(self, url, **kw):
        return self._do("GET", url, kw)

    def post(self, url, **kw):
        return self._do("POST", url, kw)

    def delete(self, url, **kw):
        return self._do("DELETE", url, kw)

    def count(self, method, needle):
        return sum(1 for c in self.calls if c["method"] == method and needle in c["url"])


def init_html(payload: dict) -> str:
    return (
        '<!doctype html><html><body>'
        f'<script type="application/json" id="__LTX_INIT__">{json.dumps(payload, ensure_ascii=False)}</script>'
        '</body></html>'
    )


FAKE_LTX = FakeHTTP()
FAKE_LIB = FakeHTTP()

ltx.requests = FAKE_LTX
ltx.AVDB_GAP = 0
ltxlib_client.requests = FAKE_LIB
ltxlib_client.time.sleep = lambda _s: None


class FakeCD2:
    calls = []
    next_result = {"success": True, "error_message": "", "result_file_paths": []}
    raise_err = None

    def __init__(self, base_url="", username="", password="", token="", timeout=20.0):
        self.base_url = base_url
        self.username = username
        self.password = password
        self.static_token = token

    def get_system_info(self):
        if FakeCD2.raise_err:
            raise FakeCD2.raise_err
        return {"username": "tester", "is_login": True, "system_ready": True}

    def list_offline_files(self, path, force_refresh=False):
        if FakeCD2.raise_err:
            raise FakeCD2.raise_err
        FakeCD2.calls.append({"op": "list", "base": self.base_url, "path": path})
        return {"offline_files": [], "quota": 100, "total": 2}

    def add_offline_files(self, urls, to_folder, check_after_secs=5):
        if FakeCD2.raise_err:
            raise FakeCD2.raise_err
        FakeCD2.calls.append(
            {"op": "add", "base": self.base_url, "user": self.username, "token": self.static_token, "url": urls, "to": to_folder}
        )
        return dict(FakeCD2.next_result)


cd2_client.CD2Client = FakeCD2


def reset_all():
    FAKE_LTX.reset()
    FAKE_LIB.reset()
    FakeCD2.calls = []
    FakeCD2.next_result = {"success": True, "error_message": "", "result_file_paths": []}
    FakeCD2.raise_err = None
    ltx_store._cfg = None
    ltx_store._state = None
    ltx_submit_store._cfg = None
    ltx_submit_store._state = None
    emby_cache.reset_cache()


def base_ltx_cfg(**over):
    cfg = dict(ltx_store.DEFAULT_LTX_CONFIG)
    cfg.update(
        {
            "EMBY_BASE": "http://emby.test",
            "EMBY_KEY": "emby-secret",
            "AVDB_BASE": "http://avdb.test",
            "AVDB_TOKEN": "avdb-token",
            "DRY_RUN": False,
            "LTXLIB_FALLBACK_ENABLED": True,
            "LTXLIB_BASE": "https://ltxlib.test",
            "LTXLIB_COOKIE": make_cookie(),
            "TRAWL_BASE": "http://trawl.test:8191",
            "LTXLIB_CD2_OFFLINE_DIR": "/115open/9KG/LTXFallback",
            "LTXLIB_CD2_BASE": "http://cd2.test:19798",
            "LTXLIB_CD2_USER": "admin",
            "LTXLIB_CD2_PASS": "pass123",
            "LTXLIB_GAP": 0.0,
        }
    )
    cfg.update(over)
    return ltx_store.normalize_ltx_config(cfg)


print("\n=== A. Cookie 解析与有效期 ===")
NOW_TS = 1_798_000_000
raw_ok = make_cookie(exp_sec=NOW_TS + 5 * 86400)
ck_dict = ltxlib_client.parse_cookie_dict("Cookie: " + raw_ok)
check("提取白名单 Cookie 字段", set(ck_dict.keys()) == {"ltx_c", "ltx_pass", "ltx_u"}, ck_dict)
check("剥离 cf_clearance", "cf_clearance" not in ltxlib_client.cookie_header(raw_ok))
tc = ltxlib_client.trawl_cookies(raw_ok, "https://ltxlib.test")
check("生成 trawl cookie domain 正确", len(tc) == 3 and all(c["domain"] == "ltxlib.test" for c in tc), tc)

info_ok = ltxlib_client.parse_cookie_info(raw_ok, now=NOW_TS)
check("有效 Cookie 状态为 ok", info_ok["status"] == "ok" and info_ok["remaining_days"] == 5.0, info_ok)
info_exp = ltxlib_client.parse_cookie_info(make_cookie(exp_sec=NOW_TS - 10), now=NOW_TS)
check("过期 Cookie 状态为 expired", info_exp["status"] == "expired", info_exp)
info_soon = ltxlib_client.parse_cookie_info(make_cookie(exp_sec=NOW_TS + 6 * 3600), now=NOW_TS)
check("即将过期 Cookie 状态为 expiring", info_soon["status"] == "expiring", info_soon)
info_miss = ltxlib_client.parse_cookie_info("")
check("空 Cookie 状态为 missing", info_miss["status"] == "missing", info_miss)


print("\n=== B. 阶段 A 轻量元数据探测 ===")
reset_all()
cfg = base_ltx_cfg()
FAKE_LIB.add(
    "GET",
    "https://ltxlib.test/movie/SNIS-614",
    lambda _u, kw: Resp(
        200,
        text=init_html(
            {
                "gated": False,
                "firstPage": {
                    "items": [
                        {
                            "code": "SNIS-614",
                            "title_zh": "测试中文片名",
                            "hasLink": True,
                            "linkType": "ed2k",
                            "size": 10 * 1024**3,
                            "missing": False,
                            "waiting": False,
                        }
                    ]
                },
            }
        ),
    ),
)
r_hit = ltxlib_client.lookup_fanhao(cfg, "snis-614")
check("阶段 A 命中有效资源", r_hit["ok"] and r_hit["found"] and r_hit["size_label"] == "10.00 GB", r_hit)
check("阶段 A 不访问 /api/export 蜜罐", FAKE_LIB.count("GET", "/api/export") == 0)

FAKE_LIB.reset()
FAKE_LIB.add(
    "GET",
    "/movie/MISS-001",
    lambda _u, _kw: Resp(200, text=init_html({"gated": False, "firstPage": {"items": [{"code": "MISS-001", "missing": True, "hasLink": True}]}})),
)
r_miss = ltxlib_client.lookup_fanhao(cfg, "MISS-001")
check("missing 项判定为未找到", r_miss["ok"] and not r_miss["found"], r_miss)

FAKE_LIB.reset()
FAKE_LIB.add("GET", "/movie/GATE-001", lambda _u, _kw: Resp(200, text=init_html({"gated": True, "firstPage": {"items": []}})))
r_gate = ltxlib_client.lookup_fanhao(cfg, "GATE-001")
check("gated 空页面判定 cookie_expired", not r_gate["ok"] and r_gate["error_kind"] == "cookie_expired", r_gate)

FAKE_LIB.reset()
FAKE_LIB.add("GET", "/movie/RATE-001", lambda _u, _kw: Resp(429, text="too many"))
r_rate = ltxlib_client.lookup_fanhao(cfg, "RATE-001")
check("429 判定 rate_limited", not r_rate["ok"] and r_rate["error_kind"] == "rate_limited", r_rate)


print("\n=== C. 阶段 B trawl 会话取链 ===")
reset_all()
raw_ed2k = "ed2k://|file|SSNI-644.mp4 LTX|11590455685|EB60F900D952A855C403C81111111111|/"
eval_seq = [
    {"value": json.dumps({"hasGate": True, "hasTurnstile": False})},
    {"value": json.dumps({"ok": True, "link": raw_ed2k, "title": "SSNI-644_LTX.mp4"})},
]
FAKE_LIB.add("POST", "/sessions/sid-1/click", lambda _u, _kw: Resp(200, {"status": "ok"}))
FAKE_LIB.add("POST", "/sessions/sid-1/eval", lambda _u, _kw: Resp(200, eval_seq.pop(0)))
FAKE_LIB.add("POST", "/sessions", lambda _u, _kw: Resp(201, {"id": "sid-1"}))
FAKE_LIB.add("POST", "/scrape", lambda _u, _kw: Resp(200, {"statusCode": 200}))
FAKE_LIB.add("DELETE", "/sessions/sid-1", lambda _u, _kw: Resp(200, {"status": "ok"}))
res_claim = ltxlib_client.claim_link(cfg, "SSNI-644")
check("trawl 取链成功并优化 ED2K 文件名", res_claim["ok"] and res_claim["link"] == "ed2k://|file|SSNI-644.mp4|11590455685|EB60F900D952A855C403C81111111111|/", res_claim)
check("trawl 取链优先使用 /movie/ 详情路径", any("/movie/SSNI-644" in str(c.get("json", {}).get("url", "")) for c in FAKE_LIB.calls if "/scrape" in c["url"]) and FAKE_LIB.count("POST", "/scrape") == 1)
check("trawl 绝不调用 solveCaptchas", FAKE_LIB.count("POST", "solveCaptcha") == 0)
check("finally 已删除 trawl 会话", FAKE_LIB.count("DELETE", "/sessions/sid-1") == 1)

# 详情页返回 not_found 时，同一会话回退 /?q={CODE}&status=ok 并取链成功
reset_all()
fb_eval_seq = [
    {"value": json.dumps({"hasGate": False, "hasTurnstile": False})},
    {"value": json.dumps({"ok": False, "error_kind": "not_found", "error": "页面未找到目标番号卡片", "diag": {"url": "https://ltxlib.test/movie/YRZ-019", "cards": 0}})},
    {"value": json.dumps({"hasGate": False, "hasTurnstile": False})},
    {"value": json.dumps({"ok": True, "link": "ed2k://|file|YRZ-019.mp4 LTX|15304534105|AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA|/", "title": "YRZ-019.mp4"})},
]
FAKE_LIB.add("POST", "/sessions/sid-fb/eval", lambda _u, _kw: Resp(200, fb_eval_seq.pop(0)))
FAKE_LIB.add("POST", "/sessions", lambda _u, _kw: Resp(201, {"id": "sid-fb"}))
FAKE_LIB.add("POST", "/scrape", lambda _u, _kw: Resp(200, {"statusCode": 200}))
FAKE_LIB.add("DELETE", "/sessions/sid-fb", lambda _u, _kw: Resp(200, {"status": "ok"}))
res_fb = ltxlib_client.claim_link(cfg, "YRZ-019")
scrape_urls = [str(c.get("json", {}).get("url", "")) for c in FAKE_LIB.calls if "/scrape" in c["url"]]
check("详情页 not_found 自动回退搜索页取链成功", res_fb["ok"] and res_fb["link"] == "ed2k://|file|YRZ-019.mp4|15304534105|AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA|/", res_fb)
check("回退场景恰好调用 2 次 /scrape（先 /movie/ 后 /?q=&status=ok）", len(scrape_urls) == 2 and "/movie/YRZ-019" in scrape_urls[0] and "/?q=YRZ-019&status=ok" in scrape_urls[1], scrape_urls)
check("回退场景仍仅释放 1 次会话", FAKE_LIB.count("DELETE", "/sessions/sid-fb") == 1)

# 遇 Turnstile 立即中止并清理会话，且绝不回退
reset_all()
FAKE_LIB.add("POST", "/sessions/sid-ts/eval", lambda _u, _kw: Resp(200, {"value": json.dumps({"hasGate": False, "hasTurnstile": True})}))
FAKE_LIB.add("POST", "/sessions", lambda _u, _kw: Resp(201, {"id": "sid-ts"}))
FAKE_LIB.add("POST", "/scrape", lambda _u, _kw: Resp(200, {"statusCode": 200}))
FAKE_LIB.add("DELETE", "/sessions/sid-ts", lambda _u, _kw: Resp(200, {"status": "ok"}))
res_ts = ltxlib_client.claim_link(cfg, "SSNI-644")
check("遇 Turnstile 立即中止并返回 turnstile", not res_ts["ok"] and res_ts["error_kind"] == "turnstile", res_ts)
check("遇 Turnstile 绝不回退搜索页", FAKE_LIB.count("POST", "/scrape") == 1)
check("遇 Turnstile 仍释放 trawl 会话", FAKE_LIB.count("DELETE", "/sessions/sid-ts") == 1)
check("遇 Turnstile 不调用 solveCaptchas", FAKE_LIB.count("POST", "solveCaptcha") == 0)

# 遇 429 配额上限（绝不回退）
reset_all()
FAKE_LIB.add(
    "POST",
    "/sessions/sid-q/eval",
    lambda _u, _kw: Resp(
        200,
        {"value": json.dumps({"hasGate": False, "hasTurnstile": False})}
        if FAKE_LIB.count("POST", "/sessions/sid-q/eval") == 1
        else {"value": json.dumps({"ok": False, "error_kind": "quota_exceeded", "error": "今日配额已用尽"})},
    ),
)
FAKE_LIB.add("POST", "/sessions", lambda _u, _kw: Resp(201, {"id": "sid-q"}))
FAKE_LIB.add("POST", "/scrape", lambda _u, _kw: Resp(200, {"statusCode": 200}))
FAKE_LIB.add("DELETE", "/sessions/sid-q", lambda _u, _kw: Resp(200, {"status": "ok"}))
res_q = ltxlib_client.claim_link(cfg, "SSNI-644")
check("遇配额上限返回 quota_exceeded", not res_q["ok"] and res_q["error_kind"] == "quota_exceeded", res_q)
check("遇配额上限绝不回退搜索页", FAKE_LIB.count("POST", "/scrape") == 1)

# 检查生成 JS 含双结构选择器、免责声明自愈、boot 报错与诊断信息
claim_js = ltxlib_client._build_claim_js("YRZ-019")
check("claim JS 包含 code-pill / data-code / dialog.gate / .boot[role=alert] / diag", all(
    tok in claim_js for tok in ("code-pill", "data-code", "dialog.gate", ".boot[role=alert]", "makeDiag", "diag:")
) or all(
    tok in claim_js for tok in ("code-pill", "data-code", "dialog.gate", ".boot[role=alert]", "diag")
))


print("\n=== D. CD2 配置继承与独立覆盖 ===")
reset_all()
ltx_submit_store.save_submit_config({"CD2_BASE": "http://sub-cd2.test:19798", "CD2_USER": "subu", "CD2_PASS": "subp"})
inherit_cfg = base_ltx_cfg(LTXLIB_CD2_BASE="", LTXLIB_CD2_USER="", LTXLIB_CD2_PASS="", LTXLIB_CD2_OFFLINE_DIR="/115open/洗版")
cd2_got, cd2_src = ltxlib_client.resolve_cd2_config(inherit_cfg)
check("留空 CD2 地址自动复用频道投稿 CD2", cd2_src == "复用频道投稿 CD2" and cd2_got["CD2_BASE"] == "http://sub-cd2.test:19798", (cd2_src, cd2_got))
ok_cd2, note_cd2, _ = ltxlib_client.submit_to_cd2(inherit_cfg, "magnet:?xt=urn:btih:1234567890ABCDEF1234567890ABCDEF12345678")
check("复用 CD2 离线提交成功", ok_cd2 and "复用频道投稿 CD2" in note_cd2 and FakeCD2.calls[-1]["to"] == "/115open/洗版", (ok_cd2, note_cd2, FakeCD2.calls))

own_cfg = base_ltx_cfg(LTXLIB_CD2_BASE="http://own-cd2.test:19798", LTXLIB_CD2_OFFLINE_DIR="/115open/独立")
cd2_own, cd2_own_src = ltxlib_client.resolve_cd2_config(own_cfg)
check("填写独立 CD2 覆盖频道投稿", cd2_own_src == "独立配置" and cd2_own["CD2_BASE"] == "http://own-cd2.test:19798", (cd2_own_src, cd2_own))


print("\n=== E. 开关组合 × 严格 avdb 优先 ===")
check("全局关 + 单库开 -> 关", not ltx.is_ltxlib_enabled({"LTXLIB_FALLBACK_ENABLED": False}, {"ltxlib_fallback": True}))
check("全局关 + 单库关 -> 关", not ltx.is_ltxlib_enabled({"LTXLIB_FALLBACK_ENABLED": False}, {"ltxlib_fallback": False}))
check("全局开 + 单库关 -> 关", not ltx.is_ltxlib_enabled({"LTXLIB_FALLBACK_ENABLED": True}, {"ltxlib_fallback": False}))
check("全局开 + 单库开 -> 开", ltx.is_ltxlib_enabled({"LTXLIB_FALLBACK_ENABLED": True}, {"ltxlib_fallback": True}))

reset_all()
ltx_store.save_ltx_config(
    base_ltx_cfg(
        LIBRARIES=[
            {"id": "lib1", "name": "库1", "enabled": True, "judge": "path", "ltxlib_fallback": True},
            {"id": "lib2", "name": "库2", "enabled": True, "judge": "path", "ltxlib_fallback": False},
        ]
    )
)
FAKE_LTX.add(
    "GET",
    "/Items",
    lambda _u, _kw: Resp(
        200,
        {
            "Items": [
                {"Id": "1", "Name": "AAA-001", "Path": "/media/AAA-001.mp4"},
                {"Id": "2", "Name": "BBB-002", "Path": "/media/BBB-002.mp4"},
            ]
        },
    ),
)
# avdb: AAA-001 有资源；BBB-002 无资源
FAKE_LTX.add(
    "POST",
    "/api/v1/articles/search",
    lambda _u, kw: Resp(200, {"data": [{"tid": 11, "title": "AAA avdb", "section": "LTX"}]})
    if kw["json"]["number"] == "AAA-001"
    else Resp(200, {"data": []}),
)
FAKE_LIB.add(
    "GET",
    "/movie/",
    lambda u, _kw: Resp(
        200,
        text=init_html(
            {
                "gated": False,
                "firstPage": {
                    "items": [
                        {"code": "BBB-002", "title_zh": "BBB 兜底", "hasLink": True, "linkType": "ed2k", "size": 5 * 1024**3}
                    ]
                },
            }
        ),
    )
    if "BBB-002" in u
    else Resp(404, text=""),
)

# 1) 手动扫描：avdb 有 AAA-001 绝不查 ltxlib；BBB-002 走阶段 A，且绝不调用 trawl
scan_res = ltx.run_library_task("lib1", trigger="manual", dry_run=False, mode="full", auto_submit=False)
check("手动扫描找到 2 个（1 avdb + 1 ltxlib）", scan_res["ok"] and scan_res["found"] == 2 and scan_res["submitted"] == 0, scan_res)
check("avdb 命中的 AAA-001 绝不请求 ltxlib", FAKE_LIB.count("GET", "/movie/AAA-001") == 0)
check("avdb 未命中的 BBB-002 触发 ltxlib 阶段 A", FAKE_LIB.count("GET", "/movie/BBB-002") == 1)
check("手动扫描绝不调用 trawl 取链", FAKE_LIB.count("POST", "/sessions") == 0)
it_aaa = ltx_store.get_item("AAA-001")
it_bbb = ltx_store.get_item("BBB-002")
check("AAA-001 标记 source_provider=avdb", it_aaa.get("source_provider") == "avdb", it_aaa)
check("BBB-002 标记 source_provider=ltxlib", it_bbb.get("source_provider") == "ltxlib" and it_bbb.get("source_section") == "LTXLib", it_bbb)

# 2) 单库开关关闭的 lib2：即使 avdb 无资源也不请求 ltxlib
FAKE_LIB.reset()
scan_lib2 = ltx.run_library_task("lib2", trigger="manual", dry_run=False, mode="full", auto_submit=False)
check("单库关闭兜底时仅命中 avdb 1 个", scan_lib2["ok"] and scan_lib2["found"] == 1, scan_lib2)
check("单库关闭兜底时零次请求 ltxlib", len(FAKE_LIB.calls) == 0, FAKE_LIB.calls)


print("\n=== F. 真实下载闭环、模拟运行与熔断 ===")
# BBB-002 刚被 lib2（关闭兜底）扫描过，先确认手动下载尊重单库关闭开关
FAKE_LIB.reset()
lib2_dl = ltx.download_by_fanhao("BBB-002", dry_run=False)
check("单库关闭兜底时手动下载不请求 ltxlib", not lib2_dl["ok"] and len(FAKE_LIB.calls) == 0, lib2_dl)

# 将 BBB-002 切回开启兜底的 lib1
ltx_store.upsert_item("BBB-002", library_id="lib1", library_name="库1")

# 模拟运行不耗配额
FAKE_LIB.reset()
FakeCD2.calls = []
FAKE_LIB.add(
    "GET",
    "/movie/BBB-002",
    lambda _u, _kw: Resp(200, text=init_html({"gated": False, "firstPage": {"items": [{"code": "BBB-002", "title_zh": "BBB 兜底", "hasLink": True, "linkType": "ed2k", "size": 5 * 1024**3}]}})),
)
dry_res = ltx.download_by_fanhao("BBB-002", dry_run=True)
check("模拟下载返回 ok 且 provider=ltxlib", dry_res["ok"] and dry_res.get("dry_run") and dry_res.get("provider") == "ltxlib", dry_res)
check("模拟下载不调 trawl 不推 CD2", FAKE_LIB.count("POST", "/sessions") == 0 and not FakeCD2.calls)

# 真实下载：avdb 无 -> 阶段 A -> trawl 取链 -> CD2 离线提交
FAKE_LIB.reset()
FakeCD2.calls = []
FAKE_LIB.add(
    "GET",
    "/movie/BBB-002",
    lambda _u, _kw: Resp(200, text=init_html({"gated": False, "firstPage": {"items": [{"code": "BBB-002", "title_zh": "BBB 兜底", "hasLink": True, "linkType": "ed2k", "size": 5 * 1024**3}]}})),
)
FAKE_LIB.add(
    "POST",
    "/sessions/sid-dl/eval",
    lambda _u, _kw: Resp(200, {"value": json.dumps({"hasGate": False, "hasTurnstile": False})})
    if FAKE_LIB.count("POST", "/sessions/sid-dl/eval") == 1
    else Resp(200, {"value": json.dumps({"ok": True, "link": "ed2k://|file|BBB-002.mp4|5368709120|AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA|/", "title": "BBB-002.mp4"})}),
)
FAKE_LIB.add("POST", "/sessions", lambda _u, _kw: Resp(201, {"id": "sid-dl"}))
FAKE_LIB.add("POST", "/scrape", lambda _u, _kw: Resp(200, {"statusCode": 200}))
FAKE_LIB.add("DELETE", "/sessions/sid-dl", lambda _u, _kw: Resp(200, {"status": "ok"}))
real_dl = ltx.download_by_fanhao("BBB-002", dry_run=False)
check("真实下载兜底提交 CD2 成功", real_dl["ok"] and real_dl.get("provider") == "ltxlib" and len(FakeCD2.calls) == 1, (real_dl, FakeCD2.calls))
check("CD2 收到目标离线目录", FakeCD2.calls[0]["to"] == "/115open/9KG/LTXFallback", FakeCD2.calls[0])
check("状态落盘 download_state=submitted", ltx_store.get_item("BBB-002").get("download_state") == "submitted")

# 熔断测试：定时扫描遇到首个编号 Cookie 过期，后续编号直接跳过 ltxlib
FAKE_LTX.reset()
FAKE_LIB.reset()
FAKE_LTX.add(
    "GET",
    "/Items",
    lambda _u, _kw: Resp(
        200,
        {
            "Items": [
                {"Id": "10", "Name": "CCC-001", "Path": "/media/CCC-001.mp4"},
                {"Id": "11", "Name": "CCC-002", "Path": "/media/CCC-002.mp4"},
            ]
        },
    ),
)
FAKE_LTX.add("POST", "/api/v1/articles/search", lambda _u, _kw: Resp(200, {"data": []}))
FAKE_LIB.add("GET", "/movie/", lambda _u, _kw: Resp(200, text=init_html({"gated": True, "firstPage": {"items": []}})))
cb_res = ltx.run_library_task("lib1", trigger="schedule", dry_run=False, mode="full", auto_submit=True)
check("触发熔断后仅向 ltxlib 发起 1 次请求", cb_res["ok"] and FAKE_LIB.count("GET", "/movie/") == 1, FAKE_LIB.calls)


print("\n=== G. API 脱敏保存、自检与前端检查 ===")
reset_all()
app = create_app()
client = app.test_client()
cookie_val = make_cookie()
r_save = client.post(
    "/api/ltx/config",
    json={
        "EMBY_BASE": "http://emby.test",
        "EMBY_KEY": "e-key-123456",
        "AVDB_BASE": "http://avdb.test",
        "AVDB_TOKEN": "a-tok-123456",
        "LTXLIB_FALLBACK_ENABLED": True,
        "LTXLIB_COOKIE": cookie_val,
        "TRAWL_BASE": "http://trawl.test:8191",
        "TRAWL_API_KEY": "trawl-secret-9999",
        "LTXLIB_CD2_OFFLINE_DIR": "/115open/洗版",
    },
)
d_save = r_save.get_json() or {}
check("POST /api/ltx/config 保存成功", r_save.status_code == 200 and d_save.get("ok"), d_save)
check("返回 Cookie 与 Trawl Key 已打码", d_save["config"]["LTXLIB_COOKIE"].startswith("*") and cookie_val not in json.dumps(d_save), d_save["config"]["LTXLIB_COOKIE"])
check("返回包含 ltxlib_cookie_info", (d_save.get("ltxlib_cookie_info") or {}).get("status") == "ok", d_save.get("ltxlib_cookie_info"))

# 再次提交空/打码串保留旧值
r_keep = client.post("/api/ltx/config", json={"LTXLIB_COOKIE": d_save["config"]["LTXLIB_COOKIE"], "TRAWL_API_KEY": ""})
check("留空/打码保存保留原 Cookie 和 Key", r_keep.status_code == 200 and ltx_store.current_ltx_config()["LTXLIB_COOKIE"] == cookie_val and ltx_store.current_ltx_config()["TRAWL_API_KEY"] == "trawl-secret-9999")

# 自检接口
FAKE_LTX.reset()
FAKE_LIB.reset()
FAKE_LTX.add("GET", "/Library/MediaFolders", lambda _u, _kw: Resp(200, {"Items": []}))
FAKE_LTX.add("POST", "/api/v1/articles/search", lambda _u, _kw: Resp(200, {"data": []}))
FAKE_LIB.add("GET", "http://trawl.test:8191/health", lambda _u, _kw: Resp(200, {"status": "ok", "pool": {"available": 2, "total": 3}}))
FAKE_LIB.add("GET", "/movie/SNIS-614", lambda _u, _kw: Resp(200, text=init_html({"gated": False, "firstPage": {"items": [{"code": "SNIS-614", "hasLink": True, "linkType": "ed2k", "size": 9 * 1024**3}]}})))
r_st = client.post("/api/ltx/selftest", json={"LTXLIB_CD2_BASE": "http://cd2.test:19798"})
d_st = (r_st.get_json() or {}).get("result") or {}
check("selftest 返回 ltxlib 全部通过", d_st.get("ltxlib", {}).get("ok") is True, d_st.get("ltxlib"))

# 前端 DOM 存在性
html = client.get("/").get_data(as_text=True)
check("HTML 含 LTXLib 总开关与字段", all(tok in html for tok in ('id="ltx-ltxlib-enabled"', 'id="ltx-ltxlib-cookie"', 'id="ltx-trawl-base"', 'id="ltx-ltxlib-cd2-dir"', 'id="ltx-ltxlib-cookie-badge"')))
check("HTML 进度条数量仍为 3", html.count('class="progress"') == 3, html.count('class="progress"'))

# 老配置无损迁移
old_lib = ltx_store.normalize_library({"id": "legacy", "name": "旧库", "enabled": True})
check("老媒体库配置默认开启 ltxlib_fallback", old_lib["ltxlib_fallback"] is True, old_lib)

shutil.rmtree(TMP, ignore_errors=True)
print(f"\n结果: {_ok} 通过, {_fail} 失败")
sys.exit(1 if _fail else 0)
