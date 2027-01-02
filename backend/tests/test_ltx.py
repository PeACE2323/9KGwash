"""LTX 洗版：解析 / 判定 / 客户端 / 扫描流程 / API / 前端结构。

全程用假 HTTP 层（``ltx.requests``）拦截，不碰真实 Emby 与 avdb。
"""

import os
import shutil
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = os.environ.get("XIBAN_TEST_TMP") or os.path.join(BASE, "tests", "_tmp_ltx")
CFG = os.path.join(TMP, "cfg")

shutil.rmtree(TMP, ignore_errors=True)
os.makedirs(CFG, exist_ok=True)

os.environ["XIBAN_CONFIG_DIR"] = CFG
os.environ["XIBAN_PRINT_BANNER"] = "0"
os.environ["XIBAN_DISABLE_WATCHER"] = "1"
os.environ["XIBAN_DISABLE_LTX_SCHEDULER"] = "1"

from app.services import emby_cache, ltx, ltx_store, progress  # noqa: E402
from app import logging_setup  # noqa: E402
import app as from_app  # noqa: E402
from app.factory import create_app  # noqa: E402
from app.routers import ltx_api  # noqa: E402

_ok = 0
_fail = 0


def check(name, cond, detail=""):
    global _ok, _fail
    if cond:
        _ok += 1
    else:
        _fail += 1
        print(f"  ❌ {name} {detail}")


# ---------------------------------------------------------------------------
# 假 HTTP 层
# ---------------------------------------------------------------------------
class Resp:
    def __init__(self, status=200, payload=None, headers=None, content=b""):
        self.status_code = status
        self._p = payload
        self.headers = headers or {}
        self.content = content

    def json(self):
        if self._p is None:
            raise ValueError("not json")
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
        return Resp(404, {"detail": "no route"})

    def get(self, url, **kw):
        return self._do("GET", url, kw)

    def post(self, url, **kw):
        return self._do("POST", url, kw)

    def count(self, method, needle):
        return sum(1 for c in self.calls if c["method"] == method and needle in c["url"])


FAKE = FakeHTTP()
_REAL_REQUESTS = ltx.requests
ltx.requests = FAKE
ltx.AVDB_GAP = 0


def reset_store():
    ltx_store._cfg = None
    ltx_store._state = None
    emby_cache.reset_cache()


def base_cfg(**over):
    cfg = dict(ltx_store.DEFAULT_LTX_CONFIG)
    cfg.update(
        {
            "EMBY_BASE": "http://emby.test",
            "EMBY_KEY": "emby-key",
            "AVDB_BASE": "http://avdb.test",
            "AVDB_TOKEN": "avdb-token",
        }
    )
    cfg.update(over)
    return ltx_store.normalize_ltx_config(cfg)


def lib(**over):
    raw = {
        "id": "lib1",
        "name": "日本有码",
        "enabled": True,
        "judge": "path+avdb",
        "sites": ["ltx", "ltxjav"],
        "section": "",
        "auto_download": True,
        "max_per_run": 0,
        "cron_none": "",
    }
    raw.update(over)
    return ltx_store.normalize_library(raw)


# ---------------------------------------------------------------------------
# A. 纯函数
# ---------------------------------------------------------------------------
def section_a():
    print("[A] 解析与归一化")
    check("A1 jav 带标记", ltx.extract_key("ABP-123-U.strm") == ("ABP-123", "jav"))
    check("A2 jav 裸番号", ltx.extract_key("SSIS-001.mp4") == ("SSIS-001", "jav"))
    check("A3 无连字符归一", ltx.extract_key("katu00118hhb.mp4") == ("KATU-118", "jav"))
    check("A4 分部号保留", ltx.extract_key("MDSR-0006-2.mp4") == ("MDSR-0006-2", "jav"))
    check(
        "A5 上下部不混淆",
        ltx.extract_key("MDSR-0006-1.mp4")[0] != ltx.extract_key("MDSR-0006-2.mp4")[0],
    )
    check("A6 欧美两位年份", ltx.extract_key("BlackedRaw.26.09.23.mp4") == ("BlackedRaw.26.09.23", "western"))
    check(
        "A7 欧美四位年份",
        ltx.extract_key("BlackedRaw.2026.09.23.1080p.mp4") == ("BlackedRaw.2026.09.23", "western"),
    )
    check("A8 带目录", ltx.extract_key("/media/a/b/ABP-123.mp4") == ("ABP-123", "jav"))
    check("A9 认不出", ltx.extract_key("random_video.mp4") == ("", ""))
    check("A10 空", ltx.extract_key("") == ("", ""))

    check("A11 _first 大小写", ltx._first({"Items": [1]}, "items") == [1])
    check("A12 _first 缺省", ltx._first({}, "x", default=7) == 7)
    check("A13 _as_list 直接列表", ltx._as_list([1, 2]) == [1, 2])
    check("A14 _as_list data", ltx._as_list({"data": [{"a": 1}]}) == [{"a": 1}])
    check("A15 _as_list 嵌套", ltx._as_list({"data": {"items": [{"b": 2}]}}) == [{"b": 2}])
    check("A16 _as_list 垃圾", ltx._as_list("nope") == [])
    check(
        "A17 磁力提取",
        ltx._extract_magnet({"data": [{"magnet": "magnet:?xt=abc"}]}) == "magnet:?xt=abc",
    )
    check("A18 磁力缺失", ltx._extract_magnet({"data": []}) == "")
    check("A19 _num", ltx._num("42") == 42 and ltx._num("x") == 0)

    rows = [
        {"tid": 1, "website": "ltx"},
        {"tid": 2, "website": "sehuatang"},
        {"tid": 3, "site_name": "ltxjav"},
    ]
    hits, known = ltx.filter_by_site(rows, ["ltx", "ltxjav"])
    check("A20 站点过滤", [r["tid"] for r in hits] == [1, 3], str(hits))
    check("A21 站点已识别", known is True)
    hits2, known2 = ltx.filter_by_site([{"tid": 9, "title": "x"}], ["ltx"])
    check("A22 无站点字段 fail-open", len(hits2) == 1 and known2 is False)

    cfg = ltx_store.normalize_ltx_config({})
    check("A23 默认 DRY_RUN", cfg["DRY_RUN"] is True)
    check("A24 默认上限", cfg["MAX_PER_RUN"] == 30)
    check("A25 默认关键字", cfg["MARK_KEYWORDS"] == ["ltx"])
    check("A26 默认站点", cfg["SOURCE_SITES"] == ["ltx", "ltxjav"])

    cfg2 = ltx_store.normalize_ltx_config({"MARK_KEYWORDS": "ltx，LTX、4k", "SOURCE_SITES": "LTX, ltxjav"})
    check("A27 关键字去重", cfg2["MARK_KEYWORDS"] == ["ltx", "4k"], str(cfg2["MARK_KEYWORDS"]))
    check("A28 站点小写", cfg2["SOURCE_SITES"] == ["ltx", "ltxjav"])

    cfg3 = ltx_store.normalize_ltx_config({"MAX_PER_RUN": "999"})
    check("A29 上限夹紧", cfg3["MAX_PER_RUN"] == 500)
    check("A30 上限非法", ltx_store.normalize_ltx_config({"MAX_PER_RUN": "abc"})["MAX_PER_RUN"] == 30)

    times = ltx_store._norm_times("3:5, 03:05, 25:00, 07:30")
    check("A31 时间归一", times == ["03:05", "07:30"], str(times))

    libs = ltx_store.normalize_ltx_config(
        {"LIBRARIES": [{"id": "a", "judge": "bogus"}, {"id": "a"}, {"name": "no-id"}]}
    )["LIBRARIES"]
    check("A32 库去重", len(libs) == 1, str(libs))
    check("A33 非法判据回落", libs[0]["judge"] == ltx_store.DEFAULT_JUDGE)

    masked = ltx_store.masked_config() if ltx_store.save_ltx_config(base_cfg())[0] else {}
    check("A34 凭据打码", masked.get("EMBY_KEY", "").startswith("*") and not masked.get("EMBY_KEY", "").endswith("key"))
    check("A35 地址不脱敏", masked.get("EMBY_BASE") == "http://emby.test")


# ---------------------------------------------------------------------------
# B. 判定
# ---------------------------------------------------------------------------
def section_b():
    print("[B] 三级判定")
    cfg = base_cfg()
    item = {"Id": "e1", "Name": "某片", "Path": "/m/ABP-123-LTX.mp4", "Tags": []}
    r = ltx.judge_item(cfg, lib(judge="path"), item, {})
    check("B1 L1 命中", r["is_ltx"] is True and r["hits"] == ["path:ltx"], str(r["hits"]))
    check("B2 番号解析", r["key"] == "ABP-123" and r["kind"] == "jav")

    plain = {"Id": "e2", "Name": "某片2", "Path": "/m/SSIS-001.mp4", "Tags": []}
    check("B3 L1 未命中", ltx.judge_item(cfg, lib(judge="path"), plain, {})["is_ltx"] is False)

    tagged = {"Id": "e3", "Name": "x", "Path": "/m/SSIS-002.mp4", "Tags": ["LTX破解"]}
    check("B4 只看路径时忽略标签", ltx.judge_item(cfg, lib(judge="path"), tagged, {})["is_ltx"] is False)
    r4 = ltx.judge_item(cfg, lib(judge="path+tags"), tagged, {})
    check("B5 标签判据命中", r4["is_ltx"] is True and "tag:ltx" in r4["hits"], str(r4["hits"]))

    status = {"SSIS-003": {"in_library": True, "sites": ["ltx"]}}
    avdb_item = {"Id": "e4", "Name": "y", "Path": "/m/SSIS-003.mp4", "Tags": []}
    r6 = ltx.judge_item(cfg, lib(judge="path+avdb"), avdb_item, status)
    check("B6 avdb 判据命中", r6["is_ltx"] is True and "avdb:ltx" in r6["hits"], str(r6["hits"]))
    r6_kw = ltx.judge_item(
        base_cfg(MARK_KEYWORDS=["破解"]),
        lib(judge="path+avdb"),
        {"Id": "e4b", "Name": "y2", "Path": "/m/SSIS-004.mp4", "Tags": []},
        {"SSIS-004": {"in_library": True, "sites": ["ftav"], "sections": ["LTX破解"]}},
    )
    check("B6b avdb 判据沿用 MARK_KEYWORDS 匹配板块", r6_kw["is_ltx"] is True and "avdb:破解" in r6_kw["hits"], str(r6_kw["hits"]))
    r7 = ltx.judge_item(cfg, lib(judge="path+tags"), avdb_item, status)
    check("B7 未启用 avdb 判据", r7["is_ltx"] is False)
    r8 = ltx.judge_item(cfg, lib(judge="all"), tagged, status)
    check("B8 all 模式", r8["is_ltx"] is True and len(r8["hits"]) >= 1)

    check("B9 MediaSources 路径", ltx.judge_item(cfg, lib(), {"Id": "e5", "Name": "z", "MediaSources": [{"Path": "/m/ABP-999-LTX.mkv"}]}, {})["key"] == "ABP-999")


# ---------------------------------------------------------------------------
# C. Emby 客户端
# ---------------------------------------------------------------------------
def section_c():
    print("[C] Emby 客户端")
    FAKE.reset()
    check("C1 未填地址", ltx.emby_libraries(base_cfg(EMBY_BASE=""))[1] != "")
    check("C2 未填 Key", ltx.emby_libraries(base_cfg(EMBY_KEY=""))[1] != "")

    FAKE.add("GET", "/Library/MediaFolders", lambda u, k: Resp(401, {"detail": "bad"}))
    check("C3 Key 无效", "API Key" in ltx.emby_libraries(base_cfg())[1])

    FAKE.reset()
    FAKE.add(
        "GET",
        "/Library/MediaFolders",
        lambda u, k: Resp(200, {"Items": [{"Id": "b", "Name": "欧美", "CollectionType": "movies"}, {"Id": "a", "Name": "日本"}]}),
    )
    libs, err = ltx.emby_libraries(base_cfg())
    check("C4 列出媒体库", err == "" and len(libs) == 2, str(err))
    check("C5 按名称排序", [x["name"] for x in libs] == ["日本", "欧美"])

    FAKE.reset()
    FAKE.add(
        "GET",
        "/Items",
        lambda u, k: Resp(200, {"Items": [{"Id": "i1", "Name": "n", "Path": "/m/ABP-123.mp4"}]}),
    )
    items, err2 = ltx.emby_items(base_cfg(), "lib1")
    check("C6 读取条目", err2 == "" and len(items) == 1)
    check("C7 ParentId 传参", any(c.get("params", {}).get("ParentId") == "lib1" for c in FAKE.calls))
    check("C8 请求头带 Key", any(c.get("headers", {}).get("X-Emby-Token") == "emby-key" for c in FAKE.calls))


# ---------------------------------------------------------------------------
# D. avdb 客户端
# ---------------------------------------------------------------------------
def section_d():
    print("[D] avdb 客户端")
    FAKE.reset()
    tok, err = ltx.avdb_token(base_cfg())
    check("D1 用长期 Token", tok == "avdb-token" and err == "")
    check("D2 不发起请求", len(FAKE.calls) == 0)

    reset_store()
    FAKE.reset()
    FAKE.add(
        "POST",
        "/users/login",
        lambda u, k: Resp(200, {"code": 0, "message": "ok", "data": {"access_token": "fresh"}}),
    )
    tok2, err2 = ltx.avdb_token(base_cfg(AVDB_TOKEN="", AVDB_USER="u", AVDB_PASS="p"))
    check("D3 账号换 Token", tok2 == "fresh" and err2 == "", f"{tok2} {err2}")
    check("D4 Token 已缓存", ltx_store.get_cached_token() == "fresh")

    reset_store()
    FAKE.reset()
    FAKE.add("POST", "/users/login", lambda u, k: Resp(200, {"code": 1, "message": "用户名或密码错误"}))
    tok3, err3 = ltx.avdb_token(base_cfg(AVDB_TOKEN="", AVDB_USER="u", AVDB_PASS="bad"))
    check("D5 登录失败", tok3 == "" and "用户名或密码错误" in err3, err3)

    FAKE.reset()
    FAKE.add("POST", "/articles/search", lambda u, k: Resp(200, {"data": [{"tid": 11, "website": "ltx"}]}))
    rows, err4 = ltx.avdb_search(base_cfg(), "avdb-token", "ABP-123", lib())
    check("D6 搜索返回", err4 == "" and len(rows) == 1)
    body = FAKE.calls[-1].get("json") or {}
    check("D7 搜索体番号", body.get("number") == "ABP-123")
    check("D8 搜索模式", body.get("search_mode") == "number")
    check("D9 Bearer 头", FAKE.calls[-1].get("headers", {}).get("Authorization") == "Bearer avdb-token")

    FAKE.reset()
    FAKE.add("POST", "/articles/search", lambda u, k: Resp(401, {"detail": "Token 无效"}))
    check("D10 Token 无效", "Token" in ltx.avdb_search(base_cfg(), "x", "A-1", lib())[1])

    # 凭据形态：JWT 走 Bearer，访问令牌两种标记都带
    check(
        "D21 识别 JWT 形态",
        ltx.looks_like_jwt("a.b.c") is True and ltx.looks_like_jwt("avdb-token") is False,
    )
    hd = ltx._avdb_headers("a.b.c")
    check(
        "D22 记录用 Bearer",
        hd.get("Authorization") == "Bearer a.b.c" and "X-API-Key" not in hd,
        str(hd),
    )
    hd2 = ltx._avdb_headers("avdb-token")
    check(
        "D23 令牌用 X-API-Key",
        hd2.get("X-API-Key") == "avdb-token" and hd2.get("Authorization") == "Bearer avdb-token",
        str(hd2),
    )

    # 账号密码优先登录换 JWT
    reset_store()
    FAKE.reset()
    FAKE.add("POST", "/users/login", lambda u, k: Resp(200, {"code": 0, "data": {"access_token": "a.b.c"}}))
    tok5, err5 = ltx.avdb_token(base_cfg(AVDB_USER="u", AVDB_PASS="p"))
    check("D24 账号登录优先", tok5 == "a.b.c" and err5 == "", f"{tok5}/{err5}")

    FAKE.reset()
    FAKE.add(
        "POST",
        "/articles/library-status",
        lambda u, k: Resp(200, {"data": [{"number": "ABP-123", "in_library": True, "sites": [{"site": "ltx"}]}]}),
    )
    smap, serr = ltx.avdb_library_status(base_cfg(), "t", ["ABP-123"])
    check("D11 来源反查", serr == "" and smap["ABP-123"]["in_library"] is True)
    check("D12 来源站解析", smap["ABP-123"]["sites"] == ["ltx"], str(smap))

    FAKE.reset()
    FAKE.add("GET", "/articles/download", lambda u, k: Resp(200, {"ok": True}))
    ok, note = ltx.avdb_submit(base_cfg(), "t", 11)
    check("D13 直接提交", ok is True, note)
    check("D14 带上 tid", (FAKE.calls[-1].get("params") or {}).get("tid") == 11, str(FAKE.calls[-1].get("params")))

    FAKE.reset()
    FAKE.add("GET", "/articles/download", lambda u, k: Resp(404, {"detail": "no"}))
    FAKE.add("POST", "/articles/magnets", lambda u, k: Resp(200, {"data": [{"magnet": "magnet:?xt=z"}]}))
    FAKE.add("POST", "/articles/download/link", lambda u, k: Resp(200, {"ok": True}))
    ok2, note2 = ltx.avdb_submit(base_cfg(), "t", 12)
    check("D15 回退 link 接口", ok2 is True and "link" in note2, note2)
    link_body = [c for c in FAKE.calls if c["url"].endswith("/download/link")][0]["json"]
    check("D16 link 体含磁力", link_body.get("link") == "magnet:?xt=z")
    check("D17 link 体含 tid", link_body.get("tid") == 12)

    # HTTP 200 + 业务错误码（Go 版 avdb 常见返回）
    FAKE.reset()
    FAKE.add("GET", "/articles/download", lambda u, k: Resp(200, {"code": 0, "message": "操作成功"}))
    ok_c0, note_c0 = ltx.avdb_submit(base_cfg(), "t", 13)
    check("D25 submit HTTP 200 + code=0 成功", ok_c0 is True and "download" in note_c0, note_c0)

    FAKE.reset()
    FAKE.add(
        "GET",
        "/articles/download",
        lambda u, k: Resp(200, {"code": 1, "message": "下载规则正则表达式无效或不受支持", "data": None}),
    )
    FAKE.add("POST", "/articles/magnets", lambda u, k: Resp(200, {"code": 1, "message": "无磁力"}))
    ok_c1, note_c1 = ltx.avdb_submit(base_cfg(), "t", 14)
    check(
        "D26 submit HTTP 200 + code=1 判定失败并透传原因",
        ok_c1 is False and "下载规则正则表达式无效或不受支持" in note_c1,
        note_c1,
    )

    FAKE.reset()
    FAKE.add("GET", "/articles/download", lambda u, k: Resp(200, {"code": 1, "message": "自动规则失败"}))
    FAKE.add(
        "POST",
        "/articles/magnets",
        lambda u, k: Resp(200, {"code": 0, "data": [{"magnet": "magnet:?xt=fallback"}]}),
    )
    FAKE.add("POST", "/articles/download/link", lambda u, k: Resp(200, {"code": 0, "message": "ok"}))
    ok_fb, note_fb = ltx.avdb_submit(base_cfg(), "t", 15)
    check("D27 submit code=1 回退 link code=0 成功", ok_fb is True and "link" in note_fb, note_fb)

    FAKE.reset()
    FAKE.add("POST", "/articles/search", lambda u, k: Resp(200, {"code": 1, "message": "检索异常"}))
    s_rows, s_err = ltx.avdb_search(base_cfg(), "t", "ABP-123", lib())
    check("D28 search HTTP 200 + code=1 失败", s_rows == [] and "检索异常" in s_err, f"{s_rows}/{s_err}")

    FAKE.reset()
    FAKE.add("POST", "/articles/library-status", lambda u, k: Resp(200, {"code": 1, "message": "状态异常"}))
    ls_map, ls_err = ltx.avdb_library_status(base_cfg(), "t", ["ABP-123"])
    check("D29 library-status HTTP 200 + code=1 失败", ls_map == {} and "状态异常" in ls_err, f"{ls_map}/{ls_err}")

    # download_by_fanhao 遇到 HTTP 200 + code=1 时落盘 failed/download_note 并通过 /api/ltx/items 透传
    reset_store()
    ltx_store.clear_state()
    ltx_store.save_ltx_config(base_cfg(DRY_RUN=False, LIBRARIES=[dict(lib())]))
    FAKE.reset()
    FAKE.add("POST", "/articles/search", lambda u, k: Resp(200, {"code": 0, "data": [{"tid": 99, "website": "ltx", "title": "T99"}]}))
    FAKE.add("GET", "/articles/download", lambda u, k: Resp(200, {"code": 1, "message": "规则正则不支持"}))
    FAKE.add("POST", "/articles/magnets", lambda u, k: Resp(200, {"code": 1, "message": "no magnet"}))
    dl_res = ltx.download_by_fanhao("STARS-171", dry_run=False)
    it_st = ltx_store.get_item("STARS-171")
    check(
        "D30 download_by_fanhao 业务失败标记 failed",
        dl_res.get("ok") is False
        and it_st.get("download_state") == "failed"
        and "规则正则不支持" in (it_st.get("download_note") or ""),
        f"{dl_res} / {it_st}",
    )
    app_cli = create_app().test_client()
    r_items = app_cli.get("/api/ltx/items?q=STARS-171")
    it_rows = (r_items.get_json() or {}).get("items") or []
    check(
        "D31 /api/ltx/items 透传 download_note",
        r_items.status_code == 200
        and len(it_rows) == 1
        and "规则正则不支持" in (it_rows[0].get("download_note") or ""),
        str(it_rows),
    )


