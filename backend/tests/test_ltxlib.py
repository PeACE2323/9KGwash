"""LTXLib（ltxlib.dpdns.org）兜底来源单元测试。

全程 Mock HTTP 与 CD2，不包含真实 Cookie，不访问外网或内网服务。
覆盖：
  A. Cookie 白名单提取与 ltx_pass 到期时间/剩余天数解析
  B. 阶段 A 轻量元数据探测（已确认命中/未收录/待补/作品级 pending/资源级 linkPending/多资源混合过滤/gated/429）
  C. 阶段 B 直连 ECDH P-256 + HKDF-SHA256 + AES-256-GCM 领链（+json/+bin × identity/gzip、会话复用、428 重协商、403 verify、429 dailyQuotaExceeded、resourceId 透传、明文 direct_link 短路）
  D. CD2 配置解析（自动复用频道投稿 CD2 / 独立覆盖）与离线提交
  E. 开关组合（全局总开关 × 单媒体库开关）与严格 avdb 优先原则
  F. 扫描阶段与模拟运行绝不调领链；自动补全与手动下载走完整兜底闭环与熔断
  G. API 脱敏保存、老配置移除 Trawl 无损兼容、自检接口（site + session + cd2）与前端 DOM 检查
"""

from __future__ import annotations

import base64
import gzip
import json
import os
import shutil
import struct
import sys
import time

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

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


def make_cookie(exp_sec: float | None = None, with_user: bool = True, extra: str = "cf_clearance=SHOULD_DROP") -> str:
    ts_ms = int((exp_sec if exp_sec is not None else time.time() + 5 * 86400) * 1000)
    parts = ["ltx_c=fakeclient123", f"ltx_pass=fakeid.{ts_ms}.fakesig"]
    if extra:
        parts.append(extra)
    if with_user:
        parts.append("ltx_u=fakeuser.fakesig")
    return "; ".join(parts)


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64u_dec(text: str) -> bytes:
    pad = "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode((text + pad).encode("ascii"))


class Resp:
    def __init__(self, status=200, payload=None, text="", content=None, headers=None):
        self.status_code = status
        self._p = payload
        if content is not None:
            self.content = content
            self.text = ""
        else:
            self.text = text if text else (json.dumps(payload, ensure_ascii=False) if payload is not None else "")
            self.content = self.text.encode("utf-8")
        self.headers = headers or (
            {"Content-Type": "application/json"} if payload is not None else {"Content-Type": "text/html"}
        )

    def json(self):
        if self._p is None:
            return json.loads(self.text)
        return self._p


class FakeCryptoServer:
    """模拟 LTXLib 的 ECDH P-256 + HKDF-SHA256 + AES-256-GCM 服务端。"""

    def __init__(self):
        self.sessions: dict[str, bytes] = {}
        self.session_cookies: dict[str, str] = {}
        self.require_session_cookie = False
        self.session_counter = 0

    def handle_session(self, kw: dict, *, set_cookie: bool = False) -> Resp:
        body = kw.get("json") or {}
        cli_pub_bytes = b64u_dec(body["publicKey"])
        cli_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), cli_pub_bytes)
        srv_priv = ec.generate_private_key(ec.SECP256R1())
        srv_pub_bytes = srv_priv.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
        salt = os.urandom(32)
        self.session_counter += 1
        sid = f"srv-sid-{self.session_counter}"
        shared = srv_priv.exchange(ec.ECDH(), cli_pub)
        aes_key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=salt,
            info=f"ltx-api-response-v1:{sid}".encode("utf-8"),
        ).derive(shared)
        self.sessions[sid] = aes_key
        headers = {"Content-Type": "application/json"}
        if set_cookie:
            cs_val = f"cs-{self.session_counter}"
            self.session_cookies[sid] = cs_val
            headers["Set-Cookie"] = f"ltx_cs={cs_val}; Path=/; HttpOnly; Secure; SameSite=Lax"
        return Resp(
            200,
            {
                "v": 1,
                "sid": sid,
                "publicKey": b64u(srv_pub_bytes),
                "salt": b64u(salt),
                "expiresAt": int((time.time() + 600) * 1000),
                "capabilities": {"transportFormats": ["bin-v2"]},
            },
            headers=headers,
        )

    def encrypt_response(
        self,
        kw: dict,
        payload: dict,
        *,
        status: int = 200,
        fmt: str = "json",
        encoding: str = "identity",
        method: str = "POST",
        path: str = "/api/resources/claim",
    ) -> Resp:
        headers = kw.get("headers") or {}
        sid = headers["X-LTX-Session"]
        rid = headers["X-LTX-Request"]
        if self.require_session_cookie or sid in self.session_cookies:
            expected_cs = self.session_cookies.get(sid, "")
            ck_hdr = headers.get("Cookie") or ""
            if not expected_cs or f"ltx_cs={expected_cs}" not in ck_hdr:
                return Resp(428, {"error": "请重新建立安全会话", "reason": "cryptoSession"})
        aes_key = self.sessions[sid]
        plain = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if encoding == "gzip":
            plain = gzip.compress(plain)
        iv = os.urandom(12)
        aad = json.dumps(
            ["ltx-api-response-v1", sid, rid, method.upper(), path, status, encoding],
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        ct = AESGCM(aes_key).encrypt(iv, plain, aad)
        if fmt == "json":
            env = {"v": 1, "sid": sid, "rid": rid, "encoding": encoding, "iv": b64u(iv), "body": b64u(ct)}
            return Resp(status, payload=env, headers={"Content-Type": "application/vnd.ltx.encrypted+json"})
        sid_b = sid.encode("utf-8")
        rid_b = rid.encode("utf-8")
        enc_byte = 1 if encoding == "gzip" else 0
        raw = bytes([2, enc_byte]) + iv + struct.pack(">HH", len(sid_b), len(rid_b)) + sid_b + rid_b + ct
        return Resp(status, content=raw, headers={"Content-Type": "application/vnd.ltx.encrypted+bin"})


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
        "<!doctype html><html><body>"
        f'<script type="application/json" id="__LTX_INIT__">{json.dumps(payload, ensure_ascii=False)}</script>'
        "</body></html>"
    )


