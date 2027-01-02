"""LTX 频道投稿（一期 MVP）综合回归测试。

覆盖：
  A. Cloudflare data-cfemail 解码与 JavDB 列表/详情页解析（含 avfan09.com@[email protected] 用例）
  B. ED2K 解析与过滤、登录墙/CF 质询识别
  C. CD2 gRPC-Web 封包/解包、Protobuf 编解码与挂载路径防穿越
  D. ffprobe JSON 解析（4K / 60帧预判）与临时文件安全清理防越界
  E. Telegram Bot 回复解析器（图1~图5）与 Mock Transport 全链路状态机（含无关消息过滤、重复跳过、番号不符中止、风控熔断、Dry-Run）
  F. 配置持久化、敏感字段打码与中断状态恢复
  G. Flask /api/ltx/submit/* 全量接口、帧图片安全访问与 HTML/JS/CSS 结构断言
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

TMP = os.path.join(BASE, "tests", "_tmp_ltx_submit")
shutil.rmtree(TMP, ignore_errors=True)
CFG_DIR = os.path.join(TMP, "cfg")
MOUNT_DIR = os.path.join(TMP, "mount")
os.makedirs(CFG_DIR, exist_ok=True)
os.makedirs(os.path.join(MOUNT_DIR, "115open", "tmp"), exist_ok=True)

os.environ["XIBAN_CONFIG_DIR"] = CFG_DIR
os.environ["XIBAN_PRINT_BANNER"] = "0"
os.environ["XIBAN_DISABLE_WATCHER"] = "1"
os.environ["XIBAN_DISABLE_LTX_SCHEDULER"] = "1"

from app import BASE_VERSION, config, create_app  # noqa: E402
from app.services import (  # noqa: E402
    cd2_client,
    frame_inspector,
    frame_probe,
    javdb_crawler,
    ltx_submit_pipeline,
    ltx_submit_store,
    sehuatang_client,
    tg_submitter,
)

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail="") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} -> {detail}")


# 构造 Cloudflare data-cfemail XOR 编码
def _encode_cf_email(plain: str, key: int = 0x5A) -> str:
    return f"{key:02x}" + "".join(f"{ord(c) ^ key:02x}" for c in plain)


# ===========================================================================
print("\n=== A. Cloudflare data-cfemail 解码与 JavDB 解析 ===")
enc_part = _encode_cf_email("SSIS-985-U-LTX.mp4", 0x3C)
cf_html = f'avfan09.com<a class="__cf_email__" data-cfemail="{enc_part}">[email&#160;protected]</a>'
check("decode_cf_email 正确还原", javdb_crawler.decode_cf_email(enc_part) == "SSIS-985-U-LTX.mp4")
decoded_html = javdb_crawler.unobfuscate_cf_emails(cf_html)
check("unobfuscate_cf_emails 还原 avfan09.com@ 片段", "SSIS-985-U-LTX.mp4" in decoded_html and "cf_email" not in decoded_html, decoded_html)

ed_ok = javdb_crawler.parse_ed2k("ed2k://|file|MXGS-1435_LTX.mp4|5924805960|906834516CC0285E25B018318BD93C9C|/")
check("parse_ed2k 解析完整字段", bool(ed_ok and ed_ok["filename"] == "MXGS-1435_LTX.mp4" and ed_ok["size"] == 5924805960 and ed_ok["hash"] == "906834516CC0285E25B018318BD93C9C"), ed_ok)
check("parse_ed2k 拒绝非法的 hash", javdb_crawler.parse_ed2k("ed2k://|file|a.mp4|123|BADHASH|/") is None)

# ED2K 自动优化（需求 4）
ed_dirty = javdb_crawler.parse_ed2k(
    "ed2k://|file|DANDY-806.mp4 LTX|9585890647|F1FE8EEC649877118D91A4EC58D33ED1|/"
)
check(
    "ED2K 自动去掉 .mp4 后的 LTX 尾缀",
    bool(
        ed_dirty
        and ed_dirty["ed2k"] == "ed2k://|file|DANDY-806.mp4|9585890647|F1FE8EEC649877118D91A4EC58D33ED1|/"
        and ed_dirty["filename"] == "DANDY-806.mp4"
        and ed_dirty["raw_filename"] == "DANDY-806.mp4 LTX"
    ),
    ed_dirty,
)
check(
    "ED2K 优化扩展名前空格并小写扩展名",
    javdb_crawler.optimize_ed2k_filename("DEMO-001 .MKV [LTX]") == "DEMO-001.mkv",
    javdb_crawler.optimize_ed2k_filename("DEMO-001 .MKV [LTX]"),
)
check(
    "ED2K 优化无扩展名自动补 .mp4",
    javdb_crawler.optimize_ed2k_filename("DEMO-002-LTX") == "DEMO-002-LTX.mp4",
    javdb_crawler.optimize_ed2k_filename("DEMO-002-LTX"),
)

dirty_detail_html = """
<html><body>
  <strong class="current-title">DANDY-806 示例</strong>
  <div class="panel-block"><strong>番號:</strong><span class="value">DANDY-806</span></div>
  <div id="magnets-content">
    <a data-clipboard-text="ed2k://|file|DANDY-806.mp4 LTX|9585890647|F1FE8EEC649877118D91A4EC58D33ED1|/">dl</a>
  </div>
</body></html>
"""
det_dirty, det_dirty_err = javdb_crawler.parse_detail_page(dirty_detail_html, "https://javdb.com/v/Dirty1")
check(
    "详情页优化文件名后仍命中 LTX 关键词过滤",
    not det_dirty_err
    and len(det_dirty["ed2k_items"]) == 1
    and det_dirty["ed2k_items"][0]["filename"] == "DANDY-806.mp4",
    (det_dirty, det_dirty_err),
)

search_html = """
<div class="grid-item column">
  <a href="/v/D29DZa" class="box">
    <div class="cover"><img data-src="https://c0.jdbstatic.com/covers/d2/D29DZa.jpg"></div>
    <div class="video-title"><strong>SSIS-985</strong> 示例影片标题</div>
  </a>
</div>
"""
s_rows, s_err = javdb_crawler.parse_search_page(search_html, "https://javdb.com")
check("parse_search_page 提取 /v/D29DZa", not s_err and len(s_rows) == 1 and s_rows[0]["fanhao"] == "SSIS-985" and s_rows[0]["javdb_id"] == "D29DZa", (s_rows, s_err))

cf_block_html = "<html><title>Just a moment...</title><script src='/cdn-cgi/challenge-platform/scripts/jsd'></script></html>"
_, b_err = javdb_crawler.parse_search_page(cf_block_html)
check("识别 Cloudflare 质询页", "Cloudflare" in b_err, b_err)

# 正常 JavDB HTTP 200 页面底部注入被动 challenge-platform/scripts/jsd/main.js 不应误判
passive_jsd_search_html = (
    search_html
    + "<script>var u='/cdn-cgi/challenge-platform/scripts/jsd/main.js?ray=abc123';</script>"
)
p_rows, p_err = javdb_crawler.parse_search_page(passive_jsd_search_html, "https://javdb.com")
check("被动 CF jsd 脚本不误判正常列表页", not p_err and len(p_rows) == 1, (p_rows, p_err))

# 真实 JavDB 详情页：<strong>番號:</strong> &nbsp;<span class="value"><a ...>SSIS</a>-985</span>
real_code_html = """
<html><body>
  <div class="panel-block first-block">
    <strong>番號:</strong> &nbsp;<span class="value"><a href="/video_codes/SSIS">SSIS</a>-985</span>
  </div>
  <strong class="current-title">働く巨乳お姉さん</strong>
  <div id="magnets-content"></div>
</body></html>
"""
det_code, det_code_err = javdb_crawler.parse_detail_page(real_code_html, "https://javdb.com/v/D29DZa")
check("真实详情页 &nbsp; 与 <a> 拆分番号提取", not det_code_err and det_code["fanhao"] == "SSIS-985", (det_code, det_code_err))

# ED2K 登录锁状态识别，且 crawl_single_url 不写入 seen_javdb
locked_ed2k_html = """
<html><body>
  <div class="panel-block first-block">
    <strong>番號:</strong> &nbsp;<span class="value"><a href="/video_codes/SSIS">SSIS</a>-985</span>
  </div>
  <div id="magnets-content">
    <div class="item" data-type="ed2k">
      <a href="/login" data-auth-open="signin" data-auth-notice="ED2K 鏈接需登入後複製">
        <span class="name">avfan10.com@SSIS-985-U-LTX-4K.mp4</span>
      </a>
      <button class="button magnet-locked-button" data-auth-open="signin">登入</button>
    </div>
  </div>
</body></html>
"""


class _MockLockedSession:
    def get(self, url, timeout=25.0):
        class _Resp:
            status_code = 200
            text = locked_ed2k_html
        return _Resp()


ltx_submit_store.clear_state()
res_locked = javdb_crawler.crawl_single_url(
    {"JAVDB_BASE": "https://javdb.com"},
    "https://javdb.com/v/LOCKED1",
    session=_MockLockedSession(),
)
check(
    "ED2K 被登录锁时返回失败且不标记 seen_javdb",
    not res_locked.get("ok")
    and ("登录" in str(res_locked.get("error")) or "Cookie" in str(res_locked.get("error")))
    and not ltx_submit_store.is_javdb_seen("LOCKED1"),
    res_locked,
)

detail_html = f"""
<html>
<head><title>SSIS-985 示例标题 | JavDB</title></head>
<body>
  <strong class="current-title">SSIS-985 示例标题</strong>
  <div class="panel-block"><strong>番號:</strong><span class="value">SSIS-985</span></div>
  <img class="video-cover" src="https://c0.jdbstatic.com/covers/d2/D29DZa.jpg">
  <div id="magnets-content">
    <a data-clipboard-text="ed2k://|file|SSIS-985_NOPE.mp4|1234|11111111111111111111111111111111|/">copy</a>
    <a href="ed2k://|file|avfan10.com%40SSIS-985-U-LTX-4K.mp4|27590000000|22222222222222222222222222222222|/">dl</a>
    <a data-clipboard-text="ed2k://|file|avfan09.com@<span class=&quot;__cf_email__&quot; data-cfemail=&quot;{_encode_cf_email('SSIS-985-LTX.mp4', 0x22)}&quot;>[email protected]</span>|15570000000|33333333333333333333333333333333|/">dl2</a>
  </div>
  <div id="reviews">ed2k://|file|FAKE-REVIEW-LTX.mp4|999|44444444444444444444444444444444|/</div>
