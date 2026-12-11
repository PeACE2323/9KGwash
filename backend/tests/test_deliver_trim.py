"""投递规则组「文件名裁剪」两个开关 + 投递日志完整路径测试（不依赖 pytest）。

开关（组级，重命名之后、投递之前执行）：
  keep_fanhao_only      只保留番号（连同本组标记）与扩展名
  strip_before_fanhao   删除番号（或欧美厂牌日期）之前的所有内容

覆盖：
  A. 纯函数 naming.fanhao_core / keep_fanhao_only / strip_before_fanhao
  B. 投递引擎：真实落盘的文件名、日志内容、两个开关同时勾选时的取舍
  C. 与欧美番号日期补全的先后顺序
  D. 配置层：默认值、归一化、API 读写
  E. 投递日志必须给出完整落地路径（目录 + 最终文件名）
  F. 前端结构：组内两个勾选项 + 圆圈问号说明
"""

from __future__ import annotations

import logging
import os
import shutil
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

TMP = os.environ.get("XIBAN_TEST_TMP") or os.path.join(BASE, "tests", "_tmp_deliver_trim")
TMP = os.path.abspath(TMP)
if os.path.isdir(TMP):
    shutil.rmtree(TMP, ignore_errors=True)
os.makedirs(TMP, exist_ok=True)

CONFIG_DIR = os.path.join(TMP, "config")
SCAN = os.path.join(TMP, "inbox")
OUT_KEEP = os.path.join(TMP, "out", "keep")
OUT_STRIP = os.path.join(TMP, "out", "strip")
OUT_WEST = os.path.join(TMP, "out", "western")
OUT_FB = os.path.join(TMP, "out", "fallback")
for d in (CONFIG_DIR, SCAN, OUT_KEEP, OUT_STRIP, OUT_WEST, OUT_FB):
    os.makedirs(d, exist_ok=True)

os.environ["XIBAN_CONFIG_DIR"] = CONFIG_DIR
os.environ["XIBAN_PRINT_BANNER"] = "0"
os.environ["XIBAN_DISABLE_WATCHER"] = "1"
os.environ["XIBAN_BROWSE_ROOTS"] = TMP

from app import logging_setup  # noqa: E402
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


class Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        try:
            self.lines.append(record.getMessage())
        except Exception:  # noqa: BLE001
            pass

    def clear(self):
        self.lines = []

    def text(self):
        return "\n".join(self.lines)


CAP = Capture()
_BASE_LOGGER = logging_setup.logger
_OLD_LEVEL = _BASE_LOGGER.level
_BASE_LOGGER.addHandler(CAP)
_BASE_LOGGER.setLevel(logging.DEBUG)


GROUPS = [
    {
        "id": "g-keep",
        "name": "站水印还原",
        "kind": "jav",
        "enabled": True,
        "target_dir": OUT_KEEP,
        "action": "move",
        "keep_fanhao_only": True,
        "strip_before_fanhao": False,
        "children": [
            {
                "id": "c1",
                "keywords": ["hhd800"],
                "mark": "-U",
                "mark_position": "after",
                "enabled": True,
            }
        ],
    },
    {
        "id": "g-strip",
        "name": "去前缀",
        "kind": "jav",
        "enabled": True,
        "target_dir": OUT_STRIP,
        "action": "move",
        "keep_fanhao_only": False,
        "strip_before_fanhao": True,
        "children": [
            {
                "id": "c2",
                "keywords": ["thzu"],
                "mark": "",
                "mark_position": "after",
                "enabled": True,
            }
        ],
    },
    {
        "id": "g-west",
        "name": "欧美",
        "kind": "western",
        "enabled": True,
        "target_dir": OUT_WEST,
        "action": "move",
        "keep_fanhao_only": True,
        "strip_before_fanhao": False,
        "children": [
            {
                "id": "c3",
                "keywords": ["blackedraw"],
                "mark": "",
                "mark_position": "after",
                "enabled": True,
            }
        ],
    },
    {
        "id": "g-fb",
        "name": "兜底",
        "kind": "fallback",
        "enabled": True,
        "target_dir": OUT_FB,
        "action": "move",
        "keep_fanhao_only": True,
        "strip_before_fanhao": False,
        "children": [],
    },
]


