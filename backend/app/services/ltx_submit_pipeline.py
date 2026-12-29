"""频道投稿：后台流水线协调器（严格单条串行闭环）。

单后台 Worker 线程按**下游优先**顺序推进状态机，同一时间只闭环处理 1 条记录：
1. ``queued_submit``：优先完成当前待投稿条目并等待 Bot 响应（受 ``DAILY_LIMIT`` / ``SUBMIT_GAP_SEC`` / ``paused`` 保护）；
2. ``need_preview``：调用 CD2 离线到挂载目录 → ``ffprobe`` 探测 4K/60帧/软字幕 → ``ffmpeg`` 抽帧与四角放大
   → 双引擎识图（VLM 优先 + RapidOCR 回退）→
   - 全自动模式（``SUBMIT_MODE=auto``）：检出 98Tang.com 水印直接跳过 ``skipped_98t``；确认无水印自动入队 ``queued_submit``；
     识图失败或不确定安全降级为 ``ready_review``；
   - 手动模式（``SUBMIT_MODE=manual``）：进入 ``ready_review`` 并暂停抓取下一条，等待人工审图拍板；
3. ``collected``：仅在不存在 ``queued_submit`` 与 ``need_preview`` 时，取 1 条调用 TG Bot 查重（含图一自动补发番号查图二）；
4. 手动模式 ``ready_review`` 门禁：存在待人工审核条目时暂停抓取下一条（全自动模式不阻塞，保留在待审列表并继续抓下一条）；
5. JavDB 单步巡检（``_crawl_session.fetch_one``）：仅当前述步骤清空且未暂停、未达今日上限时，获取 1 条新 ED2K 并立刻暂停抓取，待本条闭环处理完再获取下一条。

注意：``ENABLED`` 仅控制后台定时巡检与自动触发；用户在页面手动点审图提交（``queued_submit``）
与手动巡检（``trigger_crawl_async``）不受 ``ENABLED`` 限制，只受 ``paused`` 安全熔断限制。
"""

from __future__ import annotations

import os
import threading
import time

from .. import config as app_config
from ..logging_setup import categorized
from . import (
    cd2_client,
    frame_inspector,
    frame_probe,
    javdb_crawler,
    ltx_submit_store,
    sehuatang_client,
    tg_submitter,
)

logger = categorized("submit")

_worker_lock = threading.Lock()
_worker_thread: threading.Thread | None = None
_wake_event = threading.Event()
_stop_event = threading.Event()

_crawl_lock = threading.Lock()
_crawl_session: javdb_crawler.JavDBCrawlSession | None = None

_status_lock = threading.Lock()
_runtime: dict = {
    "action": "空闲",
    "current_id": "",
    "current_fanhao": "",
    "last_submit_at": 0.0,
    "crawling": False,
    "last_crawl_at": 0.0,
    "last_crawl_result": None,
    "limit_logged_date": "",
    "offline_limit_logged_date": "",
}


def _has_active_crawl() -> bool:
    with _crawl_lock:
        return bool(_crawl_session is not None and not _crawl_session.done)


def _set_runtime(**kwargs) -> None:
    with _status_lock:
        _runtime.update(kwargs)


def worker_status() -> dict:
    with _status_lock:
        snap = dict(_runtime)
    paused, reason = ltx_submit_store.is_paused()
    cfg = ltx_submit_store.current_submit_config()
    limit_hit, submitted_cnt, daily_limit = ltx_submit_store.is_daily_limit_reached(cfg)
    offline_hit, offlined_cnt, offline_limit = ltx_submit_store.is_daily_offline_limit_reached(cfg)
    is_auto = str(cfg.get("SUBMIT_MODE") or "manual").strip().lower() == "auto"
    snap["thread_running"] = bool(_worker_thread and _worker_thread.is_alive())
    snap["crawl_active"] = _has_active_crawl()
    snap["paused"] = paused
    snap["circuit_reason"] = reason
    snap["daily_submitted"] = submitted_cnt
    snap["daily_limit"] = daily_limit
    snap["daily_limit_reached"] = bool(limit_hit)
    snap["auto_stopped_by_limit"] = bool(is_auto and limit_hit)
    snap["daily_offlined"] = offlined_cnt
    snap["daily_offline_limit"] = offline_limit
    snap["daily_offline_limit_reached"] = bool(offline_hit)
    snap["stopped_by_offline_limit"] = bool(offline_hit)
    return snap


def wake_worker() -> None:
    _wake_event.set()


