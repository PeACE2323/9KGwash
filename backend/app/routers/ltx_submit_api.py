"""LTX 频道投稿 API（/api/ltx/submit/*）。"""

from __future__ import annotations

import os
import re
import time

from flask import Blueprint, Response, jsonify, request

from .. import config as app_config
from ..logging_setup import categorized
from ..services import (
    cd2_client,
    frame_inspector,
    javdb_crawler,
    ltx_submit_pipeline,
    ltx_submit_store,
    sehuatang_client,
    tg_submitter,
)

bp = Blueprint("ltx_submit_api", __name__, url_prefix="/api/ltx/submit")
logger = categorized("submit")

_ITEM_ID_RE = re.compile(r"^[0-9A-Fa-f]{16,64}$")
_FRAME_FILE_RE = re.compile(r"^(?:frame_\d+|corner_(?:tl|tr|bl|br))\.jpg$")


def _merged_creds_from_request(data: dict) -> dict:
    """用请求体覆盖当前配置（打码或留空的敏感字段沿用原值）。"""
    cur = ltx_submit_store.current_submit_config()
    merged = dict(cur)
    for key in (
        "TG_API_ID",
        "TG_API_HASH",
        "TG_BOT_USERNAME",
        "PROXY_URL",
        "CD2_BASE",
        "CD2_USER",
        "CD2_PASS",
        "CD2_TOKEN",
        "CD2_OFFLINE_DIR",
        "JAVDB_BASE",
        "JAVDB_COOKIE",
        "SEHUATANG_BASE",
        "SEHUATANG_COOKIE",
        "VLM_API_BASE",
        "VLM_API_KEY",
        "VLM_MODEL",
    ):
        if key not in data:
            continue
        raw = data.get(key)
        if raw is None:
            continue
        text = str(raw)
        if key in ltx_submit_store.SECRET_KEYS and (text == "" or text.startswith("*")):
            continue
        merged[key] = text
    return merged


# ---------------------------------------------------------------------------
# 配置与状态
# ---------------------------------------------------------------------------
@bp.route("/config", methods=["GET"])
def get_config():
    cfg = ltx_submit_store.current_submit_config()
    mount_dir = cd2_client.resolve_mount_dir(app_config.mount_base_path(), cfg.get("CD2_OFFLINE_DIR") or "")
    return jsonify(
        {
            "ok": True,
            "config": ltx_submit_store.masked_config(),
            "mount_base": app_config.mount_base_path(),
            "resolved_mount_dir": mount_dir,
            "scheduler": ltx_submit_store.scheduler_status(),
            "tg": tg_submitter.get_auth_snapshot(),
            "worker": ltx_submit_pipeline.worker_status(),
        }
    )