# ---------------------------------------------------------------------------
# E. 扫描主流程
# ---------------------------------------------------------------------------
EMBY_ITEMS = [
    {"Id": "i1", "Name": "已是LTX", "Path": "/m/ABP-001-LTX.mp4", "Tags": []},
    {"Id": "i2", "Name": "待补一", "Path": "/m/ABP-002.mp4", "Tags": []},
    {"Id": "i3", "Name": "待补二", "Path": "/m/ABP-003.mp4", "Tags": []},
    {"Id": "i4", "Name": "认不出", "Path": "/m/holiday.mp4", "Tags": []},
]


def prepare_scan_cfg(dry_run=True, max_per_run=30, auto=True, judge="path"):
    reset_store()
    ltx_store.clear_state()
    libs = [dict(lib(judge=judge, auto_download=auto))]
    cfg = base_cfg(DRY_RUN=dry_run, MAX_PER_RUN=max_per_run, LIBRARIES=libs)
    ltx_store.save_ltx_config(cfg)
    FAKE.reset()
    FAKE.add("GET", "/Library/MediaFolders", lambda u, k: Resp(200, {"Items": [{"Id": "lib1", "Name": "日本有码"}]}))
    FAKE.add("GET", "/Items", lambda u, k: Resp(200, {"Items": EMBY_ITEMS}))
    FAKE.add("POST", "/articles/search", lambda u, k: Resp(200, {"data": [{"tid": 21, "website": "ltx", "title": "T"}]}))
    FAKE.add("GET", "/articles/download", lambda u, k: Resp(200, {"ok": True}))


def section_e():
    print("[E] 扫描主流程与定时补全")

    # 手动扫描（即使关闭模拟运行、关闭或无 auto_download）都只扫描不自动下载
    prepare_scan_cfg(dry_run=True)
    res = ltx.run_library_task("lib1", trigger="manual")
    check("E1 手动扫描成功", res["ok"] is True, str(res.get("error")))
    check("E2 条目总数", res["scanned"] == 4, str(res.get("scanned")))
    check("E3 已是 LTX", res["already"] == 1)
    check("E4 待补数", res["candidates"] == 2)
    check("E5 认不出", res["unrecognized"] == 1)
    check("E6 找到资源", res["found"] == 2)
    check("E7 手动扫描不提交", res["submitted"] == 0 and res.get("auto_submit") is False)
    check("E8 未调用下载接口", FAKE.count("GET", "/articles/download") == 0)
    check("E9 已是 LTX 不搜索", all("ABP-001" not in (c.get("json") or {}).get("number", "") for c in FAKE.calls))
    check("E10 详情提示仅扫描不自动下载", any("仅扫描" in d["state"] for d in res["details"]), str(res["details"][:2]))
    check("E11 扫描结果落盘", ltx_store.scan_result("lib1").get("scanned") == 4)
    check("E12 状态记录且不改写下载状态", ltx_store.get_item("ABP-002").get("source_state") == "found" and not ltx_store.get_item("ABP-002").get("download_state"))

    # 手动扫描（实弹模式下也绝不自动下载）
    prepare_scan_cfg(dry_run=False, auto=True)
    res2 = ltx.run_library_task("lib1", trigger="manual")
    check("E13 手动实弹也不自动下载", res2["submitted"] == 0)
    check("E14 提示仅扫描不下载", any("仅扫描" in d["state"] for d in res2["details"]))
    check("E15 仍未调用下载", FAKE.count("GET", "/articles/download") == 0)

    # 定时补全（模拟运行）
    prepare_scan_cfg(dry_run=True)
    res_sd = ltx.run_library_task("lib1", trigger="schedule")
    check("E15b 定时模拟不真实提交", res_sd["submitted"] == 0 and res_sd.get("auto_submit") is True)
    check("E15c 定时模拟写入 dry_run", ltx_store.get_item("ABP-002").get("download_state") == "dry_run")
    check("E15d 定时模拟详情有模拟提交", any(d["state"] == "模拟提交" for d in res_sd["details"]), str(res_sd["details"][:2]))

    # 定时补全（实弹）
    prepare_scan_cfg(dry_run=False)
    res3 = ltx.run_library_task("lib1", trigger="schedule")
    check("E16 定时实弹提交", res3["submitted"] == 2, str(res3["submitted"]))
    check("E17 调用了下载", FAKE.count("GET", "/articles/download") == 2)
    check("E18 下载状态", ltx_store.get_item("ABP-003").get("download_state") == "submitted")

    # 再次定时全量补全跳过已提交番号
    res3b = ltx.run_library_task("lib1", trigger="schedule")
    check("E18b 已提交不重复下载", res3b["submitted"] == 0 and FAKE.count("GET", "/articles/download") == 2)

    # 单次上限（定时补全）
    prepare_scan_cfg(dry_run=False, max_per_run=1)
    res4 = ltx.run_library_task("lib1", trigger="schedule")
    check("E19 上限生效", res4["submitted"] == 1, str(res4["submitted"]))
    check("E20 超限提示", any("超出单次上限" in d["state"] for d in res4["details"]))

    # 无资源
    reset_store()
    ltx_store.save_ltx_config(base_cfg(LIBRARIES=[dict(lib(judge="path"))]))
    FAKE.reset()
    FAKE.add("GET", "/Items", lambda u, k: Resp(200, {"Items": [{"Id": "x", "Name": "n", "Path": "/m/ABP-777.mp4"}]}))
    FAKE.add("POST", "/articles/search", lambda u, k: Resp(200, {"data": []}))
    res5 = ltx.run_library_task("lib1")
    check("E21 无资源", res5["ok"] is True and res5["found"] == 0)
    check("E22 无资源状态", ltx_store.get_item("ABP-777").get("source_state") == "none")

    # 不存在的库
    check("E23 库不存在", ltx.run_library_task("nope")["ok"] is False)

    # Emby 失败
    reset_store()
    ltx_store.save_ltx_config(base_cfg(LIBRARIES=[dict(lib())]))
    FAKE.reset()
    FAKE.add("GET", "/Items", lambda u, k: Resp(401, {"detail": "bad"}))
    res6 = ltx.run_library_task("lib1")
    check("E24 Emby 失败", res6["ok"] is False and "API Key" in res6["error"])
    check("E25 失败落盘", ltx_store.scan_result("lib1").get("ok") is False)


# ---------------------------------------------------------------------------
# F. 手动下载
# ---------------------------------------------------------------------------
def section_f():
    print("[F] 手动下载")
    reset_store()
    ltx_store.save_ltx_config(base_cfg(DRY_RUN=True, LIBRARIES=[dict(lib())]))
    ltx_store.upsert_item("ABP-500", title="t", library_id="lib1", is_ltx=False)
    FAKE.reset()
    FAKE.add("POST", "/articles/search", lambda u, k: Resp(200, {"data": [{"tid": 31, "website": "ltx"}]}))
    FAKE.add("GET", "/articles/download", lambda u, k: Resp(200, {"ok": True}))

    r1 = ltx.download_by_fanhao("ABP-500")
    check("F1 模拟提交", r1["ok"] is True and r1.get("dry_run") is True)
    check("F2 模拟不调用", FAKE.count("GET", "/articles/download") == 0)

    reset_store()
    ltx_store.save_ltx_config(base_cfg(DRY_RUN=False, LIBRARIES=[dict(lib())]))
    ltx_store.upsert_item("ABP-500", title="t", library_id="lib1", is_ltx=False)
    FAKE.reset()
    FAKE.add("POST", "/articles/search", lambda u, k: Resp(200, {"data": [{"tid": 31, "website": "ltx"}]}))
    FAKE.add("GET", "/articles/download", lambda u, k: Resp(200, {"ok": True}))
    r2 = ltx.download_by_fanhao("abp-500")
    check("F3 大小写归一", r2["fanhao"] == "ABP-500")
    check("F4 实弹提交", r2["ok"] is True and FAKE.count("GET", "/articles/download") == 1)
    check("F5 状态落盘", ltx_store.get_item("ABP-500").get("download_state") == "submitted")

    FAKE.reset()
    FAKE.add("POST", "/articles/search", lambda u, k: Resp(200, {"data": []}))
    r3 = ltx.download_by_fanhao("ABP-501")
    check("F6 无资源报错", r3["ok"] is False and "没找到" in r3["error"], str(r3))
    check("F7 空番号", ltx.download_by_fanhao("")["ok"] is False)


# ---------------------------------------------------------------------------
# G. API
# ---------------------------------------------------------------------------
def section_g():
    print("[G] API")
    app = create_app()
    app.config["TESTING"] = True
    c = app.test_client()

    reset_store()
    ltx_store.save_ltx_config(base_cfg(LIBRARIES=[dict(lib())]))

    r = c.get("/api/ltx/config")
    body = r.get_json()
    check("G1 配置接口", r.status_code == 200 and body["ok"] is not False)
    check("G2 Token 打码", body["config"]["AVDB_TOKEN"].startswith("*"))
    check("G3 库列表", len(body["config"]["LIBRARIES"]) == 1)
    check("G4 has_token", body["has_token"] is True)

    r2 = c.post("/api/ltx/config", json={"EMBY_BASE": "http://new.test", "AVDB_TOKEN": "****", "DRY_RUN": False})
    b2 = r2.get_json()
    check("G5 保存成功", b2.get("ok") is True)
    check("G6 地址更新", b2["config"]["EMBY_BASE"] == "http://new.test")
    check("G7 打码串不覆盖", ltx_store.current_ltx_config()["AVDB_TOKEN"] == "avdb-token")
    check("G8 开关更新", ltx_store.current_ltx_config()["DRY_RUN"] is False)
    check("G9 库未丢", len(ltx_store.current_ltx_config()["LIBRARIES"]) == 1)

    r3 = c.post("/api/ltx/scan", json={})
    check("G10 缺 library_id 400", r3.status_code == 400)
    r4 = c.post("/api/ltx/scan", json={"library_id": "nope"})
    check("G11 未知库 409", r4.status_code == 409)

    ltx_store.upsert_item("ABP-900", title="测试", library_id="lib1", is_ltx=True)
    r5 = c.get("/api/ltx/items?limit=10")
    b5 = r5.get_json()
    check("G12 候选列表", b5["ok"] is True and any(x["fanhao"] == "ABP-900" for x in b5["items"]))
    r6 = c.get("/api/ltx/items?only=pending")
    check("G13 只看待补", all(not x["is_ltx"] for x in r6.get_json()["items"]))

    r7 = c.get("/api/ltx/state")
    check("G14 状态接口", r7.get_json()["ok"] is True)
    r8 = c.post("/api/ltx/reset")
    check("G15 清空状态", r8.get_json()["ok"] is True and ltx_store.all_items() == {})

    r9 = c.get("/api/ltx/libraries")
    check("G16 媒体库接口", "libraries" in r9.get_json())

    r10 = c.post("/api/ltx/selftest", json={})
    check("G17 自检接口", r10.get_json()["ok"] is True and "emby" in r10.get_json()["result"])

    # ---------------- 分页 / 筛选 / 计数 ----------------
    reset_store()
    ltx_store.save_ltx_config(base_cfg(LIBRARIES=[dict(lib())]))
    for i in range(120):
        ltx_store.upsert_item(f"ABP-{i:03d}", title=f"片名{i}", library_id="lib1")
    ltx_store.upsert_item("ABP-000", is_ltx=True)
    ltx_store.upsert_item("ABP-001", source_state="found", source_count=2, source_title="t1")
    ltx_store.upsert_item("ABP-002", download_state="submitted")
    ltx_store.upsert_item("ABP-003", source_state="none")
    ltx_store.upsert_item("ABP-004", download_state="failed")

    b_all = c.get("/api/ltx/items?page=1&page_size=20").get_json()
    check("G18 分页取一页", len(b_all["items"]) == 20)
    check("G19 总数与页数", b_all["total"] == 120 and b_all["pages"] == 6)
    b_last = c.get("/api/ltx/items?page=6&page_size=20").get_json()
    check("G20 末页", b_last["page"] == 6 and len(b_last["items"]) == 20)
    b_over = c.get("/api/ltx/items?page=99&page_size=20").get_json()
    check("G21 越界夹紧", b_over["page"] == 6)
    check("G22 计数总表", b_all["counts"]["total"] == 120 and b_all["counts"]["already"] == 1)
    check(
        "G23 待补与已提交计数",
        b_all["counts"]["pending"] == 119 and b_all["counts"]["submitted"] == 1,
    )
    check(
        "G24 found / none 计数",
        b_all["counts"]["found"] == 1 and b_all["counts"]["none"] == 1,
    )
    b_found = c.get("/api/ltx/items?only=found").get_json()
    check("G25 筛选 found", b_found["total"] == 1 and b_found["items"][0]["fanhao"] == "ABP-001")
    b_none = c.get("/api/ltx/items?only=none").get_json()
    check("G26 筛选 none", b_none["total"] == 1 and b_none["items"][0]["fanhao"] == "ABP-003")
    b_already = c.get("/api/ltx/items?only=already").get_json()
    check("G27 筛选 already", b_already["total"] == 1)
    b_todo = c.get("/api/ltx/items?only=todo").get_json()
    check(
        "G28 筛选 todo = 有资源且未提交",
        b_todo["total"] == 1 and b_todo["items"][0]["fanhao"] == "ABP-001",
        str(b_todo["total"]),
    )
    check(
        "G28b 计数区分 dry_run 与可补",
        b_all["counts"]["ready"] == 1 and b_all["counts"]["dry_run"] == 0,
        str(b_all["counts"]),
    )
    check(
        "G28c 无资源的不算可补",
        all(x["source_state"] == "found" for x in b_todo["items"]),
    )
    b_q = c.get("/api/ltx/items?q=ABP-007").get_json()
    check("G29 搜索番号", b_q["total"] == 1 and b_q["items"][0]["fanhao"] == "ABP-007")
    check("G30 筛选标记", b_q["filtered"] is True and b_all["filtered"] is False)

    # ---------------- 批量下载 ----------------
    FAKE.reset()
    FAKE.add(
        "POST",
        "/api/v1/articles/search",
        lambda u, kw: Resp(200, {"data": [{"tid": 11, "title": "t", "website": "ltx"}]}),
    )
    r = c.post("/api/ltx/download_batch", json={"fanhaos": ["ABP-005", "ABP-006"], "dry_run": True})
    jb = r.get_json()
    check("G31 批量启动", r.status_code == 200 and jb["ok"] is True and jb["total"] == 2)
    st = {}
    for _ in range(300):
        st = c.get("/api/ltx/batch").get_json()["batch"]
        if not st["running"]:
            break
        time.sleep(0.02)
    check("G32 批量跑完", st.get("running") is False and st.get("done") == 2)
    check("G33 批量成功计数", st.get("ok") == 2 and st.get("failed") == 0)
    check("G34 批量明细", [x["fanhao"] for x in st.get("items") or []] == ["ABP-005", "ABP-006"])
    check("G35 状态落库", ltx_store.get_item("ABP-005").get("download_state") == "dry_run")
    r = c.post("/api/ltx/download_batch", json={"fanhaos": ["ABP-000", "ABP-002"]})
    check("G36 跳过已是 LTX / 已提交", r.status_code == 400)
    check(
        "G36b 400 里说清为什么跳过",
        "已提交" in (r.get_json().get("error") or "") and r.get_json().get("skipped_submitted") == 1,
        str(r.get_json()),
    )
    check(
        "G36c 模拟运行不算已完成",
        ltx_api._eligible({"download_state": "dry_run"}) is True
        and ltx_api._eligible({"download_state": "submitted"}) is False
        and ltx_api._eligible({"is_ltx": True}) is False,
    )
    r = c.post("/api/ltx/download_batch", json={"fanhaos": ["ABP-005", "ABP-002"], "dry_run": True})
    jb = r.get_json()
    check(
        "G36d 批量返回跳过明细",
        r.status_code == 200 and jb.get("total") == 1 and jb.get("skipped") == 1
        and jb.get("skipped_submitted") == 1,
        str(jb),
    )
    for _ in range(300):
        st = c.get("/api/ltx/batch").get_json()["batch"]
        if not st["running"]:
            break
        time.sleep(0.02)

    r = c.post("/api/ltx/download_batch", json={"only": "found", "limit": 1, "dry_run": True})
    check("G37 按筛选批量", r.status_code == 200 and r.get_json()["total"] == 1)
    for _ in range(300):
        st = c.get("/api/ltx/batch").get_json()["batch"]
        if not st["running"]:
            break
        time.sleep(0.02)
    check("G38 筛选批量完成", st.get("done") == 1 and st.get("ok") == 1)

    # 预览校验 & 无资源跳过
    r_pre = c.post(
        "/api/ltx/download_batch",
        json={"fanhaos": ["ABP-000", "ABP-002", "ABP-003", "ABP-006"], "preview": True, "dry_run": True},
    )
    jp = r_pre.get_json() or {}
    check(
        "G39 预览返回可下载数与跳过明细",
        r_pre.status_code == 200
        and jp.get("ok") is True
        and jp.get("preview") is True
        and jp.get("total") == 1
        and jp.get("skipped") == 3
        and jp.get("skipped_ltx") == 1
        and jp.get("skipped_submitted") == 1
        and jp.get("skipped_none") == 1,
        str(jp),
    )
    st_after_pre = c.get("/api/ltx/batch").get_json()["batch"]
    check("G40 预览不会启动批量任务", st_after_pre.get("running") is False and st_after_pre.get("done") == 1)
    r_none = c.post("/api/ltx/download_batch", json={"fanhaos": ["ABP-003"], "preview": True})
    jn = r_none.get_json() or {}
    check(
        "G41 无资源单独提交被拦截并返回 skipped_none",
        r_none.status_code == 400 and jn.get("skipped_none") == 1 and "暂无资源" in (jn.get("error") or ""),
        str(jn),
    )