def _tg_ready(cfg: dict) -> bool:
    if not (cfg.get("TG_API_ID") and cfg.get("TG_API_HASH") and cfg.get("TG_BOT_USERNAME")):
        return False
    auth = tg_submitter.get_auth_snapshot()
    return bool(auth.get("authorized")) or bool(auth.get("session_exists"))


def _cd2_ready(cfg: dict) -> bool:
    if not (cfg.get("CD2_BASE") and cfg.get("CD2_OFFLINE_DIR")):
        return False
    return bool(cfg.get("CD2_TOKEN") or (cfg.get("CD2_USER") and cfg.get("CD2_PASS")))


def _process_submit(item: dict, cfg: dict) -> bool:
    is_manual = bool(item.get("manual_override"))
    limit_hit, submitted_cnt, daily_limit = ltx_submit_store.is_daily_limit_reached(cfg)
    if not is_manual and limit_hit:
        _set_runtime(action=f"已达今日上限（{submitted_cnt}/{daily_limit}）", current_id="", current_fanhao="")
        return False

    gap = int(cfg.get("SUBMIT_GAP_SEC") or 0)
    with _status_lock:
        last_at = float(_runtime.get("last_submit_at") or 0.0)
    if not is_manual and gap > 0 and last_at > 0:
        remain = gap - (time.time() - last_at)
        if remain > 0:
            _set_runtime(action=f"投稿冷却中（{int(remain)}s）", current_id="", current_fanhao="")
            _wake_event.wait(min(remain, 2.0))
            return True

    iid = item["id"]
    fh = item.get("fanhao") or iid[:8]
    dec = item.get("decision") or {}
    is_prio = int(item.get("priority") or 0) > 0
    ltx_submit_store.update_item(iid, status="submitting", error="")
    _set_runtime(action=f"正在投稿 {fh}{'（手动直通）' if is_manual else ('（插队）' if is_prio else '')}", current_id=iid, current_fanhao=fh)
    logger.info(
        f"📮 [投稿] {fh} 开始投稿（{'手动直通，跳过限额与间隔' if is_manual else ('插队优先' if is_prio else '普通队列')}，"
        f"来源={dec.get('source') or 'repost'}，水印={dec.get('watermark') or 'none'}，"
        f"字幕={dec.get('sub_type') or 'none'}，4K={bool(dec.get('is_4k'))}，60帧={bool(dec.get('is_60fps'))}）。"
    )

    t0 = time.monotonic()
    res = tg_submitter.submit_item_with_bot(item, cfg)
    elapsed = time.monotonic() - t0
    _set_runtime(last_submit_at=time.time())
    if res.get("ok") and res.get("status") == "submitted":
        ltx_submit_store.update_item(
            iid,
            status="submitted",
            submitted_at=time.time(),
            bot_reply=res.get("bot_reply") or "",
            frames=[],
            corners=[],
            priority=0,
            manual_override=False,
            error="",
        )
        ltx_submit_store.remove_frames_dir(iid)
        new_cnt = ltx_submit_store.inc_daily_submitted()
        logger.info(
            f"📮 [投稿] {fh} 投稿完成（耗时 {elapsed:.1f}s，{'Dry Run' if res.get('dry_run') else '实弹'}"
            f"{'、已点击立即发布' if res.get('published_immediately') else ''}，今日 {new_cnt}/{'不限' if daily_limit <= 0 else daily_limit}）。"
        )
        is_auto = str(cfg.get("SUBMIT_MODE") or "manual").strip().lower() == "auto"
        if is_auto and daily_limit > 0 and new_cnt >= daily_limit:
            today = time.strftime("%Y-%m-%d")
            _set_runtime(
                action=f"已达今日上限（{new_cnt}/{daily_limit}），自动投稿已停止",
                current_id="",
                current_fanhao="",
                limit_logged_date=today,
            )
            logger.info(
                f"📮 [投稿] 已达今日投稿上限（{new_cnt}/{daily_limit}），全自动投稿已自动停止，次日自动恢复（或调高上限保存后继续）。"
            )
    elif res.get("status") == "skipped_dup":
        ltx_submit_store.update_item(
            iid,
            status="skipped_dup",
            frames=[],
            corners=[],
            priority=0,
            manual_override=False,
            error=res.get("reason") or "已被他人抢投",
            bot_reply=res.get("bot_reply") or "",
        )
        ltx_submit_store.remove_frames_dir(iid)
        logger.info(f"📮 [投稿] {fh} 投稿前二次查重跳过（耗时 {elapsed:.1f}s）：{res.get('reason')}")
    elif res.get("status") == "skipped_98t":
        ltx_submit_store.update_item(
            iid,
            status="skipped_98t",
            frames=[],
            corners=[],
            priority=0,
            manual_override=False,
            error=res.get("reason") or "98T 帖子不符合投稿要求",
            bot_reply=res.get("bot_reply") or "",
        )
        ltx_submit_store.remove_frames_dir(iid)
        logger.info(f"📮 [投稿] {fh} 98T 来源不符合要求（耗时 {elapsed:.1f}s），已跳过并继续下一条：{res.get('reason')}")
    else:
        ltx_submit_store.update_item(
            iid,
            status="failed",
            frames=[],
            corners=[],
            priority=0,
            manual_override=False,
            error=res.get("reason") or "投稿失败",
            bot_reply=res.get("bot_reply") or "",
        )
        ltx_submit_store.remove_frames_dir(iid)
        logger.warning(f"📮 [投稿] {fh} 投稿失败（耗时 {elapsed:.1f}s）：{res.get('reason')}")
    return True