</body>
</html>
"""
det, d_err = javdb_crawler.parse_detail_page(detail_html, "https://javdb.com/v/D29DZa")
check("parse_detail_page 仅抓磁链区含 LTX 的 ED2K", not d_err and det["fanhao"] == "SSIS-985" and len(det["ed2k_items"]) == 1, (det, d_err))
check("parse_detail_page 排除短评区和无 LTX 链接", det["ed2k_items"][0]["filename"] == "avfan10.com@SSIS-985-U-LTX-4K.mp4", det["ed2k_items"])

# ===========================================================================
print("\n=== B. CD2 gRPC-Web 编解码与路径防穿越 ===")
sample_jwt_pb = cd2_client.pb_bool(1, True) + cd2_client.pb_str(3, "jwt-abc-123")
framed = cd2_client.grpc_web_encode(sample_jwt_pb) + b"\x80" + (14).to_bytes(4, "big") + b"grpc-status:0\n"
msg_out, trailers = cd2_client.grpc_web_decode(framed)
jwt_dec = cd2_client.decode_jwt_token(msg_out)
check("gRPC-Web 帧解包与 trailer 解析", trailers.get("grpc-status") == "0" and jwt_dec["success"] is True and jwt_dec["token"] == "jwt-abc-123", (jwt_dec, trailers))

of_item_pb = (
    cd2_client.pb_str(1, "MXGS-1435_LTX.mp4")
    + cd2_client.pb_uint64(2, 5924805960)
    + cd2_client.pb_uint64(4, cd2_client.OFFLINE_FINISHED)
    + cd2_client.pb_str(5, "HASH123")
)
list_pb = b"\x0a" + cd2_client._encode_varint(len(of_item_pb)) + of_item_pb
list_dec = cd2_client.decode_offline_file_list(list_pb)
check("OfflineFileListResult 解码", len(list_dec["offline_files"]) == 1 and list_dec["offline_files"][0]["status"] == 2 and list_dec["offline_files"][0]["size"] == 5924805960, list_dec)

safe_dir = cd2_client.resolve_mount_dir(MOUNT_DIR, "/115open/tmp")
check("resolve_mount_dir 正常拼接", safe_dir.endswith(os.path.join("115open", "tmp")), safe_dir)
check("resolve_mount_dir 拦截 .. 穿越", cd2_client.resolve_mount_dir(MOUNT_DIR, "/115open/../../etc") == "")

# MOUNT_BASE_PATH 尾部与 CD2_OFFLINE_DIR 头部重叠时自动去重
overlap_base = os.path.join(MOUNT_DIR, "115open")
dedup_single = cd2_client.resolve_mount_dir(overlap_base, "/115open/9KG/LTX投稿")
check(
    "resolve_mount_dir 单层重叠去重（不重复 115open）",
    os.path.normpath(dedup_single) == os.path.normpath(os.path.join(overlap_base, "9KG", "LTX投稿")),
    dedup_single,
)
multi_base = os.path.join(MOUNT_DIR, "115open", "9KG")
dedup_multi = cd2_client.resolve_mount_dir(multi_base, "/115open/9KG/LTX投稿")
check(
    "resolve_mount_dir 多层重叠去重",
    os.path.normpath(dedup_multi) == os.path.normpath(os.path.join(multi_base, "LTX投稿")),
    dedup_multi,
)


class _MockFailCD2:
    def get_system_info(self):
        return {"username": "tester"}

    def ensure_token(self):
        return "tok"

    def list_offline_files(self, path):
        raise RuntimeError('CD2 gRPC 错误 5: get_subfiles of "/9KG" error: not found "9KG" under "/"')


_orig_client_from_cfg = cd2_client.client_from_config
_orig_mount_base_fn = config.mount_base_path
try:
    cd2_client.client_from_config = lambda _cfg: _MockFailCD2()
    config.mount_base_path = lambda: overlap_base
    r_cd2_hint = cd2_client.test_cd2_and_mount({
        "CD2_BASE": "http://127.0.0.1:19798",
        "CD2_OFFLINE_DIR": "/9KG/LTX投稿",
        "CD2_TOKEN": "tok",
    })
    check(
        "test_cd2_and_mount 对 gRPC 5 给出完整路径提示",
        not r_cd2_hint["ok"] and "完整逻辑路径" in r_cd2_hint["error"],
        r_cd2_hint,
    )
finally:
    cd2_client.client_from_config = _orig_client_from_cfg
    config.mount_base_path = _orig_mount_base_fn

# ===========================================================================
print("\n=== C. ffprobe 探测解析与安全文件清理 ===")
p_4k60 = frame_probe.parse_ffprobe_json({
    "format": {"duration": "7200.5"},
    "streams": [{"codec_type": "video", "width": 3840, "height": 2160, "avg_frame_rate": "60000/1001", "codec_name": "hevc"}],
})
check("ffprobe 识别 4K 与 60帧", p_4k60["is_4k"] is True and p_4k60["is_60fps"] is True and p_4k60["duration"] == 7200.5, p_4k60)

p_1080 = frame_probe.parse_ffprobe_json({
    "format": {"duration": "3600"},
    "streams": [{"codec_type": "video", "width": 1920, "height": 1080, "avg_frame_rate": "30000/1001", "codec_name": "h264"}],
})
check("ffprobe 识别 1080p 30帧", p_1080["is_4k"] is False and p_1080["is_60fps"] is False and p_1080["has_cn_sub_stream"] is False, p_1080)

p_sub = frame_probe.parse_ffprobe_json({
    "format": {"duration": "3600"},
    "streams": [
        {"codec_type": "video", "width": 1920, "height": 1080, "avg_frame_rate": "30/1"},
        {"codec_type": "subtitle", "tags": {"language": "chi", "title": "简体中文"}},
    ],
})
check("ffprobe 识别软字幕中文流", p_sub["has_cn_sub_stream"] is True, p_sub)

# 双引擎识图单测
check("detect_98t_in_texts 命中 98Tang.com", frame_inspector.detect_98t_in_texts(["hello", "98Tang.com"])[0] is True)
check("detect_98t_in_texts 命中模糊 98 堂", frame_inspector.detect_98t_in_texts(["98 堂首发"])[0] is True)
check("detect_98t_in_texts 忽略普通文本", frame_inspector.detect_98t_in_texts(["SSIS-985", "4K"])[0] is False)
check("detect_cn_sub_in_texts 命中硬嵌中字", frame_inspector.detect_cn_sub_in_texts(["今天天气真不错"])[0] is True)
check("detect_cn_sub_in_texts 剔除 98堂水印不误判中字", frame_inspector.detect_cn_sub_in_texts(["98Tang.com", "色花堂"])[0] is False)
vlm_parsed = frame_inspector.parse_vlm_json_response('```json\n{"has_98t_watermark": false, "has_chinese_subtitle": true, "confidence": "high", "reason": "底部有对白字幕"}\n```')
check("parse_vlm_json_response 解析 fenced JSON", bool(vlm_parsed and not vlm_parsed["has_98t_watermark"] and vlm_parsed["has_chinese_subtitle"] and vlm_parsed["confidence"] == "high"), vlm_parsed)

# VLM 失败自动回退 OCR + 合并软字幕流
insp_fb = frame_inspector.inspect_item_frames(
    TMP,
    ["frame_1.jpg"],
    [],
    probe={"has_cn_sub_stream": True},
    cfg={"VLM_API_BASE": "http://127.0.0.1:9999/v1", "VLM_MODEL": "demo"},
    vlm_fn=lambda *a, **kw: {"ok": False, "error": "timeout"},
    ocr_fn=lambda *a, **kw: {
        "ok": True,
        "engine": "ocr",
        "has_98t_watermark": False,
        "watermark_text": "",
        "has_other_watermark": False,
        "has_chinese_subtitle": False,
        "confidence": "medium",
        "summary": "OCR: 四角未检出98T水印 · 未检出硬嵌中字",
    },
)
check(
    "VLM 失败回退 OCR 并合并软字幕流",
    insp_fb["ok"] and insp_fb["engine"] == "ocr" and insp_fb["has_chinese_subtitle"] is True and "fallback_from_vlm" in insp_fb,
    insp_fb,
)

# 双引擎都不可用时安全降级
insp_none = frame_inspector.inspect_item_frames(
    TMP,
    [],
    [],
    probe={},
    cfg={},
    ocr_fn=lambda *a, **kw: {"ok": False, "error": "no ocr"},
)
check("双引擎不可用时返回 ok=False 与 low 置信度", (not insp_none["ok"]) and insp_none["confidence"] == "low", insp_none)

outside_file = os.path.join(TMP, "outside.mp4")
with open(outside_file, "wb") as f:
    f.write(b"keep")
ok_out, err_out = frame_probe.cleanup_temp_file(outside_file, os.path.join(MOUNT_DIR, "115open", "tmp"))
check("cleanup_temp_file 拒绝越界删除", not ok_out and "越界" in err_out and os.path.exists(outside_file), err_out)

inside_dir = os.path.join(MOUNT_DIR, "115open", "tmp", "sub")
os.makedirs(inside_dir, exist_ok=True)
inside_file = os.path.join(inside_dir, "demo.mp4")
with open(inside_file, "wb") as f:
    f.write(b"temp")
ok_in, how_in = frame_probe.cleanup_temp_file(inside_file, os.path.join(MOUNT_DIR, "115open", "tmp"))
check("cleanup_temp_file 清理目录内文件与空子目录", ok_in and how_in == "local" and not os.path.exists(inside_file) and not os.path.exists(inside_dir))

# ===========================================================================
print("\n=== D. Telegram Bot 解析器与 Mock 状态机 ===")
fig1_text = (
    "🔍 ED2K 查重\n未在已收录资源或有效投稿中找到相同文件。\n\n"
    "📋 MXGS-1435 · 番号状态\n没查询到此稿\n"
    "收录状态：暂未收录\n进行中：暂无"
)
p_fig1 = tg_submitter.parse_check_reply(fig1_text, ["📮 进行投稿", "🏠 返回面板"], fanhao="MXGS-1435")
check("图1 查重通过可投稿", p_fig1["matched"] and p_fig1["can_submit"] and not p_fig1["risk"], p_fig1)

p_fig1_dup = tg_submitter.parse_check_reply(
    "🔍 ED2K 查重\n已在已收录资源中找到相同文件。\n进行中：暂无", ["🏠 返回面板"], fanhao="MXGS-1435"
)
check("查重已收录不可投", p_fig1_dup["matched"] and not p_fig1_dup["can_submit"], p_fig1_dup)

p_fig2_rule = (
    "📮 搬运投稿\n若被举报并经群主核实违规，将暂停 Bot 取链和资源查询 24 小时。\n"
    "请提交搬运资源对应的网站链接。"
)
check("图2 正常规则说明不误触发风控熔断", tg_submitter.detect_risk_or_ban(p_fig2_rule) == "")
check("真实封禁提示触发风控熔断", bool(tg_submitter.detect_risk_or_ban("您的账号因违规已被暂停 Bot 取链 24 小时。")))

class _MockTransport:
    def __init__(self, script):
        self.script = list(script)
        self.sent = []
        self.clicked = []

    def send_text(self, text):
        self.sent.append(text)

    def click_button(self, reply, btn_text):
        self.clicked.append(btn_text)

    def wait_for(self, predicate, timeout=25.0):
        while self.script:
            item = self.script.pop(0)
            if predicate(item["text"], item.get("buttons", [])):
                return item
        return None


mock_item = {
    "id": "906834516CC0285E25B018318BD93C9C",
    "ed2k": "ed2k://|file|MXGS-1435_LTX.mp4|5924805960|906834516CC0285E25B018318BD93C9C|/",
    "javdb_url": "https://javdb.com/v/3nN9vz",
    "fanhao": "MXGS-1435",
    "decision": {"watermark": "none", "is_4k": True, "is_60fps": False, "remark": ""},
}
live_cfg = {"DRY_RUN": False, "STEP_DELAY_MIN": 0.0, "STEP_DELAY_MAX": 0.0}

# 模拟图3穿插无关取链推送 MIAB-245
tr_ok = _MockTransport([
    {"text": "🎬 MIAB-245 #LTX #98T 本次扣除 1 剩余额度 57", "buttons": ["查看影片详情"]},
    {"text": fig1_text, "buttons": ["📮 进行投稿", "🏠 返回面板"]},
    {"text": "📮 投稿\n请选择资源来源。", "buttons": ["色花堂", "自制", "搬运"]},
    {"text": p_fig2_rule, "buttons": ["🏠 返回面板"]},
    {"text": "📋 核对投稿番号\n来源：搬运\n番号: MXGS-1435\n请选择水印情况。", "buttons": ["无水印", "98T 水印", "自定义水印", "确认", "4K", "60帧"]},
    {"text": "📋 核对投稿番号\n番号: MXGS-1435\n水印: 无水印", "buttons": ["✅ 无水印", "确认", "4K", "60帧"]},
    {"text": "📋 核对投稿番号\n番号: MXGS-1435\n水印: 无水印", "buttons": ["✅ 无水印", "确认", "✅ 4K", "60帧"]},
    {"text": "✅ 已确认番号: MXGS-1435\n请在 10 分钟内发送对应的完整 ED2K。", "buttons": ["修改水印"]},
    {"text": "✅ 投稿成功\n番号: MXGS-1435\nED2K 查重已通过，资源已进入发布队列。", "buttons": ["继续投稿"]},
])
res_sub = tg_submitter.submit_item_with_bot(mock_item, live_cfg, transport=tr_ok)
check("Mock Bot 完整 5 步投稿成功并忽略 MIAB-245 穿插", res_sub["ok"] and res_sub["status"] == "submitted", res_sub)
check("点击顺序正确（含 4K）", tr_ok.clicked == ["📮 进行投稿", "搬运", "无水印", "4K", "确认"], tr_ok.clicked)
check("发送消息顺序正确", tr_ok.sent == [mock_item["ed2k"], mock_item["javdb_url"], mock_item["ed2k"]], tr_ok.sent)

# 番号不匹配中止
tr_bad_fh = _MockTransport([
    {"text": fig1_text, "buttons": ["📮 进行投稿"]},
    {"text": "📮 投稿\n请选择资源来源。", "buttons": ["搬运"]},
    {"text": p_fig2_rule, "buttons": []},
    {"text": "📋 核对投稿番号\n番号: WRONG-999\n请选择水印情况。", "buttons": ["无水印", "确认"]},
])
res_bad = tg_submitter.submit_item_with_bot(mock_item, live_cfg, transport=tr_bad_fh)
check("番号不匹配安全中止不发最终 ED2K", not res_bad["ok"] and "番号不匹配" in res_bad["reason"] and len(tr_bad_fh.sent) == 2, res_bad)

# Dry Run
res_dry = tg_submitter.submit_item_with_bot(mock_item, {"DRY_RUN": True})
check("Dry Run 模拟投稿不调用 Transport", res_dry["ok"] and res_dry["dry_run"] is True, res_dry)

# 图一 -> 自动补发番号 -> 图二（含查重与正式投稿）
fig1_ask_fh = (
    "🔍 ED2K 查重\n未在已收录资源或有效投稿中找到相同文件。\n"
    "按文件大小和哈希比对，文件名不同也能识别相同文件。\n\n"
    "未能确定唯一番号，请直接发送番号查看影片状态。"
)
fig2_state = (
    "📋 SAP-014 · 番号状态\n没查询到此稿\n\n"
    "收录状态：暂未收录\n进行中：暂无"
)
sap_item = {
    "id": "7B86D3C7214A6EFFBA53B2DC62B185A9",
    "ed2k": "ed2k://|file|SAP-014.mp4 LTX|4364605755|7B86D3C7214A6EFFBA53B2DC62B185A9|/",
    "javdb_url": "https://javdb.com/v/Sap014",
    "fanhao": "SAP-014",
    "decision": {"watermark": "none", "is_4k": False, "is_60fps": False, "is_cn_sub": True, "remark": ""},
}
tr_chk_2step = _MockTransport([
    {"text": fig1_ask_fh, "buttons": ["🏠 返回面板"]},
    {"text": fig2_state, "buttons": ["📮 进行投稿", "🏠 返回面板"]},
])
res_chk_2 = tg_submitter.check_item_with_bot(sap_item, live_cfg, transport=tr_chk_2step)
check(
    "查重图一自动补发番号查图二通过",
    res_chk_2["ok"] and res_chk_2["can_submit"]
    and tr_chk_2step.sent == [
        "ed2k://|file|SAP-014.mp4|4364605755|7B86D3C7214A6EFFBA53B2DC62B185A9|/",
        "SAP-014",
    ],
    (res_chk_2, tr_chk_2step.sent),
)

# 报错快返（如 ❌ 资源文件缺少可识别的扩展名）
tr_fatal = _MockTransport([
    {"text": "❌ 资源文件缺少可识别的扩展名", "buttons": []},
])
res_fatal = tg_submitter.check_item_with_bot(sap_item, live_cfg, transport=tr_fatal)
check("Bot 返回 ❌ 扩展名错误时快返失败", (not res_fatal["ok"]) and "扩展名" in res_fatal["reason"], res_fatal)

# 正式投稿：图一->补发番号->图二->点击进行投稿 + 中文字幕按钮勾选
tr_sub_cn_btn = _MockTransport([
    {"text": fig1_ask_fh, "buttons": ["🏠 返回面板"]},
    {"text": fig2_state, "buttons": ["📮 进行投稿", "🏠 返回面板"]},
    {"text": "📮 投稿\n请选择资源来源。", "buttons": ["色花堂", "搬运"]},
    {"text": p_fig2_rule, "buttons": ["🏠 返回面板"]},
    {"text": "📋 核对投稿番号\n来源：搬运\n番号: SAP-014\n请选择水印情况。", "buttons": ["无水印", "中文字幕", "确认"]},
    {"text": "📋 核对投稿番号\n番号: SAP-014\n水印: 无水印", "buttons": ["✅ 无水印", "中文字幕", "确认"]},
    {"text": "📋 核对投稿番号\n番号: SAP-014\n水印: 无水印\n字幕: 中文字幕", "buttons": ["✅ 无水印", "✅ 中文字幕", "确认"]},
    {"text": "✅ 已确认番号: SAP-014\n请在 10 分钟内发送对应的完整 ED2K。", "buttons": []},
    {"text": "✅ 投稿成功\n番号: SAP-014", "buttons": []},
])
res_sub_cn = tg_submitter.submit_item_with_bot(sap_item, live_cfg, transport=tr_sub_cn_btn)
check(
    "投稿二段查重并自动勾选「中文字幕」按钮",
    res_sub_cn["ok"] and tr_sub_cn_btn.clicked == ["📮 进行投稿", "搬运", "无水印", "中文字幕", "确认"],
    (res_sub_cn, tr_sub_cn_btn.clicked),
)

# 正式投稿：面板无中文字幕按钮时自动写入备注
tr_sub_cn_rm = _MockTransport([
    {"text": fig2_state, "buttons": ["📮 进行投稿"]},
    {"text": "📮 投稿\n请选择资源来源。", "buttons": ["搬运"]},
    {"text": p_fig2_rule, "buttons": []},
    {"text": "📋 核对投稿番号\n番号: SAP-014\n请选择水印情况。", "buttons": ["无水印", "备注", "确认"]},
    {"text": "📋 核对投稿番号\n番号: SAP-014\n水印: 无水印", "buttons": ["✅ 无水印", "备注", "确认"]},
    {"text": "请输入备注信息", "buttons": []},
    {"text": "📋 核对投稿番号\n番号: SAP-014\n备注: 中文字幕", "buttons": ["✅ 无水印", "备注", "确认"]},
    {"text": "✅ 已确认番号: SAP-014\n请在 10 分钟内发送完整 ED2K。", "buttons": []},
    {"text": "✅ 投稿成功\n番号: SAP-014", "buttons": []},
])
res_sub_rm = tg_submitter.submit_item_with_bot(sap_item, live_cfg, transport=tr_sub_cn_rm)
check(
    "无中文字幕按钮时自动回退填写「中文字幕」备注",
    res_sub_rm["ok"] and "中文字幕" in tr_sub_cn_rm.sent,
    (res_sub_rm, tr_sub_cn_rm.sent),
)

# 回归：额度不足提示不误触发熔断 + expect_fanhao_status + _TelethonTransport 游标与原地编辑
quota_msg = "⚠️ 额度不足，本次需 1，剩余额度 0。成功投稿可获得额度。\n未扣额度。"
check("取链「额度不足」提示不误触发风控熔断", tg_submitter.detect_risk_or_ban(quota_msg) == "")
check(
    "Jasna 新格式「剩余 N 点」回执不误触发风控熔断",
    tg_submitter.detect_risk_or_ban("⚠️ 额度不足，本次需 1 点，剩余 0 点。") == ""
    and tg_submitter.detect_risk_or_ban("额度不足，需 2 点，剩余 1 点") == "",
)
check(
    "无余额上下文的纯「额度不足」仍正常触发风控检测",
    tg_submitter.detect_risk_or_ban("账号额度不足，请联系管理员") != "",
)
check(
    "expect_fanhao_status=True 拒绝纯 ED2K 查重消息",
    tg_submitter.parse_check_reply(fig1_ask_fh, ["🏠 返回面板"], fanhao="STARS-480", expect_fanhao_status=True)["matched"] is False,
)
stars_state_text = (
    "📋 STARS-480 · 番号状态\n没查询到此稿\n\n"
    "收录状态：暂未收录\n进行中：暂无"
)
p_stars_ok = tg_submitter.parse_check_reply(
    stars_state_text, ["📮 进行投稿", "🏠 返回面板"], fanhao="STARS-480", expect_fanhao_status=True
)
check(
    "expect_fanhao_status=True 正确匹配目标番号状态面板",
    p_stars_ok["matched"] and p_stars_ok["can_submit"],
    p_stars_ok,
)
p_stars_mismatch = tg_submitter.parse_check_reply(
    "📋 300MIUM-999 · 番号状态\n没查询到此稿\n收录状态：暂未收录\n进行中：暂无",
    ["📮 进行投稿"],
    fanhao="STARS-480",
    expect_fanhao_status=True,
)
check("番号状态正则兼容数字前缀并防串台", p_stars_mismatch["matched"] is False, p_stars_mismatch)
check(
    "_resolve_item_fanhao 可从仅含 ed2k 的条目提取番号",
    tg_submitter._resolve_item_fanhao({  # noqa: SLF001
        "ed2k": "ed2k://|file|avfan10.com@STARS-480_restored.mp4|7415651599|A95068EAB38030B9A28C9B37731DC4E2|/",
    }) == "STARS-480",
)

stars_item = {
    "id": "A95068EAB38030B9A28C9B37731DC4E2",
    "ed2k": "ed2k://|file|avfan10.com@STARS-480_restored.mp4|7415651599|A95068EAB38030B9A28C9B37731DC4E2|/",
    "javdb_url": "https://javdb.com/v/Stars480",
    "fanhao": "STARS-480",
    "decision": {"watermark": "none", "is_4k": False, "is_60fps": False, "is_cn_sub": False, "remark": ""},
}
tr_still_need_fh = _MockTransport([
    {"text": fig1_ask_fh, "buttons": ["🏠 返回面板"]},
    {"text": "📋 STARS-480 · 番号状态\n未能确定唯一番号，请直接发送番号查看影片状态。", "buttons": ["🏠 返回面板"]},
])
res_still_need = tg_submitter.check_item_with_bot(stars_item, live_cfg, transport=tr_still_need_fh)
check(
    "补发番号后仍返回 need_fanhao 时返回失败而非跳过",
    (not res_still_need["ok"]) and ("未能确定唯一番号" in res_still_need["reason"]),
    res_still_need,
)


class _FakeBtn:
    def __init__(self, text):
        self.text = text


class _FakeMsg:
    def __init__(self, client, msg_id, text, buttons=None, out=False):
        self._client = client
        self.id = msg_id
        self.raw_text = text
        self.text = text
        self.buttons = [[_FakeBtn(b) for b in (buttons or [])]] if buttons else None
        self.out = out

    async def click(self, text=None):
        await self._client._on_click(self, text)  # noqa: SLF001


class _FakeTelethonClient:
    def __init__(self, scenario):
        self._scenario = scenario
        self._next_id = 100
        self.messages: list[_FakeMsg] = []
        self.sent: list[str] = []
        self.clicked: list[str] = []
        self._pending_edits: list[tuple[int, int, str, list[str]]] = []
        self._pending_replies: list[tuple[int, str, list[str]]] = []

    def push_bot(self, text, buttons=None):
        self._next_id += 1
        m = _FakeMsg(self, self._next_id, text, buttons=buttons, out=False)
        self.messages.append(m)
        return m

    async def is_user_authorized(self):
        return True

    async def get_entity(self, username):
        return username

    async def send_message(self, entity, text):
        self.sent.append(text)
        self._next_id += 1
        m = _FakeMsg(self, self._next_id, text, out=True)
        self.messages.append(m)
        self._scenario["on_send"](self, text)
        return m

    async def get_messages(self, entity, limit=8, ids=None):
        if ids is not None:
            for m in self.messages:
                if m.id == ids:
                    return m
            return None
        # 每次轮询推进延迟到达的新消息与原地编辑（模拟 Bot 异步响应）
        rem_edits = []
        for ticks, mid, new_text, new_btns in self._pending_edits:
            if ticks <= 0:
                for m in self.messages:
                    if m.id == mid:
                        m.raw_text = new_text
                        m.text = new_text
                        m.buttons = [[_FakeBtn(b) for b in new_btns]] if new_btns else None
                        break
            else:
                rem_edits.append((ticks - 1, mid, new_text, new_btns))
        self._pending_edits = rem_edits

        rem_replies = []
        for ticks, r_text, r_btns in self._pending_replies:
            if ticks <= 0:
                self.push_bot(r_text, r_btns)
            else:
                rem_replies.append((ticks - 1, r_text, r_btns))
        self._pending_replies = rem_replies

        return list(reversed(self.messages[-limit:]))

    async def _on_click(self, msg, btn_text):
        self.clicked.append(btn_text)
        self._scenario["on_click"](self, msg, btn_text)


class _FakeTGMgr:
    def __init__(self, fake_client):
        self._fake_client = fake_client

    async def _get_or_create_client(self, cfg):
        return self._fake_client

    def _run_coro(self, coro, timeout=60.0):
        import asyncio
        return asyncio.run(coro)


def _make_stars_scenario():
    def _on_send(cli: _FakeTelethonClient, text: str):
        if text.startswith("ed2k://") and len(cli.sent) == 1:
            cli.push_bot(fig1_ask_fh, ["🏠 返回面板"])
        elif text == "STARS-480":
            # 先穿插一条额度不足，再延迟 1 次轮询返回真正的番号状态面板
            cli.push_bot(quota_msg, [])
            cli._pending_replies.append((1, stars_state_text, ["📮 进行投稿", "🏠 返回面板"]))  # noqa: SLF001
        elif text.startswith("https://javdb.com/"):
            cli.push_bot(
                "📋 核对投稿番号\n来源：搬运\n番号: STARS-480\n请选择水印情况。",
                ["无水印", "98T 水印", "确认"],
            )
        elif text.startswith("ed2k://"):
            cli.push_bot("✅ 投稿成功\n番号: STARS-480\nED2K 查重已通过。", ["继续投稿"])

    def _on_click(cli: _FakeTelethonClient, msg: _FakeMsg, btn_text: str):
        if "进行投稿" in btn_text:
            cli.push_bot("📮 投稿\n请选择资源来源。", ["色花堂", "搬运"])
        elif btn_text == "搬运":
            cli.push_bot(p_fig2_rule, ["🏠 返回面板"])
        elif btn_text == "无水印":
            # 模拟点击后延迟 1 次轮询才原地编辑出 ✅ 无水印
            cli._pending_edits.append((  # noqa: SLF001
                1,
                msg.id,
                "📋 核对投稿番号\n来源：搬运\n番号: STARS-480\n水印: 无水印",
                ["✅ 无水印", "98T 水印", "确认"],
            ))
        elif btn_text == "确认":
            cli.push_bot("✅ 已确认番号: STARS-480\n请在 10 分钟内发送对应的完整 ED2K。", [])

    return {"on_send": _on_send, "on_click": _on_click}


ltx_submit_store.set_paused(False, "")
_fc_chk = _FakeTelethonClient(_make_stars_scenario())
_tr_chk_real = tg_submitter._TelethonTransport(_FakeTGMgr(_fc_chk), live_cfg, "bot", poll_interval=0.01)  # noqa: SLF001
_res_fc_chk = tg_submitter.check_item_with_bot(stars_item, live_cfg, transport=_tr_chk_real, timeout=2.0)
_paused_fc_chk, _ = ltx_submit_store.is_paused()
check(
    "_TelethonTransport 查重二段补发 STARS-480 不重读旧 ED2K 查重且忽略额度不足",
    _res_fc_chk["ok"]
    and _res_fc_chk["can_submit"]
    and not _paused_fc_chk
    and _fc_chk.sent == [
        "ed2k://|file|avfan10.com@STARS-480_restored.mp4|7415651599|A95068EAB38030B9A28C9B37731DC4E2|/",
        "STARS-480",
    ]
    and "STARS-480 · 番号状态" in _res_fc_chk["bot_reply"],
    (_res_fc_chk, _fc_chk.sent, _paused_fc_chk),
)

_fc_sub = _FakeTelethonClient(_make_stars_scenario())
_tr_sub_real = tg_submitter._TelethonTransport(_FakeTGMgr(_fc_sub), live_cfg, "bot", poll_interval=0.01)  # noqa: SLF001
_res_fc_sub = tg_submitter.submit_item_with_bot(stars_item, live_cfg, transport=_tr_sub_real, timeout=2.0)
_paused_fc_sub, _ = ltx_submit_store.is_paused()
check(
    "_TelethonTransport 完整投稿（含补发番号/额度不足忽略/原地编辑等待）成功",
    _res_fc_sub["ok"]
    and _res_fc_sub["status"] == "submitted"
    and not _paused_fc_sub
    and _fc_sub.sent == [
        "ed2k://|file|avfan10.com@STARS-480_restored.mp4|7415651599|A95068EAB38030B9A28C9B37731DC4E2|/",
        "STARS-480",
        "https://javdb.com/v/Stars480",
        "ed2k://|file|avfan10.com@STARS-480_restored.mp4|7415651599|A95068EAB38030B9A28C9B37731DC4E2|/",
    ]
    and _fc_sub.clicked == ["📮 进行投稿", "搬运", "无水印", "确认"],
    (_res_fc_sub, _fc_sub.sent, _fc_sub.clicked, _paused_fc_sub),
)

# 回归：默认 Bot 回复超时 90s、BOT_REPLY_TIMEOUT 覆盖与 clamp、延迟回复与超时错误文案
check("DEFAULT_BOT_REPLY_TIMEOUT 默认为 90.0s", tg_submitter.DEFAULT_BOT_REPLY_TIMEOUT == 90.0, tg_submitter.DEFAULT_BOT_REPLY_TIMEOUT)
check("_resolve_bot_timeout 默认值与显式传参优先", tg_submitter._resolve_bot_timeout({}) == 90.0 and tg_submitter._resolve_bot_timeout({"BOT_REPLY_TIMEOUT": 120}, timeout=2.0) == 2.0)  # noqa: SLF001
check(
    "_resolve_bot_timeout 读取 BOT_REPLY_TIMEOUT 并 clamp 到 [10, 600]",
    tg_submitter._resolve_bot_timeout({"BOT_REPLY_TIMEOUT": 45}) == 45.0  # noqa: SLF001
    and tg_submitter._resolve_bot_timeout({"BOT_REPLY_TIMEOUT": 3}) == 10.0  # noqa: SLF001
    and tg_submitter._resolve_bot_timeout({"BOT_REPLY_TIMEOUT": 999}) == 600.0  # noqa: SLF001
    and tg_submitter._resolve_bot_timeout({"BOT_REPLY_TIMEOUT": "bad"}) == 90.0,  # noqa: SLF001
)

cmc_item = {
    "id": "7C64B3D77D73A4EA63149EEDC44DB169",
    "ed2k": "ed2k://|file|CMC-236_restored.mp4|3883254294|7C64B3D77D73A4EA63149EEDC44DB169|/",
    "javdb_url": "https://javdb.com/v/Cmc236",
    "fanhao": "CMC-236",
    "decision": {"watermark": "none", "is_4k": False, "is_60fps": False, "is_cn_sub": False, "remark": ""},
}
cmc_check_text = (
    "🔍 ED2K 查重\n未在已收录资源或有效投稿中找到相同文件。\n\n"
    "📋 CMC-236 · 番号状态\n没查询到此稿\n\n"
    "收录状态：暂未收录\n进行中：暂无"
)


def _make_delayed_check_scenario():
    def _on_send(cli: _FakeTelethonClient, text: str):
        if text.startswith("ed2k://"):
            cli.push_bot(quota_msg, [])
            # 模拟额度不足后延迟 4 次轮询才返回真正的查重结果
            cli._pending_replies.append((4, cmc_check_text, ["📮 进行投稿", "🏠 返回面板"]))  # noqa: SLF001

    return {"on_send": _on_send, "on_click": lambda *a: None}


_fc_delay = _FakeTelethonClient(_make_delayed_check_scenario())
_tr_delay = tg_submitter._TelethonTransport(_FakeTGMgr(_fc_delay), live_cfg, "bot", poll_interval=0.01)  # noqa: SLF001
_res_delay = tg_submitter.check_item_with_bot(cmc_item, live_cfg, transport=_tr_delay, timeout=2.0)
check(
    "_TelethonTransport 忽略额度不足并持续等待延迟查重结果",
    _res_delay["ok"] and _res_delay["can_submit"] and "CMC-236 · 番号状态" in _res_delay["bot_reply"],
    _res_delay,
)

_fc_timeout = _FakeTelethonClient({"on_send": lambda *a: None, "on_click": lambda *a: None})
_tr_timeout = tg_submitter._TelethonTransport(_FakeTGMgr(_fc_timeout), live_cfg, "bot", poll_interval=0.01)  # noqa: SLF001
_res_timeout = tg_submitter.check_item_with_bot(cmc_item, live_cfg, transport=_tr_timeout, timeout=0.15)
check(
    "查重超时错误原因包含已等待秒数提示",
    (not _res_timeout["ok"])
    and ("等待 Bot 查重回复超时" in _res_timeout["reason"])
    and ("已等待" in _res_timeout["reason"]),
    _res_timeout,
)

# 严格单条闭环调度 & 全自动模式 3 分支
ltx_submit_store.clear_state()
ltx_submit_store.save_submit_config({
    "SUBMIT_MODE": "auto",
    "DRY_RUN": True,
    "TG_API_ID": "123",
    "TG_API_HASH": "hash",
    "TG_BOT_USERNAME": "bot",
    "CD2_BASE": "http://127.0.0.1:19798",
    "CD2_OFFLINE_DIR": "/115open/tmp",
    "CD2_TOKEN": "tok",
    "SUBMIT_GAP_SEC": 0,
})
config.mount_base_path = lambda: MOUNT_DIR
called_order = []
_orig_sub_fn = tg_submitter.submit_item_with_bot
_orig_chk_fn = tg_submitter.check_item_with_bot
_orig_tg_ready = ltx_submit_pipeline._tg_ready
_orig_cd2_ready = ltx_submit_pipeline._cd2_ready
_orig_cd2_cli = cd2_client.client_from_config
_orig_find = frame_probe.find_offline_file
_orig_probe = frame_probe.probe_video
_orig_extract = frame_probe.extract_frames
_orig_cleanup = frame_probe.cleanup_temp_file
_orig_inspect = frame_inspector.inspect_item_frames
try:
    ltx_submit_pipeline._tg_ready = lambda _cfg: True
    ltx_submit_pipeline._cd2_ready = lambda _cfg: True
    tg_submitter.submit_item_with_bot = lambda it, _cfg: (called_order.append(("submit", it["fanhao"])), {"ok": True, "status": "submitted", "dry_run": True})[1]
    tg_submitter.check_item_with_bot = lambda it, _cfg: (called_order.append(("check", it["fanhao"])), {"ok": True, "can_submit": True, "bot_reply": "ok"})[1]

    class _DummyCD2:
        def add_offline_files(self, *a, **kw):
            return {"success": True}

    cd2_client.client_from_config = lambda _cfg: _DummyCD2()
    frame_probe.find_offline_file = lambda **kw: (os.path.join(MOUNT_DIR, "115open", "tmp", "v.mp4"), "")
    frame_probe.probe_video = lambda _p: ({"width": 3840, "height": 2160, "fps": 60.0, "duration": 100.0, "is_4k": True, "is_60fps": True, "has_cn_sub_stream": False}, "")
    frame_probe.extract_frames = lambda _p, _d, duration=0.0: (["frame_1.jpg"], ["corner_tl.jpg"], "")
    frame_probe.cleanup_temp_file = lambda *a, **kw: (True, "local")

    # 1) 验证 queued_submit / need_preview / collected 并存时严格下游优先
    ltx_submit_store.upsert_item("1" * 32, fanhao="C-1", status="collected")
    ltx_submit_store.upsert_item("2" * 32, fanhao="P-1", status="need_preview", ed2k="ed2k://|file|P-1.mp4 LTX|1000|" + "2" * 32 + "|/")
    ltx_submit_store.upsert_item("3" * 32, fanhao="S-1", status="queued_submit")

    frame_inspector.inspect_item_frames = lambda *a, **kw: {"ok": True, "engine": "ocr", "has_98t_watermark": True, "has_other_watermark": False, "has_chinese_subtitle": False, "confidence": "high", "summary": "含98T"}
    _orig_sht_find = sehuatang_client.find_matching_thread
    _sht_mock_mode = ["matched"]

    def _mock_sht_find(fh, sz, cfg, **kw):
        if _sht_mock_mode[0] == "matched":
            return {
                "ok": True,
                "matched": True,
                "url": "https://www.sehuatang.net/forum.php?mod=viewthread&tid=4006863",
                "title": f"{fh} 【1V/5.97G/119分/1K】",
                "tid": 4006863,
                "post_time": "2026-12-28 10:00",
                "matched_size": "5.97G",
                "candidates": [],
                "error": "",
            }
        return {
            "ok": True,
            "matched": False,
            "url": "",
            "title": "",
            "tid": 0,
            "post_time": "",
            "matched_size": "",
            "candidates": [],
            "error": "未匹配到同文件大小帖子",
        }

    sehuatang_client.find_matching_thread = _mock_sht_find
    try:
        ltx_submit_pipeline._worker_tick()
        check("严格串行 tick1 优先消化 queued_submit", called_order == [("submit", "S-1")], called_order)

        ltx_submit_pipeline._worker_tick()
        p1_item = ltx_submit_store.get_item("2" * 32)
        check(
            "严格串行 tick2 检出 98T 且匹配色花堂后自动入队 queued_submit",
            p1_item["status"] == "queued_submit"
            and p1_item["decision"]["source"] == "sehuatang"
            and p1_item["sehuatang_url"].endswith("tid=4006863")
            and len(called_order) == 1,
            (called_order, p1_item),
        )
        # 消化 P-1 的投稿，再验证 tick3 查重 C-1
        ltx_submit_pipeline._worker_tick()
        ltx_submit_pipeline._worker_tick()
        check(
            "严格串行 tick3 消化色花堂投稿后查重 collected",
            called_order == [("submit", "S-1"), ("submit", "P-1"), ("check", "C-1")],
            called_order,
        )

        # 未匹配到色花堂帖子时降级为 ready_review 并保留 fanhao/ed2k/size
        _sht_mock_mode[0] = "miss"
        ltx_submit_store.upsert_item(
            "9" * 32,
            fanhao="P-MISS",
            size=6413744448,
            status="need_preview",
            ed2k="ed2k://|file|P-MISS.mp4|6413744448|" + "9" * 32 + "|/",
        )
        # C-1 刚查重完也进入 need_preview 且 created_at 更早，直接定向验证 P-MISS 降级行为
        ltx_submit_pipeline._process_preview(ltx_submit_store.get_item("9" * 32), ltx_submit_store.current_submit_config())
        pm_item = ltx_submit_store.get_item("9" * 32)
        check(
            "全自动 98T 未匹配到色花堂帖子时降级 ready_review 并保留番号/ed2k/大小",
            pm_item["status"] == "ready_review"
            and pm_item["fanhao"] == "P-MISS"
            and pm_item["size"] == 6413744448
            and pm_item["ed2k"].startswith("ed2k://|file|P-MISS.mp4|6413744448|")
            and "未匹配到同文件大小" in pm_item.get("error", ""),
            pm_item,
        )
        ltx_submit_store.delete_item("9" * 32, clear_fanhao=True)
    finally:
        sehuatang_client.find_matching_thread = _orig_sht_find

    # 2) 全自动无 98T 自动入队 queued_submit + 识图不确定降级 ready_review
    frame_inspector.inspect_item_frames = lambda *a, **kw: {"ok": True, "engine": "vlm", "has_98t_watermark": False, "has_other_watermark": False, "has_chinese_subtitle": True, "confidence": "high", "summary": "无水印有中字"}
    ltx_submit_pipeline._worker_tick()
    c1 = ltx_submit_store.get_item("1" * 32)
    check("全自动无 98T 自动入队 queued_submit 并带中字标记", c1["status"] == "queued_submit" and c1["decision"]["is_cn_sub"] is True and c1["decision"]["is_4k"] is True, c1)

    ltx_submit_store.upsert_item("4" * 32, fanhao="U-1", status="need_preview", ed2k="ed2k://|file|U-1.mp4|1000|" + "4" * 32 + "|/")
    # 先把 C-1 标记结束避免 tick 被 queued_submit 占住
    ltx_submit_store.update_item("1" * 32, status="submitted")
    frame_inspector.inspect_item_frames = lambda *a, **kw: {"ok": False, "engine": "none", "confidence": "low", "reason": "离线无模型", "summary": "不可用"}
    ltx_submit_pipeline._worker_tick()
    u1 = ltx_submit_store.get_item("4" * 32)
    check("全自动识图不确定安全降级为 ready_review", u1["status"] == "ready_review", u1)

    # 3) 验证全自动模式下非 ready_review 不保留抽帧（frames/corners 为空）
    c1_after = ltx_submit_store.get_item("1" * 32)
    p1_after = ltx_submit_store.get_item("2" * 32)
    check(
        "全自动 98T 跳过与入队均不保留 frames/corners",
        not p1_after.get("frames") and not p1_after.get("corners"),
        (p1_after, c1_after),
    )

    # 4) 验证全自动达到每日上限后自动停止全部阶段（含 queued_submit / need_preview / collected）
    ltx_submit_store.clear_state()
    ltx_submit_store.save_submit_config({
        "ENABLED": True,
        "JAVDB_CRON": "* * * * *",
        "SUBMIT_MODE": "auto",
        "DRY_RUN": True,
        "TG_API_ID": "123",
        "TG_API_HASH": "hash",
        "TG_BOT_USERNAME": "bot",
        "CD2_BASE": "http://127.0.0.1:19798",
        "CD2_OFFLINE_DIR": "/115open/tmp",
        "CD2_TOKEN": "tok",
        "DAILY_LIMIT": 1,
    })
    ltx_submit_store.inc_daily_submitted()
    ltx_submit_store.upsert_item("5" * 32, fanhao="LIM-1", status="queued_submit")
    ltx_submit_store.upsert_item("6" * 32, fanhao="LIM-2", status="need_preview", ed2k="ed2k://|file|LIM-2.mp4|1000|" + "6" * 32 + "|/")
    ltx_submit_store.upsert_item("7" * 32, fanhao="LIM-3", status="collected")
    called_order.clear()
    tick_res = ltx_submit_pipeline._worker_tick()
    wk_lim = ltx_submit_pipeline.worker_status()
    check(
        "全自动达每日上限后阻断全部阶段并标记 auto_stopped_by_limit",
        (tick_res is False)
        and called_order == []
        and wk_lim.get("auto_stopped_by_limit") is True
        and wk_lim.get("daily_limit_reached") is True,
        (tick_res, called_order, wk_lim),
    )
    # 定时巡检防刷屏测试：未命中 cron 不打日志；命中 cron 同分钟多次 tick 仅打印 1 次跳过日志
    import logging as _logging
    import time as _time_lim

    class _CapHandler(_logging.Handler):
        def __init__(self):
            super().__init__()
            self.messages = []

        def emit(self, record):
            self.messages.append(record.getMessage())

    _orig_trig = ltx_submit_pipeline.trigger_crawl_async
    sched_triggered = []
    _cap = _CapHandler()
    _sub_logger = _logging.getLogger(ltx_submit_store.logger._logger.name)
    _orig_sub_lvl = _sub_logger.level
    _sub_logger.setLevel(_logging.INFO)
    _sub_logger.addHandler(_cap)
    _now_tm = _time_lim.localtime()
    _miss_cron = f"{(_now_tm.tm_min + 30) % 60} {(_now_tm.tm_hour + 12) % 24} * * *"
    try:
        ltx_submit_pipeline.trigger_crawl_async = lambda **kw: (sched_triggered.append(kw), (True, ""))[1]
        # 未命中 cron 时达投稿上限连续 tick 2 次不打日志、不触发巡检
        ltx_submit_store.save_submit_config({
            **ltx_submit_store.current_submit_config(),
            "JAVDB_CRON": _miss_cron,
        })
        ltx_submit_store._sched_tick()
        ltx_submit_store._sched_tick()
        _miss_logs = [m for m in _cap.messages if "跳过本轮定时巡检" in m]
        check("未命中 cron 时达投稿上限不打跳过日志且不触发", len(_miss_logs) == 0 and len(sched_triggered) == 0, (_miss_logs, sched_triggered))

        # 命中 cron 时达投稿上限连续 tick 3 次仅打印 1 次跳过日志、不触发巡检
        _cap.messages.clear()
        ltx_submit_store.save_submit_config({
            **ltx_submit_store.current_submit_config(),
            "JAVDB_CRON": "* * * * *",
        })
        ltx_submit_store._sched_tick()
        ltx_submit_store._sched_tick()
        ltx_submit_store._sched_tick()
        _hit_logs = [m for m in _cap.messages if "已达今日投稿上限" in m and "跳过本轮定时巡检" in m]
        check("全自动达上限时定时巡检自动跳过且同分钟仅打 1 次日志", len(_hit_logs) == 1 and len(sched_triggered) == 0, (_hit_logs, sched_triggered))
    finally:
        _sub_logger.removeHandler(_cap)
        _sub_logger.setLevel(_orig_sub_lvl)
        ltx_submit_pipeline.trigger_crawl_async = _orig_trig
    # 调高上限后自动恢复推进
    ltx_submit_store.save_submit_config({
        **ltx_submit_store.current_submit_config(),
        "DAILY_LIMIT": 5,
        "SUBMIT_GAP_SEC": 0,
    })
    tick_after_raise = ltx_submit_pipeline._worker_tick()
    wk_after_raise = ltx_submit_pipeline.worker_status()
    check(
        "调高每日上限后全自动流水线自动恢复",
        tick_after_raise is True
        and ("submit", "LIM-1") in called_order
        and wk_after_raise.get("auto_stopped_by_limit") is False,
        (tick_after_raise, called_order, wk_after_raise),
    )
finally:
    tg_submitter.submit_item_with_bot = _orig_sub_fn
    tg_submitter.check_item_with_bot = _orig_chk_fn
    ltx_submit_pipeline._tg_ready = _orig_tg_ready
    ltx_submit_pipeline._cd2_ready = _orig_cd2_ready
    cd2_client.client_from_config = _orig_cd2_cli
    frame_probe.find_offline_file = _orig_find
    frame_probe.probe_video = _orig_probe
    frame_probe.extract_frames = _orig_extract
    frame_probe.cleanup_temp_file = _orig_cleanup
    frame_inspector.inspect_item_frames = _orig_inspect

# ---------------------------------------------------------------------------
# 单步游标 JavDBCrawlSession 与严格「抓 1 条 → 闭环处理完 → 再抓下 1 条」回归测试
# ---------------------------------------------------------------------------
print("\n=== D2. 单步巡检游标与严格单条闭环调度 ===")
_s_list_3 = """
<div class="grid-item column"><a href="/v/SerialM1" class="box"><div class="video-title"><strong>SER-001</strong> 第一部</div></a></div>
<div class="grid-item column"><a href="/v/SerialM2" class="box"><div class="video-title"><strong>SER-002</strong> 第二部</div></a></div>
<div class="grid-item column"><a href="/v/SerialM3" class="box"><div class="video-title"><strong>SER-003</strong> 第三部</div></a></div>
"""
_s_details = {
    "SerialM1": (
        '<html><body><div class="panel-block"><strong>番號:</strong><span class="value">SER-001</span></div>'
        '<div id="magnets-content">'
        f'<a data-clipboard-text="ed2k://|file|SER-001-LTX.mp4|1000|{"A" * 31}1|/">dl1</a>'
        '</div></body></html>'
    ),
    "SerialM2": (
        '<html><body><div class="panel-block"><strong>番號:</strong><span class="value">SER-002</span></div>'
        '<div id="magnets-content">'
        f'<a data-clipboard-text="ed2k://|file|SER-002-LTX.mp4|1000|{"A" * 31}2|/">dl2</a>'
        '</div></body></html>'
    ),
    "SerialM3": (
        '<html><body><div class="panel-block"><strong>番號:</strong><span class="value">SER-003</span></div>'
        '<div id="magnets-content">'
        f'<a data-clipboard-text="ed2k://|file|SER-003-LTX.mp4|1000|{"A" * 31}3|/">dl3</a>'
        '</div></body></html>'
    ),
}


class _MockSerialSess:
    def __init__(self, details_map, list_html):
        self.visited = []
        self.details_map = details_map
        self.list_html = list_html

    def get(self, url, timeout=25.0):
        self.visited.append(url)
        body = self.list_html
        for jid, html_d in self.details_map.items():
            if f"/v/{jid}" in url:
                body = html_d
                break

        class _R:
            status_code = 200
            text = body

        return _R()


# 1) JavDBCrawlSession.fetch_one() 每次仅抓 1 条，绝不提前请求下一部详情页
ltx_submit_store.clear_state()
_cur_sess = _MockSerialSess(_s_details, _s_list_3)
_cursor = javdb_crawler.JavDBCrawlSession(
    {"JAVDB_BASE": "https://javdb.com", "JAVDB_ENTRY_URLS": ["https://javdb.com/search?q=LTX"], "JAVDB_MAX_LINKS": 20},
    session=_cur_sess,
)
_r1 = _cursor.fetch_one()
check(
    "JavDBCrawlSession 第 1 次 fetch_one 只获取 SER-001 且未请求 M2/M3",
    _r1.get("step_added") == 1
    and _r1.get("fanhao") == "SER-001"
    and any("/v/SerialM1" in u for u in _cur_sess.visited)
    and not any("/v/SerialM2" in u or "/v/SerialM3" in u for u in _cur_sess.visited)
    and not _cursor.done,
    (_r1, _cur_sess.visited),
)
_r2 = _cursor.fetch_one()
check(
    "JavDBCrawlSession 第 2 次 fetch_one 只获取 SER-002 且未请求 M3",
    _r2.get("step_added") == 1
    and _r2.get("fanhao") == "SER-002"
    and any("/v/SerialM2" in u for u in _cur_sess.visited)
    and not any("/v/SerialM3" in u for u in _cur_sess.visited),
    (_r2, _cur_sess.visited),
)

# 2) 单详情页含 2 条 LTX ED2K：skipped_dup 跳过第 2 条；submitted 继续获取第 2 条
ltx_submit_store.clear_state()
_multi_list = '<div class="grid-item column"><a href="/v/MultiEd1" class="box"><div class="video-title"><strong>MUL-001</strong> 多链1</div></a></div>'
_h_m1a = "B" * 31 + "1"
_h_m1b = "B" * 31 + "2"
_multi_detail = {
    "MultiEd1": (
        '<html><body><div class="panel-block"><strong>番號:</strong><span class="value">MUL-001</span></div>'
        '<div id="magnets-content">'
        f'<a data-clipboard-text="ed2k://|file|MUL-001-LTX-A.mp4|1000|{_h_m1a}|/">a</a>'
        f'<a data-clipboard-text="ed2k://|file|MUL-001-LTX-B.mp4|2000|{_h_m1b}|/">b</a>'
        '</div></body></html>'
    ),
}
_ms_dup = _MockSerialSess(_multi_detail, _multi_list)
_mc_dup = javdb_crawler.JavDBCrawlSession(
    {"JAVDB_BASE": "https://javdb.com", "JAVDB_ENTRY_URLS": ["https://javdb.com/search?q=LTX"], "JAVDB_MAX_LINKS": 20},
    session=_ms_dup,
)
_mr1 = _mc_dup.fetch_one()
check(
    "同详情页多 ED2K 先仅入队第 1 条",
    _mr1.get("step_added") == 1 and _mr1.get("item_id") == _h_m1a and ltx_submit_store.get_item(_h_m1b) is None,
    _mr1,
)
ltx_submit_store.update_item(_h_m1a, status="skipped_dup")
_mr2 = _mc_dup.fetch_one()
check(
    "同详情页第 1 条 skipped_dup（已收录）后直接跳过第 2 条并标记 seen",
    _mr2.get("step_added") == 0 and _mr2.get("done") is True and ltx_submit_store.get_item(_h_m1b) is None and ltx_submit_store.is_javdb_seen("MultiEd1"),
    _mr2,
)

ltx_submit_store.clear_state()
_ms_sub_cont = _MockSerialSess(_multi_detail, _multi_list)
_mc_sub_cont = javdb_crawler.JavDBCrawlSession(
    {"JAVDB_BASE": "https://javdb.com", "JAVDB_ENTRY_URLS": ["https://javdb.com/search?q=LTX"], "JAVDB_MAX_LINKS": 20},
    session=_ms_sub_cont,
)
_mc_sub_cont.fetch_one()
ltx_submit_store.update_item(_h_m1a, status="submitted")
_detail_visits_before = sum(1 for u in _ms_sub_cont.visited if "/v/MultiEd1" in u)
_mr_sub2 = _mc_sub_cont.fetch_one()
_detail_visits_after = sum(1 for u in _ms_sub_cont.visited if "/v/MultiEd1" in u)
check(
    "同详情页第 1 条 submitted 后仍继续吐出第 2 条 LTX 链接",
    _mr_sub2.get("step_added") == 1
    and _mr_sub2.get("item_id") == _h_m1b
    and _detail_visits_before == 1
    and _detail_visits_after == 1,
    (_mr_sub2, _detail_visits_before, _detail_visits_after),
)

# 同影片手动补录多条待查重链接：首条 skipped_dup 时联动跳过同 javdb_id 其余 collected
ltx_submit_store.clear_state()
ltx_submit_store.upsert_item("E" * 31 + "1", fanhao="SIB-001", javdb_id="SibJ1", status="collected")
ltx_submit_store.upsert_item("E" * 31 + "2", fanhao="SIB-001", javdb_id="SibJ1", status="collected")
_sib_cnt = ltx_submit_store.skip_sibling_collected_by_javdb("SibJ1", exclude_id="E" * 31 + "1")
check(
    "skip_sibling_collected_by_javdb 联动跳过同影片其余待查重链接",
    _sib_cnt == 1 and ltx_submit_store.get_item("E" * 31 + "2")["status"] == "skipped_dup",
    (_sib_cnt, ltx_submit_store.get_item("E" * 31 + "2")),
)

# 3) 全自动模式严格闭环 + 识图不确定降级 ready_review 不阻塞继续抓取下一条
ltx_submit_store.clear_state()
ltx_submit_pipeline.stop_crawl("测试清理")
ltx_submit_store.save_submit_config({
    "SUBMIT_MODE": "auto",
    "DRY_RUN": True,
    "TG_API_ID": "123",
    "TG_API_HASH": "hash",
    "TG_BOT_USERNAME": "bot",
    "CD2_BASE": "http://127.0.0.1:19798",
    "CD2_OFFLINE_DIR": "/115open/tmp",
    "CD2_TOKEN": "tok",
    "JAVDB_BASE": "https://javdb.com",
    "JAVDB_ENTRY_URLS": ["https://javdb.com/search?q=LTX"],
    "JAVDB_MAX_LINKS": 20,
    "SUBMIT_GAP_SEC": 0,
    "DAILY_LIMIT": 10,
})
_auto_events = []
_orig_sub_fn2 = tg_submitter.submit_item_with_bot
_orig_chk_fn2 = tg_submitter.check_item_with_bot
_orig_tg_ready2 = ltx_submit_pipeline._tg_ready
_orig_cd2_ready2 = ltx_submit_pipeline._cd2_ready
_orig_cd2_cli2 = cd2_client.client_from_config
_orig_find2 = frame_probe.find_offline_file
_orig_probe2 = frame_probe.probe_video
_orig_extract2 = frame_probe.extract_frames
_orig_cleanup2 = frame_probe.cleanup_temp_file
_orig_inspect2 = frame_inspector.inspect_item_frames
try:
    ltx_submit_pipeline._tg_ready = lambda _cfg: True
    ltx_submit_pipeline._cd2_ready = lambda _cfg: True
    tg_submitter.check_item_with_bot = lambda it, _cfg: (_auto_events.append(("check", it["fanhao"])), {"ok": True, "can_submit": True, "bot_reply": "ok"})[1]
    tg_submitter.submit_item_with_bot = lambda it, _cfg: (_auto_events.append(("submit", it["fanhao"])), {"ok": True, "status": "submitted", "dry_run": True})[1]

    class _DummyCD2b:
        def add_offline_files(self, *a, **kw):
            return {"success": True}

    cd2_client.client_from_config = lambda _cfg: _DummyCD2b()
    frame_probe.find_offline_file = lambda **kw: (os.path.join(MOUNT_DIR, "115open", "tmp", "v.mp4"), "")
    frame_probe.probe_video = lambda _p: ({"width": 1920, "height": 1080, "fps": 30.0, "duration": 60.0, "is_4k": False, "is_60fps": False, "has_cn_sub_stream": False}, "")
    frame_probe.extract_frames = lambda _p, _d, duration=0.0: (["frame_1.jpg"], ["corner_tl.jpg"], "")
    frame_probe.cleanup_temp_file = lambda *a, **kw: (True, "local")
    frame_inspector.inspect_item_frames = lambda *a, **kw: {"ok": True, "engine": "vlm", "has_98t_watermark": False, "has_other_watermark": False, "has_chinese_subtitle": False, "confidence": "high", "summary": "无水印"}

    _pipe_sess = _MockSerialSess(_s_details, _s_list_3)
    ok_trig, err_trig = ltx_submit_pipeline.trigger_crawl_async(session=_pipe_sess)
    check("trigger_crawl_async 挂起单步巡检游标成功", ok_trig and ltx_submit_pipeline.worker_status().get("crawl_active") is True, err_trig)

    # tick1: 抓 M1；tick2: 查重 M1；tick3: 抽帧入队 M1；tick4: 投稿 M1（期间未碰 M2）
    t1 = ltx_submit_pipeline._worker_tick()
    check("闭环 tick1 抓 SER-001", t1 is True and ltx_submit_store.get_item("A" * 31 + "1") is not None and not any("/v/SerialM2" in u for u in _pipe_sess.visited), _pipe_sess.visited)
    ltx_submit_pipeline._worker_tick()
    ltx_submit_pipeline._worker_tick()
    ltx_submit_pipeline._worker_tick()
    check(
        "闭环 tick2~4 完整处理完 SER-001 前未请求 M2",
        _auto_events == [("check", "SER-001"), ("submit", "SER-001")]
        and not any("/v/SerialM2" in u for u in _pipe_sess.visited),
        (_auto_events, _pipe_sess.visited),
    )

    # tick5: 抓 M2；M2 识图不确定降级为 ready_review；全自动模式不阻塞，tick9 直接抓 M3
    frame_inspector.inspect_item_frames = lambda *a, **kw: {"ok": False, "engine": "none", "confidence": "low", "reason": "不确定", "summary": "待审"}
    ltx_submit_pipeline._worker_tick()
    ltx_submit_pipeline._worker_tick()
    ltx_submit_pipeline._worker_tick()
    m2 = ltx_submit_store.get_item("A" * 31 + "2")
    check("全自动 SER-002 识图不确定降级为 ready_review", bool(m2 and m2["status"] == "ready_review"), m2)
    t_next = ltx_submit_pipeline._worker_tick()
    check(
        "全自动 ready_review 不阻塞并继续抓取 SER-003",
        t_next is True and ltx_submit_store.get_item("A" * 31 + "3") is not None,
        (_pipe_sess.visited, ltx_submit_store.get_item("A" * 31 + "3")),
    )
    ltx_submit_pipeline.stop_crawl("测试结束")

    # 4) 手动模式 ready_review 阻塞下一条，人工 skip_98t 后立刻恢复抓下一条
    ltx_submit_store.clear_state()
    ltx_submit_store.save_submit_config({
        **ltx_submit_store.current_submit_config(),
        "SUBMIT_MODE": "manual",
    })
    _man_sess = _MockSerialSess(_s_details, _s_list_3)
    ltx_submit_pipeline.trigger_crawl_async(session=_man_sess)
    ltx_submit_pipeline._worker_tick()  # fetch M1
    ltx_submit_pipeline._worker_tick()  # check M1
    ltx_submit_pipeline._worker_tick()  # preview M1 -> ready_review
    m1_man = ltx_submit_store.get_item("A" * 31 + "1")
    t_blocked = ltx_submit_pipeline._worker_tick()
    wk_man = ltx_submit_pipeline.worker_status()
    check(
        "手动模式 ready_review 暂停抓取下一条",
        bool(m1_man and m1_man["status"] == "ready_review")
        and t_blocked is False
        and not any("/v/SerialM2" in u for u in _man_sess.visited)
        and "等待人工审核" in str(wk_man.get("action") or ""),
        (m1_man, t_blocked, _man_sess.visited, wk_man),
    )
    ltx_submit_store.update_item("A" * 31 + "1", status="skipped_98t")
    t_resumed = ltx_submit_pipeline._worker_tick()
    check(
        "手动模式处理完 ready_review 后下一 tick 立刻抓 SER-002",
        t_resumed is True and ltx_submit_store.get_item("A" * 31 + "2") is not None,
        _man_sess.visited,
    )
    ltx_submit_pipeline.stop_crawl("测试结束")

    # 5) 达到每日上限后自动停止巡检游标不再抓取下一条
    ltx_submit_store.clear_state()
    ltx_submit_store.save_submit_config({
        **ltx_submit_store.current_submit_config(),
        "SUBMIT_MODE": "auto",
        "DAILY_LIMIT": 1,
    })
    ltx_submit_store.inc_daily_submitted()
    _lim_sess = _MockSerialSess(_s_details, _s_list_3)
    ltx_submit_pipeline.trigger_crawl_async(session=_lim_sess)
    t_lim = ltx_submit_pipeline._worker_tick()
    check(
        "全自动达每日上限后自动停止巡检游标且不请求详情页",
        t_lim is False and ltx_submit_pipeline.worker_status().get("crawl_active") is False and not any("/v/" in u for u in _lim_sess.visited),
        (t_lim, ltx_submit_pipeline.worker_status(), _lim_sess.visited),
    )
finally:
    ltx_submit_pipeline.stop_crawl("finally 清理")
    tg_submitter.submit_item_with_bot = _orig_sub_fn2
    tg_submitter.check_item_with_bot = _orig_chk_fn2
    ltx_submit_pipeline._tg_ready = _orig_tg_ready2
    ltx_submit_pipeline._cd2_ready = _orig_cd2_ready2
    cd2_client.client_from_config = _orig_cd2_cli2
    frame_probe.find_offline_file = _orig_find2
    frame_probe.probe_video = _orig_probe2
    frame_probe.extract_frames = _orig_extract2
    frame_probe.cleanup_temp_file = _orig_cleanup2
    frame_inspector.inspect_item_frames = _orig_inspect2

# 风控熔断
ltx_submit_store.clear_state()
tr_ban = _MockTransport([{"text": "账号违规，暂停使用 24 小时。", "buttons": []}])
res_ban = tg_submitter.check_item_with_bot(mock_item, live_cfg, transport=tr_ban)
paused_after, reason_after = ltx_submit_store.is_paused()
check("风控文案自动触发熔断暂停", not res_ban["ok"] and paused_after and "风控" in reason_after, (res_ban, paused_after, reason_after))
ltx_submit_store.set_paused(False, "")

# ===========================================================================
print("\n=== E. 配置存储与中断态恢复 ===")
ltx_submit_store.clear_state()
ok_s, saved = ltx_submit_store.save_submit_config({
    "TG_API_ID": "123456",
    "TG_API_HASH": "supersecrethash9999",
    "CD2_PASS": "cd2pass8888",
    "JAVDB_CRON": "0 */4 * * *",
    "DRY_RUN": True,
})
check("保存合法投稿配置成功", ok_s and saved["TG_API_ID"] == "123456")
masked = ltx_submit_store.masked_config()
check("敏感字段脱敏回显", masked["TG_API_HASH"].endswith("9999") and masked["TG_API_HASH"].startswith("****") and masked["CD2_PASS"].startswith("****"), masked)
ok_bad_cron, err_cron = ltx_submit_store.save_submit_config({"JAVDB_CRON": "99 99 * * *"})
check("非法 cron 保存被拒绝", not ok_bad_cron and "Cron" in str(err_cron), err_cron)

# 写入 submitting 中间态并重加载验证恢复为 failed，同时验证历史遗留非待审帧清理与番号回填
ltx_submit_store.upsert_item(
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
    fanhao="TEST-001",
    status="submitting",
    frames=["frame_0.jpg"],
    corners=["corner_tl.jpg"],
)
legacy_fdir = os.path.join(ltx_submit_store.SUBMIT_FRAMES_DIR, "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
os.makedirs(legacy_fdir, exist_ok=True)
with open(os.path.join(legacy_fdir, "frame_0.jpg"), "wb") as f:
    f.write(b"\xff\xd8\xff\xe0OLD")
orphan_fdir = os.path.join(ltx_submit_store.SUBMIT_FRAMES_DIR, "CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC")
os.makedirs(orphan_fdir, exist_ok=True)
with open(os.path.join(orphan_fdir, "frame_0.jpg"), "wb") as f:
    f.write(b"\xff\xd8\xff\xe0ORPHAN")
# 人工构造无 fanhao_records 的旧状态文件，验证启动回填（仅 submitted/skipped_dup）并清理非法脏记录
import json as _json
with open(ltx_submit_store.SUBMIT_STATE_FILE, "r", encoding="utf-8") as f:
    _raw_st = _json.load(f)
_raw_st["fanhao_records"] = {
    "DIRTY-001": {"fanhao": "DIRTY-001", "status": "failed", "has_resource": True},
}
_raw_st["items"]["E1" * 16] = {
    "id": "E1" * 16,
    "fanhao": "OK-001",
    "status": "submitted",
    "updated_at": 1700000001.0,
}
_raw_st["items"]["E2" * 16] = {
    "id": "E2" * 16,
    "fanhao": "DUP-001",
    "status": "skipped_dup",
    "error": "查重命中：已收录",
    "updated_at": 1700000002.0,
}
with open(ltx_submit_store.SUBMIT_STATE_FILE, "w", encoding="utf-8") as f:
    _json.dump(_raw_st, f, ensure_ascii=False)
ltx_submit_store.reset_store()
rec_item = ltx_submit_store.get_item("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
check("进程重启将 submitting 恢复为 failed 防盲投", rec_item is not None and rec_item["status"] == "failed", rec_item)
check(
    "重启自动清理非待审条目抽帧与孤儿帧目录",
    not rec_item.get("frames") and not os.path.exists(legacy_fdir) and not os.path.exists(orphan_fdir),
    (rec_item.get("frames"), os.path.exists(legacy_fdir), os.path.exists(orphan_fdir)),
)
check(
    "重启自动回填 submitted/skipped_dup 并清理 failed 脏记录",
    ltx_submit_store.is_fanhao_acquired("OK-001")
    and ltx_submit_store.is_fanhao_acquired("DUP-001")
    and not ltx_submit_store.is_fanhao_acquired("TEST-001")
    and not ltx_submit_store.is_fanhao_acquired("DIRTY-001"),
    ltx_submit_store.fanhao_stats(),
)
ltx_submit_store.delete_item("E1" * 16, clear_fanhao=True)
ltx_submit_store.delete_item("E2" * 16, clear_fanhao=True)

# ===========================================================================
print("\n=== F. Flask API 全量闭环与帧安全访问 ===")
config.mount_base_path = lambda: MOUNT_DIR
app = create_app()
client = app.test_client()

r_cfg = client.get("/api/ltx/submit/config")
check("GET /api/ltx/submit/config 200", r_cfg.status_code == 200 and (r_cfg.get_json() or {}).get("ok") is True)

# 提交打码凭据不得覆盖原值
r_post = client.post("/api/ltx/submit/config", json={
    "TG_API_HASH": "****9999",
    "CD2_OFFLINE_DIR": "/115open/tmp",
    "DRY_RUN": True,
})
check("POST /api/ltx/submit/config 保留打码凭据", r_post.status_code == 200 and ltx_submit_store.current_submit_config()["TG_API_HASH"] == "supersecrethash9999")

# 存在 session 但缺少 API ID / Hash 时，refresh_status 明确暴露 error 状态
sess_path = ltx_submit_store.TG_SESSION_BASE + ".session"
with open(sess_path, "wb") as f:
    f.write(b"fake-session")
try:
    st_missing_creds = tg_submitter.get_auth_status({"TG_API_ID": "", "TG_API_HASH": ""})
    check(
        "有 session 但缺 API 凭据时暴露 error 提示",
        st_missing_creds.get("login_state") == "error"
        and not st_missing_creds.get("authorized")
        and st_missing_creds.get("session_exists") is True
        and "API ID" in (st_missing_creds.get("error") or ""),
        st_missing_creds,
    )
finally:
    if os.path.exists(sess_path):
        os.remove(sess_path)
    tg_submitter._manager._set_auth(login_state="idle", authorized=False, user=None, error="")

# POST /api/ltx/submit/tg/qr 自动持久化非空 TG 凭据
_orig_start_qr = tg_submitter.start_qr_login
try:
    tg_submitter.start_qr_login = lambda _cfg: (True, {"login_state": "qr_pending", "authorized": False})
    r_qr = client.post("/api/ltx/submit/tg/qr", json={
        "TG_API_ID": "888888",
        "TG_API_HASH": "autosavedhash1234",
        "TG_BOT_USERNAME": "@demo_submit_bot",
        "PROXY_URL": "socks5://127.0.0.1:7890",
    })
    cur_after_qr = ltx_submit_store.current_submit_config()
    check(
        "POST /api/ltx/submit/tg/qr 自动持久化 TG 凭据",
        r_qr.status_code == 200
        and cur_after_qr["TG_API_ID"] == "888888"
        and cur_after_qr["TG_API_HASH"] == "autosavedhash1234"
        and cur_after_qr["TG_BOT_USERNAME"] == "demo_submit_bot"
        and cur_after_qr["PROXY_URL"] == "socks5://127.0.0.1:7890",
        cur_after_qr,
    )
finally:
    tg_submitter.start_qr_login = _orig_start_qr

# 准备带帧图片的待审条目
iid = "BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"
ltx_submit_store.upsert_item(
    iid,
    ed2k=f"ed2k://|file|DEMO-001_LTX.mp4|1000|{iid}|/",
    filename="DEMO-001_LTX.mp4",
    size=1000,
    fanhao="DEMO-001",
    javdb_url="https://javdb.com/v/Demo1",
    status="ready_review",
    frames=["frame_0.jpg"],
    corners=["corner_tl.jpg"],
)
fdir = os.path.join(ltx_submit_store.SUBMIT_FRAMES_DIR, iid)
os.makedirs(fdir, exist_ok=True)
with open(os.path.join(fdir, "frame_0.jpg"), "wb") as f:
    f.write(b"\xff\xd8\xff\xe0TESTJPG")

r_frame = client.get(f"/api/ltx/submit/frame/{iid}/frame_0.jpg")
check("GET frame 返回 200 image/jpeg 且带缓存头", r_frame.status_code == 200 and r_frame.mimetype == "image/jpeg" and "max-age=3600" in r_frame.headers.get("Cache-Control", ""))
r_bad_frame = client.get(f"/api/ltx/submit/frame/{iid}/../../etc/passwd")
check("帧路由拒绝路径穿越", r_bad_frame.status_code in (400, 404), r_bad_frame.status_code)

r_dec = client.post(f"/api/ltx/submit/items/{iid}/decide", json={"action": "submit_none", "is_4k": True})
dec_item = (r_dec.get_json() or {})["item"]
check(
    "POST decide submit_none 入队成功并清理抽帧",
    r_dec.status_code == 200
    and dec_item["status"] == "queued_submit"
    and not dec_item.get("frames")
    and not os.path.exists(fdir),
    (dec_item, os.path.exists(fdir)),
)

# 失败重试：已审图清空帧的条目 retry 仍直接回到 queued_submit
ltx_submit_store.update_item(iid, status="failed", error="模拟网络错误")
r_retry = client.post(f"/api/ltx/submit/items/{iid}/retry", json={})
check(
    "已审图失败条目 retry 仍直接回到 queued_submit",
    r_retry.status_code == 200 and (r_retry.get_json() or {})["item"]["status"] == "queued_submit",
    r_retry.get_json(),
)

r_items = client.get("/api/ltx/submit/items?status=queued")
check("GET /api/ltx/submit/items 按排队筛选", r_items.status_code == 200 and (r_items.get_json() or {})["total"] == 1)

# 验证 status 接口暴露 fanhao_stats（仅 submitted/exists/manual 三类，当前只有 failed 与 queued_submit 故 total==0）
r_st = client.get("/api/ltx/submit/status")
st_json = r_st.get_json() or {}
_fs_chk = st_json.get("fanhao_stats") or {}
check(
    "GET /api/ltx/submit/status 包含 fanhao_stats",
    r_st.status_code == 200
    and set(("total", "submitted", "exists", "manual")).issubset(_fs_chk.keys())
    and _fs_chk.get("total") == 0,
    st_json,
)

# 验证清空接口：clear_fanhao=False 保留番号记录，JavDB 仍跳过
ltx_submit_store.upsert_item(
    "DDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDD",
    ed2k="ed2k://|file|SKIP-888_LTX.mp4|1000|DDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDD|/",
    filename="SKIP-888_LTX.mp4",
    size=1000,
    fanhao="SKIP-888",
    javdb_id="Skip888",
    javdb_url="https://javdb.com/v/Skip888",
    status="submitted",
)
r_clr_keep = client.post("/api/ltx/submit/items/clear", json={"status": "submitted", "q": "", "clear_fanhao": False})
clr_keep_j = r_clr_keep.get_json() or {}
check(
    "清空已投稿记录（保留番号记录）后 is_fanhao_acquired 仍为 True",
    r_clr_keep.status_code == 200
    and clr_keep_j.get("deleted") == 1
    and clr_keep_j.get("cleared_fanhao") == 0
    and ltx_submit_store.is_fanhao_acquired("SKIP-888"),
    clr_keep_j,
)

# 巡检列表页命中已记录番号时跳过，不再请求详情页
_list_html_skip = """
<div class="grid-item column">
  <a href="/v/Skip888New" class="box">
    <div class="video-title"><strong>SKIP-888</strong> 同番号新条目</div>
  </a>