# ---------------------------------------------------------------------------
# H. 前端结构
# ---------------------------------------------------------------------------
def section_h():
    print("[H] 前端结构")
    root = os.path.dirname(BASE)
    html = open(os.path.join(BASE, "app", "templates", "index.html"), encoding="utf-8").read()
    js = open(os.path.join(BASE, "app", "static", "js", "app.js"), encoding="utf-8").read()
    css = open(os.path.join(BASE, "app", "static", "css", "app.css"), encoding="utf-8").read()

    check("H1 导航项", 'data-view="ltx"' in html)
    check("H2 视图容器", 'id="view-ltx"' in html)
    check("H3 Emby 地址输入", 'id="ltx-emby-base"' in html)
    check("H4 Key 输入", 'id="ltx-emby-key"' in html)
    check("H5 avdb Token 输入", 'id="ltx-avdb-token"' in html)
    check("H6 库列表容器", 'id="ltx-lib-list"' in html)
    check("H7 候选容器", 'id="ltx-items-box"' in html)
    check("H8 单个扫描按钮", 'id="ltx-scan-btn"' in html)
    check(
        "H8b 旧的全量/增量/合并扫描按钮已移除",
        'id="ltx-scan-all-btn"' not in html
        and 'id="ltx-scan-full-btn"' not in html
        and 'id="ltx-scan-incr-btn"' not in html,
    )
    check("H9 自检按钮", 'id="ltx-test-btn"' in html)
    check("H10 问号说明", "模拟运行" in html and 'class="help-dot"' in html)

    check("H11 VIEW_META", 'ltx: { title: "LTX 洗版"' in js)
    check("H12 路由分支", 'if (name === "ltx") {' in js and 'syncProgress("ltx");' in js)
    check("H13 加载函数", "async function loadLtx()" in js and "async function loadLtxConfig()" in js)
    check("H14 渲染库", "function renderLtxLibs()" in js)
    check("H15 渲染候选", "function renderLtxItems(" in js)
    check("H16 判据标签", "LTX_JUDGE_LABELS" in js)
    check("H17 扫描全部接口", '"/api/ltx/scan_all"' in js)
    check("H18 事件绑定", "bindLtx()" in js)

    check("H19 徽标样式", ".ltx-badge" in css)
    check("H20 库卡片样式", ".ltx-lib-grid" in css)
    check("H21 浅色主题覆盖", 'html[data-theme="light"] .ltx-badge.warn' in css)

    # 密码框曾因选择器只写 input[type=text] 而退回浏览器默认样式
    check("H22 密码框与文本框同款样式", 'input[type="password"],' in css)
    check("H23 密码框占位符颜色", 'input[type="password"]::placeholder' in css)
    check("H24 密码框聚焦样式", 'input[type="password"]:focus' in css)
    # 气泡贴边换向，避免被左侧导航或视口边缘裁掉
    check("H25 气泡可换向", ".help-dot.tip-right::after" in css and ".help-dot.tip-left::after" in css)
    check("H26 气泡可下翻", ".help-dot.tip-below::after" in css)
    check(
        "H27 换向逻辑",
        "placeHelpTip" in js
        and "help-tooltip" in js
        and "has-help-portal" in js
        and "dotRect.bottom + gap" in js,
    )
    # 新的 avdb 板块多选优先级组件
    check(
        "H28 板块说明与刷新入口",
        'id="ltx-sections-picker"' in html
        and 'id="ltx-sections-refresh-btn"' in html
        and "articles/categories" in html,
    )
    check(
        "H28b 旧的资源站/优先级文本框已移除",
        'id="ltx-source-sites"' not in html and 'id="ltx-site-priority"' not in html,
    )
    # 筛选 / 分页 / 批量
    check("H29 筛选下拉", 'id="ltx-filter"' in html and 'value="todo"' in html)
    check("H30 搜索框", 'id="ltx-search"' in html)
    check("H31 分页容器", 'id="ltx-pager"' in html)
    check("H32 批量按钮", 'id="ltx-batch-btn"' in html)
    check("H33 计数条", 'id="ltx-counts"' in html)
    check("H34 分页渲染函数", "function renderLtxPager(" in js)
    check("H35 批量接口", '"/api/ltx/download_batch"' in js and '"/api/ltx/batch"' in js)
    check("H36 不再写死前 300 条", "只显示前 300 条" not in js)
    check("H37 分页样式", ".ltx-pager" in css and ".ltx-page-cur" in css)
    check("H38 分页状态字段", "ltxPageSize" in js and "ltxOnly" in js)
    check(
        "H39 多选板块优先级组件与样式",
        "mountSectionPicker" in js
        and '"/api/ltx/sections"' in js
        and "SECTIONS" in js
        and ".ms-picker" in css
        and ".ms-chip" in css
        and ".ms-dropdown" in css
        and ".card.has-open-picker" in css
        and ".ms-picker.drop-up" in css
        and ".ltx-policy-grid" in css
        and 'form-grid ltx-policy-grid' in html
        and '<div class="field field-span-2">\n                <div class="ltx-field-head">' not in html,
    )
    # 二级目录：连接设置已迁入「运行配置」，LTX 二级页签改为「媒体库策略」
    i_cfg = html.find('id="view-config"')
    cfg_block = html[i_cfg : html.find("</section>", i_cfg)]
    i_ltx = html.find('id="view-ltx"')
    ltx_block = html[i_ltx : html.find("</section>", i_ltx)]
    check("H39b 连接设置已移到运行配置页", 'id="ltx-emby-base"' in cfg_block and 'id="ltx-emby-key"' in cfg_block)
    check("H39c Emby 定时刷新计划与 Emby 配置在一起", 'id="ltx-emby-refresh-cron"' in cfg_block and 'id="ltx-refresh-emby-btn"' in cfg_block)
    check("H39d LTX 视图不再包含连接设置凭据输入框", 'id="ltx-emby-base"' not in ltx_block and 'id="ltx-avdb-base"' not in ltx_block)
    check("H39e 移除自动下载复选框，改为暂无资源扫描", 'class="l-auto"' not in js and "暂无资源扫描" in js and "全量补全" not in js and "增量补全" not in js)
    check("H39f 进入运行配置页时联动加载 LTX 连接设置", 'if (name === "config") {' in js and "loadLtxConfig();" in js)
    check("H40 二级目录容器", 'id="ltx-subnav"' in html and 'nav-sub' in html)
    i_nav = html.find('id="nav"')
    nav_block = html[i_nav : html.find("</nav>", i_nav)]
    check(
        "H40b 二级目录已移入侧边栏且不再位于 LTX 视图内",
        'id="ltx-subnav"' in nav_block and 'id="ltx-subnav"' not in ltx_block,
    )
    i_tb = ltx_block.find('id="ltx-task-toolbar"')
    tb_block = ltx_block[i_tb : ltx_block.find("</div>\n\n          <div class=\"ltx-status-strip\"", i_tb)]
    check(
        "H40c 快捷筛选胶囊与搜索及操作按钮在同一工具栏内",
        all(
            tok in tb_block
            for tok in (
                'id="ltx-search"',
                'id="ltx-counts"',
                'id="ltx-refresh-btn"',
                'id="ltx-scan-btn"',
                'id="ltx-select-page-btn"',
                'id="ltx-batch-btn"',
            )
        ),
    )
    p_scan = tb_block.find('id="ltx-scan-btn"')
    p_sel = tb_block.find('id="ltx-select-page-btn"')
    p_batch = tb_block.find('id="ltx-batch-btn"')
    check("H40d 全选本页按钮位于扫描与批量下载之间", 0 <= p_scan < p_sel < p_batch, (p_scan, p_sel, p_batch))
    check(
        "H40g 胶囊筛选栏简化为 6 个标签且暂无资源位于可补之后",
        'key: "todo"' in js
        and 'key: "none"' in js
        and 'key: "pending"' not in js
        and 'key: "found"' not in js
        and "暂无资源" in js
        and js.find('key: "todo"') < js.find('key: "none"') < js.find('key: "submitted"')
        and "暂无资源扫描" in html,
    )
    check("H40e LTX 页面不再写入 Emby 刷新完成消息", "Emby 刷新完成" not in js.split("function pollEmbyRefresh")[0] and 'ltxSetMsg("ltx-scan-msg", `Emby' not in js and 'ltxSetMsg(\n              "ltx-scan-msg",\n              `Emby' not in js)
    check(
        "H40f 前端包含全选本页与批量下载预览确认弹窗",
        "function toggleLtxSelectPage(" in js
        and "ltxSelected" in js
        and "preview: true" in js
        and 'confirmDialog("确认批量下载"' in js,
    )
    check(
        "H41 两个子页签",
        'data-ltx-tab="task"' in html and 'data-ltx-tab="settings"' in html,
    )
    check(
        "H42 设置面板默认隐藏",
        'data-ltx-pane="settings" hidden' in html,
    )
    check("H43 任务面板独立", 'data-ltx-pane="task"' in html)
    check(
        "H44 切换函数与记忆",
        "function switchLtxTab(" in js and "xiban.ltxTab" in js,
    )
    check(
        "H45 子页签样式",
        ".subnav-item.is-active" in css and ".ltx-pane[hidden]" in css,
    )
    check(
        "H46 静态资源带版本号",
        "app.css') }}?v={{ asset_ver }}" in html
        and "app.js') }}?v={{ asset_ver }}" in html,
    )
    check(
        "H47 缓存键不含空格",
        all(ch not in from_app.cache_key() for ch in ' \t\n·'),
    )

    css = open(os.path.join(BASE, "app", "static", "css", "app.css"), encoding="utf-8").read()
    check(
        "H48 撑满型页面不再留白",
        "#view-ltx.active," in css
        and ".card.card-fill {" in css
        and "flex: 1 1 auto;" in css,
    )
    check(
        "H49 结果区撑满卡片",
        ".card-fill > .result-box {" in css and "max-height: none;" in css,
    )
    check(
        "H50 日志滚动区也撑满",
        ".card-fill > .log-box {" in css and "height: auto;" in css,
    )
    check(
        "H51 四个撑满页面都在选择器里",
        all(
            f"#view-{name}.active," in css or f"#view-{name}.active {{" in css
            for name in ("hound", "dedup", "ltx", "logs")
        ),
    )
    check(
        "H52 日志页有 LTX 分类页签",
        'data-cat="ltx"' in html and 'data-count="ltx"' in html,
    )
    check(
        "H53 计数条有可补与模拟",
        "可补 <b>" in js and "c.dry_run" in js,
    )
    check(
        "H54 下拉说明可补含义",
        "可补（有资源未提交）" in html,
    )
    check(
        "H55 批量提示带跳过原因",
        "skipped_submitted" in js and "skipped_ltx" in js,
    )
    check(
        "H56 跑完提示还剩多少可补",
        "可再点一次" in js and "state.ltxCounts.ready" in js,
    )


# ---------------------------------------------------------------------------
# I. 日志分类
# ---------------------------------------------------------------------------
def section_i():
    print("[I] 日志分类")
    check("I1 分类名", logging_setup.CATEGORY_LABELS.get("ltx") == "LTX 洗版")
    check("I2 分类有效", "ltx" in logging_setup.VALID_CATEGORIES)
    check("I3 解析标签", logging_setup.parse_category("#ltx#扫描") == "ltx")
    check("I4 剥离标签", logging_setup.strip_category("#ltx#扫描") == "扫描")
    check("I5 未知回退", logging_setup.parse_category("没有标签") == "system")


# ---------------------------------------------------------------------------
# J. 资源站优先级
# ---------------------------------------------------------------------------
def section_j():
    print("[J] 资源站优先级")
    rows = [
        {"tid": 1, "website": "ftav"},
        {"tid": 2, "website": "ltxjav"},
        {"tid": 3, "website": "ltx"},
        {"tid": 4, "title": "无站点"},
    ]
    out, known = ltx.filter_by_site(rows, ["ltx", "ltxjav", "ftav"], ["ltx", "ltxjav", "ftav"])
    check("J1 识别到站点字段", known is True)
    check("J2 默认优先级排序", [r["tid"] for r in out] == [3, 2, 1, 4])
    out2, _ = ltx.filter_by_site(rows, ["ltx", "ltxjav", "ftav"], ["ftav", "ltxjav", "ltx"])
    check("J3 自定义优先级", [r["tid"] for r in out2] == [1, 2, 3, 4])
    out3, _ = ltx.filter_by_site(rows, ["ltx"], ["ltx"])
    check("J4 先过滤再排序", [r["tid"] for r in out3] == [3, 2, 4])
    out4, _ = ltx.filter_by_site(rows, [], ["ltx"])
    check("J5 不筛选也排序", [r["tid"] for r in out4] == [3, 2, 1, 4])
    out5, known5 = ltx.filter_by_site([{"tid": 9}], [], ["ltx"])
    check("J6 无站点字段 fail-open", known5 is False and len(out5) == 1)
    # ltxjav 不能被 ltx 抢走名次（完全相等优先于子串）
    rank_ltx = ltx._priority_rank("ltx", ["ltx", "ltxjav"])
    rank_ltxjav = ltx._priority_rank("ltxjav", ["ltx", "ltxjav"])
    check("J7 相等优先于子串", rank_ltx < rank_ltxjav)

    cfgj = ltx_store.normalize_ltx_config({"SITE_PRIORITY": "ftav, ltx"})
    check("J8 优先级归一", cfgj["SITE_PRIORITY"] == ["ftav", "ltx"])
    cfge = ltx_store.normalize_ltx_config({"SITE_PRIORITY": []})
    check("J9 空值回默认", cfge["SITE_PRIORITY"] == ["ltx", "ltxjav", "ftav"])

    # 扫描时优先用排在前面的站点（保留旧字段无损兼容断言；新版主链路走 SECTIONS）
    reset_store()
    cfg = base_cfg(LIBRARIES=[dict(lib(judge="path", auto_download=False))])
    cfg["SOURCE_SITES"] = ["ltx", "ltxjav", "ftav"]
    cfg["SITE_PRIORITY"] = ["ftav", "ltx"]
    cfg["SECTIONS"] = ["LTXJAV", "LTX破解", "LTX"]
    ltx_store.save_ltx_config(cfg)
    FAKE.reset()
    FAKE.add("GET", "/Library/MediaFolders", lambda u, kw: Resp(200, {"Items": [{"Id": "lib1", "Name": "日本有码"}]}))
    FAKE.add(
        "GET",
        "/Items",
        lambda u, kw: Resp(200, {"Items": [{"Id": "i1", "Name": "ABP-777", "Path": "/m/ABP-777.mp4"}]}),
    )
    FAKE.add(
        "POST",
        "/api/v1/articles/search",
        lambda u, kw: Resp(
            200,
            {
                "data": [
                    {"tid": 21, "title": "LTX版", "section": "LTX"},
                    {"tid": 22, "title": "LTXJAV版", "section": "LTXJAV"},
                ]
            },
        ),
    )
    FAKE.add("POST", "/api/v1/articles/library-status", lambda u, kw: Resp(200, {"data": []}))
    res = ltx.run_library_task("lib1", trigger="manual", dry_run=True)
    check("J10 扫描成功", res.get("ok") is True)
    item = ltx_store.get_item("ABP-777") or {}
    check("J11 按板块优先级取 tid", item.get("source_tid") == 22 and item.get("source_section") == "LTXJAV", str(item))