def _process_check(item: dict, cfg: dict) -> bool:
    iid = item["id"]
    fh = item.get("fanhao") or iid[:8]
    ltx_submit_store.update_item(iid, status="checking", error="")
    _set_runtime(action=f"正在查重 {fh}", current_id=iid, current_fanhao=fh)
    logger.info(f"📮 [投稿] {fh} 开始向 Bot 查重（id={iid[:12]}，文件={item.get('filename') or '-'}）。")

    t0 = time.monotonic()
    res = tg_submitter.check_item_with_bot(item, cfg)
    elapsed = time.monotonic() - t0
    if res.get("risk"):
        ltx_submit_store.update_item(
            iid,
            status="collected",
            priority=0,
            manual_override=False,
            error=res["risk"],
            bot_reply=res.get("bot_reply") or "",
        )
        return False
    if not res.get("ok"):
        ltx_submit_store.update_item(
            iid,
            status="failed",
            priority=0,
            manual_override=False,
            error=res.get("reason") or "查重失败",
            bot_reply=res.get("bot_reply") or "",
        )
        logger.warning(f"📮 [投稿] {fh} 查重失败（耗时 {elapsed:.1f}s）：{res.get('reason') or '查重失败'}")
        return True
    if res.get("can_submit"):
        ltx_submit_store.update_item(
            iid,
            status="need_preview",
            bot_check_text=res.get("bot_reply") or "",
            bot_check_msg_id=int(res.get("check_msg_id") or 0),
            bot_check_submit_btn=str(res.get("check_submit_btn") or ""),
            error="",
        )
        logger.info(
            f"📮 [投稿] {fh} 查重通过（耗时 {elapsed:.1f}s，msg_id={res.get('check_msg_id') or 0}），加入 CD2 离线抽帧队列。"
        )
    else:
        reason = res.get("reason") or "查重未通过"
        ltx_submit_store.update_item(
            iid,
            status="skipped_dup",
            priority=0,
            manual_override=False,
            bot_check_text=res.get("bot_reply") or "",
            bot_check_msg_id=0,
            bot_check_submit_btn="",
            error=reason,
        )
        jid = str(item.get("javdb_id") or "").strip()
        if jid:
            sib_skipped = ltx_submit_store.skip_sibling_collected_by_javdb(
                jid,
                exclude_id=iid,
                reason=f"同影片首个链接已收录，自动跳过（{reason}）",
            )
            if sib_skipped:
                logger.info(f"📮 [投稿] {fh} 已收录，联动跳过同影片其余 {sib_skipped} 条待查重链接。")
        logger.info(f"📮 [投稿] {fh} 查重跳过（耗时 {elapsed:.1f}s）：{reason}")
    return True