</div>
"""
_detail_html_skip = """
<html><body>
  <div class="panel-block"><strong>番號:</strong><span class="value">SKIP-888</span></div>
  <div id="magnets-content">
    <a data-clipboard-text="ed2k://|file|SKIP-888-LTX.mp4|2000|EEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEE|/">dl</a>
  </div>
</body></html>
"""
class _MockSkipSess:
    def __init__(self):
        self.visited = []
    def get(self, url, timeout=25.0):
        self.visited.append(url)
        class _R:
            status_code = 200
            text = _detail_html_skip if "/v/" in url else _list_html_skip
        return _R()

_skip_sess = _MockSkipSess()
_cr_res = javdb_crawler.crawl_entries({"JAVDB_BASE": "https://javdb.com", "JAVDB_ENTRY_URLS": ["https://javdb.com/search?q=LTX"], "JAVDB_MAX_LINKS": 20}, session=_skip_sess)
check(
    "JavDB 巡检列表页按已获取番号直接跳过且不访问详情页",
    _cr_res.get("skipped_fanhao") == 1
    and _cr_res.get("visited_details") == 0
    and _cr_res.get("added") == 0
    and not any("/v/" in u for u in _skip_sess.visited),
    (_cr_res, _skip_sess.visited),
)

# 详情页兜底按番号跳过（列表页无番号时）
_list_html_nofh = """
<div class="grid-item column">
  <a href="/v/Skip888Alt" class="box">
    <div class="video-title">无番号标题</div>
  </a>