@bp.route("/config", methods=["POST"])
def save_config():
    data = request.get_json(silent=True) or {}
    merged = _merged_creds_from_request(data)
    for key in (
        "ENABLED",
        "DRY_RUN",
        "SUBMIT_MODE",
        "AUTO_CLEAN_OFFLINE",
        "OFFLINE_WAIT_SECONDS",
        "BOT_REPLY_TIMEOUT",
        "JAVDB_ENTRY_URLS",
        "JAVDB_MAX_LINKS",
        "JAVDB_CRON",
        "EXCLUDE_KEYWORDS",
        "MIN_SIZE_GB",
        "STEP_DELAY_MIN",
        "STEP_DELAY_MAX",
        "SUBMIT_GAP_SEC",
        "DAILY_LIMIT",
        "DAILY_OFFLINE_LIMIT",
    ):
        if key in data:
            merged[key] = data[key]

    ok, res = ltx_submit_store.save_submit_config(merged)
    if not ok:
        return jsonify({"ok": False, "error": res}), 400

    mount_dir = cd2_client.resolve_mount_dir(app_config.mount_base_path(), res.get("CD2_OFFLINE_DIR") or "")
    min_sz = f"{res['MIN_SIZE_GB']:g}GB" if res.get("MIN_SIZE_GB") else "不限"
    bot_to = f"{res['BOT_REPLY_TIMEOUT']}s" if res.get("BOT_REPLY_TIMEOUT") else "不限"
    off_to = f"{res['OFFLINE_WAIT_SECONDS']}s" if res.get("OFFLINE_WAIT_SECONDS") else "不限"
    max_lk = f"{res['JAVDB_MAX_LINKS']}条" if res.get("JAVDB_MAX_LINKS") else "不限"
    day_lim = f"{res['DAILY_LIMIT']}" if res.get("DAILY_LIMIT") else "不限"
    off_lim = f"{res['DAILY_OFFLINE_LIMIT']}" if res.get("DAILY_OFFLINE_LIMIT") else "不限"
    gap_txt = f"{res['SUBMIT_GAP_SEC']}s" if res.get("SUBMIT_GAP_SEC") else "不限"
    logger.info(
        f"📮 [投稿] 配置已保存：模式={'全自动' if res.get('SUBMIT_MODE') == 'auto' else '手动'}，"
        f"定时={'启用' if res.get('ENABLED') else '关闭'}，"
        f"演练={'是' if res.get('DRY_RUN') else '否'}，"
        f"Bot超时={bot_to}，离线等待={off_to}，"
        f"最大获取链接={max_lk}，最小体积={min_sz}，"
        f"投稿间隔={gap_txt}，每日投稿上限={day_lim}，每日离线上限={off_lim}，"
        f"CD2离线目录={res.get('CD2_OFFLINE_DIR') or '未设置'}，"
        f"代理={ltx_submit_store.mask_proxy_url(res.get('PROXY_URL') or '') or '无'}。"
    )
    ltx_submit_pipeline.wake_worker()
    return jsonify(
        {
            "ok": True,
            "config": ltx_submit_store.masked_config(),
            "resolved_mount_dir": mount_dir,
            "scheduler": ltx_submit_store.scheduler_status(),
        }
    )


@bp.route("/status", methods=["GET"])
def status():
    cfg = ltx_submit_store.current_submit_config()
    probe_tg = request.args.get("probe_tg") == "1"
    tg_state = tg_submitter.get_auth_status(cfg) if probe_tg else tg_submitter.get_auth_snapshot()
    return jsonify(
        {
            "ok": True,
            "counts": ltx_submit_store.counts(),
            "fanhao_stats": ltx_submit_store.fanhao_stats(),
            "worker": ltx_submit_pipeline.worker_status(),
            "scheduler": ltx_submit_store.scheduler_status(),
            "tg": tg_state,
            "dry_run": bool(cfg.get("DRY_RUN", True)),
            "submit_mode": str(cfg.get("SUBMIT_MODE") or "manual"),
            "enabled": bool(cfg.get("ENABLED", False)),
            "sehuatang_base": str(cfg.get("SEHUATANG_BASE") or "https://www.sehuatang.net"),
            "cd2_configured": bool(
                cfg.get("CD2_BASE")
                and cfg.get("CD2_OFFLINE_DIR")
                and (cfg.get("CD2_TOKEN") or (cfg.get("CD2_USER") and cfg.get("CD2_PASS")))
            ),
            "resolved_mount_dir": cd2_client.resolve_mount_dir(
                app_config.mount_base_path(), cfg.get("CD2_OFFLINE_DIR") or ""
            ),
        }
    )


def _persist_tg_creds_from_request(data: dict) -> dict:
    """合并请求体中的 TG 凭据，并把非空变更自动持久化到 ltx_submit.json。"""
    merged = _merged_creds_from_request(data)
    cur = ltx_submit_store.current_submit_config()
    to_save = dict(cur)
    changed = False
    for key in ("TG_API_ID", "TG_API_HASH", "TG_BOT_USERNAME", "PROXY_URL"):
        val = str(merged.get(key) or "").strip()
        if not val:
            continue
        if key == "TG_API_ID" and not val.isdigit():
            continue
        if val != str(cur.get(key) or "").strip():
            to_save[key] = val
            changed = True
    if changed:
        ok, res = ltx_submit_store.save_submit_config(to_save)
        if not ok:
            logger.warning(f"📮 [投稿] 自动保存 TG 登录配置失败: {res}")
    return merged