def _process_preview(item: dict, cfg: dict) -> bool:
    is_manual = bool(item.get("manual_override"))
    offline_hit, offlined_cnt, offline_limit = ltx_submit_store.is_daily_offline_limit_reached(cfg)
    if not is_manual and offline_hit:
        _set_runtime(
            action=f"已达今日离线上限（{offlined_cnt}/{offline_limit}），已自动停止巡检",
            current_id="",
            current_fanhao="",
        )
        return False

    iid = item["id"]
    fh = item.get("fanhao") or iid[:8]
    off_dir = str(cfg.get("CD2_OFFLINE_DIR") or "").strip()
    local_dir = cd2_client.resolve_mount_dir(app_config.mount_base_path(), off_dir)
    if not local_dir:
        ltx_submit_store.update_item(
            iid,
            status="failed",
            priority=0,
            manual_override=False,
            error="无法解析 CD2 离线目录对应的本地挂载路径",
        )
        return True

    ltx_submit_store.update_item(iid, status="previewing", error="")
    _set_runtime(action=f"正在离线抽帧 {fh}{'（手动直通）' if is_manual else ''}", current_id=iid, current_fanhao=fh)

    try:
        ed2k_opt = javdb_crawler.optimize_ed2k(item.get("ed2k") or "")
        cli = cd2_client.client_from_config(cfg)
        logger.info(f"📮 [投稿] {fh} 提交 CD2 离线任务：目录={off_dir}，本地挂载={local_dir}，文件={item.get('filename') or '-'}。")
        add_res = cli.add_offline_files(ed2k_opt, off_dir, check_after_secs=5)
        if not add_res.get("success"):
            ltx_submit_store.update_item(
                iid,
                status="failed",
                priority=0,
                manual_override=False,
                error=f"CD2 提交离线失败：{add_res.get('error_message') or '未知错误'}",
            )
            logger.warning(f"📮 [投稿] {fh} CD2 提交离线失败：{add_res.get('error_message') or '未知错误'}")
            return True

        new_offlined = ltx_submit_store.inc_daily_offlined()
        if offline_limit > 0 and new_offlined >= offline_limit:
            if _has_active_crawl():
                stop_crawl(f"已达今日离线上限（{new_offlined}/{offline_limit}），自动结束本轮巡检")
            today = time.strftime("%Y-%m-%d")
            _set_runtime(offline_limit_logged_date=today)
            logger.info(
                f"📮 [投稿] 已达今日离线上限（{new_offlined}/{offline_limit}），离线抽帧与巡检已自动停止，次日自动恢复（或调高上限保存后继续）。"
            )

        raw_wait = cfg.get("OFFLINE_WAIT_SECONDS")
        wait_sec = 180 if raw_wait is None else int(raw_wait)
        local_file, ferr = frame_probe.find_offline_file(
            local_dir=local_dir,
            expected_filename=item.get("filename") or "",
            expected_size=int(item.get("size") or 0),
            fanhao=item.get("fanhao") or "",
            wait_seconds=wait_sec,
            client=cli,
            cd2_offline_dir=off_dir,
            ed2k_url=ed2k_opt,
            stop_event=_stop_event,
        )
        if ferr or not local_file:
            ltx_submit_store.update_item(
                iid,
                status="failed",
                priority=0,
                manual_override=False,
                error=ferr or "未找到离线完成文件",
            )
            logger.warning(f"📮 [投稿] {fh} 未找到离线文件：{ferr or '未找到离线完成文件'}")
            return True

        logger.info(f"📮 [投稿] {fh} 已定位离线文件：{local_file}")
        probe, perr = frame_probe.probe_video(local_file)
        if perr:
            logger.warning(f"📮 [投稿] {fh} ffprobe 探测异常（继续尝试抽帧）：{perr}")
        else:
            logger.info(
                f"📮 [投稿] {fh} ffprobe 结果：{probe.get('width')}x{probe.get('height')}@{probe.get('fps')}fps，"
                f"时长={probe.get('duration')}s，4K={probe.get('is_4k')}，60帧={probe.get('is_60fps')}，软中字={probe.get('has_cn_sub_stream')}。"
            )
        out_dir = os.path.join(ltx_submit_store.SUBMIT_FRAMES_DIR, iid)
        frames, corners, xerr = frame_probe.extract_frames(
            local_file,
            out_dir,
            duration=float(probe.get("duration") or 0.0),
        )
        if cfg.get("AUTO_CLEAN_OFFLINE", True):
            ok_del, how = frame_probe.cleanup_temp_file(local_file, local_dir, client=cli, cd2_offline_dir=off_dir)
            if not ok_del:
                logger.warning(f"📮 [投稿] {fh} 清理临时离线文件失败: {how}")

        if xerr:
            ltx_submit_store.remove_frames_dir(iid)
            ltx_submit_store.update_item(
                iid,
                status="failed",
                priority=0,
                manual_override=False,
                frames=[],
                corners=[],
                error=xerr,
                probe=probe,
            )
            return True

        inspect_res = frame_inspector.inspect_item_frames(
            out_dir,
            frames,
            corners,
            probe=probe,
            filename=item.get("raw_filename") or item.get("filename") or "",
            cfg=cfg,
        )
        is_4k = bool(probe.get("is_4k", False))
        is_60fps = bool(probe.get("is_60fps", False))
        has_soft_sub = bool(inspect_res.get("has_soft_subtitle", probe.get("has_cn_sub_stream", False)))
        has_hard_sub = bool(inspect_res.get("has_hard_subtitle", inspect_res.get("has_chinese_subtitle", False)))
        is_cn_sub = bool(has_soft_sub or has_hard_sub or inspect_res.get("has_chinese_subtitle", False))
        sub_type = "soft" if has_soft_sub else ("hard" if has_hard_sub else "none")
        submit_mode = str(cfg.get("SUBMIT_MODE") or "manual").strip().lower()
        summary = str(inspect_res.get("summary") or "")

        if inspect_res.get("ok") and inspect_res.get("has_98t_watermark"):
            item_size = int(item.get("size") or 0)
            sht = sehuatang_client.find_matching_thread(fh, item_size, cfg)
            sht_url = str(sht.get("url") or "").strip() if sht.get("ok") and sht.get("matched") else ""
            sht_title = str(sht.get("title") or "").strip() if sht_url else ""
            if submit_mode == "auto":
                if sht_url:
                    ltx_submit_store.update_item(
                        iid,
                        status="queued_submit",
                        priority=1 if is_manual else 0,
                        manual_override=is_manual,
                        queued_at=time.time(),
                        frames=[],
                        corners=[],
                        probe=probe,
                        inspect=inspect_res,
                        sehuatang_url=sht_url,
                        sehuatang_title=sht_title,
                        sehuatang_info=sht,
                        decision={
                            "source": "sehuatang",
                            "watermark": "98t",
                            "custom_watermark": "",
                            "sehuatang_url": sht_url,
                            "sub_type": sub_type,
                            "is_4k": is_4k,
                            "is_60fps": is_60fps,
                            "is_cn_sub": is_cn_sub,
                            "remark": "",
                        },
                        error="",
                    )
                    ltx_submit_store.remove_frames_dir(iid)
                    logger.info(
                        f"📮 [投稿] {fh} 检出 98T 水印，已匹配色花堂帖子（{sht.get('matched_size') or '-'}）：{sht_url}，自动入队投稿。"
                    )
                    return True

                sht_reason = str(sht.get("error") or "未找到同文件大小的色花堂帖子")
                ltx_submit_store.update_item(
                    iid,
                    status="ready_review",
                    priority=0,
                    manual_override=False,
                    frames=frames,
                    corners=corners,
                    probe=probe,
                    inspect=inspect_res,
                    sehuatang_url="",
                    sehuatang_title="",
                    sehuatang_info=sht,
                    decision={
                        "source": "sehuatang",
                        "watermark": "98t",
                        "custom_watermark": "",
                        "sehuatang_url": "",
                        "sub_type": sub_type,
                        "is_4k": is_4k,
                        "is_60fps": is_60fps,
                        "is_cn_sub": is_cn_sub,
                    },
                    error=f"检出 98T 水印，但色花堂匹配失败已转待审核：{sht_reason}",
                )
                logger.warning(f"📮 [投稿] {fh} 检出 98T 水印，色花堂未匹配（{sht_reason}），已降级为待审核。")
                return True

            # 手动模式检出 98T 水印：预搜色花堂后转待审核
            manual_err = "" if sht_url else f"检出 98T 水印：{sht.get('error') or '未匹配到同文件大小帖子'}"
            ltx_submit_store.update_item(
                iid,
                status="ready_review",
                priority=0,
                manual_override=False,
                frames=frames,
                corners=corners,
                probe=probe,
                inspect=inspect_res,
                sehuatang_url=sht_url,
                sehuatang_title=sht_title,
                sehuatang_info=sht,
                decision={
                    "source": "sehuatang",
                    "watermark": "98t",
                    "sehuatang_url": sht_url,
                    "sub_type": sub_type,
                    "is_4k": is_4k,
                    "is_60fps": is_60fps,
                    "is_cn_sub": is_cn_sub,
                },
                error=manual_err,
            )
            logger.info(
                f"📮 [投稿] {fh} 抽帧检出 98T 水印（色花堂匹配={'成功' if sht_url else '未匹配'}），等待人工审核。"
            )
            return True

        if submit_mode == "auto":
            conf = str(inspect_res.get("confidence") or "low").lower()
            if (
                inspect_res.get("ok")
                and conf in ("high", "medium")
                and not inspect_res.get("has_other_watermark", False)
            ):
                ltx_submit_store.update_item(
                    iid,
                    status="queued_submit",
                    priority=1 if is_manual else 0,
                    manual_override=is_manual,
                    queued_at=time.time(),
                    frames=[],
                    corners=[],
                    probe=probe,
                    inspect=inspect_res,
                    decision={
                        "source": "repost",
                        "watermark": "none",
                        "custom_watermark": "",
                        "sehuatang_url": "",
                        "sub_type": sub_type,
                        "is_4k": is_4k,
                        "is_60fps": is_60fps,
                        "is_cn_sub": is_cn_sub,
                        "remark": "",
                    },
                    error="",
                )
                ltx_submit_store.remove_frames_dir(iid)
                logger.info(
                    f"📮 [投稿] {fh} 全自动识图确认无 98T 水印（字幕={sub_type}, 4K={is_4k}, 60帧={is_60fps}），"
                    f"已加入投稿队列等待 Bot 完成。"
                )
                return True

            reason = str(inspect_res.get("reason") or ("存在其他未知水印" if inspect_res.get("has_other_watermark") else "置信度不足"))
            ltx_submit_store.update_item(
                iid,
                status="ready_review",
                priority=0,
                manual_override=False,
                frames=frames,
                corners=corners,
                probe=probe,
                inspect=inspect_res,
                decision={
                    "source": "repost",
                    "watermark": "",
                    "sub_type": sub_type,
                    "is_4k": is_4k,
                    "is_60fps": is_60fps,
                    "is_cn_sub": is_cn_sub,
                },
                error=f"自动识图不确定，已转人工审核：{reason}",
            )
            logger.warning(f"📮 [投稿] {fh} 全自动识图不确定（{reason}），已安全降级为待人工审核。")
            return True

        ltx_submit_store.update_item(
            iid,
            status="ready_review",
            priority=0,
            manual_override=False,
            frames=frames,
            corners=corners,
            probe=probe,
            inspect=inspect_res,
            decision={
                "source": "repost",
                "sub_type": sub_type,
                "is_4k": is_4k,
                "is_60fps": is_60fps,
                "is_cn_sub": is_cn_sub,
            },
            error="",
        )
        logger.info(
            f"📮 [投稿] {fh} 抽帧完成（{len(frames)} 帧，4K={is_4k}, 60帧={is_60fps}, 字幕={sub_type}），"
            f"等待人工审核。{summary}"
        )
    except Exception as e:  # noqa: BLE001
        logger.exception(f"📮 [投稿] {fh} 离线抽帧异常: {e}")
        ltx_submit_store.remove_frames_dir(iid)
        ltx_submit_store.update_item(
            iid,
            status="failed",
            priority=0,
            manual_override=False,
            frames=[],
            corners=[],
            error=f"离线抽帧异常: {e}",
        )
    return True