</div>
"""
class _MockSkipDetailSess:
    def get(self, url, timeout=25.0):
        class _R:
            status_code = 200
            text = _detail_html_skip if "/v/" in url else _list_html_nofh
        return _R()

_cr_det = javdb_crawler.crawl_entries({"JAVDB_BASE": "https://javdb.com", "JAVDB_ENTRY_URLS": ["https://javdb.com/search?q=LTX"], "JAVDB_MAX_LINKS": 20}, session=_MockSkipDetailSess())
check(
    "JavDB 详情页兜底按番号跳过且不重复入队",
    _cr_det.get("skipped_fanhao") == 1 and _cr_det.get("added") == 0,
    _cr_det,
)

# 第 1 页全部已看时应继续翻到第 2 页采集未看条目，遇到空页停止
ltx_submit_store.mark_javdb_seen("Page1SeenA")
ltx_submit_store.mark_javdb_seen("Page1SeenB")
_page2_hash = "F" * 32
_list_p1 = """
<div class="grid-item column"><a href="/v/Page1SeenA" class="box"><div class="video-title"><strong>SEEN-001</strong> 已看A</div></a></div>
<div class="grid-item column"><a href="/v/Page1SeenB" class="box"><div class="video-title"><strong>SEEN-002</strong> 已看B</div></a></div>
"""
_list_p2 = """
<div class="grid-item column"><a href="/v/Page2NewC" class="box"><div class="video-title"><strong>NEW-202</strong> 新片C</div></a></div>
"""
_detail_p2 = f"""
<html><body>
  <div class="panel-block"><strong>番號:</strong><span class="value">NEW-202</span></div>
  <div id="magnets-content">
    <a data-clipboard-text="ed2k://|file|NEW-202-LTX.mp4|3000|{_page2_hash}|/">dl</a>
  </div>
