"""分部号（上下部 / 分集）识别测试。

背景（用户实测事故）：
    MDSR-0006-1 与 MDSR-0006-2 是同一系列的上下部，但确实是两部独立影片。
    旧实现把 `-1` / `-2` 当成番号后面的无关标签丢掉，于是两部都被识别成
    MDSR-0006，洗板把它们当成「同番号的两个版本」，直接删掉了 -1。

规则（本次实现）：
    番号数字后面紧跟的 `-1` ~ `-99` 属于「分部号」，算番号本体的一部分；
    中间夹着版本标签（ABP-123-C-2）、或后面还接着字母数字
    （-4K / -8K / -1080p / -123）的，都不算分部号。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

# 允许用环境变量把临时目录重定向到可写位置（受限沙箱里 backend 可能不可写）
TMP = os.environ.get("XIBAN_TEST_TMP") or os.path.join(BASE, "tests", "_tmp_part_number")
shutil.rmtree(TMP, ignore_errors=True)
MOUNT = os.path.join(TMP, "cloud", "115open")
METAROOT = os.path.join(TMP, "meta")
META = os.path.join(METAROOT, "STRM")
CFG = os.path.join(TMP, "cfg")
os.makedirs(CFG)
SUB = os.path.join("9KG", "STRM")

os.environ["XIBAN_CONFIG_DIR"] = CFG
os.environ["XIBAN_PRINT_BANNER"] = "0"
os.environ["XIBAN_DISABLE_WATCHER"] = "1"

BASE_CFG = {
    "MOUNT_BASE_PATH": MOUNT.replace("\\", "/"),
    "METADATA_BASE_PATH": METAROOT.replace("\\", "/"),
    "WATCHED_DIRS": ["/9KG/STRM"],
    "META_SUBDIR_OVERRIDE": "/STRM",
    "DEDUP_SCAN_PATHS": [META.replace("\\", "/")],
    "DRY_RUN": False,
}


def write_cfg(extra=None):
    c = dict(BASE_CFG)
    if extra:
        c.update(extra)
    with open(os.path.join(CFG, "config.json"), "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False)


write_cfg()

from app import config  # noqa: E402
from app.factory import create_app  # noqa: E402
from app.services import library, washer, webhooks  # noqa: E402
from app.services.fanhao import (  # noqa: E402
    get_weight_and_fanhao,
    is_jav,
    main_fanhao,
    parse_fanhao_info,
)

app = create_app()
client = app.test_client()

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {extra}")


class Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(record.getMessage())

    def clear(self):
        self.lines.clear()

    def text(self):
        return "\n".join(self.lines)


from app import logging_setup  # noqa: E402

CAP = Capture()
_BASE_LOGGER = logging_setup.logger
_OLD_LEVEL = _BASE_LOGGER.level
_BASE_LOGGER.addHandler(CAP)
_BASE_LOGGER.setLevel(logging.DEBUG)


def wait():
    for _ in range(600):
        if webhooks.pending_count() == 0:
            time.sleep(0.05)
            if webhooks.pending_count() == 0:
                return
        time.sleep(0.02)


def reset():
    shutil.rmtree(MOUNT, ignore_errors=True)
    shutil.rmtree(METAROOT, ignore_errors=True)
    CAP.clear()


def mk(p, files=()):
    os.makedirs(p, exist_ok=True)
    for f in files:
        with open(os.path.join(p, f), "wb") as fh:
            fh.write(b"0" * 64)


def mk_mount(folder, files):
    mk(os.path.join(MOUNT, SUB, folder), files)


def mk_meta(folder, files):
    mk(os.path.join(META, folder), files)


def alive(folder, name):
    return os.path.exists(os.path.join(MOUNT, SUB, folder, name))


def hit(name, folder=None):
    folder = folder or name
    r = client.post(
        "/webhook",
        json={
            "data": [
                {
                    "action": "create",
                    "is_dir": "false",
                    "destination_file": f"/115open/9KG/STRM/{folder}/{name}.mp4",
                }
            ]
        },
    )
    wait()
    return r


# ===========================================================================
print("\n=== A. 分部号识别（纯解析） ===")

check("MDSR-0006-1 识别为 MDSR-0006-1", parse_fanhao_info("MDSR-0006-1")[0] == "MDSR-0006-1",
      parse_fanhao_info("MDSR-0006-1"))
check("MDSR-0006-2 识别为 MDSR-0006-2", parse_fanhao_info("MDSR-0006-2")[0] == "MDSR-0006-2",
      parse_fanhao_info("MDSR-0006-2"))
check("上下部是两个不同番号",
      parse_fanhao_info("MDSR-0006-1")[0] != parse_fanhao_info("MDSR-0006-2")[0])
check("无分部号的 MDSR-0006 不变", parse_fanhao_info("MDSR-0006")[0] == "MDSR-0006")
check("分部号前导零归一（-02 == -2）",
      parse_fanhao_info("MDSR-0006-02")[0] == "MDSR-0006-2",
      parse_fanhao_info("MDSR-0006-02"))
check("带扩展名的文件名同样识别", parse_fanhao_info("MDSR-0006-2.mp4")[0] == "MDSR-0006-2")
check("分部号后跟版本标签仍保留分部号",
      parse_fanhao_info("MDSR-0006-2-C")[0] == "MDSR-0006-2",
      parse_fanhao_info("MDSR-0006-2-C"))
check("三位数字不算分部号（MDSR-0006-123）",
      parse_fanhao_info("MDSR-0006-123")[0] == "MDSR-0006",
      parse_fanhao_info("MDSR-0006-123"))

print("\n--- 版本标签不能被误当成分部号 ---")
check("-4K 不是分部号", parse_fanhao_info("ABP-123-4K")[0] == "ABP-123", parse_fanhao_info("ABP-123-4K"))
check("-8K 不是分部号", parse_fanhao_info("ABP-123-8K")[0] == "ABP-123", parse_fanhao_info("ABP-123-8K"))
check("-1080p 不是分部号", parse_fanhao_info("ABP-123-1080p")[0] == "ABP-123",
      parse_fanhao_info("ABP-123-1080p"))
check("-C 不是分部号", parse_fanhao_info("ABP-123-C")[0] == "ABP-123", parse_fanhao_info("ABP-123-C"))
check("-UC 不是分部号", parse_fanhao_info("ABP-123-UC")[0] == "ABP-123", parse_fanhao_info("ABP-123-UC"))
check("标签夹在中间时不解析分部号（ABP-123-C-2）",
      parse_fanhao_info("ABP-123-C-2")[0] == "ABP-123", parse_fanhao_info("ABP-123-C-2"))
check("普通番号不受影响（START-677）", parse_fanhao_info("START-677")[0] == "START-677")
check("前置数字番号不受影响（259LUXU-1903）",
      parse_fanhao_info("259LUXU-1903")[0] == "LUXU-1903", parse_fanhao_info("259LUXU-1903"))
check("前置数字 + 分部号（100ABC-123-2）",
      parse_fanhao_info("100ABC-123-2")[0] == "ABC-123-2", parse_fanhao_info("100ABC-123-2"))
check("无连字符写法不受影响（katu00118hhb）",
      parse_fanhao_info("katu00118hhb")[0] == "KATU-118", parse_fanhao_info("katu00118hhb"))

print("\n--- 洗板取用的 root_fanhao ---")
check("MDSR-0006-1 的 root 是 MDSR-0006-1", get_weight_and_fanhao("MDSR-0006-1.mp4")[0] == "MDSR-0006-1",
      get_weight_and_fanhao("MDSR-0006-1.mp4"))
check("MDSR-0006-2 的 root 是 MDSR-0006-2", get_weight_and_fanhao("MDSR-0006-2.mp4")[0] == "MDSR-0006-2",
      get_weight_and_fanhao("MDSR-0006-2.mp4"))
check("上下部都不算分盘（is_part=False）",
      get_weight_and_fanhao("MDSR-0006-1.mp4")[2] is False
      and get_weight_and_fanhao("MDSR-0006-2.mp4")[2] is False)
check("分部号仍被判定为 JAV 番号", is_jav("MDSR-0006-2"))

print("\n--- 主番号复制（合轴） ---")
check("main_fanhao 保留分部号", main_fanhao("MDSR-0006-2.mp4") == "MDSR-0006-2",
      main_fanhao("MDSR-0006-2.mp4"))
check("main_fanhao 仍剥离版本标签", main_fanhao("ABF-391-破解.mp4") == "ABF-391",
      main_fanhao("ABF-391-破解.mp4"))
check("main_fanhao 仍剥离 -C", main_fanhao("SSNI-497-C.mkv") == "SSNI-497",
      main_fanhao("SSNI-497-C.mkv"))

# ===========================================================================
print("\n=== B. 洗板不再把上下部互删（用户实测场景） ===")
reset()
mk_mount("MDSR-0006-1", ["MDSR-0006-1.mp4"])
mk_mount("MDSR-0006-2", ["MDSR-0006-2.mp4"])
mk_meta("MDSR-0006-1", ["MDSR-0006-1.nfo", "poster.jpg"])
mk_meta("MDSR-0006-2", ["MDSR-0006-2.nfo", "poster.jpg"])

hit("MDSR-0006-2")
LOG = CAP.text()
check("上部落盘文件仍在", alive("MDSR-0006-1", "MDSR-0006-1.mp4"))
check("下部落盘文件仍在", alive("MDSR-0006-2", "MDSR-0006-2.mp4"))
check("没有触发降维删除", "降维删除" not in LOG, LOG)
check("按「仅 1 个版本队列」跳过", "仅有 1 个版本队列" in LOG, LOG)
check("雷达没有把两个文件夹算成同番号", "分散在 2 个文件夹" not in LOG, LOG)
check("日志里的番号是 MDSR-0006-2", "MDSR-0006-2" in LOG, LOG)
check("元数据目录都还在", os.path.isdir(os.path.join(META, "MDSR-0006-1"))
      and os.path.isdir(os.path.join(META, "MDSR-0006-2")))

print("\n--- 反过来触发上部也一样 ---")
reset()
mk_mount("MDSR-0006-1", ["MDSR-0006-1.mp4"])
mk_mount("MDSR-0006-2", ["MDSR-0006-2.mp4"])
hit("MDSR-0006-1")
check("触发上部时下部也保留", alive("MDSR-0006-2", "MDSR-0006-2.mp4"))
check("触发上部时上部也保留", alive("MDSR-0006-1", "MDSR-0006-1.mp4"))

print("\n--- 同目录放上下部也一样 ---")
reset()
mk_mount("MDSR-0006", ["MDSR-0006-1.mp4", "MDSR-0006-2.mp4"])
hit("MDSR-0006-2", folder="MDSR-0006")
check("同目录下两部都保留",
      alive("MDSR-0006", "MDSR-0006-1.mp4") and alive("MDSR-0006", "MDSR-0006-2.mp4"))

# ===========================================================================
print("\n=== C. 真·同番号仍然照洗（防止放宽过头） ===")
reset()
mk_mount("ABP-123", ["ABP-123.mp4", "ABP-123-C.mp4"])
hit("ABP-123-C", folder="ABP-123")
LOG = CAP.text()
check("低权重版本仍被删除", not alive("ABP-123", "ABP-123.mp4"))
check("高权重版本保留", alive("ABP-123", "ABP-123-C.mp4"))
check("日志出现降维删除", "降维删除" in LOG, LOG)

print("\n--- 分部号 + 版本标签：同一部内的洗板照旧 ---")
reset()
mk_mount("MDSR-0006-1", ["MDSR-0006-1.mp4", "MDSR-0006-1-C.mp4"])
hit("MDSR-0006-1-C", folder="MDSR-0006-1")
check("第 1 部的低权重版本被删", not alive("MDSR-0006-1", "MDSR-0006-1.mp4"))
check("第 1 部的高权重版本保留", alive("MDSR-0006-1", "MDSR-0006-1-C.mp4"))

print("\n--- 分部号 + 不同扩展名同权重：仍按豁免保留 ---")
reset()
mk_mount("MDSR-0006-2", ["MDSR-0006-2.mp4", "MDSR-0006-2.mkv"])
hit("MDSR-0006-2", folder="MDSR-0006-2")
check("同权重不同扩展名都被保留",
      alive("MDSR-0006-2", "MDSR-0006-2.mp4") and alive("MDSR-0006-2", "MDSR-0006-2.mkv"))

# ===========================================================================
print("\n=== D. 影片查重不把上下部当成重复 ===")
reset()
mk_meta("MDSR-0006-1", ["MDSR-0006-1.strm", "MDSR-0006-1.nfo"])
mk_meta("MDSR-0006-2", ["MDSR-0006-2.strm", "MDSR-0006-2.nfo"])
res = library.scan_duplicates([META])
groups = {g["canonical_fanhao"]: g for g in res.get("duplicates", [])}
check("上下部没有合并成一组", "MDSR-0006" not in groups, list(groups))
check("查重结果为空（各自独立）", len(groups) == 0, list(groups))

print("\n--- 真·同番号仍会被查重抓出来 ---")
reset()
mk_meta("ABP-123", ["ABP-123.strm", "ABP-123.nfo"])
mk_meta("ABP-123-C", ["ABP-123-C.strm", "ABP-123-C.nfo"])
res = library.scan_duplicates([META])
groups = {g["canonical_fanhao"]: g for g in res.get("duplicates", [])}
check("ABP-123 被抓成一组重复", "ABP-123" in groups, list(groups))

print("\n" + "=" * 50)
print(f"结果: {PASS} 通过, {FAIL} 失败")
print("=" * 50)
_BASE_LOGGER.removeHandler(CAP)
_BASE_LOGGER.setLevel(_OLD_LEVEL)
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAIL else 0)