def _run_manual_override_step(cfg: dict) -> bool | None:
    """优先推进带有 ``manual_override=True`` 的手动提交/重试条目，绕过每日限额与间隔冷却。"""
    nxt_submit = ltx_submit_store.pop_next_by_status("queued_submit", manual_only=True)
    if nxt_submit:
        if cfg.get("DRY_RUN", True) or _tg_ready(cfg):
            return _process_submit(nxt_submit, cfg)
        _set_runtime(action="等待 Telegram 登录后投稿", current_id="", current_fanhao="")
        return False

    nxt_prev = ltx_submit_store.pop_next_by_status("need_preview", manual_only=True)
    if nxt_prev:
        if _cd2_ready(cfg):
            return _process_preview(nxt_prev, cfg)
        _set_runtime(action="等待 CloudDrive2 配置后离线抽帧", current_id="", current_fanhao="")
        return False

    nxt_check = ltx_submit_store.pop_next_by_status("collected", manual_only=True)
    if nxt_check:
        if _tg_ready(cfg):
            return _process_check(nxt_check, cfg)
        _set_runtime(action="等待 Telegram 登录后查重", current_id="", current_fanhao="")
        return False

    return None


def _worker_tick() -> bool:
    global _crawl_session
    paused, reason = ltx_submit_store.is_paused()
    if paused:
        _set_runtime(action=f"已风控熔断停止：{reason or '触发保护'}", current_id="", current_fanhao="")
        return False

    cfg = ltx_submit_store.current_submit_config()
    is_auto = str(cfg.get("SUBMIT_MODE") or "manual").strip().lower() == "auto"
    limit_hit, submitted_cnt, daily_limit = ltx_submit_store.is_daily_limit_reached(cfg)
    if is_auto and limit_hit:
        if _has_active_crawl():
            stop_crawl("已达今日投稿上限，自动结束本轮巡检")
        manual_res = _run_manual_override_step(cfg)
        if manual_res is not None:
            return manual_res
        today = time.strftime("%Y-%m-%d")
        with _status_lock:
            logged_date = str(_runtime.get("limit_logged_date") or "")
        if logged_date != today:
            _set_runtime(limit_logged_date=today)
            logger.info(
                f"📮 [投稿] 已达今日投稿上限（{submitted_cnt}/{daily_limit}），全自动投稿已自动停止，次日自动恢复（或调高上限保存后继续）。"
            )
        _set_runtime(
            action=f"已达今日上限（{submitted_cnt}/{daily_limit}），自动投稿已停止",
            current_id="",
            current_fanhao="",
        )
        return False
    if not limit_hit:
        _set_runtime(limit_logged_date="")

    # 0) 手动提交 / 手动重试直通：不受每日投稿上限、每日离线上限与投稿间隔冷却限制
    manual_res = _run_manual_override_step(cfg)
    if manual_res is not None:
        return manual_res

    # 1) 严格下游优先：先消化 queued_submit（未完成前绝不越级查重或抓取下一条）
    nxt_submit = ltx_submit_store.pop_next_by_status("queued_submit")
    if nxt_submit:
        if cfg.get("DRY_RUN", True) or _tg_ready(cfg):
            return _process_submit(nxt_submit, cfg)
        _set_runtime(action="等待 Telegram 登录后投稿", current_id="", current_fanhao="")
        return False

    # 1.5) 每日离线上限（手动与全自动模式均生效）：已入队投稿仍可完成，但停止后续离线/查重/巡检
    offline_hit, offlined_cnt, offline_limit = ltx_submit_store.is_daily_offline_limit_reached(cfg)
    if offline_hit:
        if _has_active_crawl():
            stop_crawl(f"已达今日离线上限（{offlined_cnt}/{offline_limit}），自动结束本轮巡检")
        today = time.strftime("%Y-%m-%d")
        with _status_lock:
            logged_off_date = str(_runtime.get("offline_limit_logged_date") or "")
        if logged_off_date != today:
            _set_runtime(offline_limit_logged_date=today)
            logger.info(
                f"📮 [投稿] 已达今日离线上限（{offlined_cnt}/{offline_limit}），离线抽帧与巡检已自动停止，次日自动恢复（或调高上限保存后继续）。"
            )
        _set_runtime(
            action=f"已达今日离线上限（{offlined_cnt}/{offline_limit}），已自动停止巡检",
            current_id="",
            current_fanhao="",
        )
        return False
    _set_runtime(offline_limit_logged_date="")

    # 2) 再消化 need_preview（完成转存、抽帧、识图后再查重或抓取下一条）
    nxt_prev = ltx_submit_store.pop_next_by_status("need_preview")
    if nxt_prev:
        if _cd2_ready(cfg):
            return _process_preview(nxt_prev, cfg)
        _set_runtime(action="等待 CloudDrive2 配置后离线抽帧", current_id="", current_fanhao="")
        return False

    # 3) 仅当前面两条流水线清空时，才取 1 条 collected 向 Bot 查重
    nxt_check = ltx_submit_store.pop_next_by_status("collected")
    if nxt_check:
        if not _tg_ready(cfg):
            _set_runtime(action="等待 Telegram 登录后查重", current_id="", current_fanhao="")
            return False
        return _process_check(nxt_check, cfg)

    # 4) 手动模式下存在待人工审核条目时暂停抓取下一条（全自动模式不阻塞，保留在待审列表继续抓下一条）
    if not is_auto:
        nxt_review = ltx_submit_store.pop_next_by_status("ready_review")
        if nxt_review:
            fh = nxt_review.get("fanhao") or nxt_review["id"][:8]
            tip = f"等待人工审核 {fh}（审完后获取下一条）" if _has_active_crawl() else f"等待人工审核 {fh}"
            _set_runtime(action=tip, current_id=nxt_review["id"], current_fanhao=fh)
            return False

    # 5) 仅当前面步骤全部清空且存在活跃巡检游标时，才向 JavDB 获取下 1 条 ED2K 链接
    with _crawl_lock:
        sess = _crawl_session if (_crawl_session is not None and not _crawl_session.done) else None
    if sess is not None:
        if limit_hit:
            _set_runtime(
                action=f"已达今日上限（{submitted_cnt}/{daily_limit}），暂停获取新链接",
                current_id="",
                current_fanhao="",
            )
            return False
        _set_runtime(crawling=True, action="正在从 JavDB 获取下一条链接…", current_id="", current_fanhao="")
        res: dict | None = None
        try:
            res = sess.fetch_one(cfg)
            return bool(res.get("step_added"))
        except Exception as e:  # noqa: BLE001
            res = {"ok": False, "error": str(e), "added": sess.added, "step_added": 0, "done": True}
            sess.cancel()
            logger.error(f"📮 [投稿] JavDB 巡检异常: {e}")
            return False
        finally:
            with _crawl_lock:
                if _crawl_session is sess and sess.done:
                    _crawl_session = None
            _set_runtime(
                crawling=False,
                last_crawl_at=time.time(),
                last_crawl_result=res,
                action="空闲" if not (res and res.get("step_added")) else f"已获取 {res.get('fanhao') or '新链接'}",
            )

    _set_runtime(action="空闲", current_id="", current_fanhao="")
    return False