</body></html>
"""


class _MockPageWalkSess:
    def __init__(self):
        self.visited = []

    def get(self, url, timeout=25.0):
        self.visited.append(url)

        class _R:
            status_code = 200
            if "/v/" in url:
                text = _detail_p2
            elif "page=2" in url:
                text = _list_p2
            elif "page=3" in url:
                text = "<html><body><div class='empty-message'>no more</div></body></html>"
            else:
                text = _list_p1

        return _R()


_walk_sess = _MockPageWalkSess()
_cr_walk = javdb_crawler.crawl_entries(
    {"JAVDB_BASE": "https://javdb.com", "JAVDB_ENTRY_URLS": ["https://javdb.com/search?q=LTX"], "JAVDB_MAX_LINKS": 1},
    session=_walk_sess,
)
check(
    "第 1 页全部已看时继续翻页并新增第 2 页条目",
    _cr_walk.get("scanned_pages") == 2
    and _cr_walk.get("skipped_seen") == 2
    and _cr_walk.get("visited_details") == 1
    and _cr_walk.get("added") == 1,
    (_cr_walk, _walk_sess.visited),
)
# 清理新增测试条目及 seen 记录，避免干扰后续断言
ltx_submit_store.delete_item(_page2_hash, clear_fanhao=True)
with ltx_submit_store._lock:  # noqa: SLF001
    _st_clean = ltx_submit_store._ensure_state_loaded_locked()  # noqa: SLF001
    for _k_seen in ("Page1SeenA", "Page1SeenB", "Page2NewC"):
        (_st_clean.get("seen_javdb") or {}).pop(_k_seen, None)
    ltx_submit_store._save_state_locked()  # noqa: SLF001

# 重复页保护：各页返回相同 javdb_id 列表时，第 2 页检测重复即停
class _MockDupPageSess:
    def __init__(self):
        self.visited = []

    def get(self, url, timeout=25.0):
        self.visited.append(url)

        class _R:
            status_code = 200
            text = _list_p1

        return _R()


ltx_submit_store.mark_javdb_seen("Page1SeenA")
ltx_submit_store.mark_javdb_seen("Page1SeenB")
_dup_sess = _MockDupPageSess()
_cr_dup = javdb_crawler.crawl_entries(
    {"JAVDB_BASE": "https://javdb.com", "JAVDB_ENTRY_URLS": ["https://javdb.com/search?q=LTX"], "JAVDB_MAX_LINKS": 20},
    session=_dup_sess,
)
check(
    "重复页保护在连续两页相同时停止翻页",
    _cr_dup.get("scanned_pages") == 1 and len(_dup_sess.visited) == 2,
    (_cr_dup, _dup_sess.visited),
)

# 入口链接带 page=5 时也强制从第 1 页开始巡检
class _MockStartPageSess:
    def __init__(self):
        self.visited = []

    def get(self, url, timeout=25.0):
        self.visited.append(url)

        class _R:
            status_code = 200
            text = _list_p2 if "page=2" in url else ("<html><body><div class='empty-message'>end</div></body></html>" if "page=3" in url else _list_p1)

        return _R()


ltx_submit_store.mark_javdb_seen("Page2NewC")
_start_sess = _MockStartPageSess()
_cr_start = javdb_crawler.crawl_entries(
    {"JAVDB_BASE": "https://javdb.com", "JAVDB_ENTRY_URLS": ["https://javdb.com/search?q=LTX&page=5"], "JAVDB_MAX_LINKS": 5},
    session=_start_sess,
)
check(
    "入口链接带 page=5 时仍强制从第 1 页开始巡检",
    len(_start_sess.visited) >= 2
    and "page=" not in _start_sess.visited[0]
    and "page=2" in _start_sess.visited[1],
    (_cr_start, _start_sess.visited),
)

# restart=True 取消旧游标并从第 1 页重新开始
_r_old_sess = _MockSerialSess(_s_details, _s_list_3)
ltx_submit_pipeline.trigger_crawl_async(session=_r_old_sess)
_r_new_sess = _MockSerialSess(_s_details, _s_list_3)
ok_restart, err_restart = ltx_submit_pipeline.trigger_crawl_async(restart=True, session=_r_new_sess)
check("trigger_crawl_async(restart=True) 可重置未完成旧游标", ok_restart is True, err_restart)
ltx_submit_pipeline.stop_crawl("测试清理")
with ltx_submit_store._lock:  # noqa: SLF001
    _st_clean = ltx_submit_store._ensure_state_loaded_locked()  # noqa: SLF001
    for _k_seen in ("Page1SeenA", "Page1SeenB", "Page2NewC"):
        (_st_clean.get("seen_javdb") or {}).pop(_k_seen, None)
    ltx_submit_store._save_state_locked()  # noqa: SLF001

# 清空接口携带 clear_fanhao=True 后可释放已记录番号并允许重新抓取
r_clr_fh = client.post("/api/ltx/submit/items/clear", json={"status": "submitted", "q": "SKIP-888", "clear_fanhao": True})
clr_fh_j = r_clr_fh.get_json() or {}
check(
    "清空勾选 clear_fanhao 后同步清除番号记录",
    r_clr_fh.status_code == 200
    and clr_fh_j.get("cleared_fanhao") == 1
    and not ltx_submit_store.is_fanhao_acquired("SKIP-888"),
    clr_fh_j,
)

r_pause = client.post("/api/ltx/submit/pause", json={"reason": "测试暂停"})
r_resume = client.post("/api/ltx/submit/resume")
check("pause / resume 接口已移除", r_pause.status_code in (404, 405) and r_resume.status_code in (404, 405), (r_pause.status_code, r_resume.status_code))

# 熔断状态下点击「立即巡检」自动解除熔断并启动巡检；触发熔断时联动停止活跃巡检
ltx_submit_pipeline.stop_crawl("前置清理")
ltx_submit_store.set_paused(True, "测试熔断态")
r_cr_unpause = client.post("/api/ltx/submit/crawl", json={})
j_cr_unpause = r_cr_unpause.get_json() or {}
check(
    "熔断态启动巡检自动解除熔断",
    r_cr_unpause.status_code == 200
    and (j_cr_unpause.get("worker") or {}).get("paused") is False
    and (j_cr_unpause.get("worker") or {}).get("crawl_active") is True,
    (r_cr_unpause.status_code, j_cr_unpause),
)
tg_submitter._trip_circuit("测试风控文案", stage="测试", fanhao="TEST-001")
check(
    "_trip_circuit 熔断联动停止活跃巡检",
    ltx_submit_store.is_paused()[0] is True and ltx_submit_pipeline.worker_status().get("crawl_active") is False,
    ltx_submit_pipeline.worker_status(),
)
ltx_submit_store.set_paused(False, "")

# POST /api/ltx/submit/crawl -> crawl_active=True -> POST /api/ltx/submit/crawl/stop -> crawl_active=False
ltx_submit_pipeline.stop_crawl("前置清理")
r_cr_start_api = client.post("/api/ltx/submit/crawl", json={})
j_cr_start = r_cr_start_api.get_json() or {}
r_cr_stop_api = client.post("/api/ltx/submit/crawl/stop", json={})
j_cr_stop = r_cr_stop_api.get_json() or {}
r_cr_stop_again = client.post("/api/ltx/submit/crawl/stop", json={})
check(
    "API 启动与停止巡检切换 crawl_active 状态",
    r_cr_start_api.status_code == 200
    and (j_cr_start.get("worker") or {}).get("crawl_active") is True
    and r_cr_stop_api.status_code == 200
    and (j_cr_stop.get("worker") or {}).get("crawl_active") is False
    and r_cr_stop_again.status_code == 409,
    (r_cr_start_api.status_code, j_cr_start, r_cr_stop_api.status_code, j_cr_stop, r_cr_stop_again.status_code),
)

r_del = client.delete(f"/api/ltx/submit/items/{iid}")
check("DELETE 条目并清理帧目录", r_del.status_code == 200 and not os.path.exists(fdir))

# ---------------------------------------------------------------------------
# 回归：最小文件大小过滤 MIN_SIZE_GB
# ---------------------------------------------------------------------------
check("DEFAULT_SUBMIT_CONFIG 默认 MIN_SIZE_GB 为 0.0", ltx_submit_store.DEFAULT_SUBMIT_CONFIG.get("MIN_SIZE_GB") == 0.0)
check(
    "normalize_submit_config 解析小数与边界 clamp MIN_SIZE_GB",
    ltx_submit_store.normalize_submit_config({"MIN_SIZE_GB": 1.5})["MIN_SIZE_GB"] == 1.5
    and ltx_submit_store.normalize_submit_config({"MIN_SIZE_GB": -3})["MIN_SIZE_GB"] == 0.0
    and ltx_submit_store.normalize_submit_config({"MIN_SIZE_GB": 999})["MIN_SIZE_GB"] == 200.0
    and ltx_submit_store.normalize_submit_config({"MIN_SIZE_GB": "bad"})["MIN_SIZE_GB"] == 0.0,
)
r_sz_cfg = client.post("/api/ltx/submit/config", json={"MIN_SIZE_GB": 2.0})
check(
    "POST /api/ltx/submit/config 持久化 MIN_SIZE_GB",
    r_sz_cfg.status_code == 200
    and (r_sz_cfg.get_json() or {}).get("config", {}).get("MIN_SIZE_GB") == 2.0
    and ltx_submit_store.current_submit_config()["MIN_SIZE_GB"] == 2.0,
    r_sz_cfg.get_json(),
)

_gib = 1024 ** 3
_sz_h1 = "1" * 32
_sz_h2 = "2" * 32
_sz_h3 = "3" * 32
_sz_detail_mixed = f"""
<html><body>
  <div class="panel-block"><strong>番號:</strong><span class="value">SIZE-101</span></div>
  <div id="magnets-content">
    <a data-clipboard-text="ed2k://|file|SIZE-101-SMALL-LTX.mp4|{int(1.5 * _gib)}|{_sz_h1}|/">s1</a>
    <a data-clipboard-text="ed2k://|file|SIZE-101-EXACT-LTX.mp4|{2 * _gib}|{_sz_h2}|/">s2</a>
    <a data-clipboard-text="ed2k://|file|SIZE-101-BIG-LTX.mp4|{int(3.5 * _gib)}|{_sz_h3}|/">s3</a>
  </div>
</body></html>
"""


class _MockSizeSingleSess:
    def get(self, url, timeout=25.0):
        class _R:
            status_code = 200
            text = _sz_detail_mixed
        return _R()


_res_sz_single = javdb_crawler.crawl_single_url(
    {"JAVDB_BASE": "https://javdb.com", "MIN_SIZE_GB": 2.0},
    "https://javdb.com/v/Size101",
    session=_MockSizeSingleSess(),
)
check(
    "crawl_single_url 严格跳过小于 MIN_SIZE_GB 的链接并保留等于/大于阈值的链接",
    _res_sz_single.get("ok") is True
    and _res_sz_single.get("added") == 2
    and _res_sz_single.get("skipped_small") == 1
    and "过小跳过" in str(_res_sz_single.get("message") or "")
    and ltx_submit_store.get_item(_sz_h1) is None
    and ltx_submit_store.get_item(_sz_h2) is not None
    and ltx_submit_store.get_item(_sz_h3) is not None,
    _res_sz_single,
)
for _h in (_sz_h1, _sz_h2, _sz_h3):
    ltx_submit_store.delete_item(_h, clear_fanhao=True)

_sz_h4 = "4" * 32
_sz_h5 = "5" * 32
_sz_h6 = "6" * 32
_sz_list_html = """
<div class="grid-item column"><a href="/v/SizeMix1" class="box"><div class="video-title"><strong>SIZE-201</strong> 混合大小</div></a></div>
<div class="grid-item column"><a href="/v/SizeAllSmall" class="box"><div class="video-title"><strong>SIZE-202</strong> 全小</div></a></div>
"""
_sz_detail_mix2 = f"""
<html><body>
  <div class="panel-block"><strong>番號:</strong><span class="value">SIZE-201</span></div>
  <div id="magnets-content">
    <a data-clipboard-text="ed2k://|file|SIZE-201-SMALL-LTX.mp4|{int(1.2 * _gib)}|{_sz_h4}|/">s4</a>
    <a data-clipboard-text="ed2k://|file|SIZE-201-BIG-LTX.mp4|{int(3.0 * _gib)}|{_sz_h5}|/">s5</a>
  </div>
</body></html>
"""
_sz_detail_all_small = f"""
<html><body>
  <div class="panel-block"><strong>番號:</strong><span class="value">SIZE-202</span></div>
  <div id="magnets-content">
    <a data-clipboard-text="ed2k://|file|SIZE-202-SMALL-LTX.mp4|{int(0.8 * _gib)}|{_sz_h6}|/">s6</a>
  </div>
</body></html>
"""


class _MockSizeCrawlSess:
    def get(self, url, timeout=25.0):
        class _R:
            status_code = 200
            if "SizeMix1" in url:
                text = _sz_detail_mix2
            elif "SizeAllSmall" in url:
                text = _sz_detail_all_small
            else:
                text = _sz_list_html
        return _R()


_cr_sz = javdb_crawler.crawl_entries(
    {
        "JAVDB_BASE": "https://javdb.com",
        "JAVDB_ENTRY_URLS": ["https://javdb.com/search?q=LTX"],
        "JAVDB_MAX_LINKS": 20,
        "MIN_SIZE_GB": 2.0,
    },
    session=_MockSizeCrawlSess(),
)
check(
    "crawl_entries 跳过小链接且全小详情页标记 seen_javdb 不写入 fanhao_records",
    _cr_sz.get("added") == 1
    and _cr_sz.get("skipped_small") == 2
    and ltx_submit_store.get_item(_sz_h4) is None
    and ltx_submit_store.get_item(_sz_h5) is not None
    and ltx_submit_store.get_item(_sz_h6) is None
    and not ltx_submit_store.is_fanhao_acquired("SIZE-202")
    and ltx_submit_store.is_javdb_seen("SizeAllSmall"),
    _cr_sz,
)

# 同详情页缓冲 _pending_detail 动态响应 MIN_SIZE_GB 更新
_sz_h7 = "7" * 32
_sz_h8 = "8" * 32
_sz_sess_dyn = javdb_crawler.JavDBCrawlSession(
    {
        "JAVDB_BASE": "https://javdb.com",
        "JAVDB_ENTRY_URLS": ["https://javdb.com/search?q=LTX"],
        "JAVDB_MAX_LINKS": 20,
        "MIN_SIZE_GB": 0.0,
    },
    session=_MockSizeCrawlSess(),
)
_sz_sess_dyn._pending_detail = {  # noqa: SLF001
    "javdb_id": "SizeDynBuf",
    "javdb_url": "https://javdb.com/v/SizeDynBuf",
    "fanhao": "SIZE-301",
    "title": "动态缓冲测试",
    "cover_url": "",
    "ed2ks": [
        {
            "ed2k": f"ed2k://|file|SIZE-301-SMALL-LTX.mp4|{int(1.0 * _gib)}|{_sz_h7}|/",
            "filename": "SIZE-301-SMALL-LTX.mp4",
            "raw_filename": "SIZE-301-SMALL-LTX.mp4",
            "size": int(1.0 * _gib),
            "hash": _sz_h7,
        },
        {
            "ed2k": f"ed2k://|file|SIZE-301-BIG-LTX.mp4|{int(4.0 * _gib)}|{_sz_h8}|/",
            "filename": "SIZE-301-BIG-LTX.mp4",
            "raw_filename": "SIZE-301-BIG-LTX.mp4",
            "size": int(4.0 * _gib),
            "hash": _sz_h8,
        },
    ],
    "last_item_id": "",
}
_dyn_res = _sz_sess_dyn.fetch_one({"MIN_SIZE_GB": 2.0})
check(
    "JavDBCrawlSession 动态 MIN_SIZE_GB 对同详情页缓冲生效",
    _dyn_res.get("step_added") == 1
    and _sz_sess_dyn.skipped_small == 1
    and ltx_submit_store.get_item(_sz_h7) is None
    and ltx_submit_store.get_item(_sz_h8) is not None,
    _dyn_res,
)

for _h in (_sz_h4, _sz_h5, _sz_h6, _sz_h7, _sz_h8):
    ltx_submit_store.delete_item(_h, clear_fanhao=True)
with ltx_submit_store._lock:  # noqa: SLF001
    _st_clean = ltx_submit_store._ensure_state_loaded_locked()  # noqa: SLF001
    for _k_seen in ("Size101", "SizeMix1", "SizeAllSmall", "SizeDynBuf"):
        (_st_clean.get("seen_javdb") or {}).pop(_k_seen, None)
    ltx_submit_store._save_state_locked()  # noqa: SLF001
client.post("/api/ltx/submit/config", json={"MIN_SIZE_GB": 0.0})

# ===========================================================================
print("\n=== F2. 每日离线上限（默认 0 不限，达上限自动停巡检） ===")
ltx_submit_store.clear_state()
r_def_off = client.get("/api/ltx/submit/config").get_json() or {}
check("DAILY_OFFLINE_LIMIT 默认为 0（不限）", (r_def_off.get("config") or {}).get("DAILY_OFFLINE_LIMIT") == 0, r_def_off)

# 保存 DAILY_OFFLINE_LIMIT=1，验证手动模式与全自动模式均生效
ltx_submit_store.save_submit_config({
    "ENABLED": True,
    "JAVDB_CRON": "* * * * *",
    "SUBMIT_MODE": "manual",
    "DRY_RUN": True,
    "TG_API_ID": "123",
    "TG_API_HASH": "hash",
    "TG_BOT_USERNAME": "bot",
    "CD2_BASE": "http://127.0.0.1:19798",
    "CD2_OFFLINE_DIR": "/115open/tmp",
    "CD2_TOKEN": "tok",
    "DAILY_LIMIT": 10,
    "DAILY_OFFLINE_LIMIT": 1,
    "SUBMIT_GAP_SEC": 0,
})
_off_events = []
_orig_sub_off = tg_submitter.submit_item_with_bot
_orig_chk_off = tg_submitter.check_item_with_bot
_orig_tg_ready_off = ltx_submit_pipeline._tg_ready
_orig_cd2_ready_off = ltx_submit_pipeline._cd2_ready
_orig_cd2_cli_off = cd2_client.client_from_config
_orig_find_off = frame_probe.find_offline_file
_orig_probe_off = frame_probe.probe_video
_orig_extract_off = frame_probe.extract_frames
_orig_cleanup_off = frame_probe.cleanup_temp_file
_orig_inspect_off = frame_inspector.inspect_item_frames
_orig_trig_off = ltx_submit_pipeline.trigger_crawl_async
try:
    ltx_submit_pipeline._tg_ready = lambda _cfg: True
    ltx_submit_pipeline._cd2_ready = lambda _cfg: True
    tg_submitter.check_item_with_bot = lambda it, _cfg: (_off_events.append(("check", it["fanhao"])), {"ok": True, "can_submit": True, "bot_reply": "ok"})[1]
    tg_submitter.submit_item_with_bot = lambda it, _cfg: (_off_events.append(("submit", it["fanhao"])), {"ok": True, "status": "submitted", "dry_run": True})[1]

    _cd2_should_fail = [True]

    class _MockOffCD2:
        def add_offline_files(self, *a, **kw):
            if _cd2_should_fail[0]:
                return {"success": False, "error_message": "mock fail"}
            return {"success": True}

    cd2_client.client_from_config = lambda _cfg: _MockOffCD2()
    frame_probe.find_offline_file = lambda **kw: (os.path.join(MOUNT_DIR, "115open", "tmp", "v.mp4"), "")
    frame_probe.probe_video = lambda _p: ({"width": 1920, "height": 1080, "fps": 30.0, "duration": 60.0, "is_4k": False, "is_60fps": False, "has_cn_sub_stream": False}, "")
    frame_probe.extract_frames = lambda _p, _d, duration=0.0: (["frame_1.jpg"], ["corner_tl.jpg"], "")
    frame_probe.cleanup_temp_file = lambda *a, **kw: (True, "local")
    frame_inspector.inspect_item_frames = lambda *a, **kw: {"ok": True, "engine": "ocr", "has_98t_watermark": False, "has_other_watermark": False, "has_chinese_subtitle": False, "confidence": "high", "summary": "ok"}

    # CD2 提交失败时不递增离线上限计数
    ltx_submit_store.upsert_item("D" * 31 + "1", fanhao="OFF-0", status="need_preview", ed2k="ed2k://|file|OFF-0.mp4|1000|" + "D" * 31 + "1|/")
    ltx_submit_pipeline._worker_tick()
    check("CD2 离线失败不计入每日离线上限", ltx_submit_store.daily_offlined_count() == 0, ltx_submit_store.daily_offlined_count())

    # 挂起巡检游标后，第 1 次离线成功触发自动停巡检
    _cd2_should_fail[0] = False
    _off_sess = _MockSerialSess(_s_details, _s_list_3)
    ok_off_trig, _ = ltx_submit_pipeline.trigger_crawl_async(session=_off_sess)
    check("离线上限未满时允许启动巡检", ok_off_trig is True)
    ltx_submit_store.upsert_item("D" * 31 + "2", fanhao="OFF-1", status="need_preview", ed2k="ed2k://|file|OFF-1.mp4|1000|" + "D" * 31 + "2|/")
    ltx_submit_pipeline._worker_tick()
    wk_off = ltx_submit_pipeline.worker_status()
    check(
        "CD2 离线成功计数 +1 且达上限后立即停止活跃巡检",
        ltx_submit_store.daily_offlined_count() == 1
        and wk_off.get("daily_offline_limit_reached") is True
        and wk_off.get("stopped_by_offline_limit") is True
        and wk_off.get("crawl_active") is False,
        wk_off,
    )

    # 达离线上限后：手动 trigger_crawl_async 与定时 _sched_tick 均被阻止，且防刷屏
    ok_blocked, err_blocked = ltx_submit_pipeline.trigger_crawl_async(session=_off_sess)
    check("达离线上限后手动启动巡检返回拒绝", not ok_blocked and "离线上限" in err_blocked, (ok_blocked, err_blocked))
    _sched_calls = []
    ltx_submit_pipeline.trigger_crawl_async = lambda **kw: (_sched_calls.append(kw), (True, ""))[1]
    import logging as _logging_off
    import time as _time_off

    class _CapOffHandler(_logging_off.Handler):
        def __init__(self):
            super().__init__()
            self.messages = []

        def emit(self, record):
            self.messages.append(record.getMessage())

    _cap_off = _CapOffHandler()
    _sub_logger_off = _logging_off.getLogger(ltx_submit_store.logger._logger.name)
    _sub_logger_off.addHandler(_cap_off)
    _now_off = _time_off.localtime()
    _miss_cron_off = f"{(_now_off.tm_min + 30) % 60} {(_now_off.tm_hour + 12) % 24} * * *"
    try:
        # 未命中 cron 不打日志
        ltx_submit_store.save_submit_config({
            **ltx_submit_store.current_submit_config(),
            "JAVDB_CRON": _miss_cron_off,
        })
        ltx_submit_store._sched_tick()
        ltx_submit_store._sched_tick()
        _off_miss_logs = [m for m in _cap_off.messages if "跳过本轮定时巡检" in m]
        check("达离线上限但未命中 cron 时不打跳过日志", len(_off_miss_logs) == 0 and len(_sched_calls) == 0, (_off_miss_logs, _sched_calls))

        # 命中 cron 同分钟多次 tick 仅打印 1 次跳过日志
        _cap_off.messages.clear()
        ltx_submit_store.save_submit_config({
            **ltx_submit_store.current_submit_config(),
            "JAVDB_CRON": "* * * * *",
        })
        ltx_submit_store._sched_tick()
        ltx_submit_store._sched_tick()
        ltx_submit_store._sched_tick()
        _off_hit_logs = [m for m in _cap_off.messages if "已达今日离线上限" in m and "跳过本轮定时巡检" in m]
        check("达离线上限后定时巡检自动跳过且同分钟仅打 1 次日志", len(_off_hit_logs) == 1 and len(_sched_calls) == 0, (_off_hit_logs, _sched_calls))
    finally:
        _sub_logger_off.removeHandler(_cap_off)

    # 达离线上限后：need_preview 与 collected 暂停，但已入队的 queued_submit 仍允许完成
    ltx_submit_store.upsert_item("D" * 31 + "3", fanhao="OFF-2", status="need_preview", ed2k="ed2k://|file|OFF-2.mp4|1000|" + "D" * 31 + "3|/")
    ltx_submit_store.upsert_item("D" * 31 + "4", fanhao="OFF-3", status="collected")
    _off_events.clear()
    t_off_blk = ltx_submit_pipeline._worker_tick()
    check("达离线上限后阻断 need_preview 与 collected", t_off_blk is False and _off_events == [], (t_off_blk, _off_events))

    ltx_submit_store.upsert_item("D" * 31 + "5", fanhao="OFF-Q", status="queued_submit")
    t_off_sub = ltx_submit_pipeline._worker_tick()
    check("达离线上限后已入队 queued_submit 仍正常完成投稿", t_off_sub is True and ("submit", "OFF-Q") in _off_events, (t_off_sub, _off_events))

    # 跨天自动双清零（submitted + offlined）
    with ltx_submit_store._lock:  # noqa: SLF001
        _st_day = ltx_submit_store._ensure_state_loaded_locked()  # noqa: SLF001
        _st_day["daily"] = {"date": "2020-01-01", "submitted": 9, "offlined": 7}
        ltx_submit_store._save_state_locked()  # noqa: SLF001
    check(
        "跨天自动同步清零 submitted 与 offlined",
        ltx_submit_store.daily_offlined_count() == 0 and ltx_submit_store.daily_submitted_count() == 0,
    )
finally:
    ltx_submit_pipeline.stop_crawl("测试结束")
    ltx_submit_pipeline.trigger_crawl_async = _orig_trig_off
    tg_submitter.submit_item_with_bot = _orig_sub_off
    tg_submitter.check_item_with_bot = _orig_chk_off
    ltx_submit_pipeline._tg_ready = _orig_tg_ready_off
    ltx_submit_pipeline._cd2_ready = _orig_cd2_ready_off
    cd2_client.client_from_config = _orig_cd2_cli_off
    frame_probe.find_offline_file = _orig_find_off
    frame_probe.probe_video = _orig_probe_off
    frame_probe.extract_frames = _orig_extract_off
    frame_probe.cleanup_temp_file = _orig_cleanup_off
    frame_inspector.inspect_item_frames = _orig_inspect_off
    client.post("/api/ltx/submit/config", json={"DAILY_OFFLINE_LIMIT": 0, "ENABLED": False, "JAVDB_CRON": ""})

# ===========================================================================
print("\n=== F3. 色花堂（98T）搜索客户端、Bot 色花堂投稿与 API ===")
# 真实大小匹配：6413744448 字节 == 5.97326 GiB，匹配标题【1V/5.97G/119分/1K】
check(
    "色花堂标题大小精确匹配 6413744448 -> 5.97G",
    sehuatang_client.match_title_size("对黏腻满身大汗的中年大叔 SSIS-559【1V/5.97G/119分/1K】", 6413744448) == (2, "5.97G"),
)
check(
    "色花堂标题大小不匹配不同体积",
    sehuatang_client.match_title_size("SSIS-559【1V/3.20G/119分/1K】", 6413744448)[0] == 0,
)

_sht_search_html = """
<html><body>
<ul>
  <li class="pbw" id="4001001">
    <h3 class="xs3"><a href="forum.php?mod=viewthread&amp;tid=4001001&amp;highlight=SSIS-559">SSIS-559 旧帖【1V/5.97G/119分/1K】</a></h3>
    <p><span>2026-10-01 09:00</span></p>
  </li>
  <li class="pbw" id="4006863">
    <h3 class="xs3"><a href="forum.php?mod=viewthread&amp;tid=4006863&amp;highlight=SSIS-559">SSIS-559 最新帖【1V/5.97G/119分/1K】</a></h3>
    <p><span>2026-12-28 12:30</span></p>
  </li>
  <li class="pbw" id="4009999">
    <h3 class="xs3"><a href="forum.php?mod=viewthread&amp;tid=4009999&amp;highlight=SSIS-559">SSIS-559 不一致大小【1V/8.50G/119分/4K】</a></h3>
    <p><span>2026-12-29 00:10</span></p>
  </li>
