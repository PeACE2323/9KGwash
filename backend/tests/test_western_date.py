"""欧美番号日期补全测试（不依赖 pytest）。

功能：``BlackedRaw.26.11.07`` -> ``BlackedRaw.2026.11.07``（严格的 YYYY.MM.DD）。

覆盖：
  A. 纯函数 naming.complete_western_date（补全、幂等、不误伤分辨率/非法日期）
  B. 投递引擎：开关打开才补全、关闭原样投递、真实移动时文件名已补全
  C. 不影响其它规则类型（JAV 加标记、无日期文件、兜底组）
  D. 配置层：默认值、归一化、API 读写
  E. DB online 转发：欧美番号同时发「四位年份」「两位年份」两份负载
  F. 前端结构：开关控件 + 圆圈问号悬停说明
"""

from __future__ import annotations

import os
import shutil
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

TMP = os.environ.get("XIBAN_TEST_TMP") or os.path.join(BASE, "tests", "_tmp_western_date")
TMP = os.path.abspath(TMP)
if os.path.isdir(TMP):
    shutil.rmtree(TMP, ignore_errors=True)
os.makedirs(TMP, exist_ok=True)

CONFIG_DIR = os.path.join(TMP, "config")
SCAN = os.path.join(TMP, "inbox")
OUT_WEST = os.path.join(TMP, "out", "western")
OUT_JAV = os.path.join(TMP, "out", "jav")
OUT_FB = os.path.join(TMP, "out", "fallback")
for d in (CONFIG_DIR, SCAN, OUT_WEST, OUT_JAV, OUT_FB):
    os.makedirs(d, exist_ok=True)

os.environ["XIBAN_CONFIG_DIR"] = CONFIG_DIR
os.environ["XIBAN_PRINT_BANNER"] = "0"
os.environ["XIBAN_DISABLE_WATCHER"] = "1"
os.environ["XIBAN_BROWSE_ROOTS"] = TMP

from app.factory import create_app  # noqa: E402
from app.services import deliver, naming  # noqa: E402

app = create_app()
client = app.test_client()

PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {extra}")


def clean(*dirs):
    for d in dirs:
        if os.path.isdir(d):
            for n in os.listdir(d):
                p = os.path.join(d, n)
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    os.remove(p)


GROUPS = [
    {
        "id": "w1",
        "name": "欧美厂牌",
        "kind": "western",
        "enabled": True,
        "target_dir": OUT_WEST,
        "action": "move",
        "children": [
            {
                "id": "c1",
                "keywords": ["blackedraw", "tushy", "vixen"],
                "mark": "",
                "mark_position": "after",
                "enabled": True,
            }
        ],
    },
    {
        "id": "j1",
        "name": "还原版",
        "kind": "jav",
        "enabled": True,
        "target_dir": OUT_JAV,
        "action": "move",
        "children": [
            {
                "id": "c2",
                "keywords": ["restored"],
                "mark": "-U",
                "mark_position": "after",
                "enabled": True,
            }
        ],
    },
    {
        "id": "f1",
        "name": "兜底",
        "kind": "fallback",
        "enabled": True,
        "target_dir": OUT_FB,
        "action": "move",
        "children": [],
    },
]


def make_cfg(date_complete: bool) -> dict:
    return deliver.normalize_deliver_config(
        {
            "SCAN_DIR": SCAN,
            "MIN_SIZE_MB": 0,
            "GROUPS": [dict(g) for g in GROUPS],
            "WESTERN_DATE_COMPLETE": date_complete,
        }
    )


def make_file(name: str, body: bytes = b"x" * 4096) -> str:
    p = os.path.join(SCAN, name)
    with open(p, "wb") as f:
        f.write(body)
    return p


# ---------------------------------------------------------------------------
print("\nA. 纯函数 complete_western_date")
# ---------------------------------------------------------------------------
A = [
    ("BlackedRaw.26.09.23.Delilah.Dagger.XXX.1080p.MP4-P2P.mp4",
     "BlackedRaw.2026.09.23.Delilah.Dagger.XXX.1080p.MP4-P2P.mp4"),
    ("Blackedraw.26.11.07.mp4", "Blackedraw.2026.11.07.mp4"),
    ("Vixen.99.12.31.1080p.mp4", "Vixen.1999.12.31.1080p.mp4"),
    ("Vixen.70.01.01.mp4", "Vixen.1970.01.01.mp4"),
    ("Vixen.69.01.01.mp4", "Vixen.2069.01.01.mp4"),
    ("Tushy.26.01.01.mp4", "Tushy.2026.01.01.mp4"),
]
for src, want in A:
    got = naming.complete_western_date(src)
    check(f"{src} -> {want}", got == want, f"实际: {got}")