def _worker_loop() -> None:
    if os.environ.get("XIBAN_PRINT_BANNER", "1") != "0":
        logger.info("📮 [投稿] 流水线 Worker 线程已启动。")
    while not _stop_event.is_set():
        did = False
        try:
            did = _worker_tick()
        except Exception as e:  # noqa: BLE001
            logger.exception(f"📮 [投稿] Worker 异常: {e}")
        if not did:
            _wake_event.wait(3.0)
            _wake_event.clear()
    if os.environ.get("XIBAN_PRINT_BANNER", "1") != "0":
        logger.info("📮 [投稿] 流水线 Worker 线程已停止。")


def start_worker() -> None:
    global _worker_thread
    with _worker_lock:
        if _worker_thread and _worker_thread.is_alive():
            return
        _stop_event.clear()
        _worker_thread = threading.Thread(target=_worker_loop, name="ltx-submit-worker", daemon=True)
        _worker_thread.start()


def stop_worker() -> None:
    _stop_event.set()
    _wake_event.set()


def trigger_crawl_async(
    force: bool = False,
    max_links: int | None = None,
    *,
    restart: bool = False,
    session=None,
) -> tuple[bool, str]:
    """挂起单步 JavDB 巡检游标并唤醒单 Worker 严格串行推进（抓 1 条 → 处理完 → 再抓下 1 条）。"""
    global _crawl_session
    paused, _reason = ltx_submit_store.is_paused()
    if paused:
        ltx_submit_store.set_paused(False, "")
        logger.info("📮 [投稿] 已通过立即巡检解除熔断暂停状态，继续执行巡检。")
    cfg = ltx_submit_store.current_submit_config()
    offline_hit, offlined_cnt, offline_limit = ltx_submit_store.is_daily_offline_limit_reached(cfg)
    if offline_hit:
        return False, f"已达今日离线上限（{offlined_cnt}/{offline_limit}），请次日再巡检或调高上限"
    with _crawl_lock:
        if _crawl_session is not None and not _crawl_session.done:
            if not restart:
                return False, "已有巡检任务正在运行（单条串行处理中）"
            _crawl_session.cancel()
            logger.info("📮 [投稿] 取消未完成的旧巡检游标，从入口第 1 页重新开始巡检。")
        _crawl_session = javdb_crawler.JavDBCrawlSession(
            cfg,
            force=force,
            max_links=max_links,
            session=session,
        )
    wake_worker()
    return True, ""


def stop_crawl(reason: str = "用户手动停止巡检") -> tuple[bool, str]:
    """停止当前活跃的 JavDB 单步巡检轮次（不影响队列中已有条目）。"""
    global _crawl_session
    with _crawl_lock:
        sess = _crawl_session
        if sess is None or sess.done:
            _crawl_session = None
            return False, "当前没有正在进行的巡检任务"
        sess.cancel()
        _crawl_session = None
    summary = sess.summary()
    summary["stopped"] = True
    summary["stop_reason"] = str(reason or "").strip()
    _set_runtime(last_crawl_at=time.time(), last_crawl_result=summary, crawling=False)
    logger.info(f"📮 [投稿] {reason}（本轮已新增 ED2K {summary.get('added') or 0} 条）。")
    wake_worker()
    return True, ""