# ---------------------------------------------------------------------------
# K. cron 定时与全量 / 增量
# ---------------------------------------------------------------------------
class _FakeTime:
    """只替换 localtime / strftime，其余属性透传给真正的 time 模块。"""

    def __init__(self, st):
        self._st = st

    def localtime(self, *args):
        if args:
            return time.localtime(*args)
        return self._st

    def strftime(self, fmt, t=None):
        return time.strftime(fmt, t or self._st)

    def __getattr__(self, name):
        return getattr(time, name)


def section_k():
    print("[K] cron 定时与全量/增量")

    # ---- 表达式解析 ----
    spec, err = ltx_store.cron_parse("0 3 * * *")
    check("K1 解析成功", spec is not None and err == "", err)
    check("K2 分/时取值", spec["minute"] == {0} and spec["hour"] == {3})
    check(
        "K3 日/月/周为任意",
        spec["dom_any"] and spec["dow_any"] and spec["month"] == set(range(1, 13)),
    )

    spec, err = ltx_store.cron_parse("*/30 * * * *")
    check("K4 步长", spec["minute"] == {0, 30}, str(err))

    spec, _ = ltx_store.cron_parse("0 9-17 * * *")
    check("K5 范围", spec["hour"] == set(range(9, 18)))

    spec, _ = ltx_store.cron_parse("0 1,13 * * *")
    check("K6 逗号列表", spec["hour"] == {1, 13})

    spec, _ = ltx_store.cron_parse("0 0 1 jan *")
    check("K7 月份英文缩写", spec["month"] == {1})

    spec, _ = ltx_store.cron_parse("0 4 * * mon")
    check("K8 星期英文缩写", spec["dow"] == {1})

    spec, _ = ltx_store.cron_parse("0 0 * * 7")
    check("K9 周日 7 归一为 0", spec["dow"] == {0})

    spec, _ = ltx_store.cron_parse("0 0 3 * * *")
    check("K10 六段丢秒位", spec["hour"] == {3})

    spec, _ = ltx_store.cron_parse("@daily")
    check("K11 别名 @daily", spec["minute"] == {0} and spec["hour"] == {0})

    spec, err = ltx_store.cron_parse("60 * * * *")
    check("K12 越界报错", spec is None and "超出" in err, err)

    spec, err = ltx_store.cron_parse("0 3 * *")
    check("K13 段数不对", spec is None and "5 段" in err, err)

    check("K14 cron_valid 合法", ltx_store.cron_valid("0 3 * * *") == (True, ""))
    ok, err = ltx_store.cron_valid("随便写")
    check("K15 cron_valid 非法", ok is False and err != "")

    # ---- 时刻匹配 ----
    monday_3 = time.struct_time((2026, 1, 5, 3, 0, 0, 0, 5, -1))  # 2026-01-05 周一
    check("K16 命中", ltx_store.cron_match("0 3 * * *", monday_3))
    check("K17 分钟不符不命中", not ltx_store.cron_match("1 3 * * *", monday_3))
    check("K18 周几命中", ltx_store.cron_match("0 3 * * 1", monday_3))
    check("K19 周几不符不命中", not ltx_store.cron_match("0 3 * * 2", monday_3))
    check("K20 非法表达式不命中", not ltx_store.cron_match("bad", monday_3))

    base = time.mktime((2026, 1, 5, 3, 0, 0, 0, 5, -1))
    nxt = ltx_store.cron_next("0 3 * * *", base)
    check("K21 下次为次日", time.localtime(nxt)[:5] == (2026, 1, 6, 3, 0), str(time.localtime(nxt)[:5]))
    check("K22 非法表达式返回 0", ltx_store.cron_next("bad", base) == 0.0)
    nxt2 = ltx_store.cron_next("*/30 * * * *", base)
    check("K23 半小时一次", time.localtime(nxt2)[:5] == (2026, 1, 5, 3, 30), str(time.localtime(nxt2)[:5]))

    # ---- 归一化与旧数据迁移 ----
    lib_new = ltx_store.normalize_library(
        {"id": "L1", "name": "有码", "cron_none": "0 3 * * *"}
    )
    check(
        "K24 cron_none 字段保留",
        lib_new["cron_none"] == "0 3 * * *" and "cron_full" not in lib_new and "cron_incr" not in lib_new,
    )
    check(
        "K25 旧的定时字段已移除",
        "schedule_times" not in lib_new and "schedule_enabled" not in lib_new,
    )

    lib_old = ltx_store.normalize_library(
        {"id": "L2", "name": "旧配置", "cron_full": "0 3 * * *", "cron_incr": "*/30 * * * *", "schedule_enabled": True, "schedule_times": ["03:00", "15:30"]}
    )
    check("K26 旧 cron_full/cron_incr 不自动迁入 cron_none", lib_old["cron_none"] == "", lib_old["cron_none"])

    lib_empty = ltx_store.normalize_library({"id": "L3"})
    check("K28 默认不启用定时", lib_empty["cron_none"] == "")

    # ---- 保存时校验 ----
    reset_store()
    ok, msg = ltx_store.save_ltx_config(
        base_cfg(LIBRARIES=[lib(id="L1", name="有码", cron_none="0 3 * *")])
    )
    check("K29 非法 cron 拒绝保存", ok is False and "cron 无效" in str(msg), str(msg))
    check("K30 拒绝时给出写法示例", "0 3 * * *" in str(msg))

    ok, saved = ltx_store.save_ltx_config(
        base_cfg(LIBRARIES=[lib(id="L1", name="有码", cron_none="0 3 * * *")])
    )
    check("K31 合法 cron 保存成功", ok is True and isinstance(saved, dict))

    client = create_app().test_client()
    res = client.post(
        "/api/ltx/config",
        json={"LIBRARIES": [{"id": "L9", "name": "写错", "cron_none": "0 25 * * *"}]},
    )
    check("K32 接口返回 400", res.status_code == 400, str(res.status_code))
    check("K33 接口说明原因", "cron 无效" in (res.get_json() or {}).get("error", ""))

    # ---- 调度触发 ----
    reset_store()
    fake_st = time.struct_time((2026, 1, 5, 3, 0, 0, 0, 5, -1))
    ltx_store._cfg = ltx_store.normalize_ltx_config(
        base_cfg(
            LIBRARIES=[
                lib(id="L1", name="有码", cron_none="0 3 * * *"),
                lib(id="L2", name="停用", enabled=False, cron_none="0 3 * * *"),
                lib(id="L3", name="别的点", cron_none="0 4 * * *"),
            ]
        )
    )
    ltx_store._state = None

    fired = []

    def _rec(lib, expr):
        fired.append((lib["id"], expr))

    real_time = ltx_store.time
    real_fire = ltx_store._sched_fire
    ltx_store.time = _FakeTime(fake_st)
    ltx_store._sched_fire = _rec
    try:
        ltx_store._sched_tick()
        time.sleep(0.1)
        check(
            "K34 命中的启用库触发暂无资源扫描",
            fired == [("L1", "0 3 * * *")],
            str(fired),
        )
        ltx_store._sched_tick()
        time.sleep(0.1)
        check("K35 同一分钟只触发一次", len(fired) == 1, str(len(fired)))
        slots = [k for k in (ltx_store.load_state().get("sched") or {}) if k.startswith("L1|")]
        check(
            "K36 触发记录已落盘",
            len(slots) == 1 and slots[0] == "L1|none|2026-01-05T03:00",
            str(slots),
        )
    finally:
        ltx_store.time = real_time
        ltx_store._sched_fire = real_fire

    status = ltx_store.scheduler_status()
    check(
        "K37 状态给出下次时间",
        len(status["next"]) >= 1
        and status["next"][0]["cron"] in ("0 3 * * *", "0 4 * * *")
        and status["next"][0]["next_at"] > 0,
        str(status["next"][:1]),
    )
    check("K38 状态标明暂无资源扫描/刷新", status["next"][0]["mode_label"] in ("暂无资源扫描", "Emby 刷新"))
    check("K39 状态含可读时间", bool(status["next"][0]["time"]))

    reset_store()
    ltx_store._cfg = ltx_store.normalize_ltx_config(
        base_cfg(
            LIBRARIES=[
                lib(id="L1", name="正常", cron_none="0 3 * * *"),
                lib(id="L2", name="写错", cron_none="0 99 * * *"),
            ]
        )
    )
    status = ltx_store.scheduler_status()
    check(
        "K40 非法表达式排最前",
        bool(status["next"]) and status["next"][0]["library_id"] == "L2",
        str(status["next"][:1]),
    )
    check(
        "K41 非法表达式带错误原因",
        bool(status["next"]) and status["next"][0]["valid"] is False and status["next"][0]["error"],
    )

    # ---- 按标签扫描（暂无资源扫描） ----
    check(
        "K42 模式归一（增量）",
        ltx_api._norm_mode("增量") == "incr" and ltx_api._norm_mode("INCR") == "incr",
    )
    check(
        "K43 模式默认全量",
        ltx_api._norm_mode("") == "full" and ltx_api._norm_mode(None) == "full",
    )

    reset_store()
    ltx_store._cfg = ltx_store.normalize_ltx_config(base_cfg(LIBRARIES=[lib(id="L1", name="有码")]))
    ltx_store._state = None
    ltx_store.clear_state()
    FAKE.reset()
    FAKE.add(
        "POST",
        "/api/v1/articles/search",
        lambda u, kw: Resp(200, {"data": [{"tid": 88, "title": "新出 LTX", "website": "ltx"}]})
        if (kw.get("json") or {}).get("number") == "ABP-N1"
        else Resp(200, {"data": []}),
    )
    ltx_store.upsert_item("ABP-N1", title="暂无转可补", library_id="L1", is_ltx=False, source_state="none")
    ltx_store.upsert_item("ABP-N2", title="依然暂无", library_id="L1", is_ltx=False, source_state="none")
    ltx_store.upsert_item("ABP-SUB", title="已提交不纳入暂无", library_id="L1", is_ltx=False, source_state="none", download_state="submitted")
    ltx_store.upsert_item("ABP-LTX", title="已是LTX不纳入暂无", library_id="L1", is_ltx=True, source_state="none")

    b_none_check = client.get("/api/ltx/items?only=none").get_json() or {}
    check(
        "K44 暂无资源标签排除已提交与已是LTX",
        b_none_check.get("total") == 2 and (b_none_check.get("counts") or {}).get("none") == 2,
        str(b_none_check.get("counts")),
    )

    r_tab = ltx.run_tab_scan(only="none", library_id="L1", trigger="schedule")
    check(
        "K45 run_tab_scan 扫暂无资源命中转可补且不自动下载",
        r_tab.get("ok") is True
        and r_tab.get("scanned") == 2
        and r_tab.get("found") == 1
        and r_tab.get("still_none") == 1
        and r_tab.get("submitted") == 0
        and ltx_store.get_item("ABP-N1").get("source_state") == "found"
        and ltx_store.get_item("ABP-N1").get("download_state", "") != "submitted"
        and ltx_store.get_item("ABP-N2").get("source_state") == "none",
        str(r_tab),
    )

    r_api_tab = client.post("/api/ltx/scan_all", json={"only": "none", "library_id": "L1"})
    check("K46 POST /api/ltx/scan_all 支持按标签扫描", r_api_tab.status_code == 200)
    for _ in range(100):
        jb = client.get("/api/ltx/job").get_json()["job"]
        if not jb.get("running"):
            break
        time.sleep(0.02)
    check(
        "K46b 按标签扫描任务完成且只扫剩余 1 部暂无资源",
        (jb.get("result") or {}).get("scanned") == 1 and (jb.get("result") or {}).get("only") == "none",
        str(jb),
    )

    # ---- 前端与启动横幅 ----
    html = open(os.path.join(BASE, "app", "templates", "index.html"), encoding="utf-8").read()
    js = open(os.path.join(BASE, "app", "static", "js", "app.js"), encoding="utf-8").read()
    css = open(os.path.join(BASE, "app", "static", "css", "app.css"), encoding="utf-8").read()
    fac = open(os.path.join(BASE, "app", "factory.py"), encoding="utf-8").read()

    check("K47 单个扫描按钮", 'id="ltx-scan-btn"' in html and 'id="ltx-scan-full-btn"' not in html)
    check("K48 cron_none 输入框", 'class="l-cron-none"' in js and 'class="l-cron-full"' not in js)
    check("K49 cron 写法提示", "ltx-cron-hint" in js and "cron 5 段" in js)
    check("K50 提示样式", ".ltx-cron-hint" in css)
    check("K51 按钮绑定按标签扫描", "scanSelectedLtx" in js and '"/api/ltx/scan_all"' in js)
    check("K52 收集 cron_none 字段", "cron_none:" in js and "cron_full:" not in js)
    check("K53 横幅按规则组统计", "规则组=" in fac and "dcfg.get('RULES', [])" not in fac)
    check("K54 横幅统计子规则", "child_total" in fac)