# 已是四位年份：原样返回（幂等）
for src in [
    "Tushy.2024.01.05.xxx.mp4",
    "BlackedRaw.2026.09.23.Delilah.mp4",
]:
    check(f"四位年份不动: {src}", naming.complete_western_date(src) == src,
          naming.complete_western_date(src))

# 幂等：补全后再补一次结果不变
once = naming.complete_western_date("Blackedrat.26.11.07.mp4")
check("幂等", naming.complete_western_date(once) == once, once)

# 不是欧美番号：不动
for src in [
    "ABP-123.mp4",
    "MDSR-0006-1.mp4",
    "plain_video.mp4",
    "START-677.mp4",
]:
    check(f"无日期不动: {src}", naming.complete_western_date(src) == src,
          naming.complete_western_date(src))

# 非法日期：不动（避免把 26.13.45 当日期）
for src in ["Foo.26.13.07.mp4", "Foo.26.11.32.mp4", "Foo.26.00.10.mp4"]:
    check(f"非法日期不动: {src}", naming.complete_western_date(src) == src,
          naming.complete_western_date(src))

# 分辨率/体积/集数不受影响
got = naming.complete_western_date("BlackedRaw.26.09.23.2160p.5.1.GB.mp4")
check("分辨率与体积不变", got == "BlackedRaw.2026.09.23.2160p.5.1.GB.mp4", got)

# western_date_forms：两种日期写法（删除通知要用）
check("两位年份 -> 两种写法",
      naming.western_date_forms("Blackedraw.26.11.07.mp4") == ["2026.11.07", "26.11.07"],
      naming.western_date_forms("Blackedraw.26.11.07.mp4"))
check("四位年份 -> 两种写法",
      naming.western_date_forms("Blackedraw.2026.11.07.mp4") == ["2026.11.07", "26.11.07"],
      naming.western_date_forms("Blackedraw.2026.11.07.mp4"))
check("路径也能取到两种写法",
      naming.western_date_forms("/media/STRM/x/Blackedraw.26.11.07/Blackedraw.26.11.07.mp4")
      == ["2026.11.07", "26.11.07"])
check("不是欧美番号时为空列表",
      naming.western_date_forms("ABP-123.mp4") == [] and naming.western_date_forms("") == [])

# 发布站前缀保留
got = naming.complete_western_date("www.98T.la@BlackedRaw.26.09.23.1080p.mp4")
check("发布站前缀保留", got == "www.98T.la@BlackedRaw.2026.09.23.1080p.mp4", got)

# 无扩展名也能处理
check("无扩展名", naming.complete_western_date("Tushy.26.07.04") == "Tushy.2026.07.04",
      naming.complete_western_date("Tushy.26.07.04"))

# 空输入
check("空输入", naming.complete_western_date("") == "", naming.complete_western_date(""))

# find_western 本身仍能识别两位年份（说明补全发生在日期定位之后）
info = naming.find_western("BlackedRaw.26.09.23.1080p.mp4")
check("find_western 识别两位年份", bool(info) and info["date"] == "26.09.23", info)

# ---------------------------------------------------------------------------
print("\nB. 投递引擎：开关决定是否补全")
# ---------------------------------------------------------------------------
clean(SCAN, OUT_WEST, OUT_JAV, OUT_FB)

# B1 关闭：原样投递
cfg_off = make_cfg(False)
p = make_file("Blackedraw.26.11.07.mp4")
r = deliver.process_one_file(p, cfg_off, dry_run=True)
check("关闭时改名结果为空", r["new_name"] == "Blackedraw.26.11.07.mp4", r["new_name"])
check("关闭时动作是 dry-run", r["action"] == "dry-run", r["action"])
os.remove(p)