</ul>
</body></html>
"""


class _FakeCookieJar:
    def __init__(self):
        self.data = {}

    def set(self, k, v):
        self.data[k] = v


class _MockShtSession:
    def __init__(self):
        self.cookies = _FakeCookieJar()
        self.gets = 0

    def get(self, url, headers=None, timeout=25.0):
        self.gets += 1

        class _R:
            status_code = 200
            encoding = "utf-8"

        r = _R()
        if "_safe" not in self.cookies.data:
            r.text = "<script>var safeid='SAFE12345';document.cookie='_safe='+safeid;</script>"
        else:
            r.text = '<form><input type="hidden" name="formhash" value="abcd1234"></form>'
        return r

    def post(self, url, data=None, headers=None, timeout=25.0):
        class _R:
            status_code = 200
            encoding = "utf-8"
            text = _sht_search_html

        return _R()


_mock_sht_sess = _MockShtSession()
_sht_match = sehuatang_client.find_matching_thread("SSIS-559", 6413744448, {}, session=_mock_sht_sess)
check(
    "色花堂自动过 _safe 年龄门、提取 formhash 并按最新+同大小选中 tid=4006863",
    _sht_match.get("ok") is True
    and _sht_match.get("matched") is True
    and _sht_match.get("tid") == 4006863
    and "tid=4006863" in _sht_match.get("url", "")
    and _mock_sht_sess.cookies.data.get("_safe") == "SAFE12345",
    _sht_match,
)

# Telegram Bot 色花堂完整交互流程（按用户 4 张截图）
_sht_item = {
    "id": "4F609A0B921C00354DECF5BE0A8C36D6",
    "ed2k": "ed2k://|file|SSIS-559.mp4%20LTX|6413744448|4F609A0B921C00354DECF5BE0A8C36D6|/",
    "fanhao": "SSIS-559",
    "javdb_url": "https://javdb.com/v/Ssis559",
    "sehuatang_url": "https://www.sehuatang.net/forum.php?mod=viewthread&tid=4006863&highlight=SSIS-559",
    "decision": {
        "source": "sehuatang",
        "watermark": "98t",
        "sub_type": "hard",
        "sehuatang_url": "https://www.sehuatang.net/forum.php?mod=viewthread&tid=4006863&highlight=SSIS-559",
        "is_4k": False,
        "is_60fps": False,
    },
}
_tr_sht = _MockTransport([
    {
        "text": "🔍 ED2K 查重\n未在已收录资源或有效投稿中找到相同文件。\n📋 SSIS-559 · 番号状态\n没查询到此稿\n收录状态：暂未收录\n进行中：暂无",
        "buttons": ["📮 进行投稿", "🏠 返回面板"],
    },
    {"text": "📮 投稿\n请选择资源来源。", "buttons": ["色花堂", "自制", "搬运"]},
    {"text": "📮 色花堂投稿\n请提交色花堂对应的帖子链接。", "buttons": ["🏠 返回面板"]},
    {"text": "🔍 正在检查色花堂来源，请稍候......", "buttons": []},
    {
        "text": "📋 核对投稿番号\n来源：色花堂\n番号: SSIS-559\n影片: SSIS-559【1V/5.97G/119分/1K】\n字幕: 无字幕",
        "buttons": ["确认", "修改", "✅ 无字幕", "硬字幕", "软字幕", "⬜ 4K", "⬜ 60帧", "⬜ 分集"],
    },
    {
        "text": "📋 核对投稿番号\n来源：色花堂\n番号: SSIS-559\n字幕: 硬字幕",
        "buttons": ["确认", "修改", "无字幕", "✅ 硬字幕", "软字幕", "⬜ 4K", "⬜ 60帧", "⬜ 分集"],
    },
    {"text": "✅ 已确认番号: SSIS-559\n请在 10 分钟内发送对应的完整 ED2K。", "buttons": ["打开认领来源"]},
    {"text": "✅ 投稿成功\n番号: SSIS-559\nED2K 查重已通过，资源已进入发布队列。", "buttons": ["继续投稿"]},
])
_res_sht_sub = tg_submitter.submit_item_with_bot(_sht_item, live_cfg, transport=_tr_sht)
_opt_ssis = "ed2k://|file|SSIS-559.mp4|6413744448|4F609A0B921C00354DECF5BE0A8C36D6|/"
check(
    "Bot 色花堂完整流程成功（跳过中间检查消息、选硬字幕、发优化 ED2K）",
    _res_sht_sub["ok"] is True
    and _res_sht_sub["status"] == "submitted"
    and _tr_sht.clicked == ["📮 进行投稿", "色花堂", "硬字幕", "确认"]
    and _tr_sht.sent == [_opt_ssis, _sht_item["sehuatang_url"], _opt_ssis],
    (_res_sht_sub, _tr_sht.clicked, _tr_sht.sent),
)

# API：配置读写 BOT_REPLY_TIMEOUT / JAVDB_MAX_LINKS / SEHUATANG_* + sehuatang/test + search_sehuatang + decide(submit_98t)
_r_new_cfg = client.post("/api/ltx/submit/config", json={
    "BOT_REPLY_TIMEOUT": 150,
    "JAVDB_MAX_LINKS": 15,
    "SEHUATANG_BASE": "https://www.sehuatang.net",
    "SEHUATANG_COOKIE": "_safe=testcookie9999",
})
_new_cfg_j = (_r_new_cfg.get_json() or {}).get("config") or {}
check(
    "API 保存并脱敏回显 BOT_REPLY_TIMEOUT / JAVDB_MAX_LINKS / SEHUATANG_COOKIE",
    _r_new_cfg.status_code == 200
    and _new_cfg_j.get("BOT_REPLY_TIMEOUT") == 150
    and _new_cfg_j.get("JAVDB_MAX_LINKS") == 15
    and "JAVDB_MAX_PAGES" not in _new_cfg_j
    and str(_new_cfg_j.get("SEHUATANG_COOKIE") or "").startswith("****"),
    _new_cfg_j,
)

_orig_sht_test = sehuatang_client.test_sehuatang
_orig_sht_find_api = sehuatang_client.find_matching_thread
try:
    sehuatang_client.test_sehuatang = lambda cfg, keyword="SSIS-559": {"ok": True, "keyword": keyword, "count": 2, "error": ""}
    _r_sht_test = client.post("/api/ltx/submit/sehuatang/test", json={"keyword": "SSIS-559"})
    check("POST /api/ltx/submit/sehuatang/test 200", _r_sht_test.status_code == 200 and (_r_sht_test.get_json() or {}).get("ok") is True)

    _sht_api_id = "4F609A0B921C00354DECF5BE0A8C36D6"
    ltx_submit_store.upsert_item(_sht_api_id, fanhao="SSIS-559", size=6413744448, ed2k=_opt_ssis, status="ready_review")
    sehuatang_client.find_matching_thread = lambda fh, sz, cfg: {
        "ok": True, "matched": True, "url": _sht_item["sehuatang_url"], "title": "SSIS-559 5.97G", "matched_size": "5.97G", "error": "",
    }
    _r_sht_s = client.post(f"/api/ltx/submit/items/{_sht_api_id}/search_sehuatang", json={})
    check(
        "POST /api/ltx/submit/items/<id>/search_sehuatang 匹配并写回",
        _r_sht_s.status_code == 200 and (_r_sht_s.get_json() or {}).get("item", {}).get("sehuatang_url") == _sht_item["sehuatang_url"],
        _r_sht_s.get_json(),
    )
    _r_dec_98t = client.post(
        f"/api/ltx/submit/items/{_sht_api_id}/decide",
        json={"action": "submit_98t", "sub_type": "soft", "sehuatang_url": _sht_item["sehuatang_url"]},
    )
    _dec_98t_it = (_r_dec_98t.get_json() or {}).get("item") or {}
    check(
        "POST decide submit_98t 入队色花堂投稿",
        _r_dec_98t.status_code == 200
        and _dec_98t_it.get("status") == "queued_submit"
        and (_dec_98t_it.get("decision") or {}).get("source") == "sehuatang"
        and (_dec_98t_it.get("decision") or {}).get("sub_type") == "soft",
        _dec_98t_it,
    )
    ltx_submit_store.delete_item(_sht_api_id, clear_fanhao=True)
finally:
    sehuatang_client.test_sehuatang = _orig_sht_test
    sehuatang_client.find_matching_thread = _orig_sht_find_api

# ---------------------------------------------------------------------------
# 回归：复用初次查重消息（不重发 ED2K） + 98T 投稿成功后点击「立即发布」
# ---------------------------------------------------------------------------
print("\n=== F4. 复用查重消息继续投稿 & 98T 立即发布 ===")
fig1_wanz_text = (
    "🔍 ED2K 查重\n未在已收录资源或有效投稿中找到相同文件。\n"
    "按文件大小和哈希比对，文件名不同也能识别相同文件。\n\n"
    "📋 WANZ-966 · 番号状态\n没查询到此稿\n\n"
    "收录状态：暂未收录\n进行中：暂无"
)
fig2_98t_success_text = (
    "✅ 投稿成功\n\n"
    "番号: WANZ-971\n"
    "ED2K 查重已通过，资源已进入发布队列。\n\n"
    "⏳ 为了保护投稿人，98T 资源将在6-12小时内随机发布。\n"
    "✨ 有效已发布投稿满 10 条后可使用“立即发布”，仅适用于非新资源；自制和搬运不受延时约束。"
)

# 1) check_item_with_bot 返回 check_msg_id 与 check_submit_btn，并由 _process_check 持久化
ltx_submit_store.clear_state()
_reuse_id = "11223344556677889900AABBCCDDEEFF"
_reuse_ed2k = f"ed2k://|file|WANZ-966.mp4|5000000000|{_reuse_id}|/"
ltx_submit_store.upsert_item(
    _reuse_id,
    fanhao="WANZ-966",
    ed2k=_reuse_ed2k,
    javdb_url="https://javdb.com/v/Wanz966",
    status="collected",
)


def _make_reuse_transport(source_mode="repost", *, push_noise_after_check=False, expire_on_reuse=False, risk_on_reuse=False, delete_old=False, pub_mode="ok", pub_click_raises=False):
    state = {"check_msg_id": 0, "first_check_msg_id": 0, "pub_msg_id": 0, "pub_clicked": False, "confirmed": False}

    class _ReuseFakeClient(_FakeTelethonClient):
        async def _on_click(self, msg, btn_text):
            if pub_click_raises and "立即发布" in btn_text:
                raise RuntimeError("mock click immediate publish failed")
            await super()._on_click(msg, btn_text)

    def _on_send(cli: _FakeTelethonClient, text: str):
        if text.startswith("ed2k://") and not state["confirmed"]:
            m = cli.push_bot(fig1_wanz_text, ["📮 进行投稿", "🏠 返回面板"])
            state["check_msg_id"] = m.id
            if not state["first_check_msg_id"]:
                state["first_check_msg_id"] = m.id
        elif text.startswith("https://javdb.com/"):
            cli.push_bot(
                "📋 核对投稿番号\n来源：搬运\n番号: WANZ-966\n请选择水印情况。",
                ["无水印", "98T 水印", "确认"],
            )
        elif text.startswith("https://www.sehuatang.net/"):
            cli.push_bot(
                "📋 核对投稿番号\n来源：色花堂\n番号: WANZ-966\n字幕: 无字幕",
                ["确认", "修改", "✅ 无字幕", "硬字幕", "软字幕"],
            )
        elif text.startswith("ed2k://"):
            if source_mode == "sehuatang":
                m_pub = cli.push_bot(fig2_98t_success_text, ["立即发布", "继续投稿", "返回面板"])
                state["pub_msg_id"] = m_pub.id
            else:
                cli.push_bot("✅ 投稿成功\n番号: WANZ-966\nED2K 查重已通过。", ["立即发布", "继续投稿"])

    def _on_click(cli: _FakeTelethonClient, msg: _FakeMsg, btn_text: str):
        if "进行投稿" in btn_text:
            if risk_on_reuse and msg.id == state["first_check_msg_id"]:
                cli.push_bot("账号违规，暂停使用 24 小时。", [])
            elif expire_on_reuse and msg.id == state["first_check_msg_id"]:
                cli.push_bot("本次会话已过期，请重新发送链接。", [])
            elif push_noise_after_check and msg.id == state["first_check_msg_id"]:
                # 模拟旧查重消息超出最近 15 条后被原地编辑为资源来源面板
                cli._pending_edits.append((  # noqa: SLF001
                    1,
                    msg.id,
                    "📮 投稿\n请选择资源来源。",
                    ["色花堂", "自制", "搬运"],
                ))
            else:
                cli.push_bot("📮 投稿\n请选择资源来源。", ["色花堂", "自制", "搬运"])
        elif btn_text in ("搬运", "色花堂"):
            if btn_text == "色花堂":
                cli.push_bot("📮 色花堂投稿\n请提交色花堂对应的帖子链接。", ["🏠 返回面板"])
            else:
                cli.push_bot(p_fig2_rule, ["🏠 返回面板"])
        elif btn_text == "无水印":
            cli._pending_edits.append((  # noqa: SLF001
                1,
                msg.id,
                "📋 核对投稿番号\n来源：搬运\n番号: WANZ-966\n水印: 无水印",
                ["✅ 无水印", "98T 水印", "确认"],
            ))
        elif btn_text == "确认":
            state["confirmed"] = True
            cli.push_bot("✅ 已确认番号: WANZ-966\n请在 10 分钟内发送对应的完整 ED2K。", [])
        elif btn_text == "立即发布":
            state["pub_clicked"] = True
            if pub_mode == "ok":
                cli._pending_edits.append((  # noqa: SLF001
                    1,
                    msg.id,
                    "✅ 投稿成功\n番号: WANZ-966\n已触发立即发布，正在推送。",
                    ["继续投稿", "返回面板"],
                ))
            elif pub_mode == "deny":
                cli.push_bot("⚠️ 当前仅适用于非新资源，暂时无法立即发布。", [])

    fc = _ReuseFakeClient({"on_send": _on_send, "on_click": _on_click})
    if delete_old:
        orig_get = fc.get_messages

        async def _get_with_deleted(entity, limit=8, ids=None):
            if ids is not None and ids == state["check_msg_id"]:
                return None
            return await orig_get(entity, limit=limit, ids=ids)

        fc.get_messages = _get_with_deleted

    tr = tg_submitter._TelethonTransport(_FakeTGMgr(fc), live_cfg, "bot", poll_interval=0.01)  # noqa: SLF001
    return fc, tr, state


# 1) 初次查重 + 复用查重消息完成搬运投稿（且搬运不点立即发布）
_fc_r1, _tr_r1, _st_r1 = _make_reuse_transport("repost")
_orig_create_tr = tg_submitter._manager.create_transport  # noqa: SLF001
try:
    tg_submitter._manager.create_transport = lambda _cfg: _tr_r1  # noqa: SLF001
    ltx_submit_pipeline._process_check(ltx_submit_store.get_item(_reuse_id), live_cfg)
    _saved_after_chk = ltx_submit_store.get_item(_reuse_id)
    check(
        "_process_check 持久化 bot_check_msg_id 与 bot_check_submit_btn",
        _saved_after_chk["status"] == "need_preview"
        and _saved_after_chk["bot_check_msg_id"] == _st_r1["check_msg_id"]
        and _saved_after_chk["bot_check_submit_btn"] == "📮 进行投稿",
        _saved_after_chk,
    )
finally:
    tg_submitter._manager.create_transport = _orig_create_tr  # noqa: SLF001

_fc_r1.sent.clear()
_fc_r1.clicked.clear()
_res_r1_sub = tg_submitter.submit_item_with_bot(
    {**_saved_after_chk, "decision": {"source": "repost", "watermark": "none"}},
    live_cfg,
    transport=_tr_r1,
    timeout=2.0,
)
check(
    "搬运复用查重消息直接点击进行投稿，不再重发 ED2K 查重，且不点立即发布",
    _res_r1_sub["ok"]
    and _res_r1_sub["status"] == "submitted"
    and _res_r1_sub.get("published_immediately") is False
    and _st_r1["pub_clicked"] is False
    and _fc_r1.sent == ["https://javdb.com/v/Wanz966", _reuse_ed2k]
    and _fc_r1.clicked == ["📮 进行投稿", "搬运", "无水印", "确认"],
    (_res_r1_sub, _fc_r1.sent, _fc_r1.clicked, _st_r1),
)

# 2) 旧查重消息超过最近 15 条 + 原地编辑为资源来源面板
_fc_r2, _tr_r2, _st_r2 = _make_reuse_transport("repost", push_noise_after_check=True)
_chk_r2 = tg_submitter.check_item_with_bot({"id": _reuse_id, "fanhao": "WANZ-966", "ed2k": _reuse_ed2k}, live_cfg, transport=_tr_r2, timeout=2.0)
for _i in range(18):
    _fc_r2.push_bot(f"无关取链通知 #{_i}", [])
_res_r2 = tg_submitter.submit_item_with_bot(
    {
        "id": _reuse_id,
        "fanhao": "WANZ-966",
        "ed2k": _reuse_ed2k,
        "javdb_url": "https://javdb.com/v/Wanz966",
        "bot_check_msg_id": _chk_r2["check_msg_id"],
        "bot_check_submit_btn": _chk_r2["check_submit_btn"],
        "decision": {"source": "repost", "watermark": "none"},
    },
    live_cfg,
    transport=_tr_r2,
    timeout=2.0,
)
check(
    "旧查重消息超出最近 15 条后原地编辑仍可捕获并跳过重发查重",
    _res_r2["ok"]
    and len([x for x in _fc_r2.sent if x == _reuse_ed2k]) == 2,
    (_res_r2, _fc_r2.sent, _fc_r2.clicked),
)

# 3) 98T 色花堂端到端：查重 1 次 + 复用直接点进行投稿 + 成功后点击立即发布（整流程仅发 2 次 ED2K）
_fc_r3, _tr_r3, _st_r3 = _make_reuse_transport("sehuatang", pub_mode="ok")
_chk_r3 = tg_submitter.check_item_with_bot({"id": _reuse_id, "fanhao": "WANZ-966", "ed2k": _reuse_ed2k}, live_cfg, transport=_tr_r3, timeout=2.0)
_sht_url_966 = "https://www.sehuatang.net/forum.php?mod=viewthread&tid=4009666"
_res_r3 = tg_submitter.submit_item_with_bot(
    {
        "id": _reuse_id,
        "fanhao": "WANZ-966",
        "ed2k": _reuse_ed2k,
        "sehuatang_url": _sht_url_966,
        "bot_check_msg_id": _chk_r3["check_msg_id"],
        "bot_check_submit_btn": _chk_r3["check_submit_btn"],
        "decision": {"source": "sehuatang", "watermark": "98t", "sehuatang_url": _sht_url_966, "sub_type": "none"},
    },
    live_cfg,
    transport=_tr_r3,
    timeout=2.0,
)
check(
    "98T 端到端：复用查重消息且投稿成功后自动点击立即发布（ED2K 仅发 2 次）",
    _res_r3["ok"]
    and _res_r3["status"] == "submitted"
    and _res_r3.get("published_immediately") is True
    and _st_r3["pub_clicked"] is True
    and _fc_r3.sent == [_reuse_ed2k, _sht_url_966, _reuse_ed2k]
    and _fc_r3.clicked == ["📮 进行投稿", "色花堂", "确认", "立即发布"],
    (_res_r3, _fc_r3.sent, _fc_r3.clicked, _st_r3),
)

# 4) 复用失败安全回退：过期提示 & 消息已删除
_fc_exp, _tr_exp, _st_exp = _make_reuse_transport("repost", expire_on_reuse=True)
_chk_exp = tg_submitter.check_item_with_bot({"id": _reuse_id, "fanhao": "WANZ-966", "ed2k": _reuse_ed2k}, live_cfg, transport=_tr_exp, timeout=2.0)
_res_exp = tg_submitter.submit_item_with_bot(
    {
        "id": _reuse_id,
        "fanhao": "WANZ-966",
        "ed2k": _reuse_ed2k,
        "javdb_url": "https://javdb.com/v/Wanz966",
        "bot_check_msg_id": _chk_exp["check_msg_id"],
        "bot_check_submit_btn": _chk_exp["check_submit_btn"],
        "decision": {"source": "repost", "watermark": "none"},
    },
    live_cfg,
    transport=_tr_exp,
    timeout=2.0,
)
check(
    "复用查重消息提示已过期时自动回退重发 ED2K 并投稿成功",
    _res_exp["ok"] and len([x for x in _fc_exp.sent if x == _reuse_ed2k]) == 3,
    (_res_exp, _fc_exp.sent),
)

_fc_del, _tr_del, _st_del = _make_reuse_transport("repost", delete_old=True)
_chk_del = tg_submitter.check_item_with_bot({"id": _reuse_id, "fanhao": "WANZ-966", "ed2k": _reuse_ed2k}, live_cfg, transport=_tr_del, timeout=2.0)
_res_del = tg_submitter.submit_item_with_bot(
    {
        "id": _reuse_id,
        "fanhao": "WANZ-966",
        "ed2k": _reuse_ed2k,
        "javdb_url": "https://javdb.com/v/Wanz966",
        "bot_check_msg_id": _chk_del["check_msg_id"],
        "bot_check_submit_btn": _chk_del["check_submit_btn"],
        "decision": {"source": "repost", "watermark": "none"},
    },
    live_cfg,
    transport=_tr_del,
    timeout=2.0,
)
check(
    "历史查重消息已删除时自动回退重发 ED2K 并投稿成功",
    _res_del["ok"] and len([x for x in _fc_del.sent if x == _reuse_ed2k]) == 3,
    (_res_del, _fc_del.sent),
)

# 5) 复用点击命中风控文案立即熔断，绝不回退
ltx_submit_store.set_paused(False, "")
_fc_risk, _tr_risk, _st_risk = _make_reuse_transport("repost", risk_on_reuse=True)
_chk_risk = tg_submitter.check_item_with_bot({"id": _reuse_id, "fanhao": "WANZ-966", "ed2k": _reuse_ed2k}, live_cfg, transport=_tr_risk, timeout=2.0)
_res_risk = tg_submitter.submit_item_with_bot(
    {
        "id": _reuse_id,
        "fanhao": "WANZ-966",
        "ed2k": _reuse_ed2k,
        "javdb_url": "https://javdb.com/v/Wanz966",
        "bot_check_msg_id": _chk_risk["check_msg_id"],
        "bot_check_submit_btn": _chk_risk["check_submit_btn"],
        "decision": {"source": "repost", "watermark": "none"},
    },
    live_cfg,
    transport=_tr_risk,
    timeout=2.0,
)
_paused_risk, _reason_risk = ltx_submit_store.is_paused()
check(
    "复用点击命中风控立即熔断且不回退重发 ED2K",
    (not _res_risk["ok"])
    and _paused_risk is True
    and len([x for x in _fc_risk.sent if x == _reuse_ed2k]) == 1,
    (_res_risk, _paused_risk, _reason_risk, _fc_risk.sent),
)
ltx_submit_store.set_paused(False, "")

# 6) 98T 点击「立即发布」被拒或抛异常时仍保持 status=submitted
_fc_deny, _tr_deny, _st_deny = _make_reuse_transport("sehuatang", pub_mode="deny")
_chk_deny = tg_submitter.check_item_with_bot({"id": _reuse_id, "fanhao": "WANZ-966", "ed2k": _reuse_ed2k}, live_cfg, transport=_tr_deny, timeout=2.0)
_res_deny = tg_submitter.submit_item_with_bot(
    {
        "id": _reuse_id,
        "fanhao": "WANZ-966",
        "ed2k": _reuse_ed2k,
        "sehuatang_url": _sht_url_966,
        "bot_check_msg_id": _chk_deny["check_msg_id"],
        "bot_check_submit_btn": _chk_deny["check_submit_btn"],
        "decision": {"source": "sehuatang", "watermark": "98t", "sehuatang_url": _sht_url_966, "sub_type": "none"},
    },
    live_cfg,
    transport=_tr_deny,
    timeout=2.0,
)
check(
    "98T 立即发布提示仅适用于非新资源时仍保持 submitted",
    _res_deny["ok"]
    and _res_deny["status"] == "submitted"
    and _res_deny.get("published_immediately") is False
    and _st_deny["pub_clicked"] is True,
    (_res_deny, _st_deny),
)

_fc_err, _tr_err, _st_err = _make_reuse_transport("sehuatang", pub_click_raises=True)
_chk_err = tg_submitter.check_item_with_bot({"id": _reuse_id, "fanhao": "WANZ-966", "ed2k": _reuse_ed2k}, live_cfg, transport=_tr_err, timeout=2.0)
_res_err = tg_submitter.submit_item_with_bot(
    {
        "id": _reuse_id,
        "fanhao": "WANZ-966",
        "ed2k": _reuse_ed2k,
        "sehuatang_url": _sht_url_966,
        "bot_check_msg_id": _chk_err["check_msg_id"],
        "bot_check_submit_btn": _chk_err["check_submit_btn"],
        "decision": {"source": "sehuatang", "watermark": "98t", "sehuatang_url": _sht_url_966, "sub_type": "none"},
    },
    live_cfg,
    transport=_tr_err,
    timeout=2.0,
)
check(
    "98T 点击立即发布抛异常时仍保持 submitted 不误判失败",
    _res_err["ok"] and _res_err["status"] == "submitted" and _res_err.get("published_immediately") is False,
    _res_err,
)

# 7) retry(stage=collected) 清空 bot_check_msg_id / bot_check_submit_btn
_r_retry_col = client.post(f"/api/ltx/submit/items/{_reuse_id}/retry", json={"stage": "collected"})
_retry_col_item = (_r_retry_col.get_json() or {}).get("item") or {}
check(
    "retry 回到 collected 时清空 bot_check_msg_id 与 bot_check_submit_btn",
    _r_retry_col.status_code == 200
    and _retry_col_item.get("bot_check_msg_id") == 0
    and _retry_col_item.get("bot_check_submit_btn") == "",
    _retry_col_item,
)
ltx_submit_store.delete_item(_reuse_id, clear_fanhao=True)

# 8) 98T 帖子不符合 [Jansa-LTX] AI 专区要求：点击「返回面板」、记为 skipped_98t 并继续下一条
_sht_reject_text = "❌ 仅接收色花堂 AI专区、标题前分类为 [Jansa-LTX] 的帖子"
_p_sht_rej = tg_submitter.parse_verify_reply(_sht_reject_text, ["🏠 返回面板"], expected_fanhao="MIAB-142")
check(
    "parse_verify_reply 识别色花堂 [Jansa-LTX] 拒绝文案并标记 sehuatang_rejected",
    _p_sht_rej["matched"] is True
    and bool(_p_sht_rej["fatal_error"])
    and _p_sht_rej.get("sehuatang_rejected") is True,
    _p_sht_rej,
)

_miab_id = "223344556677889900AABBCCDDEEFF11"
_miab_ed2k = f"ed2k://|file|MIAB-142.mp4|5200000000|{_miab_id}|/"
_miab_sht = "https://www.sehuatang.net/forum.php?mod=viewthread&tid=3869857&highlight=MIAB-142"
_next_id = "3344556677889900AABBCCDDEEFF1122"
_next_ed2k = f"ed2k://|file|NEXT-001.mp4|4200000000|{_next_id}|/"
_next_javdb = "https://javdb.com/v/Next001"


def _make_sht_reject_client():
    state = {"panel_returned": False, "confirmed_next": False}

    def _on_send(cli: _FakeTelethonClient, text: str):
        if text == _miab_ed2k:
            cli.push_bot(
                "🔍 ED2K 查重\n未在已收录资源或有效投稿中找到相同文件。\n📋 MIAB-142 · 番号状态\n没查询到此稿\n收录状态：暂未收录\n进行中：暂无",
                ["📮 进行投稿", "🏠 返回面板"],
            )
        elif text == _miab_sht:
            cli.push_bot("🔍 正在检查色花堂来源，请稍候......", [])
            cli._pending_replies.append((1, _sht_reject_text, ["🏠 返回面板"]))  # noqa: SLF001
        elif text == _next_ed2k and not state["confirmed_next"]:
            cli.push_bot(
                "🔍 ED2K 查重\n未在已收录资源或有效投稿中找到相同文件。\n📋 NEXT-001 · 番号状态\n没查询到此稿\n收录状态：暂未收录\n进行中：暂无",
                ["📮 进行投稿", "🏠 返回面板"],
            )
        elif text == _next_javdb:
            cli.push_bot(
                "📋 核对投稿番号\n来源：搬运\n番号: NEXT-001\n请选择水印情况。",
                ["无水印", "98T 水印", "确认"],
            )
        elif text == _next_ed2k and state["confirmed_next"]:
            cli.push_bot("✅ 投稿成功\n番号: NEXT-001\nED2K 查重已通过。", ["继续投稿"])

    def _on_click(cli: _FakeTelethonClient, msg: _FakeMsg, btn_text: str):
        if "进行投稿" in btn_text:
            cli.push_bot("📮 投稿\n请选择资源来源。", ["色花堂", "自制", "搬运", "🏠 返回面板"])
        elif btn_text == "色花堂":
            cli.push_bot("📮 色花堂投稿\n请提交色花堂对应的帖子链接。", ["🏠 返回面板"])
        elif btn_text == "搬运":
            cli.push_bot(p_fig2_rule, ["🏠 返回面板"])
        elif "返回面板" in btn_text:
            state["panel_returned"] = True
            cli.push_bot("🏠 投稿主面板\n请发送 ED2K 或番号查重。", [])
        elif btn_text == "无水印":
            cli._pending_edits.append((  # noqa: SLF001
                1,
                msg.id,
                "📋 核对投稿番号\n来源：搬运\n番号: NEXT-001\n水印: 无水印",
                ["✅ 无水印", "98T 水印", "确认"],
            ))
        elif btn_text == "确认":
            state["confirmed_next"] = True
            cli.push_bot("✅ 已确认番号: NEXT-001\n请在 10 分钟内发送对应的完整 ED2K。", [])

    fc = _FakeTelethonClient({"on_send": _on_send, "on_click": _on_click})
    tr = tg_submitter._TelethonTransport(_FakeTGMgr(fc), live_cfg, "bot", poll_interval=0.01)  # noqa: SLF001
    return fc, tr, state


_fc_rej, _tr_rej, _st_rej = _make_sht_reject_client()
_res_rej = tg_submitter.submit_item_with_bot(
    {
        "id": _miab_id,
        "fanhao": "MIAB-142",
        "ed2k": _miab_ed2k,
        "sehuatang_url": _miab_sht,
        "decision": {"source": "sehuatang", "watermark": "98t", "sehuatang_url": _miab_sht, "sub_type": "none"},
    },
    live_cfg,
    transport=_tr_rej,
    timeout=2.0,
)
check(
    "98T 帖子不符合 [Jansa-LTX] 要求时点击返回面板、返回 skipped_98t 且不发最终 ED2K",
    _res_rej["ok"] is False
    and _res_rej["status"] == "skipped_98t"
    and _res_rej.get("returned_to_panel") is True
    and _st_rej["panel_returned"] is True
    and _fc_rej.sent == [_miab_ed2k, _miab_sht]
    and _fc_rej.clicked == ["📮 进行投稿", "色花堂", "🏠 返回面板"],
    (_res_rej, _st_rej, _fc_rej.sent, _fc_rej.clicked),
)

# 串联流水线：第 1 条触发 98T 拒绝返回面板记为 skipped_98t，紧接下一 tick 完成第 2 条投稿
ltx_submit_store.clear_state()
ltx_submit_store.save_submit_config({
    "SUBMIT_MODE": "auto",
    "DRY_RUN": False,
    "TG_API_ID": "123",
    "TG_API_HASH": "hash",
    "TG_BOT_USERNAME": "bot",
    "SUBMIT_GAP_SEC": 0,
    "STEP_DELAY_MIN": 0.0,
    "STEP_DELAY_MAX": 0.0,
    "DAILY_LIMIT": 10,
})
ltx_submit_store.upsert_item(
    _miab_id,
    fanhao="MIAB-142",
    ed2k=_miab_ed2k,
    sehuatang_url=_miab_sht,
    status="queued_submit",
    decision={"source": "sehuatang", "watermark": "98t", "sehuatang_url": _miab_sht, "sub_type": "none"},
)
ltx_submit_store.upsert_item(
    _next_id,
    fanhao="NEXT-001",
    ed2k=_next_ed2k,
    javdb_url=_next_javdb,
    status="queued_submit",
    decision={"source": "repost", "watermark": "none"},
)
_fc_seq, _tr_seq, _st_seq = _make_sht_reject_client()
_orig_create_tr_seq = tg_submitter._manager.create_transport  # noqa: SLF001
_orig_tg_ready_seq = ltx_submit_pipeline._tg_ready
try:
    tg_submitter._manager.create_transport = lambda _cfg: _tr_seq  # noqa: SLF001
    ltx_submit_pipeline._tg_ready = lambda _cfg: True
    _t_seq1 = ltx_submit_pipeline._worker_tick()
    _t_seq2 = ltx_submit_pipeline._worker_tick()
    _it_miab = ltx_submit_store.get_item(_miab_id)
    _it_next = ltx_submit_store.get_item(_next_id)
    _paused_seq, _ = ltx_submit_store.is_paused()
    check(
        "流水线遇到 98T [Jansa-LTX] 拒绝后记为 skipped_98t 并顺畅完成下一条投稿",
        _t_seq1 is True
        and _t_seq2 is True
        and not _paused_seq
        and _st_seq["panel_returned"] is True
        and _it_miab["status"] == "skipped_98t"
        and _it_next["status"] == "submitted",
        (_t_seq1, _t_seq2, _paused_seq, _it_miab, _it_next),
    )
finally:
    tg_submitter._manager.create_transport = _orig_create_tr_seq  # noqa: SLF001
    ltx_submit_pipeline._tg_ready = _orig_tg_ready_seq
ltx_submit_store.delete_item(_miab_id, clear_fanhao=True)
ltx_submit_store.delete_item(_next_id, clear_fanhao=True)

# ===========================================================================
print("\n=== G. HTML / JS / CSS 与红线校验 ===")
html = open(os.path.join(BASE, "app", "templates", "index.html"), "r", encoding="utf-8").read()
js_main = open(os.path.join(BASE, "app", "static", "js", "app.js"), "r", encoding="utf-8").read()
js_sub = open(os.path.join(BASE, "app", "static", "js", "ltx_submit.js"), "r", encoding="utf-8").read()
css = open(os.path.join(BASE, "app", "static", "css", "app.css"), "r", encoding="utf-8").read()

check("版本号已升至 9.46.0", BASE_VERSION == "9.46.0", BASE_VERSION)
check("HTML 含 Bot 超时、最大获取链接数与色花堂配置", 'id="ltxs-bot-timeout"' in html and 'id="ltxs-javdb-max-links"' in html and 'id="ltxs-sht-base"' in html and 'id="ltxs-sht-cookie"' in html and 'id="ltxs-sht-test-btn"' in html and 'id="ltxs-javdb-pages"' not in html)
check("ltx_submit.js 含新配置与色花堂审图控件", "BOT_REPLY_TIMEOUT" in js_sub and "JAVDB_MAX_LINKS" in js_sub and "SEHUATANG_COOKIE" in js_sub and "submit_98t" in js_sub and "js-copy-ed2k" in js_sub and "js-sub-type" in js_sub and "js-sht-url" in js_sub)
check("HTML 含每日离线上限输入框与徽章", 'id="ltxs-daily-offline-limit"' in html and 'id="ltxs-offline-daily-badge"' in html)
check("ltx_submit.js 含 DAILY_OFFLINE_LIMIT 读写", "DAILY_OFFLINE_LIMIT" in js_sub and "ltxs-daily-offline-limit" in js_sub)
check("HTML 含最小文件大小输入框", 'id="ltxs-min-size-gb"' in html)
check("ltx_submit.js 含 MIN_SIZE_GB 读写", "MIN_SIZE_GB" in js_sub and "ltxs-min-size-gb" in js_sub)
check("HTML 保持恰有 3 个 class=\"progress\"", html.count('class="progress"') == 3, html.count('class="progress"'))
check("HTML 含频道投稿子页签与面板", 'data-ltx-tab="submit"' in html and 'data-ltx-pane="submit"' in html)
check("HTML 频道投稿队列含 card-fill、清空按钮与弹窗选项", "ltx-submit-queue-card" in html and 'id="ltxs-clear-btn"' in html and 'id="ltxs-clear-modal"' in html and 'id="ltxs-clear-fanhao"' in html and 'id="ltxs-fanhao-badge"' in html)
check("HTML 含已记录番号管理弹窗与按钮", 'id="ltxs-fanhao-modal"' in html and 'id="ltxs-fanhao-manage-btn"' in html and 'id="ltxs-fh-add-btn"' in html and 'id="ltxs-fh-search"' in html)
check("HTML 投稿配置所有数字输入框 min=0", all(tok in html for tok in ('id="ltxs-bot-timeout" min="0"', 'id="ltxs-offline-wait" min="0"', 'id="ltxs-javdb-max-links" min="0"', 'id="ltxs-daily-limit" min="0"', 'id="ltxs-daily-offline-limit" min="0"')))
check("ltx_submit.js 含搜98堂新开标签页、输入即保存、插队标签与番号管理弹窗", 'target="_blank"' in js_sub and "buildSehuatangSearchUrl" in js_sub and "/sehuatang_url" in js_sub and "is-priority" in js_sub and "/api/ltx/submit/fanhao_records" in js_sub and "numVal(" in js_sub)
check("HTML 日志标签含独立频道投稿按钮", 'data-cat="submit"' in html)
check("HTML 投稿配置含模式选择与 VLM 配置", 'id="ltxs-submit-mode"' in html and 'id="ltxs-vlm-base"' in html and 'id="ltxs-inspector-test-btn"' in html)
check("HTML 引入 ltx_submit.js", "js/ltx_submit.js" in html)
check("app.js switchLtxTab 支持 submit", 'name === "submit"' in js_main and "window.LtxSubmit" in js_main)
check("CSS 含频道投稿撑满布局、搜索框修复与高密度列表样式", ".ltx-submit-grid" in css and ".ltx-submit-card" in css and ".ltx-submit-list" in css and ".ltx-submit-row" in css and ".ltx-search-wrap .ltx-search" in css and '.ltx-pane[data-ltx-pane="submit"]' in css)
check("ltx_submit.js 含列表渲染、删除按钮、停止巡检与清空番号记录逻辑", "renderListRow" in js_sub and "clear_fanhao" in js_sub and "/api/ltx/submit/items/clear" in js_sub and "/api/ltx/submit/crawl/stop" in js_sub and "停止巡检" in js_sub)
check(
    "index.html 与 ltx_submit.js 已移除暂停/恢复按钮与接口",
    "ltxs-pause-btn" not in html
    and "ltxs-pause-btn" not in js_sub
    and "/api/ltx/submit/pause" not in js_sub
    and "/api/ltx/submit/resume" not in js_sub,
)

# ===========================================================================
print("\n=== H. v9.42.0 六项增强专项回归 ===")
# 1) 「24 小时」防误熔断 + _trip_circuit 详细原因
check("仅适用于发布超过 24 小时的非新资源 不误熔断", tg_submitter.detect_risk_or_ban("⚠️ 仅适用于发布超过 24 小时的非新资源，暂时无法立即发布。") == "")
check("核对投稿番号标题含 24 小时 不误熔断", tg_submitter.detect_risk_or_ban("📋 核对投稿番号\n来源：色花堂\n番号: TEST-001\n影片: 24 小时密着") == "")
check("账号已被限制 24 小时 正确命中熔断", bool(tg_submitter.detect_risk_or_ban("❌ 您的账号已被限制 24 小时，请稍后再试。")))
ltx_submit_store.set_paused(False, "")
_full_risk = tg_submitter._trip_circuit("命中限制", stage="ED2K查重", fanhao="RISK-001", raw_text="账号已被限制 24 小时", buttons=["返回"])  # noqa: SLF001
_p_on, _p_reason = ltx_submit_store.is_paused()
check("_trip_circuit 写入步骤、番号与 Bot 原文", _p_on and "ED2K查重" in _p_reason and "RISK-001" in _p_reason and "账号已被限制 24 小时" in _p_reason and _full_risk == _p_reason, _p_reason)
ltx_submit_store.set_paused(False, "")

# 2) 已记录番号仅 3 类 + GET/POST/DELETE API
ltx_submit_store.clear_state()
ltx_submit_store.upsert_item("A0" * 16, fanhao="FH-COL", status="collected")
ltx_submit_store.upsert_item("A1" * 16, fanhao="FH-FAIL", status="failed", error="err")
ltx_submit_store.upsert_item("A2" * 16, fanhao="FH-98T", status="skipped_98t")
ltx_submit_store.upsert_item("A3" * 16, fanhao="FH-IGN", status="ignored")
ltx_submit_store.upsert_item("A4" * 16, fanhao="FH-SUB", status="submitted")
ltx_submit_store.upsert_item("A5" * 16, fanhao="FH-DUP", status="skipped_dup", javdb_id="JdDup", error="频道已收录")
check(
    "fanhao_records 仅记录 submitted 与 skipped_dup",
    ltx_submit_store.is_fanhao_acquired("FH-SUB")
    and ltx_submit_store.is_fanhao_acquired("FH-DUP")
    and not ltx_submit_store.is_fanhao_acquired("FH-COL")
    and not ltx_submit_store.is_fanhao_acquired("FH-FAIL")
    and not ltx_submit_store.is_fanhao_acquired("FH-98T")
    and not ltx_submit_store.is_fanhao_acquired("FH-IGN"),
    ltx_submit_store.fanhao_stats(),
)
_r_fh_add = client.post("/api/ltx/submit/fanhao_records", json={"fanhao": "MAN-001, man-002", "detail": "已手动投过"})
check("POST /api/ltx/submit/fanhao_records 批量手动标记", _r_fh_add.status_code == 200 and (_r_fh_add.get_json() or {}).get("count") == 2, _r_fh_add.get_json())
_r_fh_list = client.get("/api/ltx/submit/fanhao_records?reason_type=manual&q=MAN-001")
_fh_list_j = _r_fh_list.get_json() or {}
check(
    "GET /api/ltx/submit/fanhao_records 搜索与原因筛选",
    _r_fh_list.status_code == 200
    and _fh_list_j.get("total") == 1
    and _fh_list_j["records"][0]["reason_label"] == "手动标记"
    and _fh_list_j["records"][0]["reason_detail"] == "已手动投过",
    _fh_list_j,
)
ltx_submit_store.mark_javdb_seen("JdDup")
_r_fh_del = client.delete("/api/ltx/submit/fanhao_records/FH-DUP")
check(
    "DELETE /api/ltx/submit/fanhao_records/<fh> 剔除并清理 seen_javdb",
    _r_fh_del.status_code == 200 and not ltx_submit_store.is_fanhao_acquired("FH-DUP") and not ltx_submit_store.is_javdb_seen("JdDup"),
    _r_fh_del.get_json(),
)

# 3) 色花堂链接手动输入即保存 + status 返回 sehuatang_base
_sht_save_id = "B1" * 16
ltx_submit_store.upsert_item(_sht_save_id, fanhao="SHT-999", status="ready_review", error="色花堂未找到")
_r_sht_save = client.post(f"/api/ltx/submit/items/{_sht_save_id}/sehuatang_url", json={"sehuatang_url": "https://www.sehuatang.net/forum.php?mod=viewthread&tid=12345"})
_sht_saved_it = (_r_sht_save.get_json() or {}).get("item") or {}
check(
    "POST sehuatang_url 即时保存并清空旧色花堂错误",
    _r_sht_save.status_code == 200
    and _sht_saved_it.get("sehuatang_url") == "https://www.sehuatang.net/forum.php?mod=viewthread&tid=12345"
    and _sht_saved_it.get("error") == "",
    _sht_saved_it,
)
_r_st_base = client.get("/api/ltx/submit/status")
check("GET /api/ltx/submit/status 包含 sehuatang_base", bool((_r_st_base.get_json() or {}).get("sehuatang_base")))

# 4) 待审核投稿插队模式
ltx_submit_store.clear_state()
ltx_submit_store.upsert_item("C0" * 16, fanhao="AUTO-1", status="queued_submit", priority=0, queued_at=100.0)
ltx_submit_store.upsert_item("C1" * 16, fanhao="REV-1", status="ready_review", javdb_url="https://javdb.com/v/R1", ed2k="ed2k://|file|REV-1.mp4|1000|" + "C1" * 16 + "|/")
ltx_submit_store.upsert_item("C2" * 16, fanhao="REV-2", status="ready_review", javdb_url="https://javdb.com/v/R2", ed2k="ed2k://|file|REV-2.mp4|1000|" + "C2" * 16 + "|/")
client.post(f"/api/ltx/submit/items/{'C1' * 16}/decide", json={"action": "submit_none"})
client.post(f"/api/ltx/submit/items/{'C2' * 16}/decide", json={"action": "submit_none"})
_p1 = ltx_submit_store.pop_next_by_status("queued_submit")
check("待审核提交插队优先于普通队列", bool(_p1 and _p1["fanhao"] == "REV-1" and int(_p1.get("priority") or 0) == 1), _p1)
ltx_submit_store.update_item("C1" * 16, status="submitted")
_p2 = ltx_submit_store.pop_next_by_status("queued_submit")
check("多条插队按先后顺序执行", bool(_p2 and _p2["fanhao"] == "REV-2"), _p2)
ltx_submit_store.update_item("C2" * 16, status="submitted")
_p3 = ltx_submit_store.pop_next_by_status("queued_submit")
check("插队清空后恢复普通队列", bool(_p3 and _p3["fanhao"] == "AUTO-1"), _p3)

# 5) 所有数字配置 0 = 不限制
_zero_cfg = ltx_submit_store.normalize_submit_config({
    "BOT_REPLY_TIMEOUT": 0,
    "OFFLINE_WAIT_SECONDS": 0,
    "JAVDB_MAX_LINKS": 0,
    "MIN_SIZE_GB": 0,
    "STEP_DELAY_MIN": 0,
    "STEP_DELAY_MAX": 0,
    "SUBMIT_GAP_SEC": 0,
    "DAILY_LIMIT": 0,
    "DAILY_OFFLINE_LIMIT": 0,
})
check(
    "所有数字配置项 0 均保留为 0",
    all(_zero_cfg[k] == 0 for k in (
        "BOT_REPLY_TIMEOUT", "OFFLINE_WAIT_SECONDS", "JAVDB_MAX_LINKS",
        "MIN_SIZE_GB", "STEP_DELAY_MIN", "STEP_DELAY_MAX",
        "SUBMIT_GAP_SEC", "DAILY_LIMIT", "DAILY_OFFLINE_LIMIT",
    )),
    _zero_cfg,
)
check("DAILY_LIMIT=0 时不触发每日上限", ltx_submit_store.is_daily_limit_reached(_zero_cfg)[0] is False)
check("BOT_REPLY_TIMEOUT=0 时 _resolve_bot_timeout 返回 0.0", tg_submitter._resolve_bot_timeout(_zero_cfg) == 0.0)  # noqa: SLF001
_zero_sess = javdb_crawler.JavDBCrawlSession(_zero_cfg, session=_MockSkipSess())
check("JAVDB_MAX_LINKS=0 时 JavDBCrawlSession.max_links 为 0", _zero_sess.max_links == 0)

# 6) 9.44.2 手动提交与手动重试不受投稿配置限制（绕过 DAILY_LIMIT / DAILY_OFFLINE_LIMIT / SUBMIT_GAP_SEC）
ltx_submit_store.clear_state()
ltx_submit_store.save_submit_config({
    "ENABLED": True,
    "JAVDB_CRON": "",
    "SUBMIT_MODE": "auto",
    "DRY_RUN": True,
    "TG_API_ID": "123",
    "TG_API_HASH": "hash",
    "TG_BOT_USERNAME": "bot",
    "CD2_BASE": "http://127.0.0.1:19798",
    "CD2_OFFLINE_DIR": "/115open/tmp",
    "CD2_TOKEN": "tok",
    "DAILY_LIMIT": 1,
    "DAILY_OFFLINE_LIMIT": 1,
    "SUBMIT_GAP_SEC": 600,
})
ltx_submit_store.inc_daily_submitted()
ltx_submit_store.inc_daily_offlined()
import time as _time  # noqa: E402
ltx_submit_pipeline._set_runtime(last_submit_at=_time.time())  # noqa: SLF001

_man_events = []
_orig_sub_m = tg_submitter.submit_item_with_bot
_orig_chk_m = tg_submitter.check_item_with_bot
_orig_tg_ready_m = ltx_submit_pipeline._tg_ready
_orig_cd2_ready_m = ltx_submit_pipeline._cd2_ready
_orig_cd2_cli_m = cd2_client.client_from_config
_orig_find_m = frame_probe.find_offline_file
_orig_probe_m = frame_probe.probe_video
_orig_extract_m = frame_probe.extract_frames
_orig_cleanup_m = frame_probe.cleanup_temp_file
_orig_inspect_m = frame_inspector.inspect_item_frames
try:
    ltx_submit_pipeline._tg_ready = lambda _cfg: True
    ltx_submit_pipeline._cd2_ready = lambda _cfg: True
    tg_submitter.check_item_with_bot = lambda it, _cfg: (_man_events.append(("check", it["fanhao"])), {"ok": True, "can_submit": True, "bot_reply": "ok"})[1]
    tg_submitter.submit_item_with_bot = lambda it, _cfg: (_man_events.append(("submit", it["fanhao"])), {"ok": True, "status": "submitted", "dry_run": True})[1]

    class _MockManCD2:
        def add_offline_files(self, *a, **kw):
            return {"success": True}

    cd2_client.client_from_config = lambda _cfg: _MockManCD2()
    frame_probe.find_offline_file = lambda **kw: (os.path.join(MOUNT_DIR, "115open", "tmp", "v.mp4"), "")
    frame_probe.probe_video = lambda _p: ({"width": 1920, "height": 1080, "fps": 30.0, "duration": 60.0, "is_4k": False, "is_60fps": False, "has_cn_sub_stream": False}, "")
    frame_probe.extract_frames = lambda _p, _d, duration=0.0: (["frame_1.jpg"], ["corner_tl.jpg"], "")
    frame_probe.cleanup_temp_file = lambda *a, **kw: (True, "local")
    frame_inspector.inspect_item_frames = lambda *a, **kw: {"ok": True, "engine": "ocr", "has_98t_watermark": False, "has_other_watermark": False, "has_chinese_subtitle": False, "confidence": "high", "summary": "ok"}

    # 自动条目在已达上限且冷却中仍被阻断
    ltx_submit_store.upsert_item("E0" * 16, fanhao="AUTO-BLK", status="queued_submit", manual_override=False)
    _t_auto_blk = ltx_submit_pipeline._worker_tick()
    check("自动条目达 DAILY_LIMIT 与冷却时仍被阻断", _t_auto_blk is False and _man_events == [], (_t_auto_blk, _man_events))

    # 手动审图 submit_none：绕过 DAILY_LIMIT 与 SUBMIT_GAP_SEC，完成后复位 manual_override
    _m_id1 = "E1" * 16
    ltx_submit_store.upsert_item(
        _m_id1,
        fanhao="MAN-SUB1",
        status="ready_review",
        javdb_url="https://javdb.com/v/M1",
        ed2k="ed2k://|file|MAN-SUB1.mp4|1000|" + _m_id1 + "|/",
    )
    _r_m1 = client.post(f"/api/ltx/submit/items/{_m_id1}/decide", json={"action": "submit_none"})
    _m1_after_dec = ltx_submit_store.get_item(_m_id1)
    _t_m1 = ltx_submit_pipeline._worker_tick()
    _m1_done = ltx_submit_store.get_item(_m_id1)
    check(
        "手动 submit_none 绕过 DAILY_LIMIT 与 SUBMIT_GAP_SEC 并复位 manual_override",
        _r_m1.status_code == 200
        and _m1_after_dec.get("manual_override") is True
        and _t_m1 is True
        and ("submit", "MAN-SUB1") in _man_events
        and _m1_done.get("status") == "submitted"
        and _m1_done.get("manual_override") is False,
        (_m1_after_dec, _t_m1, _man_events, _m1_done),
    )

    # 手动审图 submit_98t：同样绕过限制
    _m_id2 = "E2" * 16
    ltx_submit_store.upsert_item(
        _m_id2,
        fanhao="MAN-98T",
        status="ready_review",
        sehuatang_url="https://www.sehuatang.net/forum.php?mod=viewthread&tid=55555",
        ed2k="ed2k://|file|MAN-98T.mp4|1000|" + _m_id2 + "|/",
    )
    _r_m2 = client.post(f"/api/ltx/submit/items/{_m_id2}/decide", json={"action": "submit_98t"})
    _t_m2 = ltx_submit_pipeline._worker_tick()
    _m2_done = ltx_submit_store.get_item(_m_id2)
    check(
        "手动 submit_98t 绕过 DAILY_LIMIT 与 SUBMIT_GAP_SEC",
        _r_m2.status_code == 200
        and _t_m2 is True
        and ("submit", "MAN-98T") in _man_events
        and _m2_done.get("status") == "submitted"
        and _m2_done.get("manual_override") is False,
        (_t_m2, _man_events, _m2_done),
    )

    # 手动重试（直接回到 queued_submit）
    _m_id3 = "E3" * 16
    ltx_submit_store.upsert_item(
        _m_id3,
        fanhao="MAN-RTQ",
        status="failed",
        decision={"watermark": "none", "source": "repost"},
        ed2k="ed2k://|file|MAN-RTQ.mp4|1000|" + _m_id3 + "|/",
    )
    _r_m3 = client.post(f"/api/ltx/submit/items/{_m_id3}/retry", json={})
    _t_m3 = ltx_submit_pipeline._worker_tick()
    _m3_done = ltx_submit_store.get_item(_m_id3)
    check(
        "手动 retry(queued_submit) 绕过 DAILY_LIMIT 与 SUBMIT_GAP_SEC",
        _r_m3.status_code == 200
        and _t_m3 is True
        and ("submit", "MAN-RTQ") in _man_events
        and _m3_done.get("status") == "submitted"
        and _m3_done.get("manual_override") is False,
        (_t_m3, _man_events, _m3_done),
    )

    # 手动重试全链路（collected -> need_preview -> queued_submit -> submitted），绕过 DAILY_OFFLINE_LIMIT + DAILY_LIMIT + SUBMIT_GAP_SEC
    _man_events.clear()
    _m_id4 = "E4" * 16
    ltx_submit_store.upsert_item(
        _m_id4,
        fanhao="MAN-FULL",
        status="failed",
        ed2k="ed2k://|file|MAN-FULL.mp4|1000|" + _m_id4 + "|/",
    )
    _r_m4 = client.post(f"/api/ltx/submit/items/{_m_id4}/retry", json={"stage": "collected"})
    _t4_1 = ltx_submit_pipeline._worker_tick()  # collected -> need_preview
    _t4_2 = ltx_submit_pipeline._worker_tick()  # need_preview -> queued_submit
    _t4_3 = ltx_submit_pipeline._worker_tick()  # queued_submit -> submitted
    _m4_done = ltx_submit_store.get_item(_m_id4)
    check(
        "手动 retry(collected) 全链路绕过离线上限、投稿上限与冷却间隔",
        _r_m4.status_code == 200
        and _t4_1 is True
        and _t4_2 is True
        and _t4_3 is True
        and _man_events == [("check", "MAN-FULL"), ("submit", "MAN-FULL")]
        and _m4_done.get("status") == "submitted"
        and _m4_done.get("manual_override") is False,
        (_t4_1, _t4_2, _t4_3, _man_events, _m4_done),
    )

    # 确认普通 collected / need_preview 条目仍被 DAILY_OFFLINE_LIMIT 阻断
    ltx_submit_store.upsert_item("E5" * 16, fanhao="AUTO-OFF-BLK", status="need_preview", manual_override=False)
    _man_events.clear()
    _t_auto_off_blk = ltx_submit_pipeline._worker_tick()
    check("无手动直通条目时自动条目仍受 DAILY_LIMIT / DAILY_OFFLINE_LIMIT 限制", _t_auto_off_blk is False and _man_events == [], (_t_auto_off_blk, _man_events))
finally:
    tg_submitter.submit_item_with_bot = _orig_sub_m
    tg_submitter.check_item_with_bot = _orig_chk_m
    ltx_submit_pipeline._tg_ready = _orig_tg_ready_m
    ltx_submit_pipeline._cd2_ready = _orig_cd2_ready_m
    cd2_client.client_from_config = _orig_cd2_cli_m
    frame_probe.find_offline_file = _orig_find_m
    frame_probe.probe_video = _orig_probe_m
    frame_probe.extract_frames = _orig_extract_m
    frame_probe.cleanup_temp_file = _orig_cleanup_m
    frame_inspector.inspect_item_frames = _orig_inspect_m
    ltx_submit_pipeline._set_runtime(last_submit_at=0.0)  # noqa: SLF001
    client.post("/api/ltx/submit/config", json={"DAILY_OFFLINE_LIMIT": 0, "ENABLED": False, "JAVDB_CRON": ""})

node_bin = shutil.which("node") or r"C:\Users\zhang\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\node\bin\node.exe"
if node_bin and (os.path.exists(node_bin) or shutil.which(node_bin)):
    for jpath in (
        os.path.join(BASE, "app", "static", "js", "app.js"),
        os.path.join(BASE, "app", "static", "js", "ltx_submit.js"),
    ):
        proc = subprocess.run([node_bin, "--check", jpath], capture_output=True, text=True)
        check(f"node --check {os.path.basename(jpath)}", proc.returncode == 0, proc.stderr)
else:
    check("node 可用（跳过语法检查）", True)

print("\n" + "=" * 50)
print(f"结果: {PASS} 通过, {FAIL} 失败")
print("=" * 50)
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if FAIL else 0)