def make_cfg(date_complete: bool = False) -> dict:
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
print("\nA. 纯函数：fanhao_core / keep_fanhao_only / strip_before_fanhao")
# ---------------------------------------------------------------------------

# A1 番号核心段定位
core = naming.fanhao_core("hhd800.com@ABP-123_chinese.mp4")
check("JAV 核心段类型", core and core[0] == "jav", core)
check("JAV 核心段内容", core and "hhd800.com@ABP-123_chinese.mp4"[core[1]:core[2]] == "ABP-123",
      core and "hhd800.com@ABP-123_chinese.mp4"[core[1]:core[2]])

core = naming.fanhao_core("BlackedRaw.26.09.23.Delilah.1080p.mp4")
check("欧美核心段类型", core and core[0] == "western", core)
check("欧美核心段从厂牌开始",
      core and "BlackedRaw.26.09.23.Delilah.1080p.mp4"[core[1]:core[2]] == "BlackedRaw.26.09.23",
      core and "BlackedRaw.26.09.23.Delilah.1080p.mp4"[core[1]:core[2]])

core = naming.fanhao_core("[ThZu.Cc]DASS-787無防備.mp4")
check("发布站前缀后的核心段",
      core and "[ThZu.Cc]DASS-787無防備.mp4"[core[1]:core[2]] == "DASS-787",
      core and "[ThZu.Cc]DASS-787無防備.mp4"[core[1]:core[2]])

check("认不出番号 -> None", naming.fanhao_core("plain_video.mp4") is None,
      naming.fanhao_core("plain_video.mp4"))
check("空串 -> None", naming.fanhao_core("") is None)

# A2 只保留番号
KEEP = [
    ("hhd800.com@ABP-123_chinese_1080p.mp4", "-U", "after", "ABP-123-U.mp4"),
    ("hhd800.com@ABP-123_chinese_1080p.mp4", "", "after", "ABP-123.mp4"),
    ("[ThZu.Cc]DASS-787無防備_restored_wm.mkv", "-U", "after", "DASS-787-U.mkv"),
    ("UABP-123_restored.mp4", "U", "before", "UABP-123.mp4"),
    ("UABP-123_restored.mp4", "-U", "after", "UABP-123-U.mp4"),
    ("BlackedRaw.26.09.23.Delilah.Dagger.1080p.mp4", "", "after", "BlackedRaw.26.09.23.mp4"),
    ("259LUXU-1903.hd.mp4", "", "after", "259LUXU-1903.mp4"),
]
for src, mark, pos, want in KEEP:
    got = naming.keep_fanhao_only(src, mark, pos)
    check(f"只保留番号: {src} ({mark or '无标记'}/{pos}) -> {want}", got == want, f"实际: {got}")

# 幂等：已经是「番号+标记」时再裁一次不重复加标记
once = naming.keep_fanhao_only("ABP-123.mp4", "-U", "after")
check("只保留番号幂等（不会变成 ABP-123-U-U）", once == "ABP-123-U.mp4"
      and naming.keep_fanhao_only(once, "-U", "after") == once, once)

# 认不出番号：原样返回
for src in ["plain_video.mp4", "random_home_clip.mkv", ""]:
    check(f"无番号不动: {src or '(空)'}", naming.keep_fanhao_only(src) == src,
          naming.keep_fanhao_only(src))

# A3 去除番号前信息
STRIP = [
    ("hhd800.com@ABP-123_chinese.mp4", "ABP-123_chinese.mp4"),
    ("[ThZu.Cc]DASS-787無防備_restored_wm.mp4", "DASS-787無防備_restored_wm.mp4"),
    ("[ThZu.Cc]BlackedRaw.26.09.23.1080p.mp4", "BlackedRaw.26.09.23.1080p.mp4"),
    ("ABP-123.mp4", "ABP-123.mp4"),
    ("BlackedRaw.26.09.23.Delilah.mp4", "BlackedRaw.26.09.23.Delilah.mp4"),
]
for src, want in STRIP:
    got = naming.strip_before_fanhao(src)
    check(f"去番号前: {src} -> {want}", got == want, f"实际: {got}")