# B2 打开：补全
cfg_on = make_cfg(True)
p = make_file("Blackedraw.26.11.07.mp4")
r = deliver.process_one_file(p, cfg_on, dry_run=True)
check("开启时补全年份", r["new_name"] == "Blackedraw.2026.11.07.mp4", r["new_name"])
check("目标目录正确", r["target"] == os.path.join(OUT_WEST, "Blackedraw.2026.11.07.mp4"),
      r["target"])
check("命中规则组", r["rule"] == "欧美厂牌", r["rule"])
os.remove(p)

# B3 真实移动：落盘文件名已补全
p = make_file("Blackedraw.26.11.07.mp4")
r = deliver.process_one_file(p, cfg_on, dry_run=False)
check("真实投递状态为 moved", r["action"] == "moved", r)
check("目标文件存在", os.path.isfile(os.path.join(OUT_WEST, "Blackedraw.2026.11.07.mp4")),
      os.listdir(OUT_WEST) if os.path.isdir(OUT_WEST) else "无目录")
check("源文件已移走", not os.path.exists(p))

# B4 已是四位年份：不改名，直接投递
p = make_file("Tushy.2024.01.05.1080p.mp4")
r = deliver.process_one_file(p, cfg_on, dry_run=True)
check("四位年份不改名", r["new_name"] == "Tushy.2024.01.05.1080p.mp4", r["new_name"])
os.remove(p)

# B5 批量跑一遍（run_deliver）
clean(SCAN, OUT_WEST, OUT_JAV, OUT_FB)
make_file("Vixen.26.03.09.1080p.mp4")
make_file("Blackedraw.99.12.31.mp4")
stats = deliver.run_deliver(dict(cfg_on, SCAN_DIR=SCAN), dry_run=False)
check("批量投递成功", stats["success"] and stats["moved"] == 2, stats)
names = sorted(os.listdir(OUT_WEST))
check("批量结果两个文件都补全年份",
      names == ["Blackedraw.1999.12.31.mp4", "Vixen.2026.03.09.1080p.mp4"], names)

# ---------------------------------------------------------------------------
print("\nC. 不影响其它规则类型")
# ---------------------------------------------------------------------------
clean(SCAN, OUT_WEST, OUT_JAV, OUT_FB)

# C1 JAV 加标记照旧，日期补全不干扰
p = make_file("ABP-123_restored.mp4")
r = deliver.process_one_file(p, cfg_on, dry_run=True)
check("JAV 标记照旧", r["new_name"] == "ABP-123-U_restored.mp4", r["new_name"])
check("JAV 投递到 JAV 目录", r["target"] == os.path.join(OUT_JAV, "ABP-123-U_restored.mp4"),
      r["target"])
os.remove(p)

# C2 兜底组：无关键字命中，但开关打开时同样补全日期
p = make_file("SomeStudio.26.05.06.1080p.mp4")
r = deliver.process_one_file(p, cfg_on, dry_run=True)
check("兜底组命中", r.get("fallback") is True, r)
check("兜底组也补全日期", r["new_name"] == "SomeStudio.2026.05.06.1080p.mp4", r["new_name"])
os.remove(p)

# C3 兜底组 + 开关关闭：原名投递
p = make_file("SomeStudio.26.05.06.1080p.mp4")
r = deliver.process_one_file(p, cfg_off, dry_run=True)
check("兜底组关闭时不补全", r["new_name"] == "SomeStudio.26.05.06.1080p.mp4", r["new_name"])
os.remove(p)

# C4 非媒体文件不受影响（跳过）
p = make_file("Blackedraw.26.11.07.nfo")
r = deliver.process_one_file(p, cfg_on, dry_run=True)
check("非媒体文件跳过", r["action"] == "skipped" and r["reason"] == "非媒体文件", r)
os.remove(p)

# C5 关键字命中但无欧美日期 -> 跳过该子规则（原有行为不变）
p = make_file("Blackedraw.onlyno.and.mp4")
r = deliver.process_one_file(p, cfg_on, dry_run=True)
check("命中厂牌但无日期走兜底", r.get("fallback") is True, r)
os.remove(p)

# ---------------------------------------------------------------------------
print("\nD. 配置层")
# ---------------------------------------------------------------------------
defaults = deliver.default_deliver_config()
check("默认关闭", defaults.get("WESTERN_DATE_COMPLETE") is False, defaults.get("WESTERN_DATE_COMPLETE"))