def section_l():
    print("[L] >3000 条保留、Emby 定时刷新、海报缓存与保存隔离")

    # ---- L1: 解除 3000 条截断 Bug ----
    reset_store()
    ltx_store.clear_state()
    ltx_store.save_ltx_config(base_cfg(LIBRARIES=[lib(id="L1", name="大媒体库")]))
    check("L1 MAX_STATE_ITEMS 远大于 3000", ltx_store.MAX_STATE_ITEMS >= 100000, ltx_store.MAX_STATE_ITEMS)
    for i in range(1, 3106):
        ltx_store.upsert_item(f"BIG-{i:04d}", title=f"影片{i}", library_id="L1", library_name="大媒体库", is_ltx=(i % 2 == 0))
    ltx_store.save_state()
    ltx_store._state = None
    reloaded = ltx_store.all_items()
    check("L2 落盘重读保留全部 3105 条（不卡 3000）", len(reloaded) == 3105, str(len(reloaded)))
    client = create_app().test_client()
    r_big = client.get("/api/ltx/items?page=1&page_size=20")
    d_big = r_big.get_json() or {}
    check("L3 /api/ltx/items 统计全部 3105 条", (d_big.get("counts") or {}).get("total") == 3105, d_big.get("counts"))

    # ---- L2: EMBY_REFRESH_CRON 校验、保存隔离与调度 ----
    reset_store()
    ltx_store.save_ltx_config(base_cfg(EMBY_BASE="http://emby.test", EMBY_KEY="k1", LIBRARIES=[lib(id="L1", name="有码")]))
    r_bad = client.post("/api/ltx/config", json={"EMBY_REFRESH_CRON": "bad cron"})
    check("L4 非法 Emby 刷新 cron 返回 400", r_bad.status_code == 400, r_bad.status_code)
    r_conn = client.post("/api/ltx/config", json={"EMBY_REFRESH_CRON": "0 4 * * *", "EMBY_BASE": "http://emby2.test"})
    check("L5 合法 Emby 刷新 cron 保存成功", r_conn.status_code == 200)
    cfg_after_conn = ltx_store.current_ltx_config()
    check("L6 只保存连接设置时保留 LIBRARIES", len(cfg_after_conn.get("LIBRARIES") or []) == 1 and cfg_after_conn["LIBRARIES"][0]["id"] == "L1")
    r_libs = client.post("/api/ltx/config", json={"LIBRARIES": [lib(id="L1", name="有码", cron_none="0 3 * * *"), lib(id="L2", name="欧美")]})
    check("L7 只保存策略成功", r_libs.status_code == 200)
    cfg_after_libs = ltx_store.current_ltx_config()
    check("L8 只保存策略时保留连接与刷新 cron", cfg_after_libs["EMBY_BASE"] == "http://emby2.test" and cfg_after_libs["EMBY_REFRESH_CRON"] == "0 4 * * *")

    st_sched = ltx_store.scheduler_status()
    check("L9 scheduler_status 包含 Emby 刷新", any(x["mode"] == "refresh" and x["mode_label"] == "Emby 刷新" for x in st_sched["next"]), st_sched["next"])

    fake_4am = time.struct_time((2026, 1, 5, 4, 0, 0, 0, 5, -1))
    ref_fired = []
    real_time = ltx_store.time
    real_fire_ref = ltx_store._sched_fire_refresh
    ltx_store.time = _FakeTime(fake_4am)
    ltx_store._sched_fire_refresh = lambda expr: ref_fired.append(expr)
    try:
        ltx_store._sched_tick()
        time.sleep(0.1)
        ltx_store._sched_tick()
        time.sleep(0.1)
        check("L10 Emby 刷新 cron 到点只触发一次", ref_fired == ["0 4 * * *"], str(ref_fired))
    finally:
        ltx_store.time = real_time
        ltx_store._sched_fire_refresh = real_fire_ref

    # ---- L3: refresh_emby 完全独立于 LTX（不依赖 LIBRARIES、不写 ltx_state、不查 avdb、不触碰 progress("ltx")） ----
    reset_store()
    ltx_store.clear_state()
    emby_cache.clear_cache()
    ltx.clear_cover_cache()
    progress.reset()
    ltx_store.save_ltx_config(
        base_cfg(
            EMBY_BASE="http://emby.test",
            EMBY_KEY="k1",
            LIBRARIES=[],  # 故意清空 LTX 媒体库，验证 Emby 刷新不依赖它
        )
    )
    # 预置 Emby 缓存：e_del 已从 Emby 删除；e_mv 从 L1 移到 L2
    emby_cache.upsert_item("e_del", fanhao="ABP-999", title="已删", library_id="L1", library_name="有码")
    emby_cache.upsert_item("e_mv", fanhao="ABP-333", title="移动", library_id="L1", library_name="有码")
    # 预置 LTX 候选：refresh_emby 绝不能改动它
    ltx_store.upsert_item("ABP-LTX-KEEP", title="保留", emby_id="e_keep", library_id="L1", library_name="有码", is_ltx=True, judge_hits=["avdb:ltx"])
    fake_jpg = b"\xff\xd8\xff\xe0FAKECOVER"

    def _fake_libs(u, kw):
        return Resp(
            200,
            {
                "Items": [
                    {"Id": "L1", "Name": "有码"},
                    {"Id": "L2", "Name": "欧美"},
                ]
            },
        )

    def _fake_items(u, kw):
        pid = (kw.get("params") or {}).get("ParentId")
        if pid == "L1":
            return Resp(
                200,
                {
                    "Items": [
                        {"Id": "e1", "Name": "ABP-001 新标题", "Path": "/m/ABP-001.mp4", "BackdropImageTags": ["tag1"]},
                        {"Id": "e2", "Name": "ABP-002", "Path": "/m/ABP-002-ltx.mp4", "ImageTags": {"Primary": "p2"}},
                    ]
                },
            )
        return Resp(
            200,
            {
                "Items": [
                    {"Id": "e_mv", "Name": "ABP-333", "Path": "/m2/ABP-333.mp4", "ImageTags": {"Thumb": "t3"}},
                ]
            },
        )

    def _fake_img(u, kw):
        return Resp(200, None, headers={"Content-Type": "image/jpeg"}, content=fake_jpg)

    # 先验证空 LIBRARIES 下 EMBY_REFRESH_CRON 仍可正常触发
    ltx_store._cfg = ltx_store.normalize_ltx_config(
        base_cfg(EMBY_BASE="http://emby.test", EMBY_KEY="k1", EMBY_REFRESH_CRON="0 4 * * *", LIBRARIES=[])
    )
    fake_4am2 = time.struct_time((2026, 1, 6, 4, 0, 0, 1, 6, -1))
    ref_fired2 = []
    real_time = ltx_store.time
    real_fire_ref = ltx_store._sched_fire_refresh
    ltx_store.time = _FakeTime(fake_4am2)
    ltx_store._sched_fire_refresh = lambda expr: ref_fired2.append(expr)
    try:
        ltx_store._sched_tick()
        time.sleep(0.1)
        check("L10b 未配 LTX 媒体库时 EMBY_REFRESH_CRON 仍触发", ref_fired2 == ["0 4 * * *"], str(ref_fired2))
    finally:
        ltx_store.time = real_time
        ltx_store._sched_fire_refresh = real_fire_ref

    FAKE.reset()
    FAKE.add("GET", "/Library/MediaFolders", _fake_libs)
    FAKE.add("GET", "/Items/", _fake_img)
    FAKE.add("GET", "/Items", _fake_items)
    res_ref = ltx.refresh_emby(trigger="manual")
    check("L11 refresh_emby 成功（无需 LTX LIBRARIES）", res_ref.get("ok") is True, str(res_ref))
    check("L12 同步条目数=3、缓存海报=3、移除=1", res_ref.get("items") == 3 and res_ref.get("covers_updated") == 3 and res_ref.get("removed") == 1, str(res_ref))
    check("L13 Emby 缓存已落盘到 /config/emby_covers/ 且含 3 条", len(emby_cache.all_items()) == 3 and os.path.basename(ltx.cover_cache_dir()) == "emby_covers")
    check("L14 未污染 ltx_store 候选（仅保留原有 ABP-LTX-KEEP）", set(ltx_store.all_items().keys()) == {"ABP-LTX-KEEP"}, str(list(ltx_store.all_items().keys())))
    check("L15 未调用 avdb 且未触碰 progress('ltx')", FAKE.count("POST", "/api/v1/") == 0 and progress.snapshot("ltx")["started_at"] == 0, progress.snapshot("ltx"))
    check("L16 Emby 已删条目 e_del 从缓存移除，e_mv 跨库不误删", not emby_cache.get_item("e_del") and emby_cache.get_item("e_mv").get("library_id") == "L2")

    # 读缓存不再打 Emby 网络（LTX 可单向复用 Emby 同步的封面缓存）
    before_calls = len([c for c in FAKE.calls if "/Images/" in c["url"]])
    got = ltx.fetch_cover("ABP-001")
    after_calls = len([c for c in FAKE.calls if "/Images/" in c["url"]])
    check("L17 fetch_cover 单向命中 Emby 缓存不请求网络", got is not None and got[0] == fake_jpg and before_calls == after_calls, (before_calls, after_calls))

    # 某个库读取失败时不误删该库缓存条目
    FAKE.reset()
    FAKE.add("GET", "/Library/MediaFolders", _fake_libs)
    FAKE.add("GET", "/Items", lambda u, kw: Resp(500, {"error": "boom"}) if (kw.get("params") or {}).get("ParentId") == "L1" else Resp(200, {"Items": [{"Id": "e_mv", "Name": "ABP-333", "Path": "/m2/ABP-333.mp4"}]}))
    res_err = ltx.refresh_emby(trigger="manual")
    check("L18 某个库失败返回 ok=False", res_err.get("ok") is False)
    check("L19 失败库缓存条目不会被误删", bool(emby_cache.get_item("e1")) and bool(emby_cache.get_item("e2")))

    # refresh_emby 之后执行 LTX 增量扫描，不会把刚同步的 ABP-001/002 误判为已扫过而跳过
    ltx_store.save_ltx_config(base_cfg(EMBY_BASE="http://emby.test", EMBY_KEY="k1", LIBRARIES=[lib(id="L1", name="有码", judge="path")]))
    FAKE.reset()
    FAKE.add("GET", "/Items", _fake_items)
    FAKE.add("POST", "/api/v1/articles/search", lambda u, kw: Resp(200, {"data": []}))
    res_incr = ltx.run_library_task("L1", trigger="manual", dry_run=True, mode="incr")
    check("L20 refresh_emby 后 LTX 增量扫描不误跳过", res_incr.get("ok") is True and res_incr.get("scanned") == 2 and res_incr.get("skipped") == 0, str(res_incr))

    # POST/GET /api/ltx/refresh_emby 使用独立 refresh_job，不占用 LTX _job
    FAKE.reset()
    FAKE.add("GET", "/Library/MediaFolders", _fake_libs)
    FAKE.add("GET", "/Items/", _fake_img)
    FAKE.add("GET", "/Items", _fake_items)
    r_post = client.post("/api/ltx/refresh_emby", json={})
    d_post = r_post.get_json() or {}
    check("L21 POST /api/ltx/refresh_emby 返回独立 refresh_job", r_post.status_code == 200 and "refresh_job" in d_post and "job" not in d_post, str(d_post))
    check("L22 LTX _job 未被占用", client.get("/api/ltx/job").get_json()["job"]["running"] is False)
    for _ in range(100):
        st_r = client.get("/api/ltx/refresh_emby").get_json() or {}
        if not (st_r.get("refresh_job") or {}).get("running"):
            break
        time.sleep(0.02)
    check("L23 GET /api/ltx/refresh_emby 正常收尾", (st_r.get("refresh") or {}).get("ok") is True, str(st_r))

    # POST /api/ltx/reset 不删除 Emby 海报缓存
    r_rst = client.post("/api/ltx/reset")
    check("L24 POST /api/ltx/reset 保留 Emby 海报缓存", r_rst.status_code == 200 and os.path.isfile(ltx.emby_cover_cache_path("e1")))

    # 日志分类归属 #emby#，不归属 #ltx#
    log_fp = os.path.join(CFG, "logs", "xiban.log")
    log_text = open(log_fp, encoding="utf-8", errors="replace").read() if os.path.isfile(log_fp) else ""
    check("L25 Emby 同步日志归属 #emby# 而非 #ltx#", "#emby#📺 [Emby 同步]" in log_text and "#ltx#📺 [Emby 同步]" not in log_text)

    # 前端 js 与模板隔离检查
    js = open(os.path.join(BASE, "app", "static", "js", "app.js"), encoding="utf-8").read()
    html = open(os.path.join(BASE, "app", "templates", "index.html"), encoding="utf-8").read()
    trig_start = js.find("async function triggerEmbyRefresh()")
    trig_block = js[trig_start : js.find("function pollEmbyRefresh()", trig_start)]
    check("L26 前端 triggerEmbyRefresh 走独立 pollEmbyRefresh 且不调 startLtxPoll", "pollEmbyRefresh()" in trig_block and "startLtxPoll" not in trig_block)
    check("L27 模板说明指向 /config/emby_covers/", "/config/emby_covers/" in html)


# ---------------------------------------------------------------------------
# M. avdb 板块拉取、精确匹配与多选优先级
# ---------------------------------------------------------------------------
def section_m():
    print("[M] avdb 资源板块与多选优先级")
    # 归一化：保留大小写、去重、保序、允许空
    secs = ltx_store._norm_sections(["LTX破解", " ltx破解 ", "LTXJAV", "LTX", "4K原版"])
    check("M1 _norm_sections 保留大小写并去重保序", secs == ["LTX破解", "LTXJAV", "LTX", "4K原版"], str(secs))
    check("M2 _norm_sections 空值返回空列表", ltx_store._norm_sections([]) == [] and ltx_store._norm_sections("") == [])
    lib_mig = ltx_store.normalize_library({"id": "l1", "section": "LTX破解"})
    check("M3 老字段 section 自动迁移为 sections", lib_mig["sections"] == ["LTX破解"] and lib_mig["section"] == "LTX破解", str(lib_mig))
    lib_override = ltx_store.normalize_library({"id": "l2", "section": "旧值", "sections": ["LTXJAV", "LTX"]})
    check("M4 sections 优先于旧 section", lib_override["sections"] == ["LTXJAV", "LTX"] and lib_override["section"] == "", str(lib_override))

    # _parse_sections_payload 多格式容错 + 同名累加 + 置顶排序
    p1 = ltx._parse_sections_payload({"code": 0, "data": [{"section": "LTX破解", "count": 10185}, {"name": "LTXJAV", "total": "10120"}]})
    check("M5 解析对象列表", p1 == [{"name": "LTX破解", "count": 10185}, {"name": "LTXJAV", "count": 10120}], str(p1))
    p1b = ltx._parse_sections_payload(
        {
            "code": 0,
            "data": [
                {"name": "亚洲有码", "count": 161299},
                {"name": "LTX", "count": 136},
                {"name": "LTX破解", "count": 6000},
                {"name": "4K原版", "count": 6206},
                {"name": "LTXJAV", "count": 10120},
                {"name": "LTX破解", "count": 4185},
            ],
        }
    )
    check(
        "M5b 同名板块累加计数且 LTX 置顶其余倒序",
        p1b
        == [
            {"name": "LTX破解", "count": 10185},
            {"name": "LTXJAV", "count": 10120},
            {"name": "LTX", "count": 136},
            {"name": "亚洲有码", "count": 161299},
            {"name": "4K原版", "count": 6206},
        ],
        str(p1b),
    )
    p2 = ltx._parse_sections_payload({"data": ["LTX破解", "MGS", "ltx破解"]})
    check("M6 解析字符串列表并去重", p2 == [{"name": "LTX破解", "count": None}, {"name": "MGS", "count": None}], str(p2))
    p3 = ltx._parse_sections_payload({"code": 0, "data": {"LTX破解": 10185, "4K原版": 6206}})
    check("M7 解析字典映射", p3 == [{"name": "LTX破解", "count": 10185}, {"name": "4K原版", "count": 6206}], str(p3))

    # avdb_sections 401 自动重登重试
    reset_store()
    FAKE.reset()
    sec_calls = {"n": 0}
    def _fake_sec(url, kw):
        sec_calls["n"] += 1
        auth = (kw.get("headers") or {}).get("Authorization", "")
        if "fresh.jwt.tok" in auth:
            return Resp(200, {"code": 0, "data": [{"name": "LTX破解", "count": 10185}, {"name": "LTXJAV", "count": 10120}]})
        return Resp(401, {"message": "expired"})
    FAKE.add("GET", "/api/v1/articles/categories", _fake_sec)
    FAKE.add("POST", "/api/v1/users/login", lambda u, kw: Resp(200, {"code": 0, "data": {"access_token": "fresh.jwt.tok"}}))
    ltx_store.set_cached_token("old.jwt.tok")
    cfg_m = base_cfg(AVDB_TOKEN="", AVDB_USER="u", AVDB_PASS="p")
    got_secs, sec_err = ltx.avdb_sections(cfg_m)
    check("M8 avdb_sections 401 自动重登重试", sec_err == "" and sec_calls["n"] == 2 and len(got_secs) == 2, (sec_err, sec_calls["n"], got_secs))

    # /api/ltx/sections GET 与 POST（临时凭据）
    app = create_app()
    client = app.test_client()
    ltx_store.save_ltx_config(cfg_m)
    FAKE.reset()
    seen_bases = []
    def _fake_sec_api(url, kw):
        seen_bases.append(url)
        return Resp(200, {"code": 0, "data": [{"name": "LTX破解", "count": 10185}, {"name": "LTX", "count": 136}]})
    FAKE.add("GET", "/api/v1/articles/categories", _fake_sec_api)
    FAKE.add("POST", "/api/v1/users/login", lambda u, kw: Resp(200, {"code": 0, "data": {"access_token": "fresh.jwt.tok"}}))
    r_get = client.get("/api/ltx/sections")
    check("M9 GET /api/ltx/sections 正常返回", r_get.status_code == 200 and r_get.get_json()["ok"] is True and len(r_get.get_json()["sections"]) == 2, str(r_get.get_json()))
    r_post = client.post("/api/ltx/sections", json={"AVDB_BASE": "http://temp-avdb.test", "AVDB_PASS": "****"})
    check("M10 POST /api/ltx/sections 支持临时地址且保留打码密码", r_post.status_code == 200 and any("temp-avdb.test" in u for u in seen_bases), str(seen_bases))

    # filter_by_section 精确匹配与保序（LTX 不能误匹配 LTX破解 / LTXJAV）
    sample_rows = [
        {"tid": 1, "section": "LTX破解"},
        {"tid": 2, "section": "LTXJAV"},
        {"tid": 3, "section": "LTX"},
        {"tid": 4, "section": "亚洲有码"},
    ]
    f1, k1 = ltx.filter_by_section(sample_rows, ["LTX"])
    check("M11 精确匹配 LTX 不误撞 LTX破解/LTXJAV", k1 is True and [r["tid"] for r in f1] == [3], str(f1))
    f2, k2 = ltx.filter_by_section(sample_rows, ["LTXJAV", "LTX破解", "LTX"])
    check("M12 按多选顺序排序", k2 is True and [r["tid"] for r in f2] == [2, 1, 3], str(f2))
    f3, k3 = ltx.filter_by_section([{"tid": 9, "title": "no-sec"}], ["LTX"])
    check("M13 无板块字段标记 unknown", k3 is False and len(f3) == 1)

    # 继承与覆盖 + 无板块字段回退逐板块查询 + download_by_fanhao + source_section 透传
    reset_store()
    ltx_store.clear_state()
    cfg_p = base_cfg(
        SECTIONS=["LTXJAV", "LTX破解"],
        DRY_RUN=True,
        LIBRARIES=[
            dict(lib(id="libA", judge="path", sections=[])),
            dict(lib(id="libB", judge="path", sections=["LTX"])),
        ],
    )
    ltx_store.save_ltx_config(cfg_p)
    check("M14 媒体库留空继承全局 SECTIONS", ltx.effective_sections(cfg_p, cfg_p["LIBRARIES"][0]) == ["LTXJAV", "LTX破解"])
    check("M15 媒体库非空覆盖全局 SECTIONS", ltx.effective_sections(cfg_p, cfg_p["LIBRARIES"][1]) == ["LTX"])

    # 回退场景：搜索结果不带 section 字段时，按优先级顺序逐个传 section 参数
    FAKE.reset()
    queried_secs = []
    def _fake_search_fb(url, kw):
        sec = (kw.get("json") or {}).get("section")
        queried_secs.append(sec)
        if sec == "LTX破解":
            return Resp(200, {"data": [{"tid": 88, "title": "命中LTX破解"}]})
        return Resp(200, {"data": [{"tid": 77, "title": "无板块字段"}] if not sec else []})
    FAKE.add("POST", "/api/v1/articles/search", _fake_search_fb)
    dl_res = ltx.download_by_fanhao("TEST-001", dry_run=True)
    check(
        "M16 无板块字段时按顺序逐板块回退查询",
        dl_res.get("ok") is True and dl_res.get("tid") == 88 and dl_res.get("section") == "LTX破解" and queried_secs == [None, "LTXJAV", "LTX破解"],
        (dl_res, queried_secs),
    )

    # /api/ltx/items 透传 source_section
    r_items = client.get("/api/ltx/items?q=TEST-001")
    it_rows = (r_items.get_json() or {}).get("items") or []
    check("M17 /api/ltx/items 透传 source_section", bool(it_rows) and it_rows[0].get("source_section") == "LTX破解", str(it_rows))