FAKE_LTX = FakeHTTP()
FAKE_LIB = FakeHTTP()
CRYPTO_SRV = FakeCryptoServer()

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
    CRYPTO_SRV.sessions.clear()
    CRYPTO_SRV.session_cookies.clear()
    CRYPTO_SRV.require_session_cookie = False
    CRYPTO_SRV.session_counter = 0
    ltxlib_client.clear_crypto_sessions()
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
ck_extra = ltxlib_client.parse_cookie_dict(
    raw_ok + "; ltx_cs=sess1; __Host-ltx_bind=bind2; __cf_bm=dropme"
)
check(
    "保留新增 ltx_* 与 __Host-ltx_* 并剥离 cf_clearance/__cf_bm",
    set(ck_extra.keys()) == {"ltx_c", "ltx_pass", "ltx_u", "ltx_cs", "__Host-ltx_bind"},
    ck_extra,
)
check("已移除 trawl_cookies 辅助函数", not hasattr(ltxlib_client, "trawl_cookies"))

info_ok = ltxlib_client.parse_cookie_info(raw_ok, now=NOW_TS)
check("有效 Cookie 状态为 ok", info_ok["status"] == "ok" and info_ok["remaining_days"] == 5.0, info_ok)
info_exp = ltxlib_client.parse_cookie_info(make_cookie(exp_sec=NOW_TS - 10), now=NOW_TS)
check("过期 Cookie 状态为 expired", info_exp["status"] == "expired", info_exp)
info_soon = ltxlib_client.parse_cookie_info(make_cookie(exp_sec=NOW_TS + 6 * 3600), now=NOW_TS)
check("即将过期 Cookie 状态为 expiring", info_soon["status"] == "expiring", info_soon)
info_miss = ltxlib_client.parse_cookie_info("")
check("空 Cookie 状态为 missing", info_miss["status"] == "missing", info_miss)