n1 = deliver.normalize_deliver_config({"WESTERN_DATE_COMPLETE": True})
check("归一化为 True", n1["WESTERN_DATE_COMPLETE"] is True, n1["WESTERN_DATE_COMPLETE"])

n2 = deliver.normalize_deliver_config({"WESTERN_DATE_COMPLETE": 0})
check("归一化为 False", n2["WESTERN_DATE_COMPLETE"] is False, n2["WESTERN_DATE_COMPLETE"])

n3 = deliver.normalize_deliver_config({})
check("缺省键回落为 False", n3["WESTERN_DATE_COMPLETE"] is False, n3["WESTERN_DATE_COMPLETE"])

# API 读写
r = client.post("/api/deliver/config", json={"WESTERN_DATE_COMPLETE": True})
check("POST 保存成功", r.status_code == 200, r.status_code)
got = client.get("/api/deliver/config").get_json()["config"]
check("GET 读回 True", got.get("WESTERN_DATE_COMPLETE") is True, got.get("WESTERN_DATE_COMPLETE"))

r = client.post("/api/deliver/config", json={"WESTERN_DATE_COMPLETE": False})
check("POST 关闭成功", r.status_code == 200, r.status_code)
got = client.get("/api/deliver/config").get_json()["config"]
check("GET 读回 False", got.get("WESTERN_DATE_COMPLETE") is False, got.get("WESTERN_DATE_COMPLETE"))

# 运行接口：勾了开关不保存也能立刻预览（临时覆盖 WESTERN_DATE_COMPLETE）
client.post(
    "/api/deliver/config",
    json={
        "WESTERN_DATE_COMPLETE": True,
        "SCAN_DIR": SCAN,
        "MIN_SIZE_MB": 0,
        "GROUPS": [dict(g) for g in GROUPS],
    },
)
clean(SCAN, OUT_WEST)
make_file("Blackedraw.26.11.07.mp4")
r = client.post("/api/deliver/run", json={"dry_run": True})
body = r.get_json()
detail = (body.get("details") or [{}])[0]
check("预览请求被接受", r.status_code == 200 and body.get("success") is True, body.get("error"))
check("预览结果已补全年份", detail.get("new_name") == "Blackedraw.2026.11.07.mp4", detail)
clean(SCAN, OUT_WEST)

# ---------------------------------------------------------------------------
print("\nE. DB online 转发：欧美番号两种日期写法都发")
# ---------------------------------------------------------------------------
import requests as _requests  # noqa: E402

from app import config as cfg  # noqa: E402
from app.services import webhooks  # noqa: E402


class _Resp:
    status_code = 200


class _NoSleep:
    @staticmethod
    def sleep(*_a, **_k):
        pass


POSTED = []
_orig_post = _requests.post
_orig_time = webhooks.time


def _fake_post(url, json=None, headers=None, timeout=None):
    POSTED.append({"url": url, "json": json})
    return _Resp()


_requests.post = _fake_post
webhooks.time = _NoSleep  # 跳过 2.5s 幽灵等待
cfg.update_runtime(DB_ONLINE_WEBHOOK="http://fake/db")


def emby_deleted(name, path):
    """模拟 Emby 的 library.deleted 事件。"""
    return client.post(
        "/emby_webhook",
        json={"Event": "library.deleted", "Item": {"Type": "Movie", "Name": name, "Path": path}},
    )


# E1 两位年份：转发两份（四位 + 两位），Name 与 Path 都改写
POSTED.clear()
r = emby_deleted(
    "Blackedraw.26.11.07",
    "/media/STRM/欧美/Blackedraw.26.11.07/Blackedraw.26.11.07.mp4",
)
check("E1 事件被放行", r.data.decode() == "Forwarded", r.data.decode())
check("E1 欧美影片转发两次", len(POSTED) == 2, POSTED)
if len(POSTED) == 2:
    names = [p["json"]["Item"]["Name"] for p in POSTED]
    paths = [p["json"]["Item"]["Path"] for p in POSTED]
    check("E1 第一份是四位年份", names[0] == "Blackedraw.2026.11.07", names)
    check("E1 第二份是两位年份", names[1] == "Blackedraw.26.11.07", names)
    check("E1 文件夹名一起改写",
          "/Blackedraw.2026.11.07/" in paths[0] and "/Blackedraw.26.11.07/" in paths[1], paths)
    check("E1 文件名一起改写",
          paths[0].endswith("Blackedraw.2026.11.07.mp4"), paths[0])
    check("E1 负载其余字段原样保留",
          POSTED[0]["json"]["Event"] == "library.deleted", POSTED[0]["json"])