# ---------------------------------------------------------------------------
# Telegram 登录控制
# ---------------------------------------------------------------------------
@bp.route("/tg/qr", methods=["POST"])
def tg_qr():
    data = request.get_json(silent=True) or {}
    cfg = _persist_tg_creds_from_request(data)
    ok, res = tg_submitter.start_qr_login(cfg)
    if not ok:
        return jsonify({"ok": False, "error": res}), 400
    return jsonify({"ok": True, "tg": res})


@bp.route("/tg/phone", methods=["POST"])
def tg_phone():
    data = request.get_json(silent=True) or {}
    cfg = _persist_tg_creds_from_request(data)
    phone = str(data.get("phone") or "").strip()
    ok, res = tg_submitter.start_phone_login(cfg, phone)
    if not ok:
        return jsonify({"ok": False, "error": res}), 400
    return jsonify({"ok": True, "tg": res})


@bp.route("/tg/code", methods=["POST"])
def tg_code():
    data = request.get_json(silent=True) or {}
    cfg = _persist_tg_creds_from_request(data)
    code = str(data.get("code") or "").strip()
    ok, res = tg_submitter.verify_phone_code(cfg, code)
    if not ok:
        return jsonify({"ok": False, "error": res}), 400
    return jsonify({"ok": True, "tg": res})


@bp.route("/tg/2fa", methods=["POST"])
def tg_2fa():
    data = request.get_json(silent=True) or {}
    cfg = _persist_tg_creds_from_request(data)
    password = str(data.get("password") or "")
    ok, res = tg_submitter.verify_2fa(cfg, password)
    if not ok:
        return jsonify({"ok": False, "error": res}), 400
    return jsonify({"ok": True, "tg": res})


@bp.route("/tg/logout", methods=["POST"])
def tg_logout():
    ok, res = tg_submitter.logout()
    if not ok:
        return jsonify({"ok": False, "error": res}), 400
    return jsonify({"ok": True, "tg": res})


# ---------------------------------------------------------------------------
# CD2 连接与挂载目录自检
# ---------------------------------------------------------------------------
@bp.route("/cd2/test", methods=["POST"])
def cd2_test():
    data = request.get_json(silent=True) or {}
    cfg = _merged_creds_from_request(data)
    res = cd2_client.test_cd2_and_mount(cfg)
    return jsonify({"ok": bool(res.get("ok")), "result": res, "error": res.get("error") or ""})


@bp.route("/inspector/test", methods=["POST"])
def inspector_test():
    data = request.get_json(silent=True) or {}
    cfg = _merged_creds_from_request(data)
    res = frame_inspector.test_inspector(cfg)
    return jsonify({"ok": bool(res.get("ok")), "result": res, "error": res.get("error") or ""})


@bp.route("/sehuatang/test", methods=["POST"])
def sehuatang_test():
    data = request.get_json(silent=True) or {}
    cfg = _merged_creds_from_request(data)
    kw = str(data.get("keyword") or "SSIS-559").strip() or "SSIS-559"
    res = sehuatang_client.test_sehuatang(cfg, keyword=kw)
    return jsonify({"ok": bool(res.get("ok")), "result": res, "error": res.get("error") or ""})


# ---------------------------------------------------------------------------
# JavDB 巡检 / 手动补录
# ---------------------------------------------------------------------------
@bp.route("/crawl", methods=["POST"])
def crawl():
    data = request.get_json(silent=True) or {}
    force = bool(data.get("force", False))
    restart = bool(data.get("restart", False))
    max_links = data.get("max_links")
    if max_links is not None:
        try:
            max_links = int(max_links)
        except (TypeError, ValueError):
            max_links = None
    ok, err = ltx_submit_pipeline.trigger_crawl_async(force=force, max_links=max_links, restart=restart)
    if not ok:
        return jsonify({"ok": False, "error": err}), 409
    return jsonify({"ok": True, "worker": ltx_submit_pipeline.worker_status()})