print("\n=== B. 阶段 A 轻量探测（仅保留已确认资源） ===")
reset_all()
cfg = base_ltx_cfg()
FAKE_LIB.add(
    "GET",
    "https://ltxlib.test/movie/SNIS-614",
    lambda _u, _kw: Resp(
        200,
        text=init_html(
            {
                "gated": False,
                "firstPage": {
                    "items": [
                        {
                            "code": "SNIS-614",
                            "title_zh": "测试中文片名",
                            "pending": False,
                            "linkPending": False,
                            "hasLink": True,
                            "linkId": "res-main",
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
check("阶段 A 命中已确认资源并提取 linkId", r_hit["ok"] and r_hit["found"] and r_hit["size_label"] == "10.00 GB" and r_hit["resource_id"] == "res-main", r_hit)
check("阶段 A 不访问 /api/export 蜜罐", FAKE_LIB.count("GET", "/api/export") == 0)

# 作品级 pending=True 必须跳过
FAKE_LIB.reset()
FAKE_LIB.add(
    "GET",
    "/movie/PEND-001",
    lambda _u, _kw: Resp(
        200,
        text=init_html(
            {
                "gated": False,
                "firstPage": {"items": [{"code": "PEND-001", "pending": True, "hasLink": True, "linkType": "ed2k"}]},
            }
        ),
    ),
)
r_pend_item = ltxlib_client.lookup_fanhao(cfg, "PEND-001")
check("作品级 pending=True 被过滤", r_pend_item["ok"] and not r_pend_item["found"] and r_pend_item.get("skipped_pending") is True, r_pend_item)

# 资源级 linkPending=True 必须跳过
FAKE_LIB.reset()
FAKE_LIB.add(
    "GET",
    "/movie/PEND-002",
    lambda _u, _kw: Resp(
        200,
        text=init_html(
            {
                "gated": False,
                "firstPage": {"items": [{"code": "PEND-002", "pending": False, "linkPending": True, "hasLink": True, "linkType": "ed2k"}]},
            }
        ),
    ),
)
r_pend_link = ltxlib_client.lookup_fanhao(cfg, "PEND-002")
check("资源级 linkPending=True 被过滤", r_pend_link["ok"] and not r_pend_link["found"] and r_pend_link.get("skipped_pending") is True, r_pend_link)

# 多资源混合：跳过 pending 子资源，精准选中已确认子资源并保留其 id
FAKE_LIB.reset()
FAKE_LIB.add(
    "GET",
    "/movie/MULTI-001",
    lambda _u, _kw: Resp(
        200,
        text=init_html(
            {
                "gated": False,
                "firstPage": {
                    "items": [
                        {
                            "code": "MULTI-001",
                            "pending": False,
                            "resources": [
                                {"id": "r-pend", "pending": True, "type": "ed2k", "size": 9 * 1024**3},
                                {"id": "r-ok", "pending": False, "type": "ed2k", "size": 12 * 1024**3, "name": "MULTI-001.mp4"},
                            ],
                        }
                    ]
                },
            }
        ),
    ),
)
r_multi = ltxlib_client.lookup_fanhao(cfg, "MULTI-001")
check("多资源混合精准选中已确认子资源", r_multi["ok"] and r_multi["found"] and r_multi["resource_id"] == "r-ok" and r_multi["size_label"] == "12.00 GB", r_multi)

# 多资源全部待确认 -> 未命中
FAKE_LIB.reset()
FAKE_LIB.add(
    "GET",
    "/movie/MULTI-002",
    lambda _u, _kw: Resp(
        200,
        text=init_html(
            {
                "gated": False,
                "firstPage": {
                    "items": [
                        {
                            "code": "MULTI-002",
                            "pending": False,
                            "resources": [
                                {"id": "r-p1", "pending": True, "type": "ed2k"},
                                {"id": "r-p2", "pending": True, "type": "magnet"},
                            ],
                        }
                    ]
                },
            }
        ),
    ),
)
r_multi_all_p = ltxlib_client.lookup_fanhao(cfg, "MULTI-002")
check("多资源全部 pending 时判定未命中", r_multi_all_p["ok"] and not r_multi_all_p["found"] and r_multi_all_p.get("skipped_pending") is True, r_multi_all_p)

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


print("\n=== C. 阶段 B 直连 ECDH + AES-256-GCM 领链 ===")
raw_ed2k = "ed2k://|file|SSNI-644.mp4 LTX|11590455685|EB60F900D952A855C403C81111111111|/"
opt_ed2k = "ed2k://|file|SSNI-644.mp4|11590455685|EB60F900D952A855C403C81111111111|/"

# 1) 测试 4 种组合：(+json / +bin) × (identity / gzip)
for fmt in ("json", "bin"):
    for enc in ("identity", "gzip"):
        reset_all()
        FAKE_LIB.add("POST", "/api/crypto/session", lambda _u, kw: CRYPTO_SRV.handle_session(kw))

        def _claim_fn(_u, kw, _fmt=fmt, _enc=enc):
            items = (kw.get("json") or {}).get("items") or []
            return CRYPTO_SRV.encrypt_response(
                kw,
                {
                    "results": [{"code": items[0]["code"], "resourceId": items[0].get("resourceId", ""), "link": raw_ed2k, "name": "SSNI-644.mp4"}],
                    "quota": {"limit": 60, "remaining": 59},
                },
                fmt=_fmt,
                encoding=_enc,
            )

        FAKE_LIB.add("POST", "/api/resources/claim", _claim_fn)
        res_c = ltxlib_client.claim_link(cfg, "SSNI-644", resource_id="r-ok")
        check(
            f"加密领链 {fmt}/{enc} 成功并优化 ED2K 与透传 resourceId",
            res_c["ok"]
            and res_c["link"] == opt_ed2k
            and (res_c.get("quota") or {}).get("remaining") == 59
            and any((c.get("json") or {}).get("items") == [{"code": "SSNI-644", "resourceId": "r-ok"}] for c in FAKE_LIB.calls if "/api/resources/claim" in c["url"]),
            res_c,
        )

# 2) 会话缓存复用：连续 2 次领链只协商 1 次 /api/crypto/session
res_c2 = ltxlib_client.claim_link(cfg, "SSNI-644", resource_id="r-ok")
check("加密会话复用不重复协商", res_c2["ok"] and FAKE_LIB.count("POST", "/api/crypto/session") == 1, FAKE_LIB.calls)

# 3) 428 cryptoSession 自动清除缓存并重协商重试成功
reset_all()
FAKE_LIB.add("POST", "/api/crypto/session", lambda _u, kw: CRYPTO_SRV.handle_session(kw))
_claim_try = [0]


def _claim_428(_u, kw):
    _claim_try[0] += 1
    if _claim_try[0] == 1:
        return Resp(428, {"reason": "cryptoSession"})
    return CRYPTO_SRV.encrypt_response(kw, {"results": [{"code": "RETRY-01", "link": "magnet:?xt=urn:btih:1234567890ABCDEF1234567890ABCDEF12345678"}]})


FAKE_LIB.add("POST", "/api/resources/claim", _claim_428)
res_428 = ltxlib_client.claim_link(cfg, "RETRY-01")
check("428 cryptoSession 自动重协商重试成功", res_428["ok"] and res_428["link_type"] == "magnet" and FAKE_LIB.count("POST", "/api/crypto/session") == 2, (res_428, FAKE_LIB.calls))

# 4) 403 reason=verify -> turnstile 熔断（绝不绕过）
reset_all()
FAKE_LIB.add("POST", "/api/crypto/session", lambda _u, _kw: Resp(403, {"error": "请先完成人机验证", "reason": "verify", "sitekey": "0xFAKE"}))
res_ts = ltxlib_client.claim_link(cfg, "SSNI-644")
check("403 reason=verify 返回 turnstile 熔断", not res_ts["ok"] and res_ts["error_kind"] == "turnstile", res_ts)

# 5) 429 dailyQuotaExceeded -> quota_exceeded 熔断
reset_all()
FAKE_LIB.add("POST", "/api/crypto/session", lambda _u, kw: CRYPTO_SRV.handle_session(kw))
FAKE_LIB.add("POST", "/api/resources/claim", lambda _u, _kw: Resp(429, {"reason": "dailyQuotaExceeded", "error": "今日配额已用尽", "quota": {"limit": 60, "remaining": 0}}))
res_q = ltxlib_client.claim_link(cfg, "SSNI-644")
check("429 dailyQuotaExceeded 返回 quota_exceeded 熔断", not res_q["ok"] and res_q["error_kind"] == "quota_exceeded" and "60" in res_q["error"], res_q)

# 6) direct_link 明文短路：零 API 请求
reset_all()
res_direct = ltxlib_client.claim_link(cfg, "SSNI-644", direct_link=raw_ed2k)
check("direct_link 明文短路不发 HTTP 请求", res_direct["ok"] and res_direct["link"] == opt_ed2k and not FAKE_LIB.calls, (res_direct, FAKE_LIB.calls))

# 7) 服务端 Set-Cookie 下发安全会话 Cookie，领链必须自动透传
reset_all()
CRYPTO_SRV.require_session_cookie = True
FAKE_LIB.add("POST", "/api/crypto/session", lambda _u, kw: CRYPTO_SRV.handle_session(kw, set_cookie=True))
FAKE_LIB.add(
    "POST",
    "/api/resources/claim",
    lambda _u, kw: CRYPTO_SRV.encrypt_response(
        kw,
        {"results": [{"code": "CK-001", "link": raw_ed2k, "name": "CK-001.mp4"}]},
    ),
)
res_ck = ltxlib_client.claim_link(cfg, "CK-001")
check("自动透传 /api/crypto/session 下发的 Set-Cookie 并领链成功", res_ck["ok"] and res_ck["link"] == opt_ed2k, res_ck)

# 8) 验证真实 requests.Session 构造助手的 host-only Cookie 注入与 Set-Cookie 更新无重复
import requests as real_requests  # noqa: E402
from email.message import Message as EmailMessage  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from requests.cookies import extract_cookies_to_jar  # noqa: E402

orig_req_mod = ltxlib_client.requests
try:
    ltxlib_client.requests = real_requests
    hs = ltxlib_client._build_http_session("https://ltxlib.dpdns.org", {"ltx_c": "old_c", "ltx_pass": "p1"})
    req1 = real_requests.Request("POST", "https://ltxlib.dpdns.org/api/crypto/session").prepare()
    req1.prepare_cookies(hs.cookies)
    msg = EmailMessage()
    msg.add_header("Set-Cookie", "ltx_c=new_c; Path=/; HttpOnly; Secure; SameSite=Lax")
    msg.add_header("Set-Cookie", "__Host-ltx_cs=sealed123; Path=/; HttpOnly; Secure; SameSite=Lax")
    extract_cookies_to_jar(hs.cookies, req1, SimpleNamespace(_original_response=SimpleNamespace(msg=msg)))
    req2 = real_requests.Request("POST", "https://ltxlib.dpdns.org/api/resources/claim").prepare()
    req2.prepare_cookies(hs.cookies)
    ck_after = req2.headers.get("Cookie") or ""
    check(
        "真实 requests.Session host-only Cookie 更新无重复且接收 __Host-*",
        "ltx_c=new_c" in ck_after and "old_c" not in ck_after and "__Host-ltx_cs=sealed123" in ck_after and "ltx_pass=p1" in ck_after,
        ck_after,
    )
    hs.close()
finally:
    ltxlib_client.requests = orig_req_mod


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
                        {
                            "code": "BBB-002",
                            "title_zh": "BBB 兜底",
                            "pending": False,
                            "resources": [
                                {"id": "r-p", "pending": True, "type": "ed2k"},
                                {"id": "r-confirmed", "pending": False, "type": "ed2k", "size": 5 * 1024**3},
                            ],
                        }
                    ]
                },
            }
        ),
    )
    if "BBB-002" in u
    else Resp(404, text=""),
)

# 1) 手动扫描：avdb 有 AAA-001 绝不查 ltxlib；BBB-002 走阶段 A，绝不调用领链接口
scan_res = ltx.run_library_task("lib1", trigger="manual", dry_run=False, mode="full", auto_submit=False)
check("手动扫描找到 2 个（1 avdb + 1 ltxlib）", scan_res["ok"] and scan_res["found"] == 2 and scan_res["submitted"] == 0, scan_res)
check("avdb 命中的 AAA-001 绝不请求 ltxlib", FAKE_LIB.count("GET", "/movie/AAA-001") == 0)
check("avdb 未命中的 BBB-002 触发 ltxlib 阶段 A", FAKE_LIB.count("GET", "/movie/BBB-002") == 1)
check("手动扫描绝不调用加密领链", FAKE_LIB.count("POST", "/api/resources/claim") == 0 and FAKE_LIB.count("POST", "/api/crypto/session") == 0)
it_aaa = ltx_store.get_item("AAA-001")
it_bbb = ltx_store.get_item("BBB-002")
check("AAA-001 标记 source_provider=avdb", it_aaa.get("source_provider") == "avdb", it_aaa)
check("BBB-002 标记 source_provider=ltxlib", it_bbb.get("source_provider") == "ltxlib" and it_bbb.get("source_section") == "LTXLib", it_bbb)

# 2) 单库开关关闭的 lib2
FAKE_LIB.reset()
scan_lib2 = ltx.run_library_task("lib2", trigger="manual", dry_run=False, mode="full", auto_submit=False)
check("单库关闭兜底时仅命中 avdb 1 个", scan_lib2["ok"] and scan_lib2["found"] == 1, scan_lib2)
check("单库关闭兜底时零次请求 ltxlib", len(FAKE_LIB.calls) == 0, FAKE_LIB.calls)


print("\n=== F. 真实下载闭环、模拟运行与熔断 ===")
FAKE_LIB.reset()
lib2_dl = ltx.download_by_fanhao("BBB-002", dry_run=False)
check("单库关闭兜底时手动下载不请求 ltxlib", not lib2_dl["ok"] and len(FAKE_LIB.calls) == 0, lib2_dl)

ltx_store.upsert_item("BBB-002", library_id="lib1", library_name="库1")

# 模拟运行不耗配额
FAKE_LIB.reset()
FakeCD2.calls = []
FAKE_LIB.add(
    "GET",
    "/movie/BBB-002",
    lambda _u, _kw: Resp(
        200,
        text=init_html(
            {
                "gated": False,
                "firstPage": {
                    "items": [
                        {
                            "code": "BBB-002",
                            "title_zh": "BBB 兜底",
                            "pending": False,
                            "resources": [
                                {"id": "r-p", "pending": True, "type": "ed2k"},
                                {"id": "r-confirmed", "pending": False, "type": "ed2k", "size": 5 * 1024**3},
                            ],
                        }
                    ]
                },
            }
        ),
    ),
)
dry_res = ltx.download_by_fanhao("BBB-002", dry_run=True)
check("模拟下载返回 ok 且 provider=ltxlib", dry_res["ok"] and dry_res.get("dry_run") and dry_res.get("provider") == "ltxlib", dry_res)
check("模拟下载不调领链不推 CD2", FAKE_LIB.count("POST", "/api/resources/claim") == 0 and not FakeCD2.calls)

# 真实下载：avdb 无 -> 阶段 A 选中已确认 r-confirmed -> 加密领链透传 resourceId -> CD2 离线提交
FAKE_LIB.reset()
CRYPTO_SRV.sessions.clear()
ltxlib_client.clear_crypto_sessions()
FakeCD2.calls = []
FAKE_LIB.add(
    "GET",
    "/movie/BBB-002",
    lambda _u, _kw: Resp(
        200,
        text=init_html(
            {
                "gated": False,
                "firstPage": {
                    "items": [
                        {
                            "code": "BBB-002",
                            "title_zh": "BBB 兜底",
                            "pending": False,
                            "resources": [
                                {"id": "r-p", "pending": True, "type": "ed2k"},
                                {"id": "r-confirmed", "pending": False, "type": "ed2k", "size": 5 * 1024**3},
                            ],
                        }
                    ]
                },
            }
        ),
    ),
)
FAKE_LIB.add("POST", "/api/crypto/session", lambda _u, kw: CRYPTO_SRV.handle_session(kw))
FAKE_LIB.add(
    "POST",
    "/api/resources/claim",
    lambda _u, kw: CRYPTO_SRV.encrypt_response(
        kw,
        {"results": [{"code": "BBB-002", "resourceId": "r-confirmed", "link": "ed2k://|file|BBB-002.mp4|5368709120|AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA|/", "name": "BBB-002.mp4"}]},
    ),
)
real_dl = ltx.download_by_fanhao("BBB-002", dry_run=False)
check("真实下载兜底提交 CD2 成功", real_dl["ok"] and real_dl.get("provider") == "ltxlib" and len(FakeCD2.calls) == 1, (real_dl, FakeCD2.calls))
check(
    "真实下载阶段 B 精确透传已确认 resourceId",
    any((c.get("json") or {}).get("items") == [{"code": "BBB-002", "resourceId": "r-confirmed"}] for c in FAKE_LIB.calls if "/api/resources/claim" in c["url"]),
    FAKE_LIB.calls,
)
check("CD2 收到目标离线目录", FakeCD2.calls[0]["to"] == "/115open/9KG/LTXFallback", FakeCD2.calls[0])
check("状态落盘 download_state=submitted", ltx_store.get_item("BBB-002").get("download_state") == "submitted")

# 熔断测试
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


print("\n=== G. API 脱敏保存、老配置无损兼容、自检与前端检查 ===")
reset_all()
app = create_app()
client = app.test_client()
cookie_val = make_cookie()

# 老配置含 TRAWL_BASE / TRAWL_API_KEY 自动忽略不报错
legacy_cfg = ltx_store.normalize_ltx_config(
    {"TRAWL_BASE": "http://old-trawl:8191", "TRAWL_API_KEY": "old-key", "LTXLIB_FALLBACK_ENABLED": True}
)
check("normalize_ltx_config 自动丢弃旧 Trawl 字段", "TRAWL_BASE" not in legacy_cfg and "TRAWL_API_KEY" not in legacy_cfg, legacy_cfg)

r_save = client.post(
    "/api/ltx/config",
    json={
        "EMBY_BASE": "http://emby.test",
        "EMBY_KEY": "e-key-123456",
        "AVDB_BASE": "http://avdb.test",
        "AVDB_TOKEN": "a-tok-123456",
        "LTXLIB_FALLBACK_ENABLED": True,
        "LTXLIB_COOKIE": cookie_val,
        "LTXLIB_CD2_OFFLINE_DIR": "/115open/洗版",
    },
)
d_save = r_save.get_json() or {}
check("POST /api/ltx/config 保存成功且不含 Trawl 字段", r_save.status_code == 200 and d_save.get("ok") and "TRAWL_BASE" not in d_save["config"] and "TRAWL_API_KEY" not in d_save["config"], d_save)
check("返回 Cookie 已打码", d_save["config"]["LTXLIB_COOKIE"].startswith("*") and cookie_val not in json.dumps(d_save), d_save["config"]["LTXLIB_COOKIE"])
check("返回包含 ltxlib_cookie_info", (d_save.get("ltxlib_cookie_info") or {}).get("status") == "ok", d_save.get("ltxlib_cookie_info"))

r_keep = client.post("/api/ltx/config", json={"LTXLIB_COOKIE": d_save["config"]["LTXLIB_COOKIE"]})
check("留空/打码保存保留原 Cookie", r_keep.status_code == 200 and ltx_store.current_ltx_config()["LTXLIB_COOKIE"] == cookie_val)

# 自检接口：校验 site + session（握手 + /api/auth/me 端到端解密） + cd2（不再请求 trawl）
FAKE_LTX.reset()
FAKE_LIB.reset()
CRYPTO_SRV.sessions.clear()
CRYPTO_SRV.session_cookies.clear()
ltxlib_client.clear_crypto_sessions()
FAKE_LTX.add("GET", "/Library/MediaFolders", lambda _u, _kw: Resp(200, {"Items": []}))
FAKE_LTX.add("POST", "/api/v1/articles/search", lambda _u, _kw: Resp(200, {"data": []}))
FAKE_LIB.add("GET", "/movie/SNIS-614", lambda _u, _kw: Resp(200, text=init_html({"gated": False, "firstPage": {"items": [{"code": "SNIS-614", "pending": False, "linkPending": False, "hasLink": True, "linkType": "ed2k", "size": 9 * 1024**3}]}})))
FAKE_LIB.add("POST", "/api/crypto/session", lambda _u, kw: CRYPTO_SRV.handle_session(kw, set_cookie=True))
FAKE_LIB.add("GET", "/api/auth/me", lambda _u, kw: CRYPTO_SRV.encrypt_response(kw, {"authenticated": True}, method="GET", path="/api/auth/me"))
r_st = client.post("/api/ltx/selftest", json={"LTXLIB_CD2_BASE": "http://cd2.test:19798"})
d_st = (r_st.get_json() or {}).get("result") or {}
check(
    "selftest 返回 ltxlib 全部通过（site + session verified + cd2，无 trawl）",
    d_st.get("ltxlib", {}).get("ok") is True
    and d_st["ltxlib"]["session"]["ok"] is True
    and d_st["ltxlib"]["session"].get("verified") is True
    and "trawl" not in d_st["ltxlib"],
    d_st.get("ltxlib"),
)

# 自检负面用例：握手 200 但 /api/auth/me 返回 428 cryptoSession -> 必须判定 session 失败
FAKE_LIB.reset()
CRYPTO_SRV.sessions.clear()
CRYPTO_SRV.session_cookies.clear()
ltxlib_client.clear_crypto_sessions()
FAKE_LIB.add("GET", "/movie/SNIS-614", lambda _u, _kw: Resp(200, text=init_html({"gated": False, "firstPage": {"items": [{"code": "SNIS-614", "pending": False, "linkPending": False, "hasLink": True, "linkType": "ed2k", "size": 9 * 1024**3}]}})))
FAKE_LIB.add("POST", "/api/crypto/session", lambda _u, kw: CRYPTO_SRV.handle_session(kw))
FAKE_LIB.add("GET", "/api/auth/me", lambda _u, _kw: Resp(428, {"error": "请重新建立安全会话", "reason": "cryptoSession"}))
r_st_bad = client.post("/api/ltx/selftest", json={"LTXLIB_CD2_BASE": "http://cd2.test:19798"})
d_st_bad = (r_st_bad.get_json() or {}).get("result") or {}
check(
    "selftest 在 /api/auth/me 返回 428 时准确判定 session 失败",
    d_st_bad.get("ltxlib", {}).get("ok") is False
    and d_st_bad["ltxlib"]["session"]["ok"] is False
    and "请重新建立安全会话" in d_st_bad["ltxlib"]["session"]["error"],
    d_st_bad.get("ltxlib"),
)

# 前端 DOM 检查
html = client.get("/").get_data(as_text=True)
check("HTML 含 LTXLib 总开关与字段", all(tok in html for tok in ('id="ltx-ltxlib-enabled"', 'id="ltx-ltxlib-cookie"', 'id="ltx-ltxlib-cd2-dir"', 'id="ltx-ltxlib-cookie-badge"')))
check("HTML 已移除 Trawl 输入框", 'id="ltx-trawl-base"' not in html and 'id="ltx-trawl-api-key"' not in html)
check("HTML 进度条数量仍为 3", html.count('class="progress"') == 3, html.count('class="progress"'))

# 老配置无损迁移
old_lib = ltx_store.normalize_library({"id": "legacy", "name": "旧库", "enabled": True})
check("老媒体库配置默认开启 ltxlib_fallback", old_lib["ltxlib_fallback"] is True, old_lib)


print("\n=== H. 持久连接复用、瞬时传输重试、代理与网络熔断 ===")
import ssl  # noqa: E402

# 1) 阶段 A 模拟前 2 次抛 ConnectionResetError / SSLEOFError，第 3 次成功
reset_all()
_retry_hits = [0]


def _flaky_movie(_u, _kw):
    _retry_hits[0] += 1
    if _retry_hits[0] == 1:
        raise ConnectionResetError(104, "Connection reset by peer")
    if _retry_hits[0] == 2:
        raise ssl.SSLEOFError(8, "[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol")
    return Resp(
        200,
        text=init_html(
            {
                "gated": False,
                "firstPage": {
                    "items": [
                        {
                            "code": "FLAKY-001",
                            "pending": False,
                            "linkPending": False,
                            "hasLink": True,
                            "linkType": "ed2k",
                            "size": 7 * 1024**3,
                        }
                    ]
                },
            }
        ),
    )


FAKE_LIB.add("GET", "/movie/FLAKY-001", _flaky_movie)
r_flaky = ltxlib_client.lookup_fanhao(base_ltx_cfg(), "FLAKY-001")
check("阶段 A 遇 RST + SSLEOFError 自动重试并恢复", r_flaky["ok"] and r_flaky["found"] and _retry_hits[0] == 3, (r_flaky, _retry_hits))

# 2) 连续 3 次网络异常返回 error_kind=network
reset_all()
_fail_hits = [0]


def _always_rst(_u, _kw):
    _fail_hits[0] += 1
    raise ConnectionResetError(104, "Connection reset by peer")


FAKE_LIB.add("GET", "/movie/RST-001", _always_rst)
r_rst = ltxlib_client.lookup_fanhao(base_ltx_cfg(), "RST-001")
check("阶段 A 连续 3 次网络失败返回 network", (not r_rst["ok"]) and r_rst["error_kind"] == "network" and _fail_hits[0] == 3, (r_rst, _fail_hits))

# 3) 真实 Session 探测连接复用 & 异常后重建
reset_all()
_created_sessions = []


class FakeProbeSession:
    def __init__(self):
        self.headers = {}
        self.proxies = {}
        self.trust_env = True
        self.closed = False
        self.calls = 0
        self.fail_next = False
        _created_sessions.append(self)

    def get(self, url, **kw):
        self.calls += 1
        if self.fail_next:
            self.fail_next = False
            raise ConnectionResetError(104, "Connection reset by peer")
        return Resp(200, text=init_html({"gated": False, "firstPage": {"items": []}}))

    def close(self):
        self.closed = True


class FakeSessionModule:
    Session = FakeProbeSession


orig_req_probe = ltxlib_client.requests
try:
    ltxlib_client.requests = FakeSessionModule
    cfg_px = base_ltx_cfg(LTXLIB_PROXY="socks5://127.0.0.1:7890")
    r_p1 = ltxlib_client.lookup_fanhao(cfg_px, "KEEP-001")
    r_p2 = ltxlib_client.lookup_fanhao(cfg_px, "KEEP-002")
    check(
        "阶段 A 复用同一 Session 并正确应用独立代理",
        r_p1["ok"] and r_p2["ok"] and len(_created_sessions) == 1 and _created_sessions[0].calls == 2 and _created_sessions[0].proxies.get("https") == "socks5://127.0.0.1:7890",
        len(_created_sessions),
    )
    _created_sessions[0].fail_next = True
    r_p3 = ltxlib_client.lookup_fanhao(cfg_px, "KEEP-003")
    check(
        "阶段 A 传输异常后销毁旧 Session 并重建重试成功",
        r_p3["ok"] and len(_created_sessions) == 2 and _created_sessions[0].closed and _created_sessions[1].calls == 1,
        len(_created_sessions),
    )
    cfg_dir = base_ltx_cfg(LTXLIB_PROXY="direct")
    ltxlib_client.lookup_fanhao(cfg_dir, "DIR-001")
    check(
        "LTXLIB_PROXY=direct 强制直连且 trust_env=False",
        len(_created_sessions) == 3 and _created_sessions[2].trust_env is False and not _created_sessions[2].proxies,
        (_created_sessions[2].trust_env, _created_sessions[2].proxies),
    )
finally:
    ltxlib_client.clear_probe_sessions()
    ltxlib_client.requests = orig_req_probe

# 4) 阶段 B 握手与领链瞬时连接重置自动重试恢复
reset_all()
_sess_try = [0]


def _flaky_sess(_u, kw):
    _sess_try[0] += 1
    if _sess_try[0] == 1:
        raise ConnectionResetError(104, "Connection reset by peer")
    return CRYPTO_SRV.handle_session(kw)


_claim_net_try = [0]


def _flaky_claim(_u, kw):
    _claim_net_try[0] += 1
    if _claim_net_try[0] == 1:
        raise ssl.SSLEOFError(8, "[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred")
    return CRYPTO_SRV.encrypt_response(
        kw,
        {"results": [{"code": "NET-001", "link": "ed2k://|file|NET-001.mp4|5368709120|AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA|/", "name": "NET-001.mp4"}]},
    )


FAKE_LIB.add("POST", "/api/crypto/session", _flaky_sess)
FAKE_LIB.add("POST", "/api/resources/claim", _flaky_claim)
r_net_claim = ltxlib_client.claim_link(base_ltx_cfg(), "NET-001")
check("阶段 B 握手与领链遇瞬时异常自动重试恢复", r_net_claim["ok"] and _claim_net_try[0] == 2 and _sess_try[0] >= 3, (r_net_claim, _sess_try, _claim_net_try))

# 5) 代理配置解析优先级 + API/自检脱敏展示
reset_all()
ltx_submit_store.save_submit_config({"PROXY_URL": "http://user:pass@127.0.0.1:7890"})
px_inh, px_inh_src = ltxlib_client.resolve_proxy_config(base_ltx_cfg(LTXLIB_PROXY=""))
check("LTXLIB_PROXY 留空复用频道投稿 PROXY_URL", px_inh_src == "复用频道投稿代理" and px_inh == "http://user:pass@127.0.0.1:7890", (px_inh, px_inh_src))
px_dir, px_dir_src = ltxlib_client.resolve_proxy_config(base_ltx_cfg(LTXLIB_PROXY="direct"))
check("LTXLIB_PROXY=direct 返回强制直连", px_dir_src == "强制直连" and px_dir == "", (px_dir, px_dir_src))
px_own, px_own_src = ltxlib_client.resolve_proxy_config(base_ltx_cfg(LTXLIB_PROXY="socks5://10.0.0.1:1080"))
check("LTXLIB_PROXY 独立填写覆盖", px_own_src == "独立代理" and px_own == "socks5://10.0.0.1:1080", (px_own, px_own_src))
check("代理 URL 认证信息脱敏", "***@" in ltxlib_client._mask_proxy_url(px_inh) and "pass" not in ltxlib_client._mask_proxy_url(px_inh))

FAKE_LTX.reset()
FAKE_LIB.reset()
CRYPTO_SRV.sessions.clear()
ltxlib_client.clear_crypto_sessions()
ltx_store.save_ltx_config(base_ltx_cfg(LTXLIB_PROXY=""))
FAKE_LTX.add("GET", "/Library/MediaFolders", lambda _u, _kw: Resp(200, {"Items": []}))
FAKE_LTX.add("POST", "/api/v1/articles/search", lambda _u, _kw: Resp(200, {"data": []}))
FAKE_LIB.add("GET", "/movie/SNIS-614", lambda _u, _kw: Resp(200, text=init_html({"gated": False, "firstPage": {"items": []}})))
FAKE_LIB.add("POST", "/api/crypto/session", lambda _u, kw: CRYPTO_SRV.handle_session(kw))
FAKE_LIB.add("GET", "/api/auth/me", lambda _u, kw: CRYPTO_SRV.encrypt_response(kw, {"authenticated": True}, method="GET", path="/api/auth/me"))
r_st_px = client.post("/api/ltx/selftest", json={"LTXLIB_CD2_BASE": "http://cd2.test:19798"})
d_st_px = ((r_st_px.get_json() or {}).get("result") or {}).get("ltxlib", {}).get("proxy") or {}
check("selftest 返回脱敏代理信息", d_st_px.get("source") == "复用频道投稿代理" and "***@" in d_st_px.get("url", ""), d_st_px)

# 6) 连续网络失败熔断 & 保留原 source_state=found
reset_all()
ltx_store.clear_state()
ltx_store.save_ltx_config(
    base_ltx_cfg(
        LIBRARIES=[{"id": "lib1", "name": "库1", "enabled": True, "judge": "path", "ltxlib_fallback": True}]
    )
)
for i in range(1, 11):
    ltx_store.upsert_item(
        f"NETF-{i:03d}",
        library_id="lib1",
        library_name="库1",
        is_ltx=False,
        source_state="found" if i == 1 else "none",
    )
FAKE_LTX.add("POST", "/api/v1/articles/search", lambda _u, _kw: Resp(200, {"data": []}))
_tab_net_calls = [0]


def _tab_always_rst(_u, _kw):
    _tab_net_calls[0] += 1
    raise ConnectionResetError(104, "Connection reset by peer")


FAKE_LIB.add("GET", "/movie/", _tab_always_rst)
ltx.run_tab_scan(only="", library_id="lib1", trigger="manual")
check(
    "连续网络失败达阈值后触发本轮熔断不再刷屏",
    _tab_net_calls[0] == ltx.LTXLIB_NET_FAIL_THRESHOLD * 3,
    _tab_net_calls[0],
)
check(
    "原 found 条目遇网络异常不被覆写为 none",
    ltx_store.get_item("NETF-001").get("source_state") == "found",
    ltx_store.get_item("NETF-001"),
)

# 7) 前端代理输入框检查
check("HTML 含 LTXLib 代理输入框", 'id="ltx-ltxlib-proxy"' in html)
js_app_txt = open(os.path.join(BASE, "app", "static", "js", "app.js"), encoding="utf-8").read()
check("app.js 读写 LTXLIB_PROXY", "LTXLIB_PROXY" in js_app_txt and "ltx-ltxlib-proxy" in js_app_txt)


print("\n=== I. Cookie 过期跳过兜底查询与首页提醒 ===")
reset_all()
ltx_store.clear_state()
expired_cookie = make_cookie(exp_sec=time.time() - 3600)
ltx_store.save_ltx_config(
    base_ltx_cfg(
        LTXLIB_FALLBACK_ENABLED=True,
        LTXLIB_COOKIE=expired_cookie,
        LIBRARIES=[{"id": "lib1", "name": "库1", "enabled": True, "judge": "path", "ltxlib_fallback": True}],
    )
)
FAKE_LTX.add("GET", "/Items", lambda _u, _kw: Resp(200, {"Items": [{"Id": "1", "Name": "EXP-001", "Path": "/media/EXP-001.mp4"}]}))
FAKE_LTX.add("POST", "/api/v1/articles/search", lambda _u, _kw: Resp(200, {"data": []}))
ltx.run_library_task("lib1", trigger="manual", dry_run=True, mode="full", auto_submit=False)
check("Cookie 过期时 run_library_task 直接跳过 LTXLib（0 请求）", len(FAKE_LIB.calls) == 0, FAKE_LIB.calls)

ltx_store.upsert_item("EXP-002", library_id="lib1", library_name="库1", is_ltx=False, source_state="none")
ltx.run_tab_scan(only="none", library_id="lib1", trigger="manual")
check("Cookie 过期时 run_tab_scan 直接跳过 LTXLib（0 请求）", len(FAKE_LIB.calls) == 0, FAKE_LIB.calls)

dl_exp = ltx.download_by_fanhao("EXP-002", dry_run=False)
check(
    "Cookie 过期时 download_by_fanhao 直接跳过 LTXLib",
    (not dl_exp.get("ok")) and dl_exp.get("cookie_expired") is True and len(FAKE_LIB.calls) == 0,
    (dl_exp, FAKE_LIB.calls),
)

st_exp = client.get("/api/status").get_json() or {}
al_exp = st_exp.get("ltxlib_cookie_alert") or {}
check(
    "Cookie 过期且开启兜底时 /api/status 返回首页 danger 提醒",
    al_exp.get("show") is True and al_exp.get("expired") is True and al_exp.get("level") == "danger" and al_exp.get("status") == "expired",
    al_exp,
)

# 关闭 LTXLib 兜底时即使过期也不在首页打扰
ltx_store.save_ltx_config(base_ltx_cfg(LTXLIB_FALLBACK_ENABLED=False, LTXLIB_COOKIE=expired_cookie))
al_off = ((client.get("/api/status").get_json() or {}).get("ltxlib_cookie_alert")) or {}
check("关闭 LTXLib 兜底时首页不提醒", al_off.get("show") is False and al_off.get("status") == "disabled", al_off)

# 即将过期：仅 warn 提醒，不跳过查询
soon_cookie = make_cookie(exp_sec=time.time() + 3600)
ltx_store.save_ltx_config(
    base_ltx_cfg(
        LTXLIB_FALLBACK_ENABLED=True,
        LTXLIB_COOKIE=soon_cookie,
        LIBRARIES=[{"id": "lib1", "name": "库1", "enabled": True, "judge": "path", "ltxlib_fallback": True}],
    )
)
al_soon = ((client.get("/api/status").get_json() or {}).get("ltxlib_cookie_alert")) or {}
check("即将过期时首页返回 warn 提醒且 expired=False", al_soon.get("show") is True and al_soon.get("expired") is False and al_soon.get("level") == "warn", al_soon)

# 运行期服务端返回 gated=True -> 记录失效 -> 首页提醒 + 下次直接跳过 -> 保存新 Cookie 自动清除
FAKE_LIB.reset()
valid_cookie_1 = make_cookie(exp_sec=time.time() + 5 * 86400)
valid_cookie_2 = make_cookie(exp_sec=time.time() + 6 * 86400)
ltx_store.save_ltx_config(
    base_ltx_cfg(
        LTXLIB_FALLBACK_ENABLED=True,
        LTXLIB_COOKIE=valid_cookie_1,
        LIBRARIES=[{"id": "lib1", "name": "库1", "enabled": True, "judge": "path", "ltxlib_fallback": True}],
    )
)
FAKE_LIB.add("GET", "/movie/", lambda _u, _kw: Resp(200, text=init_html({"gated": True, "firstPage": {"items": []}})))
ltx.run_tab_scan(only="none", library_id="lib1", trigger="manual")
al_inv = ((client.get("/api/status").get_json() or {}).get("ltxlib_cookie_alert")) or {}
check("运行期 cookie_expired 后首页返回 invalid 提醒", al_inv.get("show") is True and al_inv.get("expired") is True and al_inv.get("status") == "invalid", al_inv)

FAKE_LIB.reset()
ltx.run_tab_scan(only="none", library_id="lib1", trigger="manual")
check("运行期失效后下次 run_tab_scan 直接跳过 LTXLib（0 请求）", len(FAKE_LIB.calls) == 0, FAKE_LIB.calls)

client.post("/api/ltx/config", json={"LTXLIB_COOKIE": valid_cookie_2})
al_clr = ((client.get("/api/status").get_json() or {}).get("ltxlib_cookie_alert")) or {}
check("保存新有效 Cookie 后自动清除失效标记且首页不再提醒", al_clr.get("show") is False, al_clr)

# 前端首页提醒 DOM / CSS / JS 检查
overview_html = html[html.find('id="view-overview"') : html.find('id="view-hound"')]
css_txt = open(os.path.join(BASE, "app", "static", "css", "app.css"), encoding="utf-8").read()
check("首页含 Cookie 过期提醒横幅与跳转按钮", 'id="overview-ltxlib-alert"' in overview_html and 'id="overview-ltxlib-alert-btn"' in overview_html)
check("app.css 含 .overview-alert 样式", ".overview-alert" in css_txt and ".overview-alert.is-danger" in css_txt and ".overview-alert.is-warn" in css_txt)
check("app.js 含 renderOverviewLtxlibAlert 与 ltxlib_cookie_alert", "renderOverviewLtxlibAlert" in js_app_txt and "ltxlib_cookie_alert" in js_app_txt)

ltx_store.clear_state()
shutil.rmtree(TMP, ignore_errors=True)
print(f"\n结果: {_ok} 通过, {_fail} 失败")
sys.exit(1 if _fail else 0)