# E2 已是四位年份：同样两份（四位在前、两位在后）
POSTED.clear()
r = emby_deleted(
    "Blackedraw.2026.11.07",
    "/media/STRM/欧美/Blackedraw.2026.11.07/Blackedraw.2026.11.07.mp4",
)
check("E2 四位年份也转发两次", len(POSTED) == 2, POSTED)
if len(POSTED) == 2:
    names = [p["json"]["Item"]["Name"] for p in POSTED]
    check("E2 两种写法都在",
          names == ["Blackedraw.2026.11.07", "Blackedraw.26.11.07"], names)

# E3 JAV 影片：只发一份，原样
POSTED.clear()
r = emby_deleted("ABP-123", "/media/STRM/ABP-123/ABP-123.mp4")
check("E3 JAV 只转发一次", len(POSTED) == 1, POSTED)
check("E3 JAV 名称不被改写",
      POSTED and POSTED[0]["json"]["Item"]["Name"] == "ABP-123", POSTED)

# E4 没有欧美日期的普通影片：只发一份
POSTED.clear()
r = emby_deleted("Some Movie", "/x/Some Movie.mkv")
check("E4 无日期只转发一次", len(POSTED) == 1, POSTED)

# E5 未配置 DB webhook：一次都不发
POSTED.clear()
cfg.update_runtime(DB_ONLINE_WEBHOOK="")
r = emby_deleted(
    "Blackedraw.26.11.07",
    "/media/STRM/欧美/Blackedraw.26.11.07/Blackedraw.26.11.07.mp4",
)
check("E5 未配置时不转发", POSTED == [], POSTED)

_requests.post = _orig_post
webhooks.time = _orig_time
cfg.update_runtime(DB_ONLINE_WEBHOOK="")

# ---------------------------------------------------------------------------
print("\nF. 前端结构：开关 + 圆圈问号说明")
# ---------------------------------------------------------------------------
HTML = open(os.path.join(BASE, "app", "templates", "index.html"), encoding="utf-8").read()
JS = open(os.path.join(BASE, "app", "static", "js", "app.js"), encoding="utf-8").read()
CSS = open(os.path.join(BASE, "app", "static", "css", "app.css"), encoding="utf-8").read()

check("HTML 有开关控件", 'id="deliver-western-date"' in HTML)
check("HTML 有开关说明", "欧美番号日期补全" in HTML)
check("HTML 说明含前后对照", "BlackedRaw.26.11.07" in HTML and "BlackedRaw.2026.11.07" in HTML)
check("说明挂在圆圈问号上（data-tip）", 'class="help-dot"' in HTML and "data-tip=" in HTML)
check("说明不再常显", 'id="deliver-western-date-hint"' not in HTML)
check("问号可键盘聚焦", 'tabindex="0"' in HTML)
check("CSS 有 help-dot 气泡样式", ".help-dot::after" in CSS and "content: attr(data-tip)" in CSS)
check("气泡默认隐藏、悬停显示",
      "visibility: hidden" in CSS and ".help-dot:hover::after" in CSS)
check("JS 收集该字段", "deliver-western-date" in JS and "WESTERN_DATE_COMPLETE:" in JS)
check("JS 回填该字段", "WESTERN_DATE_COMPLETE === true" in JS)
check("点击问号不会切换开关", 'closest(".help-dot")' in JS and "e.preventDefault()" in JS)

# 收尾
clean(SCAN, OUT_WEST, OUT_JAV, OUT_FB)
shutil.rmtree(TMP, ignore_errors=True)

print(f"\n{'=' * 60}")
print(f"通过 {PASS} / 失败 {FAIL}")
print("=" * 60)
sys.exit(0 if FAIL == 0 else 1)