check("无番号不动（去番号前）", naming.strip_before_fanhao("plain_video.mp4") == "plain_video.mp4",
      naming.strip_before_fanhao("plain_video.mp4"))

# ---------------------------------------------------------------------------
print("\nB. 投递引擎：真实落盘文件名 + 日志")
# ---------------------------------------------------------------------------
clean(SCAN, OUT_KEEP, OUT_STRIP, OUT_WEST, OUT_FB)
cfg = make_cfg(False)

# B1 只保留番号：真实移动
CAP.clear()
p = make_file("hhd800.com@ABP-123_chinese_1080p.mp4")
r = deliver.process_one_file(p, cfg, dry_run=False)
landed = os.listdir(OUT_KEEP)
check("B1 落盘名=番号+标记", landed == ["ABP-123-U.mp4"], landed)
check("B1 动作=moved", r["action"] == "moved", r["action"])
check("B1 target 是完整路径", r["target"] == os.path.join(OUT_KEEP, "ABP-123-U.mp4"), r["target"])
check("B1 日志含裁剪前后", "只保留番号: hhd800.com@ABP-123-U_chinese_1080p.mp4 -> ABP-123-U.mp4"
      in CAP.text(), CAP.text()[-300:])

# B2 去除番号前信息：真实移动（组内无标记）
clean(SCAN, OUT_STRIP)
CAP.clear()
p = make_file("[ThZu.Cc]DASS-787無防備_restored_wm.mp4")
r = deliver.process_one_file(p, cfg, dry_run=False)
landed = os.listdir(OUT_STRIP)
check("B2 落盘名=去前缀后原名", landed == ["DASS-787無防備_restored_wm.mp4"], landed)
check("B2 日志含裁剪", "去除番号前信息: [ThZu.Cc]DASS-787無防備_restored_wm.mp4 -> "
      "DASS-787無防備_restored_wm.mp4" in CAP.text(), CAP.text()[-300:])

# B3 只保留番号对欧美组：厂牌.年.月.日
clean(SCAN, OUT_WEST)
p = make_file("BlackedRaw.26.09.23.Delilah.Dagger.XXX.1080p.MP4-P2P.mp4")
r = deliver.process_one_file(p, cfg, dry_run=False)
landed = os.listdir(OUT_WEST)
check("B3 欧美只保留番号", landed == ["BlackedRaw.26.09.23.mp4"], landed)

# B4 兜底组也只保留番号；认不出番号时原名不动
clean(SCAN, OUT_FB)
p = make_file("random_home_clip.mp4")
r = deliver.process_one_file(p, cfg, dry_run=False)
landed = os.listdir(OUT_FB)
check("B4 无番号走兜底时原名不动", landed == ["random_home_clip.mp4"], landed)

clean(SCAN, OUT_FB)
p = make_file("SKY-250.sample.mp4")
r = deliver.process_one_file(p, cfg, dry_run=False)
landed = os.listdir(OUT_FB)
check("B4 兜底组也能裁成番号", landed == ["SKY-250.mp4"], landed)

# B5 两个开关同时勾选：只保留番号优先
clean(SCAN, OUT_KEEP)
cfg_both = deliver.normalize_deliver_config(
    {
        "SCAN_DIR": SCAN,
        "MIN_SIZE_MB": 0,
        "WESTERN_DATE_COMPLETE": False,
        "GROUPS": [
            dict(
                GROUPS[0],
                keep_fanhao_only=True,
                strip_before_fanhao=True,
            )
        ],
    }
)
p = make_file("hhd800.com@ABP-777_chinese.mp4")
r = deliver.process_one_file(p, cfg_both, dry_run=False)
landed = os.listdir(OUT_KEEP)
check("B5 两个都勾选时按「只保留番号」", landed == ["ABP-777-U.mp4"], landed)