# ---------------------------------------------------------------------------
# N. 同板块体积降序与跨板块逐级回退提交
# ---------------------------------------------------------------------------
def section_n():
    print("[N] 体积排序与逐级回退提交")

    # ---- N1~N9: 体积解析与格式化 ----
    check("N1 解析 GB", abs(ltx._parse_size_bytes("6.80 GB") - 6.80 * 1024**3) < 1)
    check("N2 解析 MB", abs(ltx._parse_size_bytes("850 MB") - 850 * 1024**2) < 1)
    check("N3 解析 TB", abs(ltx._parse_size_bytes("1.2 TB") - 1.2 * 1024**4) < 1)
    check("N4 解析 KB", abs(ltx._parse_size_bytes("500 KB") - 500 * 1024) < 1)
    check("N5 数值字节", ltx._parse_size_bytes(1048576) == 1048576.0)
    check("N6 size_mb / size_gb 字段", abs(ltx._size_bytes_of({"size_mb": 512}) - 512 * 1024**2) < 1 and abs(ltx._size_bytes_of({"size_gb": 2.5}) - 2.5 * 1024**3) < 1)
    check("N7 嵌套字典体积", abs(ltx._size_bytes_of({"detail": {"file_size": "3.2GB"}}) - 3.2 * 1024**3) < 1)
    check(
        "N8 标题兜底解析且 4K/1080p 不误判",
        abs(ltx._size_bytes_of({"title": "ABP-123 [4.5GB] 1080p"}) - 4.5 * 1024**3) < 1
        and ltx._size_bytes_of({"title": "ABP-123 4K 5G 1080p"}) == -1.0,
    )
    check("N9 空/非法/零返回 -1", ltx._parse_size_bytes("") == -1.0 and ltx._parse_size_bytes(0) == -1.0 and ltx._parse_size_bytes("unknown") == -1.0 and ltx._parse_size_bytes(True) == -1.0)
    check("N10 小无单位值不误格式化为 B", ltx._size_label_of({"size": 4.5}) == "" and ltx._size_label_of({"size": "6.80 GB"}) == "6.80 GB")

    # ---- N11~N13: 排序规则（板块优先级 → 同板块体积从大到小 → 未知垫底） ----
    mixed = [
        {"tid": 1, "section": "LTXJAV", "size": "2.0 GB"},
        {"tid": 2, "section": "LTX破解", "size": "1.5 GB"},
        {"tid": 3, "section": "LTX破解"},
        {"tid": 4, "section": "LTXJAV", "size": "8.0 GB"},
        {"tid": 5, "section": "LTX破解", "size": "6.0 GB"},
        {"tid": 6, "section": "LTX", "size": "10.0 GB"},
        {"tid": 7, "section": "其他板块", "size": "99.0 GB"},
    ]
    sorted_m, known_m = ltx.filter_by_section(mixed, ["LTX破解", "LTXJAV", "LTX"])
    check(
        "N11 多板块先按板块优先级再按体积降序（未知垫底）",
        known_m is True and [r["tid"] for r in sorted_m] == [5, 2, 3, 4, 1, 6],
        str([(r["tid"], r.get("section"), r.get("size")) for r in sorted_m]),
    )
    sorted_nolim, _ = ltx.filter_by_section(
        [{"tid": 10, "size": "1 GB"}, {"tid": 11, "size": "4 GB"}, {"tid": 12}],
        [],
    )
    check("N12 不限板块也按体积降序", [r["tid"] for r in sorted_nolim] == [11, 10, 12], str(sorted_nolim))
    sorted_nosec, known_ns = ltx.filter_by_section(
        [{"tid": 20, "size": "500 MB"}, {"tid": 21, "size": "3 GB"}, {"tid": 22}],
        ["LTX破解"],
    )
    check("N13 无板块字段时也按体积降序", known_ns is False and [r["tid"] for r in sorted_nosec] == [21, 20, 22], str(sorted_nosec))

    # 辅助：为回退测试安装 mock
    def _setup_fallback_cfg(sections=None, max_per_run=30):
        reset_store()
        ltx_store.clear_state()
        cfg = base_cfg(
            DRY_RUN=False,
            MAX_PER_RUN=max_per_run,
            SECTIONS=sections if sections is not None else ["LTX破解", "LTXJAV", "LTX"],
            LIBRARIES=[dict(lib(id="lib1", judge="path", sections=[]))],
        )
        ltx_store.save_ltx_config(cfg)

    def _install_download_mock(fail_tids: dict[int, str], search_rows: list[dict], emby_list=None):
        FAKE.reset()
        submit_order: list[int] = []
        if emby_list is not None:
            FAKE.add("GET", "/Items", lambda u, kw: Resp(200, {"Items": emby_list}))
        FAKE.add("POST", "/api/v1/articles/search", lambda u, kw: Resp(200, {"code": 0, "data": list(search_rows)}))

        def _dl(u, kw):
            tid = int((kw.get("params") or {}).get("tid") or 0)
            submit_order.append(tid)
            if tid in fail_tids:
                return Resp(200, {"code": 1, "message": fail_tids[tid]})
            return Resp(200, {"code": 0, "message": "ok"})

        FAKE.add("GET", "/articles/download", _dl)
        FAKE.add("POST", "/articles/magnets", lambda u, kw: Resp(200, {"code": 1, "message": "no magnet"}))
        return submit_order

    # ---- N14: 同板块大失败 → 同板块小成功（不跳过到下一板块） ----
    _setup_fallback_cfg()
    order = _install_download_mock(
        {101: "大资源规则异常"},
        [
            {"tid": 102, "section": "LTX破解", "size": "2.0 GB", "title": "破解小"},
            {"tid": 101, "section": "LTX破解", "size": "7.5 GB", "title": "破解大"},
            {"tid": 201, "section": "LTXJAV", "size": "9.0 GB", "title": "JAV大"},
        ],
    )
    r_same = ltx.download_by_fanhao("FB-001", dry_run=False)
    it_same = ltx_store.get_item("FB-001")
    check(
        "N14 同板块大失败后先试同板块小并成功",
        r_same.get("ok") is True
        and r_same.get("fallback") is True
        and r_same.get("tid") == 102
        and r_same.get("section") == "LTX破解"
        and order == [101, 102]
        and it_same.get("download_state") == "submitted"
        and it_same.get("source_tid") == 102
        and it_same.get("source_section") == "LTX破解"
        and "同板块回退" in (it_same.get("download_note") or ""),
        f"{order} / {r_same} / {it_same}",
    )

    # ---- N15: 优先板块全失败 → 下一板块大资源先提交并成功 ----
    _setup_fallback_cfg()
    order = _install_download_mock(
        {101: "err1", 102: "err2"},
        [
            {"tid": 101, "section": "LTX破解", "size": "7.0 GB", "title": "破解大"},
            {"tid": 102, "section": "LTX破解", "size": "2.0 GB", "title": "破解小"},
            {"tid": 202, "section": "LTXJAV", "size": "1.5 GB", "title": "JAV小"},
            {"tid": 201, "section": "LTXJAV", "size": "8.0 GB", "title": "JAV大"},
            {"tid": 301, "section": "LTX", "size": "9.0 GB", "title": "LTX大"},
        ],
    )
    r_next_big = ltx.download_by_fanhao("FB-002", dry_run=False)
    it_nb = ltx_store.get_item("FB-002")
    check(
        "N15 优先板块全失败后提交下一板块大资源",
        r_next_big.get("ok") is True
        and r_next_big.get("fallback") is True
        and r_next_big.get("tid") == 201
        and r_next_big.get("section") == "LTXJAV"
        and order == [101, 102, 201]
        and it_nb.get("source_tid") == 201
        and it_nb.get("source_section") == "LTXJAV"
        and "LTX破解 → LTXJAV" in (it_nb.get("download_note") or ""),
        f"{order} / {r_next_big} / {it_nb}",
    )

    # ---- N16: 跨两级板块大→小→大→小逐级回退 ----
    _setup_fallback_cfg()
    order = _install_download_mock(
        {101: "e1", 102: "e2", 201: "e3", 202: "e4"},
        [
            {"tid": 102, "section": "LTX破解", "size": "2 GB", "title": "破解小"},
            {"tid": 101, "section": "LTX破解", "size": "6 GB", "title": "破解大"},
            {"tid": 202, "section": "LTXJAV", "size": "1 GB", "title": "JAV小"},
            {"tid": 201, "section": "LTXJAV", "size": "5 GB", "title": "JAV大"},
            {"tid": 301, "section": "LTX", "size": "4 GB", "title": "LTX大"},
            {"tid": 302, "section": "LTX", "size": "1 GB", "title": "LTX小"},
        ],
    )
    r_deep = ltx.download_by_fanhao("FB-003", dry_run=False)
    check(
        "N16 跨板块大→小逐级回退至第三板块大资源",
        r_deep.get("ok") is True and r_deep.get("tid") == 301 and order == [101, 102, 201, 202, 301],
        f"{order} / {r_deep}",
    )

    # ---- N17: 所有板块的大小资源全部失败才算失败 ----
    _setup_fallback_cfg()
    order = _install_download_mock(
        {101: "规则1失败", 102: "规则2失败", 201: "规则3失败"},
        [
            {"tid": 101, "section": "LTX破解", "size": "6.0 GB", "title": "破解大"},
            {"tid": 102, "section": "LTX破解", "size": "2.0 GB", "title": "破解小"},
            {"tid": 201, "section": "LTXJAV", "size": "5.0 GB", "title": "JAV大"},
        ],
    )
    r_all_fail = ltx.download_by_fanhao("FB-004", dry_run=False)
    it_af = ltx_store.get_item("FB-004")
    check(
        "N17 全部板块候选均失败才标 failed 并汇总原因",
        r_all_fail.get("ok") is False
        and order == [101, 102, 201]
        and it_af.get("download_state") == "failed"
        and "全部 3 个候选均提交失败" in (it_af.get("download_note") or "")
        and "LTX破解" in (it_af.get("download_note") or "")
        and "LTXJAV" in (it_af.get("download_note") or "")
        and it_af.get("source_tid") == 101
        and it_af.get("source_section") == "LTX破解",
        f"{order} / {r_all_fail} / {it_af}",
    )

    # ---- N18: 重复 tid 去重 + 缺 tid 自动跳过 ----
    _setup_fallback_cfg()
    order = _install_download_mock(
        {101: "dup fail"},
        [
            {"tid": 0, "section": "LTX破解", "size": "10 GB", "title": "无tid"},
            {"tid": 101, "section": "LTX破解", "size": "6 GB", "title": "破解大"},
            {"tid": 101, "section": "LTXJAV", "size": "5 GB", "title": "重复tid"},
            {"tid": 202, "section": "LTXJAV", "size": "2 GB", "title": "JAV小"},
        ],
    )
    r_dup = ltx.download_by_fanhao("FB-005", dry_run=False)
    check(
        "N18 缺失 tid 跳过且重复 tid 只提交一次",
        r_dup.get("ok") is True and r_dup.get("tid") == 202 and order == [101, 202],
        f"{order} / {r_dup}",
    )

    # ---- N19: 无 section 字段时懒加载跨板块大→小回退 ----
    _setup_fallback_cfg(sections=["LTX破解", "LTXJAV", "LTX"])
    FAKE.reset()
    queried_secs: list = []
    submit_order_ns: list[int] = []

    def _search_nosec(u, kw):
        sec = (kw.get("json") or {}).get("section")
        queried_secs.append(sec)
        if not sec:
            return Resp(200, {"code": 0, "data": [{"tid": 1, "title": "无板块"}]})
        if sec == "LTX破解":
            return Resp(200, {"code": 0, "data": [{"tid": 12, "size": "1 GB"}, {"tid": 11, "size": "5 GB"}]})
        if sec == "LTXJAV":
            return Resp(200, {"code": 0, "data": [{"tid": 22, "size": "2 GB"}, {"tid": 21, "size": "6 GB"}]})
        return Resp(200, {"code": 0, "data": []})

    def _dl_nosec(u, kw):
        tid = int((kw.get("params") or {}).get("tid") or 0)
        submit_order_ns.append(tid)
        if tid in (11, 12, 21):
            return Resp(200, {"code": 1, "message": f"fail-{tid}"})
        return Resp(200, {"code": 0, "message": "ok"})

    FAKE.add("POST", "/api/v1/articles/search", _search_nosec)
    FAKE.add("GET", "/articles/download", _dl_nosec)
    FAKE.add("POST", "/articles/magnets", lambda u, kw: Resp(200, {"code": 1, "message": "no magnet"}))
    r_ns = ltx.download_by_fanhao("FB-006", dry_run=False)
    check(
        "N19 无板块字段懒加载按板块大→小跨板块回退",
        r_ns.get("ok") is True
        and r_ns.get("tid") == 22
        and r_ns.get("section") == "LTXJAV"
        and queried_secs == [None, "LTX破解", "LTXJAV"]
        and submit_order_ns == [11, 12, 21, 22],
        f"{queried_secs} / {submit_order_ns} / {r_ns}",
    )

    # ---- N20: 定时补全链路（含 submitted 计数与 per_run 上限） ----
    _setup_fallback_cfg(max_per_run=1)
    order = _install_download_mock(
        {101: "fail大"},
        [
            {"tid": 101, "section": "LTX破解", "size": "7 GB", "title": "破解大"},
            {"tid": 201, "section": "LTXJAV", "size": "5 GB", "title": "JAV大"},
        ],
        emby_list=[
            {"Id": "e1", "Name": "FB-100", "Path": "/m/FB-100.mp4", "Tags": []},
            {"Id": "e2", "Name": "FB-101", "Path": "/m/FB-101.mp4", "Tags": []},
        ],
    )
    res_sched = ltx.run_library_task("lib1", trigger="schedule", dry_run=False)
    it_s1 = ltx_store.get_item("FB-100")
    check(
        "N20 定时补全回退成功计入 submitted 且受单次上限约束",
        res_sched.get("ok") is True
        and res_sched.get("submitted") == 1
        and order == [101, 201]
        and it_s1.get("download_state") == "submitted"
        and it_s1.get("source_tid") == 201
        and it_s1.get("source_section") == "LTXJAV",
        f"{order} / {res_sched} / {it_s1}",
    )

    # ---- N21: 批量下载接口链路 ----
    _setup_fallback_cfg()
    ltx_store.upsert_item("FB-200", title="批量测试", library_id="lib1", is_ltx=False, source_state="found")
    order = _install_download_mock(
        {101: "fail1", 102: "fail2"},
        [
            {"tid": 101, "section": "LTX破解", "size": "7 GB", "title": "破解大"},
            {"tid": 102, "section": "LTX破解", "size": "2 GB", "title": "破解小"},
            {"tid": 201, "section": "LTXJAV", "size": "6 GB", "title": "JAV大"},
        ],
    )
    client = create_app().test_client()
    rb = client.post("/api/ltx/download_batch", json={"fanhaos": ["FB-200"], "dry_run": False})
    check("N21a 批量接口启动", rb.status_code == 200 and (rb.get_json() or {}).get("ok") is True)
    st_b = {}
    for _ in range(300):
        st_b = client.get("/api/ltx/batch").get_json()["batch"]
        if not st_b["running"]:
            break
        time.sleep(0.02)
    it_b = ltx_store.get_item("FB-200")
    check(
        "N21b 批量下载回退成功",
        st_b.get("ok") == 1
        and st_b.get("failed") == 0
        and order == [101, 102, 201]
        and it_b.get("download_state") == "submitted"
        and it_b.get("source_tid") == 201,
        f"{order} / {st_b} / {it_b}",
    )


