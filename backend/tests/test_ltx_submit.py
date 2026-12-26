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
    frame_probe,
    javdb_crawler,
    ltx_submit_store,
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
check("ffprobe 识别 1080p 30帧", p_1080["is_4k"] is False and p_1080["is_60fps"] is False, p_1080)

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

# 写入 submitting 中间态并重加载验证恢复为 failed
ltx_submit_store.upsert_item("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", fanhao="TEST-001", status="submitting")
ltx_submit_store.reset_store()
rec_item = ltx_submit_store.get_item("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
check("进程重启将 submitting 恢复为 failed 防盲投", rec_item is not None and rec_item["status"] == "failed", rec_item)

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
check("POST decide submit_none 入队成功", r_dec.status_code == 200 and (r_dec.get_json() or {})["item"]["status"] == "queued_submit")

r_items = client.get("/api/ltx/submit/items?status=queued")
check("GET /api/ltx/submit/items 按排队筛选", r_items.status_code == 200 and (r_items.get_json() or {})["total"] == 1)

r_pause = client.post("/api/ltx/submit/pause", json={"reason": "测试暂停"})
r_resume = client.post("/api/ltx/submit/resume")
check("pause / resume 接口正常", r_pause.status_code == 200 and r_resume.status_code == 200)

r_del = client.delete(f"/api/ltx/submit/items/{iid}")
check("DELETE 条目并清理帧目录", r_del.status_code == 200 and not os.path.exists(fdir))

# ===========================================================================
print("\n=== G. HTML / JS / CSS 与红线校验 ===")
html = open(os.path.join(BASE, "app", "templates", "index.html"), "r", encoding="utf-8").read()
js_main = open(os.path.join(BASE, "app", "static", "js", "app.js"), "r", encoding="utf-8").read()
js_sub = open(os.path.join(BASE, "app", "static", "js", "ltx_submit.js"), "r", encoding="utf-8").read()
css = open(os.path.join(BASE, "app", "static", "css", "app.css"), "r", encoding="utf-8").read()

check("版本号已升至 9.35.2", BASE_VERSION == "9.35.2", BASE_VERSION)
check("HTML 保持恰有 3 个 class=\"progress\"", html.count('class="progress"') == 3, html.count('class="progress"'))
check("HTML 含频道投稿子页签与面板", 'data-ltx-tab="submit"' in html and 'data-ltx-pane="submit"' in html)
check("HTML 引入 ltx_submit.js", "js/ltx_submit.js" in html)
check("app.js switchLtxTab 支持 submit", 'name === "submit"' in js_main and "window.LtxSubmit" in js_main)
check("CSS 含频道投稿网格样式", ".ltx-submit-grid" in css and ".ltx-submit-card" in css)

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
