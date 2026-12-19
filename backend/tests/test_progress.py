"""扫描进度条：登记表 / API / 三类扫描埋点 / 前端结构。

不碰真实 Emby 与 avdb：LTX 部分把 ``ltx.emby_items`` 换成假函数。
"""

import os
import shutil

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = os.environ.get("XIBAN_TEST_TMP") or os.path.join(BASE, "tests", "_tmp_progress")
CFG = os.path.join(TMP, "cfg")

shutil.rmtree(TMP, ignore_errors=True)
os.makedirs(CFG, exist_ok=True)

os.environ["XIBAN_CONFIG_DIR"] = CFG
os.environ["XIBAN_PRINT_BANNER"] = "0"
os.environ["XIBAN_DISABLE_WATCHER"] = "1"
os.environ["XIBAN_DISABLE_LTX_SCHEDULER"] = "1"

from app.services import library, ltx, ltx_store, progress  # noqa: E402
from app.factory import create_app  # noqa: E402

_ok = 0
_fail = 0


def check(name, cond, detail=""):
    global _ok, _fail
    if cond:
        _ok += 1
    else:
        _fail += 1
        print(f"  ❌ {name} {detail}")


def touch(path, text="x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


# ---------------------------------------------------------------------------
# A. 登记表单元
# ---------------------------------------------------------------------------
print("[A] 进度登记表")
progress.reset()
a = progress.begin("dedup", 40, phase="扫描本地目录", detail="开始")
check("A1 begin running", a["running"] is True)
check("A2 begin total", a["total"] == 40)
check("A3 begin current/percent", a["current"] == 0 and a["percent"] == 0)
check("A4 begin phase/detail", a["phase"] == "扫描本地目录" and a["detail"] == "开始")
check("A5 kind 自带 label/unit", a["label"] == "影片查重" and a["unit"] == "个目录")
check("A6 started_at 有值", a["started_at"] > 0)

b = progress.update("dedup", current=10)
check("A7 update 进度百分比", b["percent"] == 25, str(b.get("percent")))

c = progress.update("dedup", total=5)
check("A8 total 变小时 current 被夹住", c["current"] == 5 and c["percent"] == 100)

d = progress.update("dedup", phase="比对重复番号")
check("A9 只改 phase 不动 current", d["current"] == 5 and d["phase"] == "比对重复番号")

s = progress.snapshot("dedup")
check("A10 snapshot running", s["running"] is True)
check("A11 any_running True", progress.any_running() is True)
check("A12 is_running True", progress.is_running("dedup") is True)

f = progress.finish("dedup", ok=True, message="搞定")
check("A13 finish running False", f["running"] is False)
check("A14 finish ok True + 100%", f["ok"] is True and f["percent"] == 100)
check("A15 finish message", f["message"] == "搞定")
check("A16 finish elapsed >= 0", f["elapsed"] >= 0)
check("A17 finish 后 any_running False", progress.any_running() is False)

late = progress.update("dedup", current=99)
check("A18 finish 后 update 不复活", late is None and progress.snapshot("dedup")["current"] == 5)

progress.begin("hound", 0)
check("A19 total 为 0 时 percent 0", progress.snapshot("hound")["percent"] == 0)
progress.update("hound", current=7)
check("A20 无 total 时只报已扫数", progress.snapshot("hound")["current"] == 7)
progress.finish("hound", ok=False, message="炸了")
e = progress.snapshot("hound")
check("A21 失败态保留", e["ok"] is False and e["message"] == "炸了")
check("A22 失败态 percent 不强行 100", e["percent"] == 0, str(e["percent"]))

blank = progress.snapshot("ltx")
check("A23 未跑过是空态", blank["running"] is False and blank["total"] == 0 and blank["started_at"] == 0)
all_snap = progress.all_snapshots()
check("A24 all_snapshots 三类齐全", set(all_snap) == {"hound", "dedup", "ltx"})
check("A25 KINDS 顺序", progress.KINDS == ("hound", "dedup", "ltx"))

progress.reset("hound")
check("A26 reset(kind) 只清一个", progress.snapshot("hound")["started_at"] == 0 and progress.snapshot("dedup")["started_at"] > 0)
progress.reset()
check("A27 reset() 全清", progress.snapshot("dedup")["started_at"] == 0)

progress.begin("ltx", 3, phase="读取媒体库")
progress.update("ltx", current=1, detail="正在查 A")
t = progress.snapshot("ltx")
check("A28 百分比取整", t["percent"] == 33, str(t["percent"]))
progress.finish("ltx", ok=True, current=3, total=3)
check("A29 finish 可用 current/total 收尾", progress.snapshot("ltx")["percent"] == 100)
progress.reset()

# ---------------------------------------------------------------------------
# B. API
# ---------------------------------------------------------------------------
print("[B] GET /api/progress")
app = create_app()
client = app.test_client()

r = client.get("/api/progress")
check("B1 200", r.status_code == 200)
data = r.get_json() if r.is_json else {}
check("B2 ok True", data.get("ok") is True)
check("B3 三类都在", set((data.get("items") or {}).keys()) == {"hound", "dedup", "ltx"})
check("B4 kinds 字段", data.get("kinds") == ["hound", "dedup", "ltx"])
check("B5 未跑过时 items 为空态", (data.get("items") or {})["dedup"]["running"] is False)
check("B6 running False", data.get("running") is False)

r = client.get("/api/progress?kind=dedup")
check("B7 单查 200", r.status_code == 200)
d = r.get_json() if r.is_json else {}
check("B8 单查带 item", (d.get("item") or {}).get("kind") == "dedup")

r = client.get("/api/progress?kind=nope")
check("B9 未知 kind 400", r.status_code == 400)

progress.begin("dedup", 200, phase="扫描本地目录")
progress.update("dedup", current=50)
r = client.get("/api/progress?kind=dedup")
it = (r.get_json() or {}).get("item") or {}
check("B10 API 反映 running", it.get("running") is True)
check("B11 API 反映 total/current", it.get("total") == 200 and it.get("current") == 50)
check("B12 API 反映 percent", it.get("percent") == 25, str(it.get("percent")))
r = client.get("/api/progress")
check("B13 全部接口 running True", (r.get_json() or {}).get("running") is True)

progress.finish("dedup", ok=True, message="完成")
r = client.get("/api/progress?kind=dedup")
it = (r.get_json() or {}).get("item") or {}
check("B14 完成后 running False", it.get("running") is False)
check("B15 完成后 100% + message", it.get("percent") == 100 and it.get("message") == "完成")

check("B16 /api/status 仍正常", client.get("/api/status").status_code == 200)
check("B17 /healthz 仍正常", client.get("/healthz").status_code == 200)

# ---------------------------------------------------------------------------
# C. 影片查重埋点
# ---------------------------------------------------------------------------
print("[C] 查重扫描进度")
progress.reset()
dup_root = os.path.join(TMP, "meta_dedup")
touch(os.path.join(dup_root, "日本有码", "ABP-123", "ABP-123-U.mp4"))
touch(os.path.join(dup_root, "素人", "ABP-123", "ABP-123-LT.mp4"))
touch(os.path.join(dup_root, "日本有码", "IPX-777", "IPX-777-U.mp4"))

res = library.scan_duplicates([dup_root])
check("C1 扫描成功", res.get("success") is True, str(res.get("error")))
check("C2 认出重复组", len(res.get("duplicates") or []) >= 1)
s = progress.snapshot("dedup")
check("C3 扫描后 running False", s["running"] is False)
check("C4 扫描后 ok True", s["ok"] is True)
check("C5 有 total", s["total"] > 0, str(s["total"]))
check("C6 current 到底", s["current"] == s["total"], f'{s["current"]}/{s["total"]}')
check("C7 完成后 100%", s["percent"] == 100)
check("C8 message 有结果", "重复影片" in (s["message"] or ""), s["message"])
check("C9 phase 停在比对", s["phase"] == "比对重复番号", s["phase"])
check("C10 detail 有番号组", "番号组" in (s["detail"] or ""), s["detail"])
check("C11 unit 是个目录", s["unit"] == "个目录")

# ---------------------------------------------------------------------------
# D. 空间猎犬埋点
# ---------------------------------------------------------------------------
print("[D] 空间猎犬进度")
progress.reset()
hound_root = os.path.join(TMP, "meta_hound")
touch(os.path.join(hound_root, "日本有码", "ABP-888", "ABP-888-U.strm"), "")
os.makedirs(os.path.join(hound_root, "日本有码", "ABP-999"), exist_ok=True)
res = library.scan_empty_folders([hound_root])
check("D1 扫描成功", res.get("success") is True, str(res.get("error")))
check("D2 找到空壳", len(res.get("items") or []) >= 1, str(res.get("items")))
s = progress.snapshot("hound")
check("D3 running False", s["running"] is False)
check("D4 ok True", s["ok"] is True)
check("D5 total = 空壳数", s["total"] == len(res.get("empty_meta") or []), f'{s["total"]}')
check("D6 current 到底", s["current"] == s["total"], f'{s["current"]}/{s["total"]}')
check("D7 完成后 100%", s["percent"] == 100)
check("D8 phase 停在网盘侧", s["phase"] == "检查网盘侧", s["phase"])
check("D9 message 说空壳数", "空壳目录" in (s["message"] or ""), s["message"])
check("D10 unit 是个目录", s["unit"] == "个目录")

# 没有有效目录时也要收尾，不能永远 running
res = library.scan_empty_folders(["Z:/definitely-not-here"])
s = progress.snapshot("hound")
check("D11 无有效目录仍收尾", s["running"] is False)
check("D12 无有效目录标记失败", s["ok"] is False and "扫描目录" in (s["message"] or ""), s["message"])

# ---------------------------------------------------------------------------
# E. LTX 埋点（假 Emby）
# ---------------------------------------------------------------------------
print("[E] LTX 洗版进度")
progress.reset()
ltx_store._cfg = None
ltx_store._state = None
ltx_store.save_ltx_config(
    {
        "EMBY_BASE": "http://emby.test",
        "EMBY_KEY": "k",
        "AVDB_BASE": "http://avdb.test",
        "AVDB_TOKEN": "t",
        "LIBRARIES": [
            {"id": "lib1", "name": "日本有码", "enabled": True, "judge": "path"},
        ],
    }
)

_real_emby_items = ltx.emby_items
ltx.emby_items = lambda cfg, lib_id: ([], "")
res = ltx.run_library_task("lib1", trigger="manual")
check("E1 空库扫描 ok", res.get("ok") is True, str(res.get("error")))
s = progress.snapshot("ltx")
check("E2 空库也收尾", s["running"] is False and s["ok"] is True)
check("E3 空库 message 含媒体库名", "日本有码" in (s["message"] or ""), s["message"])
check("E4 unit 是个条目", s["unit"] == "个条目")

progress.reset()
ltx.emby_items = lambda cfg, lib_id: (
    [
        {"Path": "/media/STRM/日本有码/ABP-123/ABP-123-ltx.mp4", "Name": "ABP-123-ltx.mp4"},
        {"Path": "/media/STRM/日本有码/IPX-777/IPX-777-U.mp4", "Name": "IPX-777-U.mp4"},
    ],
    "",
)
res = ltx.run_library_task("lib1", trigger="manual")
check("E5 有内容扫描 ok", res.get("ok") is True, str(res.get("error")))
check("E6 认出已是 LTX", (res.get("already") or 0) >= 1, str(res.get("already")))
s = progress.snapshot("ltx")
check("E7 running False", s["running"] is False)
check("E8 ok True", s["ok"] is True)
check("E9 查源阶段 total 是待补番号数", s["total"] == 1 and s["current"] == 1, f'{s["current"]}/{s["total"]}')
check("E10 完成后 100%", s["percent"] == 100)
check("E11 message 含条目统计", "个条目" in (s["message"] or ""), s["message"])
check("E12 is_running False", progress.is_running("ltx") is False)

ltx.emby_items = lambda cfg, lib_id: (None, "Emby 401")
res = ltx.run_library_task("lib1", trigger="manual")
s = progress.snapshot("ltx")
check("E13 读库失败 ok False", res.get("ok") is False)
check("E14 读库失败也收尾", s["running"] is False and s["ok"] is False)
check("E15 失败信息带出来", "Emby 401" in (s["message"] or ""), s["message"])
ltx.emby_items = _real_emby_items

# ---------------------------------------------------------------------------
# F. 前端结构
# ---------------------------------------------------------------------------
print("[F] 前端结构")
html = open(os.path.join(BASE, "app", "templates", "index.html"), encoding="utf-8").read()
js = open(os.path.join(BASE, "app", "static", "js", "app.js"), encoding="utf-8").read()
css = open(os.path.join(BASE, "app", "static", "css", "app.css"), encoding="utf-8").read()

check("F1 三个进度条容器", html.count('class="progress"') == 3, str(html.count('class="progress"')))
for kind in ("hound", "dedup", "ltx"):
    check(f"F2 data-progress={kind}", f'data-progress="{kind}"' in html)
check("F3 进度条结构完整", html.count('class="progress-track"') == 3 and html.count('class="progress-fill"') == 3)
check("F4 有百分比与计数位", html.count('class="progress-pct"') == 3 and html.count('class="progress-num"') == 3)
check("F5 有阶段与明细位", html.count('class="progress-phase"') == 3 and html.count('class="progress-detail"') == 3)
check("F6 JS 轮询接口", 'api("/api/progress")' in js)
check("F7 JS 单查同步", "/api/progress?kind=" in js)
check("F8 JS 渲染函数", "function paintProgress" in js and "function beginProgressWatch" in js)
check("F9 JS 轮询函数", "async function progressTick" in js and "function syncProgress" in js)
check("F10 JS 三类都有入口", js.count('beginProgressWatch("hound")') >= 1 and js.count('beginProgressWatch("dedup")') >= 1 and js.count('beginProgressWatch("ltx")') >= 1)
check("F11 JS 单位兜底", 'hound: "个目录"' in js and 'ltx: "个条目"' in js)
check("F12 JS 最多 99% 防误导", "Math.min(99" in js)
check("F13 进页面同步进度", 'syncProgress("ltx")' in js and 'syncProgress(name)' in js)
check("F13b 刷新页面后仅在 running 时显示进度条", "if (snap && snap.running) {" in js and "el.root.hidden = true;" in js)
check("F14 CSS 有轨道与填充", ".progress-track {" in css and ".progress-fill {" in css)
check("F15 CSS 完成/失败态", ".progress.is-done .progress-fill" in css and ".progress.is-error .progress-fill" in css)
check("F16 CSS 有过渡动画", "transition: width" in css)
check("F17 CSS 隐藏规则", ".progress[hidden] {" in css)

# ---------------------------------------------------------------------------
# G. 收尾
# ---------------------------------------------------------------------------
print()
print(f"通过 {_ok} / 失败 {_fail}")
if _fail:
    raise SystemExit(1)