def section_pending_extract():
    print("[O] Avdb 待提取链接（link_pending）适配")
    reset_store()
    FAKE.reset()
    old_intervals = ltx.AVDB_EXTRACT_POLL_INTERVALS
    ltx.AVDB_EXTRACT_POLL_INTERVALS = (0, 0)
    try:
        # ---- O1: 默认配置 AVDB_AUTO_EXTRACT=False ----
        cfg_def = ltx_store.normalize_ltx_config({})
        check("O1 默认关闭自动提取", cfg_def.get("AVDB_AUTO_EXTRACT") is False)

        # ---- O2: 混合候选排序（现成链接严格优先于待提取，即便待提取体积更大/板块更靠前） ----
        rows_mix = [
            {"tid": 1, "section": "LTX破解", "size": "20 GB", "link_pending": True, "link_source_key": "k1", "title": "待提取大"},
            {"tid": 2, "section": "LTXJAV", "size": "5 GB", "link_pending": False, "title": "现成小"},
            {"tid": 3, "section": "LTX破解", "size": "2 GB", "link_pending": False, "title": "现成破解"},
        ]
        sorted_mix, known_mix = ltx.filter_by_section(rows_mix, ["LTX破解", "LTXJAV"])
        check(
            "O2 现成链接优先于待提取",
            known_mix is True and [r["tid"] for r in sorted_mix] == [3, 2, 1],
            str([r["tid"] for r in sorted_mix]),
        )

        # 仅用 _sort_by_size_desc 也应把现成链接放前面
        sorted_sz = ltx._sort_by_size_desc(rows_mix[:2])
        check("O2b 体积排序现成优先", [r["tid"] for r in sorted_sz] == [2, 1], str([r["tid"] for r in sorted_sz]))

        # ---- O3: 混合候选直接下载现成链接，不触发 /extract ----
        ltx_store.save_ltx_config(
            base_cfg(DRY_RUN=False, AVDB_AUTO_EXTRACT=False, SECTIONS=["LTX破解", "LTXJAV"], LIBRARIES=[lib(sections=["LTX破解", "LTXJAV"])])
        )
        FAKE.reset()
        FAKE.add("POST", "/api/v1/articles/search", lambda u, k: Resp(200, {"code": 0, "data": list(rows_mix)}))
        FAKE.add("GET", "/api/v1/articles/download", lambda u, k: Resp(200, {"code": 0, "message": "ok"}))
        FAKE.add("POST", "/api/v1/telegram-monitor/articles/", lambda u, k: Resp(200, {"code": 0, "data": {"queued": False}}))
        res_mix = ltx.download_by_fanhao("SNOS-100", dry_run=False)
        check(
            "O3 混合候选下现成且不调 extract",
            res_mix.get("ok") is True and res_mix.get("tid") == 3 and FAKE.count("POST", "/extract") == 0,
            f"{res_mix} / extract={FAKE.count('POST', '/extract')}",
        )

        # ---- O4: 默认关闭自动提取：扫描写入 source_link_pending，定时补全跳过不调 /extract ----
        reset_store()
        ltx_store.save_ltx_config(
            base_cfg(DRY_RUN=False, AVDB_AUTO_EXTRACT=False, SECTIONS=["LTX破解"], LIBRARIES=[lib(sections=["LTX破解"])])
        )
        pending_row = {
            "tid": 284,
            "section": "LTX破解",
            "size": "8 GB",
            "link_pending": True,
            "link_status": "",
            "link_source_key": "src-284",
            "title": "SNOS-284 待提取",
        }
        FAKE.reset()
        FAKE.add("GET", "/Items", lambda u, k: Resp(200, {"Items": [{"Id": "e284", "Name": "SNOS-284", "Path": "/m/SNOS-284.mp4"}]}))
        FAKE.add("POST", "/api/v1/articles/library-status", lambda u, k: Resp(200, {"code": 0, "data": []}))
        FAKE.add("POST", "/api/v1/articles/search", lambda u, k: Resp(200, {"code": 0, "data": [pending_row]}))
        FAKE.add("GET", "/api/v1/articles/download", lambda u, k: Resp(400, {"code": 400, "message": "文章不存在或已排除"}))
        FAKE.add("POST", "/api/v1/telegram-monitor/articles/", lambda u, k: Resp(200, {"code": 0, "data": {"queued": False}}))

        res_scan = ltx.run_library_task("lib1", trigger="schedule", dry_run=False, mode="full", auto_submit=True)
        it_284 = ltx_store.get_item("SNOS-284")
        check(
            "O4a 定时补全默认跳过待提取且不调 extract/download",
            res_scan.get("ok") is True
            and res_scan.get("submitted") == 0
            and it_284.get("source_link_pending") is True
            and it_284.get("download_state") != "failed"
            and FAKE.count("POST", "/extract") == 0
            and FAKE.count("GET", "/articles/download") == 0,
            f"{res_scan} / {it_284}",
        )

        # ---- O4b: 批量预检计入 skipped_pending ----
        client = create_app().test_client()
        r_pre = client.post("/api/ltx/download_batch", json={"fanhaos": ["SNOS-284"], "preview": True})
        jp = r_pre.get_json() or {}
        check(
            "O4b 批量预检跳过待提取",
            r_pre.status_code == 400 and jp.get("skipped_pending") == 1,
            str(jp),
        )

        # ---- O4c: 手动单条未传 allow_extract 返回 needs_extract_confirm ----
        r_one = client.post("/api/ltx/download", json={"fanhao": "SNOS-284", "dry_run": False})
        jo = r_one.get_json() or {}
        check(
            "O4c 手动单条未确认不调 extract",
            r_one.status_code == 400
            and jo.get("needs_extract_confirm") is True
            and jo.get("link_pending") is True
            and FAKE.count("POST", "/extract") == 0,
            str(jo),
        )

        # ---- O5: DRY_RUN=True 绝不调用 /extract ----
        res_dry = ltx.download_by_fanhao("SNOS-284", dry_run=True, allow_extract=True)
        check(
            "O5 DRY_RUN 绝不调 extract",
            res_dry.get("ok") is True and res_dry.get("dry_run") is True and FAKE.count("POST", "/extract") == 0,
            f"{res_dry} / extract={FAKE.count('POST', '/extract')}",
        )

        # ---- O6: 即时提取（queued=False）→ 重查出链 → 提交下载成功 ----
        extract_calls = []
        search_seq = {"n": 0}

        def _search_instant(u, k):
            search_seq["n"] += 1
            if search_seq["n"] == 1:
                return Resp(200, {"code": 0, "data": [pending_row]})
            return Resp(200, {"code": 0, "data": [{**pending_row, "link_pending": False, "tid": 2840, "title": "SNOS-284 已出链"}]})

        def _extract_instant(u, k):
            extract_calls.append({"url": u, "json": k.get("json")})
            return Resp(200, {"code": 0, "data": {"queued": False}})

        FAKE.reset()
        FAKE.add("POST", "/api/v1/articles/search", _search_instant)
        FAKE.add("POST", "/api/v1/telegram-monitor/articles/284/extract", _extract_instant)
        FAKE.add("GET", "/api/v1/articles/download", lambda u, k: Resp(200, {"code": 0, "message": "ok"}))
        res_inst = ltx.download_by_fanhao("SNOS-284", dry_run=False, allow_extract=True)
        it_inst = ltx_store.get_item("SNOS-284")
        check(
            "O6 即时提取后出链并提交成功",
            res_inst.get("ok") is True
            and res_inst.get("extracted") is True
            and res_inst.get("tid") == 2840
            and it_inst.get("source_link_pending") is False
            and it_inst.get("download_state") == "submitted"
            and len(extract_calls) == 1
            and extract_calls[0]["json"] == {"confirmed": True, "source_key": "src-284", "retry": False},
            f"{res_inst} / {extract_calls}",
        )

        # ---- O7: 异步排队（queued=True）→ 轮询出链 → 提交下载成功 ----
        search_q = {"n": 0}

        def _search_queued(u, k):
            search_q["n"] += 1
            if search_q["n"] < 3:
                return Resp(200, {"code": 0, "data": [{**pending_row, "link_status": "resolving" if search_q["n"] == 2 else ""}]})
            return Resp(200, {"code": 0, "data": [{**pending_row, "link_pending": False, "tid": 2841}]})

        FAKE.reset()
        FAKE.add("POST", "/api/v1/articles/search", _search_queued)
        FAKE.add("POST", "/api/v1/telegram-monitor/articles/284/extract", lambda u, k: Resp(200, {"code": 0, "data": {"queued": True}}))
        FAKE.add("GET", "/api/v1/articles/download", lambda u, k: Resp(200, {"code": 0, "message": "ok"}))
        res_q = ltx.download_by_fanhao("SNOS-284", dry_run=False, allow_extract=True)
        check(
            "O7 异步排队轮询出链并提交",
            res_q.get("ok") is True
            and res_q.get("extracted") is True
            and res_q.get("tid") == 2841
            and FAKE.count("POST", "/telegram-monitor/articles/284/extract") == 1,
            str(res_q),
        )

        # ---- O8: link_status=resolving 时不重复调用 /extract，超时返回 resolving ----
        FAKE.reset()
        FAKE.add("POST", "/api/v1/articles/search", lambda u, k: Resp(200, {"code": 0, "data": [{**pending_row, "link_status": "resolving"}]}))
        FAKE.add("POST", "/api/v1/telegram-monitor/articles/", lambda u, k: Resp(200, {"code": 0, "data": {"queued": True}}))
        res_rs = ltx.download_by_fanhao("SNOS-284", dry_run=False, allow_extract=True)
        check(
            "O8 resolving 不重复调 extract 且保留状态",
            res_rs.get("ok") is False
            and res_rs.get("link_pending") is True
            and res_rs.get("link_status") == "resolving"
            and FAKE.count("POST", "/extract") == 0,
            f"{res_rs} / extract={FAKE.count('POST', '/extract')}",
        )

        # ---- O9: link_status=failed 时传 retry=True，轮询仍 failed 立即中止 ----
        retry_payloads = []
        FAKE.reset()
        FAKE.add("POST", "/api/v1/articles/search", lambda u, k: Resp(200, {"code": 0, "data": [{**pending_row, "link_status": "failed", "link_error": "额度不足"}]}))
        FAKE.add("POST", "/api/v1/telegram-monitor/articles/284/extract", lambda u, k: (retry_payloads.append(k.get("json")), Resp(200, {"code": 0, "data": {"queued": True}}))[1])
        res_fl = ltx.download_by_fanhao("SNOS-284", dry_run=False, allow_extract=True)
        check(
            "O9 failed 传 retry=True 并中止返回错误",
            res_fl.get("ok") is False
            and res_fl.get("link_status") == "failed"
            and "额度不足" in str(res_fl.get("error") or "")
            and len(retry_payloads) == 1
            and retry_payloads[0].get("retry") is True,
            f"{res_fl} / {retry_payloads}",
        )

        # ---- O9b: 手动/批量首次 retry=False 遇「此帖已尝试取链」自动带 retry=True 重试一次并成功 ----
        attempted_err = "此帖已尝试取链，请核对取链记录后在资源页手动重试"
        o9b_extracts = []
        o9b_search = {"n": 0}

        def _search_o9b(u, k):
            o9b_search["n"] += 1
            if o9b_search["n"] == 1:
                return Resp(200, {"code": 0, "data": [pending_row]})
            if o9b_search["n"] == 2:
                return Resp(200, {"code": 0, "data": [{**pending_row, "link_status": "failed", "link_error": attempted_err}]})
            return Resp(200, {"code": 0, "data": [{**pending_row, "link_pending": False, "tid": 2849}]})

        def _extract_o9b(u, k):
            o9b_extracts.append(k.get("json"))
            return Resp(200, {"code": 0, "data": {"queued": True}})

        FAKE.reset()
        FAKE.add("POST", "/api/v1/articles/search", _search_o9b)
        FAKE.add("POST", "/api/v1/telegram-monitor/articles/284/extract", _extract_o9b)
        FAKE.add("GET", "/api/v1/articles/download", lambda u, k: Resp(200, {"code": 0, "message": "ok"}))
        res_o9b = ltx.download_by_fanhao("SNOS-284", dry_run=False, allow_extract=True)
        check(
            "O9b 手动遇已尝试取链自动 retry=True 重试一次并成功",
            res_o9b.get("ok") is True
            and res_o9b.get("tid") == 2849
            and [p.get("retry") for p in o9b_extracts] == [False, True],
            f"{res_o9b} / {o9b_extracts}",
        )

        # ---- O9c: 重试阶段首轮仍读到旧 failed 不误杀；定时任务不自动二次 retry=True ----
        ltx.AVDB_EXTRACT_POLL_INTERVALS = (0, 0, 0)
        o9c_extracts = []
        o9c_search = {"n": 0}

        def _search_o9c(u, k):
            o9c_search["n"] += 1
            if o9c_search["n"] == 1:
                return Resp(200, {"code": 0, "data": [{**pending_row, "link_status": "failed", "link_error": attempted_err}]})
            if o9c_search["n"] == 2:
                return Resp(200, {"code": 0, "data": [{**pending_row, "link_status": "failed", "link_error": attempted_err}]})
            return Resp(200, {"code": 0, "data": [{**pending_row, "link_pending": False, "tid": 2850}]})

        FAKE.reset()
        FAKE.add("POST", "/api/v1/articles/search", _search_o9c)
        FAKE.add("POST", "/api/v1/telegram-monitor/articles/284/extract", lambda u, k: (o9c_extracts.append(k.get("json")), Resp(200, {"code": 0, "data": {"queued": True}}))[1])
        FAKE.add("GET", "/api/v1/articles/download", lambda u, k: Resp(200, {"code": 0, "message": "ok"}))
        res_o9c = ltx.download_by_fanhao("SNOS-284", dry_run=False, allow_extract=True)
        check(
            "O9c 重试后首轮读到旧 failed 不误杀并成功出链",
            res_o9c.get("ok") is True and res_o9c.get("tid") == 2850 and len(o9c_extracts) == 1 and o9c_extracts[0].get("retry") is True,
            f"{res_o9c} / {o9c_extracts}",
        )

        # 定时任务（retry_on_attempted=False）遇「此帖已尝试取链」绝不二次 retry=True
        ltx.AVDB_EXTRACT_POLL_INTERVALS = (0, 0)
        ltx_store.clear_state()
        ltx_store.save_ltx_config(
            base_cfg(DRY_RUN=False, AVDB_AUTO_EXTRACT=True, SECTIONS=["LTX破解"], LIBRARIES=[lib(sections=["LTX破解"])])
        )
        o9d_extracts = []
        o9d_search = {"n": 0}

        def _search_o9d(u, k):
            o9d_search["n"] += 1
            if o9d_search["n"] == 1:
                return Resp(200, {"code": 0, "data": [pending_row]})
            return Resp(200, {"code": 0, "data": [{**pending_row, "link_status": "failed", "link_error": attempted_err}]})

        FAKE.reset()
        FAKE.add("GET", "/Items", lambda u, k: Resp(200, {"Items": [{"Id": "e284", "Name": "SNOS-284", "Path": "/m/SNOS-284.mp4"}]}))
        FAKE.add("POST", "/api/v1/articles/library-status", lambda u, k: Resp(200, {"code": 0, "data": []}))
        FAKE.add("POST", "/api/v1/articles/search", _search_o9d)
        FAKE.add("POST", "/api/v1/telegram-monitor/articles/284/extract", lambda u, k: (o9d_extracts.append(k.get("json")), Resp(200, {"code": 0, "data": {"queued": True}}))[1])
        res_o9d = ltx.run_library_task("lib1", trigger="schedule", dry_run=False, mode="full", auto_submit=True)
        check(
            "O9c2 定时任务遇已尝试取链不自动二次 retry=True",
            res_o9d.get("submitted") == 0 and [p.get("retry") for p in o9d_extracts] == [False],
            f"{res_o9d} / {o9d_extracts}",
        )

        # ---- O10: 配置开启 AVDB_AUTO_EXTRACT=True 后定时与 API 批量自动提取 ----
        ltx_store.clear_state()
        ltx_store.save_ltx_config(
            base_cfg(DRY_RUN=False, AVDB_AUTO_EXTRACT=True, SECTIONS=["LTX破解"], LIBRARIES=[lib(sections=["LTX破解"])])
        )
        ltx_store.upsert_item("SNOS-284", title="SNOS-284", library_id="lib1", is_ltx=False, source_state="found", source_link_pending=True)
        r_pre_on = client.post("/api/ltx/download_batch", json={"fanhaos": ["SNOS-284"], "preview": True})
        jpo = r_pre_on.get_json() or {}
        check(
            "O10 开启自动提取后批量预检计入 pending_count",
            r_pre_on.status_code == 200 and jpo.get("pending_count") == 1 and jpo.get("skipped_pending") == 0,
            str(jpo),
        )

        # ---- O11: 前端静态结构断言 ----
        html_path = os.path.join(BASE, "app", "templates", "index.html")
        js_path = os.path.join(BASE, "app", "static", "js", "app.js")
        with open(html_path, "r", encoding="utf-8") as f:
            html_txt = f.read()
        with open(js_path, "r", encoding="utf-8") as f:
            js_txt = f.read()
        check("O11a index.html 含自动提取开关", 'id="ltx-avdb-auto-extract"' in html_txt)
        check("O11b app.js 含 AVDB_AUTO_EXTRACT", "AVDB_AUTO_EXTRACT" in js_txt)
        check("O11c app.js 含 allow_extract 与 needs_extract_confirm", "allow_extract" in js_txt and "needs_extract_confirm" in js_txt)
    finally:
        ltx.AVDB_EXTRACT_POLL_INTERVALS = old_intervals