@bp.route("/crawl/stop", methods=["POST"])
def crawl_stop():
    ok, err = ltx_submit_pipeline.stop_crawl("用户手动停止巡检")
    if not ok:
        return jsonify({"ok": False, "error": err}), 409
    return jsonify({"ok": True, "worker": ltx_submit_pipeline.worker_status()})


@bp.route("/import_url", methods=["POST"])
def import_url():
    data = request.get_json(silent=True) or {}
    url = str(data.get("url") or "").strip()
    if not url:
        return jsonify({"ok": False, "error": "请输入 JavDB 详情页链接"}), 400
    cfg = ltx_submit_store.current_submit_config()
    res = javdb_crawler.crawl_single_url(cfg, url)
    if not res.get("ok"):
        return jsonify({"ok": False, "error": res.get("error") or "导入失败"}), 400
    if res.get("added"):
        if ltx_submit_store.is_paused()[0]:
            ltx_submit_store.set_paused(False, "")
            logger.info("📮 [投稿] 手动补录链接已自动解除熔断暂停状态。")
        ltx_submit_pipeline.wake_worker()
    return jsonify(res)


# ---------------------------------------------------------------------------
# 审图队列与操作
# ---------------------------------------------------------------------------
@bp.route("/items", methods=["GET"])
def items():
    status_q = request.args.get("status", "")
    search_q = request.args.get("q", "")
    try:
        page = int(request.args.get("page", 1))
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = int(request.args.get("page_size", 24))
    except (TypeError, ValueError):
        page_size = 24
    data = ltx_submit_store.list_items(status=status_q, search=search_q, page=page, page_size=page_size)
    return jsonify({"ok": True, **data})