# ---------------------------------------------------------------------------
print("\nC. 与欧美番号日期补全的先后顺序")
# ---------------------------------------------------------------------------
clean(SCAN, OUT_WEST)
cfg_date = make_cfg(True)
p = make_file("BlackedRaw.26.09.23.Delilah.1080p.mp4")
r = deliver.process_one_file(p, cfg_date, dry_run=False)
landed = os.listdir(OUT_WEST)
check("C 先补全日期再裁剪 -> 四位年份", landed == ["BlackedRaw.2026.09.23.mp4"], landed)

# ---------------------------------------------------------------------------
print("\nD. 配置层：默认值 / 归一化 / API 读写")
# ---------------------------------------------------------------------------
defc = deliver.default_deliver_config()
base_group = deliver._normalize_group({"name": "x", "children": []})
check("D 组默认不裁剪", base_group["keep_fanhao_only"] is False
      and base_group["strip_before_fanhao"] is False, base_group)

norm = deliver._normalize_group(
    {"name": "x", "keep_fanhao_only": 1, "strip_before_fanhao": "yes", "children": []}
)
check("D 归一化为布尔", norm["keep_fanhao_only"] is True and norm["strip_before_fanhao"] is True,
      (norm["keep_fanhao_only"], norm["strip_before_fanhao"]))

check("D 投递配置本身没有全局裁剪开关",
      "KEEP_FANHAO_ONLY" not in defc and "STRIP_BEFORE_FANHAO" not in defc,
      list(defc.keys()))

saved = client.post(
    "/api/deliver/config",
    json={
        "SCAN_DIR": SCAN,
        "GROUPS": [
            {
                "id": "a1",
                "name": "裁剪组",
                "kind": "jav",
                "target_dir": OUT_KEEP,
                "keep_fanhao_only": True,
                "strip_before_fanhao": False,
                "children": [{"keywords": ["abc"], "mark": "-U", "mark_position": "after"}],
            }
        ],
    },
).get_json()
g0 = (saved.get("config") or {}).get("GROUPS", [{}])[0]
check("D API 保存后能读回 keep_fanhao_only", g0.get("keep_fanhao_only") is True, g0)

got = client.get("/api/deliver/config").get_json()
g1 = (got.get("config") or {}).get("GROUPS", [{}])[0]
check("D API 读取保持开关", g1.get("keep_fanhao_only") is True
      and g1.get("strip_before_fanhao") is False, g1)

# 旧的配置（没有这两个键）读出来必须是 False，不能变成 True
legacy = deliver.normalize_deliver_config(
    {"GROUPS": [{"name": "旧组", "target_dir": OUT_KEEP, "children": []}]}
)
check("D 旧配置默认关闭", legacy["GROUPS"][0]["keep_fanhao_only"] is False
      and legacy["GROUPS"][0]["strip_before_fanhao"] is False, legacy["GROUPS"][0])

# ---------------------------------------------------------------------------
print("\nE. 投递日志必须给出完整落地路径")
# ---------------------------------------------------------------------------
def flat_cfg(**kwargs) -> dict:
    raw = {
        "SCAN_DIR": SCAN,
        "MIN_SIZE_MB": 0,
        "OVERWRITE": True,
        "GROUPS": [dict(GROUPS[0])],
    }
    raw.update(kwargs)
    return deliver.normalize_deliver_config(raw)


clean(SCAN, OUT_KEEP)
cfg_flat = flat_cfg()
p = make_file("hhd800.com@ABP-555_chinese.mp4")
CAP.clear()
r = deliver.process_one_file(p, cfg_flat, dry_run=False)
full = os.path.join(OUT_KEEP, "ABP-555-U.mp4")
check("E 已移动日志 = 原文件名 -> 完整落地路径",
      f"已移动: hhd800.com@ABP-555_chinese.mp4 -> {full}" in CAP.text(), CAP.text()[-300:])
check("E 日志路径里含最终文件名", full in CAP.text() and full != OUT_KEEP, full)
check("E target 字段是完整路径", r["target"] == full, r["target"])

# 覆盖关闭时落盘名会加 _1，日志必须给实际落盘路径
clean(SCAN, OUT_KEEP)
with open(os.path.join(OUT_KEEP, "ABP-666-U.mp4"), "wb") as f:
    f.write(b"old")