def section_stop_scan():
    import threading

    print("[P] 扫描中途手动停止与前端停止按钮")
    reset_store()
    ltx_store.clear_state()
    ltx_store.save_ltx_config(base_cfg(LIBRARIES=[lib(id="lib1", name="库1")]))
    ltx.clear_scan_stop()

    # 1) run_library_task 收到停止信号后中止并保存已扫描成果
    FAKE.reset()
    FAKE.add(
        "GET",
        "/Items",
        lambda _u, _kw: Resp(
            200,
            {
                "Items": [
                    {"Id": "1", "Name": "STP-001", "Path": "/media/STP-001.mp4"},
                    {"Id": "2", "Name": "STP-002", "Path": "/media/STP-002.mp4"},
                    {"Id": "3", "Name": "STP-003", "Path": "/media/STP-003.mp4"},
                ]
            },
        ),
    )

    _stp_calls = [0]

    def _stp_search(_u, kw):
        _stp_calls[0] += 1
        if _stp_calls[0] == 2:
            ltx.request_scan_stop()
        return Resp(200, {"data": [{"tid": 1, "title": "hit", "section": "LTX破解"}]})

    FAKE.add("POST", "/api/v1/articles/search", _stp_search)
    res_lib_stop = ltx.run_library_task("lib1", trigger="manual", dry_run=True, mode="full", auto_submit=False)
    ltx.clear_scan_stop()
    check(
        "P1 run_library_task 收到停止信号中止并保留已查结果",
        res_lib_stop.get("ok") is True and res_lib_stop.get("stopped") is True and _stp_calls[0] == 2 and res_lib_stop.get("found") == 1,
        (res_lib_stop, _stp_calls),
    )
    check("P1b 已扫描条目已落盘", ltx_store.get_item("STP-001").get("source_state") == "found")

    # 2) run_tab_scan 收到停止信号后中止
    for i in range(1, 5):
        ltx_store.upsert_item(f"TABSTP-{i:03d}", library_id="lib1", library_name="库1", is_ltx=False, source_state="none")
    _tab_stp_calls = [0]

    def _tab_stp_search(_u, kw):
        _tab_stp_calls[0] += 1
        if _tab_stp_calls[0] == 2:
            ltx.request_scan_stop()
        return Resp(200, {"data": []})

    FAKE.reset()
    FAKE.add("POST", "/api/v1/articles/search", _tab_stp_search)
    res_tab_stop = ltx.run_tab_scan(only="none", library_id="lib1", trigger="manual")
    ltx.clear_scan_stop()
    check(
        "P2 run_tab_scan 收到停止信号中止并返回 scanned=2",
        res_tab_stop.get("ok") is True and res_tab_stop.get("stopped") is True and res_tab_stop.get("scanned") == 2 and _tab_stp_calls[0] == 2,
        (res_tab_stop, _tab_stp_calls),
    )

    # 3) API POST /api/ltx/scan/stop 空闲时幂等 & 运行中可中止
    from app.factory import create_app

    app = create_app()
    client = app.test_client()
    r_idle = client.post("/api/ltx/scan/stop", json={})
    d_idle = r_idle.get_json() or {}
    check("P3 空闲时 POST /api/ltx/scan/stop 幂等返回", r_idle.status_code == 200 and d_idle.get("ok") is True and d_idle.get("running") is False, d_idle)

    _api_gate = threading.Event()
    _api_calls = [0]

    def _slow_search(_u, _kw):
        _api_calls[0] += 1
        _api_gate.wait(timeout=2.0)
        return Resp(200, {"data": []})

    FAKE.reset()
    FAKE.add("POST", "/api/v1/articles/search", _slow_search)
    r_start = client.post("/api/ltx/scan_all", json={"only": "none", "library_id": "lib1"})
    check("P4 启动后台按标签扫描", r_start.status_code == 200 and (r_start.get_json() or {}).get("ok") is True)
    for _ in range(50):
        if _api_calls[0] >= 1:
            break
        time.sleep(0.02)
    r_stop = client.post("/api/ltx/scan/stop", json={})
    d_stop = r_stop.get_json() or {}
    _api_gate.set()
    check("P4b 运行中 POST /api/ltx/scan/stop 返回 stopping=True", r_stop.status_code == 200 and d_stop.get("stopping") is True, d_stop)
    jb = {}
    for _ in range(100):
        jb = client.get("/api/ltx/job").get_json()["job"]
        if not jb.get("running"):
            break
        time.sleep(0.02)
    check("P4c 后台扫描顺利中止", not jb.get("running") and (jb.get("result") or {}).get("stopped") is True, jb)

    # 4) 前端 JS 静态检查
    js_txt = open(os.path.join(BASE, "app", "static", "js", "app.js"), encoding="utf-8").read()
    check(
        "P5 app.js 含停止扫描按钮逻辑",
        all(tok in js_txt for tok in ("stopLtxScan", "syncLtxScanBtn", '"/api/ltx/scan/stop"', "⏹ 停止扫描")),
    )


def section_open_api_v2():
    print("[Q] AVDB Go 20270101-0102 开放接口、post_tid、分集下载与体积过滤")
    old_intervals = ltx.AVDB_EXTRACT_POLL_INTERVALS
    ltx.AVDB_EXTRACT_POLL_INTERVALS = (0, 0)
    try:
        # ---- Q1: 纯访问令牌搜索走 GET /api/v1/articles/torrents?num=...&include_pending=true 且仅带 X-API-Key ----
        reset_store()
        ltx_store.clear_state()
        cfg_ak = base_cfg(AVDB_TOKEN="ak-plain", AVDB_USER="", AVDB_PASS="")
        FAKE.reset()
        FAKE.add(
            "GET",
            "/api/v1/articles/torrents",
            lambda u, k: Resp(
                200,
                {
                    "code": 0,
                    "data": [
                        {
                            "id": 9001,
                            "post_tid": 9001,
                            "website": "ltx",
                            "section": "LTX破解",
                            "number": "OPEN-001",
                            "size_bytes": int(6.5 * 1024**3),
                            "download_url": "",
                            "link_pending": True,
                            "link_status": "pending",
                            "link_source_key": "sk-9001",
                        }
                    ],
                },
            ),
        )
        rows_q1, err_q1 = ltx.avdb_search(cfg_ak, "ak-plain", "OPEN-001", {"section": ""})
        c_q1 = FAKE.calls[-1]
        check(
            "Q1 纯访问令牌查询走 torrents 且仅带 X-API-Key",
            err_q1 == ""
            and len(rows_q1) == 1
            and c_q1["method"] == "GET"
            and "/api/v1/articles/torrents" in c_q1["url"]
            and (c_q1.get("params") or {}).get("num") == "OPEN-001"
            and (c_q1.get("params") or {}).get("include_pending") == "true"
            and (c_q1.get("headers") or {}).get("X-API-Key") == "ak-plain"
            and "Authorization" not in (c_q1.get("headers") or {})
            and FAKE.count("POST", "/articles/search") == 0,
            f"{err_q1} / {c_q1}",
        )

        # ---- Q2 & Q3 & Q4: 纯访问令牌取链走 /articles/{tid}/extract + post_tid 精准轮询 + 多文件分集完整提交 ----
        reset_store()
        ltx_store.clear_state()
        cfg_ak_dl = base_cfg(
            AVDB_TOKEN="ak-plain",
            AVDB_USER="",
            AVDB_PASS="",
            AVDB_DOWNLOADER="115",
            AVDB_SAVE_PATH="0",
            DRY_RUN=False,
            AVDB_AUTO_EXTRACT=True,
            SECTIONS=["LTX破解"],
            LIBRARIES=[lib(sections=["LTX破解"])],
        )
        ltx_store.save_ltx_config(cfg_ak_dl)
        FAKE.reset()
        post_poll_n = {"n": 0}
        dl_tids = []

        def _torrents_q2(u, k):
            params = k.get("params") or {}
            if "post_tid" in params:
                assert "num" not in params and "keyword" not in params, f"post_tid 混传参数: {params}"
                post_poll_n["n"] += 1
                if post_poll_n["n"] == 1:
                    return Resp(
                        200,
                        {"code": 0, "data": [{"id": 9001, "post_tid": 9001, "link_status": "resolving"}]},
                    )
                return Resp(
                    200,
                    {
                        "code": 0,
                        "data": [
                            {"id": 9101, "post_tid": 9001, "section": "LTX破解", "size_bytes": int(4.2 * 1024**3), "link_status": "ready", "download_url": "ed2k://|file|a|1|2|/"},
                            {"id": 9102, "post_tid": 9001, "section": "LTX破解", "size_bytes": int(3.8 * 1024**3), "link_status": "ready", "download_url": "ed2k://|file|b|1|2|/"},
                        ],
                    },
                )
            return Resp(
                200,
                {
                    "code": 0,
                    "data": [
                        {
                            "id": 9001,
                            "post_tid": 9001,
                            "section": "LTX破解",
                            "size_bytes": int(8.0 * 1024**3),
                            "link_pending": True,
                            "link_status": "pending",
                            "link_source_key": "sk-9001",
                            "title": "OPEN-002 分集",
                        }
                    ],
                },
            )

        def _dl_manual_q2(u, k):
            dl_tids.append(int((k.get("params") or {}).get("tid") or 0))
            return Resp(200, {"code": 0, "message": "ok"})

        FAKE.add("GET", "/api/v1/articles/torrents", _torrents_q2)
        FAKE.add(
            "POST",
            "/api/v1/articles/9001/extract",
            lambda u, k: Resp(200, {"code": 0, "data": {"queued": True, "post_tid": 9001}}),
        )
        FAKE.add("GET", "/api/v1/articles/download/manual", _dl_manual_q2)

        res_q2 = ltx.download_by_fanhao("OPEN-002", dry_run=False, allow_extract=True)
        extract_calls = [c for c in FAKE.calls if c["method"] == "POST" and "/api/v1/articles/9001/extract" in c["url"]]
        it_q2 = ltx_store.get_item("OPEN-002")
        check(
            "Q2-Q4 开放取链 + post_tid 精准轮询 + 双分集全量提交",
            res_q2.get("ok") is True
            and res_q2.get("extracted") is True
            and len(extract_calls) == 1
            and "Authorization" not in (extract_calls[0].get("headers") or {})
            and (extract_calls[0].get("headers") or {}).get("X-API-Key") == "ak-plain"
            and dl_tids == [9101, 9102]
            and len(res_q2.get("parts") or []) == 2
            and "2/2" in str(res_q2.get("note") or "")
            and it_q2.get("source_post_tid") == 9001
            and it_q2.get("source_file_count") == 2,
            f"{res_q2} / dl_tids={dl_tids} / it={it_q2}",
        )

        # ---- Q5: manual 404/501 兼容 manul + raw/manual 回退 + 未填下载器指引 ----
        FAKE.reset()
        FAKE.add("GET", "/api/v1/articles/download/manual", lambda u, k: Resp(404, {"detail": "not found"}))
        FAKE.add("GET", "/api/v1/articles/download/manul", lambda u, k: Resp(200, {"code": 0, "message": "ok"}))
        ok_m1, note_m1 = ltx.avdb_submit(cfg_ak_dl, "ak-plain", 55)
        check("Q5a manual 404 自动回退 manul 成功", ok_m1 is True and "manul" in note_m1, note_m1)

        FAKE.reset()
        FAKE.add("GET", "/api/v1/articles/download/manual", lambda u, k: Resp(500, {"message": "dl fail"}))
        FAKE.add(
            "POST",
            "/api/v1/articles/download/raw/manual",
            lambda u, k: Resp(200, {"code": 0, "message": "ok"})
            if (k.get("json") or {}).get("magnet") == "ed2k://|file|x|1|2|/"
            else Resp(400, {"message": "bad magnet"}),
        )
        ok_m2, note_m2 = ltx.avdb_submit(cfg_ak_dl, "ak-plain", 56, download_url="ed2k://|file|x|1|2|/")
        check("Q5b manual 失败回退 raw/manual 成功", ok_m2 is True and "raw/manual" in note_m2, note_m2)

        FAKE.reset()
        FAKE.add("GET", "/api/v1/articles/download", lambda u, k: Resp(401, {"detail": "jwt required"}))
        ok_m3, note_m3 = ltx.avdb_submit(cfg_ak, "ak-plain", 57)
        check("Q5c 未填下载器/路径时纯令牌给出清晰指引", ok_m3 is False and "下载器" in note_m3, note_m3)

        # ---- Q6: 断点续查 source_post_tid 直接拿已导出文件提交，不重复调 /extract ----
        reset_store()
        ltx_store.clear_state()
        ltx_store.save_ltx_config(cfg_ak_dl)
        ltx_store.upsert_item("OPEN-006", library_id="lib1", is_ltx=False, source_state="found", source_link_pending=True, source_post_tid=6001)
        FAKE.reset()
        FAKE.add(
            "GET",
            "/api/v1/articles/torrents",
            lambda u, k: Resp(
                200,
                {
                    "code": 0,
                    "data": [{"id": 6101, "post_tid": 6001, "section": "LTX破解", "link_status": "ready", "download_url": "magnet:?xt=urn:btih:abc"}],
                },
            )
            if (k.get("params") or {}).get("post_tid") == 6001
            else Resp(200, {"code": 0, "data": []}),
        )
        FAKE.add("GET", "/api/v1/articles/download/manual", lambda u, k: Resp(200, {"code": 0, "message": "ok"}))
        res_q6 = ltx.download_by_fanhao("OPEN-006", dry_run=False, allow_extract=True)
        check(
            "Q6 断点续查 source_post_tid 直接提交且不重复取链",
            res_q6.get("ok") is True and res_q6.get("tid") == 6101 and FAKE.count("POST", "/extract") == 0,
            f"{res_q6} / extract={FAKE.count('POST', '/extract')}",
        )

        # ---- Q7: 原帖已换成文件 ID 时自动通过 post_tid 转译新文件 ID 提交 ----
        FAKE.reset()
        conv_tids = []

        def _dl_conv(u, k):
            t = int((k.get("params") or {}).get("tid") or 0)
            conv_tids.append(t)
            if t == 7001:
                return Resp(400, {"code": 400, "message": "原帖已换成文件 ID，请用 post_tid 查询文件 ID"})
            return Resp(200, {"code": 0, "message": "ok"})

        FAKE.add("GET", "/api/v1/articles/download/manual", _dl_conv)
        FAKE.add(
            "GET",
            "/api/v1/articles/torrents",
            lambda u, k: Resp(
                200,
                {
                    "code": 0,
                    "data": [{"id": 7101, "post_tid": 7001, "section": "LTX破解", "link_status": "ready"}],
                },
            ),
        )
        sub_q7 = ltx.submit_with_fallback(
            cfg_ak_dl,
            "ak-plain",
            "OPEN-007",
            lib(sections=["LTX破解"]),
            [{"id": 7001, "section": "LTX破解", "link_pending": False}],
            "LTX破解",
        )
        check(
            "Q7 原帖转文件 ID 自动转译提交成功",
            sub_q7.get("ok") is True and sub_q7.get("tid") == 7101 and conv_tids == [7001, 7101],
            f"{sub_q7} / {conv_tids}",
        )

        # ---- Q8 & Q9: 扫描落盘体积/分集数/本地体积 + AVDB_EXTRACT_MIN_SIZE_GB 门槛过滤 ----
        reset_store()
        ltx_store.clear_state()
        cfg_min = base_cfg(
            AVDB_TOKEN="ak-plain",
            AVDB_USER="",
            AVDB_PASS="",
            AVDB_DOWNLOADER="115",
            AVDB_SAVE_PATH="0",
            DRY_RUN=False,
            AVDB_AUTO_EXTRACT=True,
            AVDB_EXTRACT_MIN_SIZE_GB=5.0,
            SECTIONS=["LTX破解"],
            LIBRARIES=[lib(sections=["LTX破解"])],
        )
        ltx_store.save_ltx_config(cfg_min)
        FAKE.reset()
        FAKE.add(
            "GET",
            "/Items",
            lambda u, k: Resp(
                200,
                {
                    "Items": [
                        {
                            "Id": "em1",
                            "Name": "OPEN-008",
                            "Path": "/m/OPEN-008.mp4",
                            "MediaSources": [{"Size": int(4.5 * 1024**3)}],
                        }
                    ]
                },
            ),
        )
        FAKE.add(
            "GET",
            "/api/v1/articles/torrents",
            lambda u, k: Resp(
                200,
                {
                    "code": 0,
                    "data": [
                        {
                            "id": 8001,
                            "post_tid": 8001,
                            "section": "LTX破解",
                            "announced_size_bytes": int(2.2 * 1024**3),
                            "file_count": 2,
                            "link_pending": True,
                            "link_status": "pending",
                            "link_source_key": "sk-8001",
                        }
                    ],
                },
            ),
        )
        FAKE.add("POST", "/api/v1/articles/8001/extract", lambda u, k: Resp(200, {"code": 0, "data": {"queued": True}}))
        res_q8 = ltx.run_library_task("lib1", trigger="schedule", dry_run=False, mode="full", auto_submit=True)
        it_q8 = ltx_store.get_item("OPEN-008")
        check(
            "Q8 落盘 AVDB 公布体积、分集数、post_tid 与本地体积",
            it_q8.get("source_size") == "2.20 GB"
            and it_q8.get("source_size_bytes") == int(2.2 * 1024**3)
            and it_q8.get("source_file_count") == 2
            and it_q8.get("source_post_tid") == 8001
            and it_q8.get("local_size") == "4.50 GB",
            str(it_q8),
        )
        check(
            "Q9 定时自动取链低于 AVDB_EXTRACT_MIN_SIZE_GB 门槛自动跳过",
            res_q8.get("submitted") == 0 and FAKE.count("POST", "/extract") == 0 and "低于设定门槛" in (it_q8.get("source_note") or ""),
            f"{res_q8} / {it_q8}",
        )

        # 批量预检同样跳过过小待提取
        client = create_app().test_client()
        r_pre_sm = client.post("/api/ltx/download_batch", json={"fanhaos": ["OPEN-008"], "preview": True})
        j_sm = r_pre_sm.get_json() or {}
        check(
            "Q9b 批量预检跳过低于体积门槛的待提取条目",
            r_pre_sm.status_code == 400 and j_sm.get("skipped_small") == 1,
            str(j_sm),
        )

        # ---- Q10: 前端静态结构检查 ----
        html_txt = open(os.path.join(BASE, "app", "templates", "index.html"), encoding="utf-8").read()
        js_txt = open(os.path.join(BASE, "app", "static", "js", "app.js"), encoding="utf-8").read()
        check(
            "Q10a index.html 含下载器/路径/最小体积输入框",
            all(i in html_txt for i in ('id="ltx-avdb-downloader"', 'id="ltx-avdb-save-path"', 'id="ltx-avdb-extract-min-gb"')),
        )
        check(
            "Q10b app.js 含新字段与体积/分集弹窗展示",
            all(
                tok in js_txt
                for tok in (
                    "AVDB_DOWNLOADER",
                    "AVDB_SAVE_PATH",
                    "AVDB_EXTRACT_MIN_SIZE_GB",
                    "资源体积：",
                    "本地体积：",
                    "source_file_count",
                )
            ),
        )
    finally:
        ltx.AVDB_EXTRACT_POLL_INTERVALS = old_intervals


def main():
    try:
        section_a()
        section_b()
        section_c()
        section_d()
        section_e()
        section_f()
        section_g()
        section_h()
        section_i()
        section_j()
        section_k()
        section_l()
        section_m()
        section_n()
        section_pending_extract()
        section_stop_scan()
        section_open_api_v2()
    finally:
        ltx.requests = _REAL_REQUESTS
        shutil.rmtree(TMP, ignore_errors=True)

    print(f"\n通过 {_ok} / 失败 {_fail}")
    return 0 if _fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