@bp.route("/frame/<item_id>/<filename>", methods=["GET"])
def frame(item_id: str, filename: str):
    if not _ITEM_ID_RE.fullmatch(item_id or ""):
        return Response("bad id", status=400)
    if not _FRAME_FILE_RE.fullmatch(filename or ""):
        return Response("bad filename", status=400)
    key = item_id.upper()
    base = os.path.realpath(ltx_submit_store.SUBMIT_FRAMES_DIR)
    target = os.path.realpath(os.path.join(ltx_submit_store.SUBMIT_FRAMES_DIR, key, filename))
    if not target.startswith(base + os.sep) or not os.path.isfile(target):
        return Response("not found", status=404)
    try:
        with open(target, "rb") as f:
            raw = f.read()
    except OSError:
        return Response("read error", status=500)
    return Response(raw, status=200, mimetype="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


@bp.route("/items/<item_id>/search_sehuatang", methods=["POST"])
def search_sehuatang(item_id: str):
    item = ltx_submit_store.get_item(item_id)
    if not item:
        return jsonify({"ok": False, "error": "条目不存在"}), 404
    fh = str(item.get("fanhao") or "").strip()
    if not fh:
        return jsonify({"ok": False, "error": "当前条目缺少番号，无法搜索色花堂"}), 400
    cfg = ltx_submit_store.current_submit_config()
    res = sehuatang_client.find_matching_thread(fh, int(item.get("size") or 0), cfg)
    if res.get("ok") and res.get("matched") and res.get("url"):
        updated = ltx_submit_store.update_item(
            item_id,
            sehuatang_url=res["url"],
            sehuatang_title=res.get("title") or "",
            sehuatang_info=res,
            decision={"source": "sehuatang", "watermark": "98t", "sehuatang_url": res["url"]},
            error="",
        )
        return jsonify({"ok": True, "result": res, "item": updated})
    updated = ltx_submit_store.update_item(item_id, sehuatang_info=res)
    return jsonify({"ok": bool(res.get("ok")), "result": res, "item": updated, "error": res.get("error") or ""})


@bp.route("/items/<item_id>/sehuatang_url", methods=["POST"])
def save_sehuatang_url(item_id: str):
    item = ltx_submit_store.get_item(item_id)
    if not item:
        return jsonify({"ok": False, "error": "条目不存在"}), 404
    data = request.get_json(silent=True) or {}
    sht_url = str(data.get("sehuatang_url") or "").strip()[:500]
    old_url = str(item.get("sehuatang_url") or "").strip()
    update_fields: dict = {
        "sehuatang_url": sht_url,
        "decision": {"sehuatang_url": sht_url},
    }
    if sht_url != old_url:
        update_fields["sehuatang_title"] = ""
    if sht_url and "色花堂" in str(item.get("error") or ""):
        update_fields["error"] = ""
    updated = ltx_submit_store.update_item(item_id, **update_fields)
    fh = item.get("fanhao") or item_id[:8]
    logger.info(f"📮 [投稿] {fh} 已手动保存色花堂帖子链接：{sht_url or '(已清空)'}")
    return jsonify({"ok": True, "item": updated, "sehuatang_url": sht_url})


@bp.route("/items/<item_id>/decide", methods=["POST"])
def decide(item_id: str):
    item = ltx_submit_store.get_item(item_id)
    if not item:
        return jsonify({"ok": False, "error": "条目不存在"}), 404
    data = request.get_json(silent=True) or {}
    action = str(data.get("action") or "").strip().lower()
    prev_dec = item.get("decision") or {}
    is_4k = bool(data.get("is_4k", prev_dec.get("is_4k", False)))
    is_60fps = bool(data.get("is_60fps", prev_dec.get("is_60fps", False)))
    sub_type = str(data.get("sub_type") or prev_dec.get("sub_type") or "").strip().lower()
    if sub_type not in ("none", "hard", "soft"):
        if bool(data.get("is_cn_sub", prev_dec.get("is_cn_sub", False))):
            sub_type = "soft" if (item.get("probe") or {}).get("has_cn_sub_stream") else "hard"
        else:
            sub_type = "none"
    is_cn_sub = sub_type in ("hard", "soft") or bool(data.get("is_cn_sub", False))
    remark = str(data.get("remark") or "").strip()[:120]
    custom_wm = str(data.get("custom_watermark") or "").strip()[:60]
    sht_url = str(data.get("sehuatang_url") or prev_dec.get("sehuatang_url") or item.get("sehuatang_url") or "").strip()

    now_ts = time.time()
    fh_label = item.get("fanhao") or item_id[:8]
    if action == "submit_none":
        updated = ltx_submit_store.update_item(
            item_id,
            status="queued_submit",
            priority=1,
            manual_override=True,
            queued_at=now_ts,
            decision={
                "source": "repost",
                "watermark": "none",
                "custom_watermark": "",
                "sehuatang_url": "",
                "sub_type": sub_type,
                "is_4k": is_4k,
                "is_60fps": is_60fps,
                "is_cn_sub": is_cn_sub,
                "remark": remark,
            },
            frames=[],
            corners=[],
            error="",
        )
        ltx_submit_store.remove_frames_dir(item_id)
        logger.info(f"📮 [投稿] {fh_label} 人工审核通过（无水印），已插队加入投稿队列。")
        if ltx_submit_store.is_paused()[0]:
            ltx_submit_store.set_paused(False, "")
            logger.info("📮 [投稿] 人工审图提交已自动解除熔断暂停状态。")
        ltx_submit_pipeline.wake_worker()
    elif action == "submit_custom":
        if not custom_wm:
            return jsonify({"ok": False, "error": "请填写自定义水印文字"}), 400
        updated = ltx_submit_store.update_item(
            item_id,
            status="queued_submit",
            priority=1,
            manual_override=True,
            queued_at=now_ts,
            decision={
                "source": "repost",
                "watermark": "custom",
                "custom_watermark": custom_wm,
                "sehuatang_url": "",
                "sub_type": sub_type,
                "is_4k": is_4k,
                "is_60fps": is_60fps,
                "is_cn_sub": is_cn_sub,
                "remark": remark,
            },
            frames=[],
            corners=[],
            error="",
        )
        ltx_submit_store.remove_frames_dir(item_id)
        logger.info(f"📮 [投稿] {fh_label} 人工审核通过（自定义水印={custom_wm}），已插队加入投稿队列。")
        if ltx_submit_store.is_paused()[0]:
            ltx_submit_store.set_paused(False, "")
            logger.info("📮 [投稿] 人工审图提交已自动解除熔断暂停状态。")
        ltx_submit_pipeline.wake_worker()
    elif action == "submit_98t":
        sht_title = str(item.get("sehuatang_title") or "")
        sht_info = item.get("sehuatang_info") or {}
        if not sht_url:
            fh = str(item.get("fanhao") or "").strip()
            if fh:
                cfg = ltx_submit_store.current_submit_config()
                sht_res = sehuatang_client.find_matching_thread(fh, int(item.get("size") or 0), cfg)
                sht_info = sht_res
                if sht_res.get("ok") and sht_res.get("matched") and sht_res.get("url"):
                    sht_url = str(sht_res["url"]).strip()
                    sht_title = str(sht_res.get("title") or "").strip()
        if not sht_url:
            err_msg = str(sht_info.get("error") or "请先填入色花堂帖子链接或点击搜98堂")
            return jsonify({"ok": False, "error": err_msg}), 400
        updated = ltx_submit_store.update_item(
            item_id,
            status="queued_submit",
            priority=1,
            manual_override=True,
            queued_at=now_ts,
            sehuatang_url=sht_url,
            sehuatang_title=sht_title,
            sehuatang_info=sht_info,
            decision={
                "source": "sehuatang",
                "watermark": "98t",
                "custom_watermark": "",
                "sehuatang_url": sht_url,
                "sub_type": sub_type,
                "is_4k": is_4k,
                "is_60fps": is_60fps,
                "is_cn_sub": is_cn_sub,
                "remark": remark,
            },
            frames=[],
            corners=[],
            error="",
        )
        ltx_submit_store.remove_frames_dir(item_id)
        logger.info(f"📮 [投稿] {fh_label} 人工审核通过（98T色花堂），已插队加入投稿队列。")
        if ltx_submit_store.is_paused()[0]:
            ltx_submit_store.set_paused(False, "")
            logger.info("📮 [投稿] 人工审图提交已自动解除熔断暂停状态。")
        ltx_submit_pipeline.wake_worker()
    elif action == "skip_98t":
        updated = ltx_submit_store.update_item(
            item_id,
            status="skipped_98t",
            priority=0,
            manual_override=False,
            decision={
                "watermark": "98t",
                "sub_type": sub_type,
                "is_4k": is_4k,
                "is_60fps": is_60fps,
                "is_cn_sub": is_cn_sub,
                "remark": remark,
            },
            frames=[],
            corners=[],
            error="人工标记含 98T 水印，已跳过",
        )
        ltx_submit_store.remove_frames_dir(item_id)
        ltx_submit_pipeline.wake_worker()
    elif action == "ignore":
        updated = ltx_submit_store.update_item(
            item_id,
            status="ignored",
            priority=0,
            manual_override=False,
            frames=[],
            corners=[],
            error="人工忽略",
        )
        ltx_submit_store.remove_frames_dir(item_id)
        ltx_submit_pipeline.wake_worker()
    else:
        return jsonify({"ok": False, "error": f"不支持的操作: {action}"}), 400

    return jsonify(
        {
            "ok": True,
            "item": updated,
            "counts": ltx_submit_store.counts(),
            "fanhao_stats": ltx_submit_store.fanhao_stats(),
        }
    )


@bp.route("/items/<item_id>/retry", methods=["POST"])
def retry(item_id: str):
    item = ltx_submit_store.get_item(item_id)
    if not item:
        return jsonify({"ok": False, "error": "条目不存在"}), 404
    data = request.get_json(silent=True) or {}
    target = str(data.get("stage") or "").strip().lower()
    if target not in ("collected", "need_preview", "ready_review", "queued_submit"):
        dec = item.get("decision") or {}
        if dec.get("watermark") in ("none", "custom") or (
            dec.get("watermark") == "98t" and (dec.get("sehuatang_url") or item.get("sehuatang_url"))
        ):
            target = "queued_submit"
        elif item.get("frames"):
            target = "ready_review"
        elif item.get("bot_check_text"):
            target = "need_preview"
        else:
            target = "collected"
    update_fields = {
        "status": target,
        "error": "",
        "manual_override": True,
        "priority": 1,
    }
    if target == "queued_submit":
        update_fields["queued_at"] = time.time()
    if target == "collected":
        update_fields["bot_check_msg_id"] = 0
        update_fields["bot_check_submit_btn"] = ""
    updated = ltx_submit_store.update_item(item_id, **update_fields)
    if ltx_submit_store.is_paused()[0]:
        ltx_submit_store.set_paused(False, "")
        logger.info("📮 [投稿] 手动重试已自动解除熔断暂停状态。")
    ltx_submit_pipeline.wake_worker()
    return jsonify(
        {
            "ok": True,
            "item": updated,
            "counts": ltx_submit_store.counts(),
            "fanhao_stats": ltx_submit_store.fanhao_stats(),
        }
    )


@bp.route("/items/clear", methods=["POST"])
def clear_items():
    data = request.get_json(silent=True) or {}
    status_q = str(data.get("status") or "").strip().lower()
    search_q = str(data.get("q") or "").strip()
    clear_fanhao = bool(data.get("clear_fanhao", False))
    res = ltx_submit_store.clear_items(status=status_q, search=search_q, clear_fanhao=clear_fanhao)
    scope = status_q or "all"
    extra = f"，同时清空番号记录 {res['cleared_fanhao']} 条" if clear_fanhao else "（保留番号状态记录）"
    logger.info(f"📮 [投稿] 清空记录（范围={scope}，搜索={search_q or '-'}）：删除 {res['deleted']} 条{extra}。")
    ltx_submit_pipeline.wake_worker()
    return jsonify({"ok": True, **res})


@bp.route("/items/<item_id>", methods=["DELETE"])
def remove(item_id: str):
    clear_fanhao = request.args.get("clear_fanhao") in ("1", "true", "True")
    ok = ltx_submit_store.delete_item(item_id, clear_fanhao=clear_fanhao)
    if not ok:
        return jsonify({"ok": False, "error": "条目不存在"}), 404
    ltx_submit_pipeline.wake_worker()
    return jsonify(
        {
            "ok": True,
            "counts": ltx_submit_store.counts(),
            "fanhao_stats": ltx_submit_store.fanhao_stats(),
        }
    )


# ---------------------------------------------------------------------------
# 已记录番号管理（仅投稿成功 / 已存在资源 / 手动标记）
# ---------------------------------------------------------------------------
@bp.route("/fanhao_records", methods=["GET"])
def get_fanhao_records():
    q = request.args.get("q", "")
    reason_type = request.args.get("reason_type", "")
    try:
        page = int(request.args.get("page", 1))
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = int(request.args.get("page_size", 50))
    except (TypeError, ValueError):
        page_size = 50
    data = ltx_submit_store.list_fanhao_records(search=q, reason_type=reason_type, page=page, page_size=page_size)
    return jsonify({"ok": True, **data})


@bp.route("/fanhao_records", methods=["POST"])
def add_fanhao_records():
    data = request.get_json(silent=True) or {}
    raw = data.get("fanhao")
    if raw is None:
        raw = data.get("codes") or ""
    detail = str(data.get("detail") or "").strip()
    res = ltx_submit_store.add_manual_fanhao_records(raw, detail=detail)
    if res["count"] == 0:
        return jsonify({"ok": False, "error": "请输入至少一个有效的番号"}), 400
    logger.info(
        f"📮 [投稿] 手动标记番号：新增 {len(res['added'])} 个，更新 {len(res['updated'])} 个（备注：{detail or '用户手动标记'}）。"
    )
    return jsonify({"ok": True, **res})


@bp.route("/fanhao_records/<fanhao>", methods=["DELETE"])
def delete_fanhao_record(fanhao: str):
    ok, stats = ltx_submit_store.delete_fanhao_record(fanhao)
    if not ok:
        return jsonify({"ok": False, "error": f"未找到番号记录：{fanhao}"}), 404
    logger.info(f"📮 [投稿] 已手动剔除番号记录：{ltx_submit_store.norm_fanhao(fanhao)}")
    return jsonify({"ok": True, "stats": stats})
