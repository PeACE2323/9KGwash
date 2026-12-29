"""前端 UI 视觉优化与配置无损迁移测试。

覆盖：
  A. CSS 缺陷修复：顶栏状态胶囊 .pill/.topbar-right、标签格子背景不再引用未定义 --bg-card
  B. 新版排版结构：概览快捷磁贴（覆盖 7 个视图）、猎犬双栏配置、投递操作栏、LTX 分区/计数栏、运行配置多栏与备份流
  C. 弹窗交互优化：Escape 关闭 weight-modal、点击遮罩关闭 modal/browser
  D. JS 语法检查（node --check）
  E. 原有配置无损迁移：升级后 config.json / deliver.json / ltx.json 无需重新输入即可直接回填
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

TMP = os.path.join(BASE, "tests", "_tmp_ui_polish")
shutil.rmtree(TMP, ignore_errors=True)
CFG_DIR = os.path.join(TMP, "cfg")
os.makedirs(CFG_DIR, exist_ok=True)

os.environ["XIBAN_CONFIG_DIR"] = CFG_DIR
os.environ["XIBAN_PRINT_BANNER"] = "0"
os.environ["XIBAN_DISABLE_WATCHER"] = "1"
os.environ["XIBAN_DISABLE_LTX_SCHEDULER"] = "1"

# 预置老版本用户的完整配置（config.json / deliver.json / ltx.json）
with open(os.path.join(CFG_DIR, "config.json"), "w", encoding="utf-8") as f:
    json.dump(
        {
            "MOUNT_BASE_PATH": "/clouddrive/115open",
            "METADATA_BASE_PATH": "/media",
            "WATCHED_DIRS": ["/9KG/STRM"],
            "DRY_RUN": False,
            "WASH_ENABLED": True,
            "DB_ONLINE_WEBHOOK": "http://192.168.6.2:8096/hook",
            "STRM_WEBHOOK": "http://192.168.6.2:19527/trigger",
            "IGNORE_LEADING_DIGITS": True,
            "HOUND_SCAN_PATHS": ["/media/STRM"],
            "DEDUP_SCAN_PATHS": ["/media/STRM"],
        },
        f,
        ensure_ascii=False,
    )

with open(os.path.join(CFG_DIR, "deliver.json"), "w", encoding="utf-8") as f:
    json.dump(
        {
            "ENABLED": True,
            "SCAN_DIR": "/clouddrive/115open/9KG/重命名",
            "MIN_SIZE_MB": 150,
            "WATCH_INTERVAL": 45,
            "SETTLE_SECONDS": 15,
            "RECURSIVE": True,
            "REMOVE_EMPTY_DIRS": True,
            "OVERWRITE": False,
            "WESTERN_DATE_COMPLETE": True,
            "GROUPS": [
                {
                    "id": "g-migrated",
                    "name": "老配置规则组",
                    "kind": "jav",
                    "action": "move",
                    "enabled": True,
                    "target_dir": "/clouddrive/115open/9KG/交付",
                    "keep_fanhao_only": True,
                    "strip_before_fanhao": False,
                    "children": [
                        {
                            "keywords": ["restored"],
                            "mark": "-U",
                            "mark_position": "after",
                            "enabled": True,
                        }
                    ],
                }
            ],
        },
        f,
        ensure_ascii=False,
    )

with open(os.path.join(CFG_DIR, "ltx.json"), "w", encoding="utf-8") as f:
    json.dump(
        {
            "EMBY_BASE": "http://192.168.6.2:8096",
            "EMBY_KEY": "secret-emby-key",
            "AVDB_BASE": "http://192.168.6.2:8081",
            "AVDB_USER": "alice",
            "AVDB_PASS": "secret-pass",
            "MARK_KEYWORDS": ["ltx", "ltxjav"],
            "SOURCE_SITES": ["ltx", "ftav"],
            "SITE_PRIORITY": ["ftav", "ltx"],
            "MAX_PER_RUN": 25,
            "DRY_RUN": False,
            "LIBRARIES": [
                {
                    "id": "lib-01",
                    "name": "日本有码",
                    "enabled": True,
                    "judge": "path+avdb",
                    "sites": ["ltx"],
                    "section": "LTX破解",
                    "max_per_run": 10,
                    "cron_full": "0 3 * * *",
                    "cron_incr": "*/30 * * * *",
                    "auto_download": True,
                }
            ],
        },
        f,
        ensure_ascii=False,
    )

from app import BASE_VERSION, config, version_full  # noqa: E402
from app.factory import create_app  # noqa: E402

app = create_app()
config.init_config()
client = app.test_client()

HTML = open(os.path.join(BASE, "app", "templates", "index.html"), encoding="utf-8").read()
CSS = open(os.path.join(BASE, "app", "static", "css", "app.css"), encoding="utf-8").read()
JS = open(os.path.join(BASE, "app", "static", "js", "app.js"), encoding="utf-8").read()

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {extra}")


# ===========================================================================
print("\n=== A. CSS 样式修复 ===")
check("版本号已升至 9.29.0+", BASE_VERSION >= "9.29.0", BASE_VERSION)
check("定义 .topbar-right 弹性对齐", ".topbar-right {" in CSS and "align-items: center;" in CSS)
check("定义 .pill 状态胶囊基础样式", ".pill {" in CSS and ".pill::before {" in CSS)
check("定义 .pill-warn 与 .pill-danger", ".pill-warn {" in CSS and ".pill-danger {" in CSS)
check("浅色主题适配 .pill-warn/.pill-danger", 'html[data-theme="light"] .pill-warn' in CSS and 'html[data-theme="light"] .pill-danger' in CSS)
check(".tag-check 不再引用未定义变量 --bg-card", "--bg-card" not in CSS)
check(".tag-check 使用已定义的 --surface-2", "background: var(--surface-2);" in CSS)

# ===========================================================================
print("\n=== B. HTML & CSS 新版布局结构 ===")
for cls in (
    "quick-grid",
    "hound-config-grid",
    "deliver-action-bar",
    "form-subhead",
    "ltx-metrics-bar",
    "config-grid",
    "bk-flow",
):
    check(f"HTML 含 .{cls}", cls in HTML)
    check(f"CSS 定义 .{cls}", f".{cls}" in CSS)

overview_block = HTML[HTML.find('id="view-overview"') : HTML.find('id="view-hound"')]
for target in ("hound", "dedup", "deliver", "ltx", "washcfg", "config", "logs"):
    check(f"概览快捷操作包含 {target}", f'data-goto="{target}"' in overview_block)

# ===========================================================================
print("\n=== C. 弹窗快捷键与遮罩关闭 ===")
check("Escape 支持关闭自定义标签弹窗", '!$("weight-modal").hidden' in JS and "closeTagModal()" in JS)
check("点击 #browser 遮罩可关闭", 'e.target.id === "browser"' in JS)
check("点击 #modal 遮罩可关闭", 'e.target.id === "modal"' in JS)

# ===========================================================================
print("\n=== D. JS 语法检查 ===")
node = shutil.which("node") or r"C:\Users\zhang\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\node\bin\node.exe"
if os.path.exists(node) or shutil.which(node):
    r = subprocess.run([node, "--check", os.path.join(BASE, "app", "static", "js", "app.js")], capture_output=True)
    check("app.js 语法无错误", r.returncode == 0, r.stderr.decode(errors="ignore")[:200])
else:
    check("node 可用（跳过语法检查）", True)

# ===========================================================================
print("\n=== E. 原有配置无损迁移（零重填验证） ===")
r_home = client.get("/")
home_html = r_home.get_data(as_text=True)
check("首页 200", r_home.status_code == 200)
check("首页回填 DB_ONLINE_WEBHOOK", "http://192.168.6.2:8096/hook" in home_html)
check("首页回填 STRM_WEBHOOK", "http://192.168.6.2:19527/trigger" in home_html)
check("首页回填版本号", BASE_VERSION in home_html)

r_status = client.get("/api/status")
st = r_status.get_json()
check("/api/status 200", r_status.status_code == 200 and st.get("success") is True)
check("保留 MOUNT_BASE_PATH", st.get("mount_base_path") == "/clouddrive/115open", st)
check("保留 METADATA_BASE_PATH", st.get("metadata_base_path") == "/media", st)
check("保留 DRY_RUN=False", st.get("dry_run") is False, st)
check("保留 IGNORE_LEADING_DIGITS=True", st.get("ignore_leading_digits") is True, st)
check("保留 HOUND_SCAN_PATHS", st.get("hound_scan_paths") == ["/media/STRM"], st)

r_deliv = client.get("/api/deliver/config")
dv = (r_deliv.get_json() or {}).get("config", {})
check("/api/deliver/config 200", r_deliv.status_code == 200)
check("投递 SCAN_DIR 无损保留", dv.get("SCAN_DIR") == "/clouddrive/115open/9KG/重命名", dv)
check("投递 WESTERN_DATE_COMPLETE 无损保留", dv.get("WESTERN_DATE_COMPLETE") is True, dv)
check("投递 GROUPS 规则组无损保留", len(dv.get("GROUPS") or []) == 1 and dv["GROUPS"][0]["name"] == "老配置规则组", dv)

r_ltx = client.get("/api/ltx/config")
lx = (r_ltx.get_json() or {}).get("config", {})
check("/api/ltx/config 200", r_ltx.status_code == 200)
check("LTX EMBY_BASE 无损保留", lx.get("EMBY_BASE") == "http://192.168.6.2:8096", lx)
check("LTX SITE_PRIORITY 无损保留", lx.get("SITE_PRIORITY") == ["ftav", "ltx"], lx)
check("LTX LIBRARIES 策略无损保留", len(lx.get("LIBRARIES") or []) == 1 and lx["LIBRARIES"][0]["cron_full"] == "0 3 * * *", lx)

r_weight = client.get("/api/weight")
check("/api/weight 200", r_weight.status_code == 200 and (r_weight.get_json() or {}).get("success") is True)

# ===========================================================================
print("\n=== F. 防缓存响应头与构建日期时区 ===")
check("版本号已升至 9.44.2", BASE_VERSION == "9.44.2", BASE_VERSION)

cc_home = r_home.headers.get("Cache-Control", "")
check("首页响应含 no-store 与 no-cache", "no-store" in cc_home and "no-cache" in cc_home, cc_home)
check("首页响应含 CDN-Cache-Control: no-store", r_home.headers.get("CDN-Cache-Control") == "no-store")
check("首页响应含 Pragma: no-cache", r_home.headers.get("Pragma") == "no-cache")

r_css = client.get("/static/css/app.css")
cc_css = r_css.headers.get("Cache-Control", "")
check("静态 CSS 响应含 no-cache 与 must-revalidate", "no-cache" in cc_css and "must-revalidate" in cc_css, cc_css)

check("HTML 带 data-app-version", 'data-app-version="{{ version }}"' in HTML)
check("HTML 含 Service Worker 清理", "serviceWorker" in HTML and "unregister" in HTML)
check("JS 含版本不一致自动破缓存逻辑", "9kgwash-ver-bust" in JS and ".foot-version" in JS)

old_env = {k: os.environ.get(k) for k in ("XIBAN_BUILD_COMMIT", "XIBAN_BUILD_TIME", "TZ")}
try:
    os.environ["XIBAN_BUILD_COMMIT"] = "f480cb41c01cae56740d45f20e73210ae955bf38"
    os.environ["XIBAN_BUILD_TIME"] = "2026-12-14T23:29:40Z"
    os.environ["TZ"] = "Asia/Shanghai"
    vf = version_full()
    check("UTC 23:29 按东八区显示为次日 2026-12-15", "2026-12-15" in vf, vf)
finally:
    for k, v in old_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v

# ===========================================================================
print("\n=== G. 深浅主题元素一致性与高分辨率自适应缩放 ===")
import re  # noqa: E402

light_sel = re.search(r'html\[data-theme="light"\]\s+select,\s*html\[data-theme="light"\]\s+textarea\s*\{([^}]+)\}', CSS, re.S)
check("浅色 select 使用 background-color 保留下拉箭头",
      bool(light_sel) and "background-color:" in light_sel.group(1) and "\n  background:" not in light_sel.group(1),
      light_sel.group(1) if light_sel else "not found")

mark_pos = re.search(r'\.child-item\s+\.child-mark-pos\s*\{([^}]+)\}', CSS, re.S)
check("子规则标记位置 select 保留下拉箭头与右内边距",
      bool(mark_pos) and "background-color:" in mark_pos.group(1) and "28px" in mark_pos.group(1),
      mark_pos.group(1) if mark_pos else "not found")

for sel in (
    'html[data-theme="light"] .group-toggle:hover',
    'html[data-theme="light"] .child-add:hover',
    'html[data-theme="light"] .browser-entry:hover',
    'html[data-theme="light"] .log-tab:hover:not(.active)',
    'html[data-theme="light"] .link-inline:hover',
    'html[data-theme="light"] .kw-chip:hover',
    'html[data-theme="light"] .log-hit',
    'html[data-theme="light"] .weight-item.is-top',
):
    check(f"浅色主题对齐 {sel}", sel in CSS)

check("定义 --ui-scale 变量", "--ui-scale: 1;" in CSS)
check("html 应用 zoom 自适应缩放", "zoom: var(--ui-scale, 1);" in CSS)
check("含 1080p/2K/4K 多档分辨率缩放媒体查询",
      "@media (min-width: 1850px)" in CSS and "@media (min-width: 2400px)" in CSS and "@media (min-width: 3500px)" in CSS)
check("placeHelpTip 补偿 root zoom", "getComputedStyle(document.documentElement).zoom" in JS)

# ===========================================================================
print("\n=== H. LTX 海报墙与封面代理 ===")
from app.services import ltx as ltx_svc, ltx_store  # noqa: E402

meta_dir = os.path.join(TMP, "meta_root")
mount_dir = os.path.join(TMP, "mount_root")
abp_meta_dir = os.path.join(meta_dir, "ABP-100")
abp_mount_dir = os.path.join(mount_dir, "ABP-200")
os.makedirs(abp_meta_dir, exist_ok=True)
os.makedirs(abp_mount_dir, exist_ok=True)
fake_jpg = b"\xff\xd8\xff\xe0FAKEJPG"
fake_png = b"\x89PNG\r\n\x1a\nFAKEPNG"
with open(os.path.join(abp_meta_dir, "fanart.jpg"), "wb") as f:
    f.write(fake_jpg)
with open(os.path.join(abp_mount_dir, "fanart.jpg"), "wb") as f:
    f.write(fake_jpg)

orig_meta = config.metadata_base_path
orig_mount = config.mount_base_path
orig_req_get = ltx_svc.requests.get
captured_emby = {}


class _FakeImgResp:
    def __init__(self, status_code, content, ctype):
        self.status_code = status_code
        self.content = content
        self.headers = {"Content-Type": ctype}


def _fake_get(url, headers=None, timeout=6):
    captured_emby["url"] = url
    captured_emby["headers"] = headers or {}
    if "/Images/Backdrop/0" in url and "emby-300" in url:
        return _FakeImgResp(200, fake_png, "image/png; charset=utf-8")
    return _FakeImgResp(404, b"", "text/plain")


try:
    config.metadata_base_path = lambda: meta_dir
    config.mount_base_path = lambda: mount_dir
    ltx_svc.requests.get = _fake_get

    ltx_store.clear_state()
    ltx_store.upsert_item(
        "ABP-100",
        title="本地元数据封面测试",
        path=os.path.join(abp_meta_dir, "ABP-100.strm"),
        library_id="lib-01",
        library_name="日本有码",
        is_ltx=False,
        source_state="found",
        source_count=2,
        source_site="ltx",
    )
    ltx_store.upsert_item(
        "ABP-200",
        title="网盘目录不读封面测试",
        path=os.path.join(abp_mount_dir, "ABP-200.mp4"),
        library_id="lib-02",
        library_name="欧美",
        is_ltx=True,
    )
    ltx_store.upsert_item(
        "ABP-300",
        title="Emby 封面代理测试",
        path="/other/ABP-300.strm",
        emby_id="emby-300",
        library_id="lib-01",
        library_name="日本有码",
        is_ltx=False,
        source_state="none",
    )

    r_miss = client.get("/api/ltx/cover/NOPE-999")
    check("未知番号封面返回 404", r_miss.status_code == 404, r_miss.status_code)

    r_local = client.get("/api/ltx/cover/ABP-100")
    check("本地元数据 fanart.jpg 返回 200 image/jpeg",
          r_local.status_code == 200 and r_local.mimetype == "image/jpeg" and r_local.data == fake_jpg,
          (r_local.status_code, r_local.mimetype))
    cc_cov = r_local.headers.get("Cache-Control", "")
    check("封面响应保留私有缓存而非 no-store",
          "max-age=3600" in cc_cov and "no-store" not in cc_cov, cc_cov)

    r_mount = client.get("/api/ltx/cover/ABP-200")
    check("绝不从网盘挂载目录读取封面", r_mount.status_code == 404, r_mount.status_code)

    r_emby = client.get("/api/ltx/cover/ABP-300")
    check("Emby Backdrop 封面代理成功",
          r_emby.status_code == 200 and r_emby.mimetype == "image/png" and r_emby.data == fake_png,
          (r_emby.status_code, r_emby.mimetype))
    check("代理向 Emby 传入 Token 且不暴露给前端",
          captured_emby.get("headers", {}).get("X-Emby-Token") == "secret-emby-key"
          and "/Items/emby-300/Images/Backdrop/0" in captured_emby.get("url", ""),
          captured_emby)

    r_all = client.get("/api/ltx/items")
    d_all = r_all.get_json() or {}
    check("/api/ltx/items 全量 counts 为 3", (d_all.get("counts") or {}).get("total") == 3, d_all.get("counts"))
    row100 = next((x for x in d_all.get("items") or [] if x.get("fanhao") == "ABP-100"), {})
    check("条目返回 source_site/emby_id/has_cover",
          row100.get("source_site") == "ltx" and "emby_id" in row100 and row100.get("has_cover") is True,
          row100)

    r_lib1 = client.get("/api/ltx/items?library_id=lib-01")
    d_lib1 = r_lib1.get_json() or {}
    check("按 library_id 筛选返回对应库的 counts",
          (d_lib1.get("counts") or {}).get("total") == 2 and (d_lib1.get("counts") or {}).get("already") == 0,
          d_lib1.get("counts"))
finally:
    config.metadata_base_path = orig_meta
    config.mount_base_path = orig_mount
    ltx_svc.requests.get = orig_req_get

check("HTML 含媒体库筛选下拉 #ltx-lib-filter", 'id="ltx-lib-filter"' in HTML)
check("HTML 含横向胶囊筛选栏 .ltx-pill-bar", "ltx-pill-bar" in HTML)
check("CSS 定义海报墙网格与卡片样式",
      all(tok in CSS for tok in (".ltx-poster-grid", ".ltx-card", ".ltx-cover", ".ltx-pill")))
check("JS 渲染封面代理与胶囊筛选",
      "/api/ltx/cover/" in JS and "ltx-poster-grid" in JS and "ltx-pill" in JS)

# ===========================================================================
print("\n=== I. 9.43.0 统一设计系统与控件规范 ===")
for tok in (
    "--ctl-h: 34px;",
    "--ctl-h-sm: 28px;",
    "--fs-xs: 11.5px;",
    "--fs-sm: 12.5px;",
    "--fs-md: 13.5px;",
    "--fs-lg: 15px;",
    "--fs-xl: 18px;",
    "--fs-2xl: 22px;",
    "--r-xs: 6px;",
    "--r-sm: 8px;",
    "--r-md: 12px;",
    "--r-lg: 14px;",
    "--r-pill: 999px;",
    "--sp-1: 4px;",
    "--sp-2: 8px;",
    "--sp-3: 12px;",
    "--sp-4: 16px;",
    "--sp-5: 20px;",
    "--sp-6: 24px;",
):
    check(f":root 含设计 token {tok}", tok in CSS)

_root_s = CSS.find(":root {")
_light_s = CSS.find('html[data-theme="light"] {')
_light_end = CSS.find("}", _light_s)
_light_blk = CSS[_light_s:_light_end]
for v in ("--switch-track:", "--focus-ring:", "--chip-active-bg:", "--danger-border:", "--btn-primary-bg:"):
    check(f"深浅双主题覆盖 {v}", v in CSS[_root_s:_light_s] and v in _light_blk)

for rule in (".ctl", ".ctl-sm", ".switch", ".btn-sm", ".btn-icon", ".form-grid", ".cfg-subnav", ".ltx-cron-human"):
    check(f"CSS 定义设计系统规则 {rule}", rule in CSS)

check("HTML 去除了重复的猎犬/查重/日志卡片标题",
      "<h2>🧽 空间猎犬</h2>" not in HTML
      and "<h2>🔍 影片查重</h2>" not in HTML
      and "<h2>📡 活动日志</h2>" not in HTML
      and "<h2>📋 日志输出</h2>" in HTML)
check("洗版权重保存按钮不再使用通栏 btn-block",
      'id="weight-save"' in HTML and "btn-block" not in HTML)
check("运行配置包含锚点导航 .cfg-subnav", "cfg-subnav" in HTML)
check("运行配置布尔项改为 switch 胶囊开关",
      'class="switch" id="wash_enabled"' in HTML
      and 'class="switch" id="ignore_digits"' in HTML)

if os.path.exists(node) or shutil.which(node):
    r_sub = subprocess.run([node, "--check", os.path.join(BASE, "app", "static", "js", "ltx_submit.js")], capture_output=True)
    check("ltx_submit.js 语法无错误", r_sub.returncode == 0, r_sub.stderr.decode(errors="ignore")[:200])
else:
    check("node 可用（跳过 ltx_submit.js 语法检查）", True)

# ===========================================================================
print("\n=== J. 9.43.1 资源板块齐平与弹窗右上角关闭按钮 ===")
check("HTML 含 .ltx-sections-row 并包裹 picker 与读取板块按钮",
      'class="ltx-sections-row"' in HTML
      and HTML.find('class="ltx-sections-row"') < HTML.find('id="ltx-sections-picker"') < HTML.find('id="ltx-sections-refresh-btn"'))
check("CSS 定义 .ltx-sections-row / .modal-head / .modal-close",
      ".ltx-sections-row {" in CSS and ".modal-head {" in CSS and ".modal-head .modal-close {" in CSS)
check("全部 7 个弹窗均含右上角 .modal-close 关闭按钮",
      HTML.count('class="btn btn-ghost btn-icon modal-close"') == 7,
      HTML.count('class="btn btn-ghost btn-icon modal-close"'))
check("app.js 绑定 modal-close / browser-close / weight-modal-close",
      all(tok in JS for tok in ('"modal-close"', '"browser-close"', '"weight-modal-close"')))

# ===========================================================================
print("\n=== K. 9.44.2 Toast 安全写入与全站 .help-dot 全局悬浮气泡 ===")
JS_SUB = open(os.path.join(BASE, "app", "static", "js", "ltx_submit.js"), encoding="utf-8").read()
check("app.js toast 安全写入 #toast-msg",
      'const msgEl = $("toast-msg");' in JS and "if (msgEl) msgEl.textContent = msg;" in JS)
_show_toast_m = re.search(r"function showToast\(text\)\s*\{([^}]+)\}", JS_SUB)
check("ltx_submit.js showToast 安全写入 #toast-msg 且不覆盖 #toast 子节点",
      bool(_show_toast_m)
      and '$("toast-msg")' in _show_toast_m.group(1)
      and "if (msgEl) msgEl.textContent = text;" in _show_toast_m.group(1),
      _show_toast_m.group(1) if _show_toast_m else "not found")

_dots_html = re.findall(r'<span[^>]*class="[^"]*help-dot[^"]*"[^>]*>', HTML)
_dots_js = re.findall(r'<span[^>]*class="[^"]*help-dot[^"]*"[^>]*>', JS)
_all_dots = _dots_html + _dots_js
check("全站所有 .help-dot 均含非空 data-tip",
      len(_all_dots) >= 34 and all(re.search(r'data-tip="[^"]+"', d) for d in _all_dots),
      len(_all_dots))
check("CSS 定义全局 .help-tooltip（fixed / z-index: 9999）",
      ".help-tooltip {" in CSS and "position: fixed;" in CSS and "z-index: 9999;" in CSS)
check("CSS 含 body.has-help-portal 禁用局部 ::after 与 field overflow: visible",
      "body.has-help-portal .help-dot::after" in CSS and ".field > span:first-child:has(.help-dot)" in CSS)
check("JS 创建 #help-tooltip 并启用 has-help-portal",
      'helpTooltipEl.id = "help-tooltip"' in JS and 'classList.add("has-help-portal")' in JS)

print("\n" + "=" * 50)
print(f"结果: {PASS} 通过, {FAIL} 失败")
print("=" * 50)
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAIL else 0)