p = make_file("hhd800.com@ABP-666_chinese.mp4")
CAP.clear()
r = deliver.process_one_file(p, flat_cfg(OVERWRITE=False), dry_run=False)
dup = os.path.join(OUT_KEEP, "ABP-666-U_1.mp4")
check("E 改名落盘时 target 与实际一致", r["target"] == dup, r["target"])
check("E 改名落盘日志用实际路径", dup in CAP.text(), CAP.text()[-300:])
check("E 原文件未被覆盖", open(os.path.join(OUT_KEEP, "ABP-666-U.mp4"), "rb").read() == b"old")

# Dry Run 也要给完整路径
clean(SCAN, OUT_KEEP)
p = make_file("hhd800.com@ABP-888_chinese.mp4")
CAP.clear()
r = deliver.process_one_file(p, cfg_flat, dry_run=True)
want = os.path.join(OUT_KEEP, "ABP-888-U.mp4")
check("E Dry Run 日志带完整路径", f"-> {want}" in CAP.text(), CAP.text()[-300:])
check("E Dry Run target 是完整路径", r["target"] == want, r["target"])

# 复制模式
clean(SCAN, OUT_KEEP)
p = make_file("hhd800.com@ABP-999_chinese.mp4")
CAP.clear()
r = deliver.process_one_file(p, flat_cfg(GROUPS=[dict(GROUPS[0], action="copy")]), dry_run=False)
check("E 已复制日志带完整路径",
      f"已复制: hhd800.com@ABP-999_chinese.mp4 -> {os.path.join(OUT_KEEP, 'ABP-999-U.mp4')}"
      in CAP.text(), CAP.text()[-300:])
check("E 复制模式源文件仍在", os.path.exists(p), p)

# ---------------------------------------------------------------------------
print("\nF. 前端结构：组内两个勾选项 + 圆圈问号")
# ---------------------------------------------------------------------------
html = open(os.path.join(BASE, "app", "templates", "index.html"), encoding="utf-8").read()
js = open(os.path.join(BASE, "app", "static", "js", "app.js"), encoding="utf-8").read()
css = open(os.path.join(BASE, "app", "static", "css", "app.css"), encoding="utf-8").read()

check("F 组模板有「只保留番号」勾选框", 'class="group-keep-fanhao"' in html)
check("F 组模板有「去除番号前信息」勾选框", 'class="group-strip-before"' in html)
check("F 两个开关都在组模板内（不超出 template）",
      html.index('class="group-keep-fanhao"') < html.index("</template>", html.index('id="group-tpl"'))
      and html.index('class="group-strip-before"') < html.index("</template>", html.index('id="group-tpl"')))
check("F 说明用圆圈问号", html.count('class="help-dot"') >= 2)
check("F 问号带 data-tip 说明", 'data-tip="重命名后只保留番号' in html
      and 'data-tip="重命名后删除番号' in html)
check("F 说明不是常显段落（没有 group-trim-hint）", "group-trim-hint" not in html)

check("F JS 渲染时回填 keep_fanhao_only", "group-keep-fanhao\").checked = group.keep_fanhao_only" in js)
check("F JS 渲染时回填 strip_before_fanhao",
      "group-strip-before\").checked = group.strip_before_fanhao" in js)
check("F JS 收集时带上两个开关",
      "keep_fanhao_only: node.querySelector" in js and "strip_before_fanhao: node.querySelector" in js)
check("F JS 切换开关会提示保存", "group-keep-fanhao\").addEventListener(\"change\", onHeadChange)" in js)
check("F JS 组头摘要显示裁剪状态", "只保留番号\"; }" in js or "trimNote = \" · 只保留番号\"" in js)

check("F CSS 有 .group-trim 布局", ".group-trim {" in css and ".group-trim .skill-check" in css)

# ---------------------------------------------------------------------------
_BASE_LOGGER.removeHandler(CAP)
_BASE_LOGGER.setLevel(_OLD_LEVEL)
clean(SCAN, OUT_KEEP, OUT_STRIP, OUT_WEST, OUT_FB)

print(f"\n通过 {PASS} / 失败 {FAIL}")
sys.exit(0 if FAIL == 0 else 1)
