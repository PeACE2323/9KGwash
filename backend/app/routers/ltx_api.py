"""LTX 洗版 API。"""

from __future__ import annotations

import threading
import time

from flask import Blueprint, Response, jsonify, request

from ..logging_setup import categorized
from ..services import ltx, ltx_store, ltxlib_client, progress

bp = Blueprint("ltx_api", __name__, url_prefix="/api/ltx")

logger = categorized("ltx")
emby_logger = categorized("emby")

# 同一时间只允许一个扫描任务在跑（Emby/avdb 都是自家服务，没必要并发）
_job_lock = threading.Lock()
_job: dict = {
    "running": False,
    "stopping": False,
    "library_id": "",
    "library_name": "",
    "started_at": 0,
    "trigger": "",
    "result": None,
}

# 独立的 Emby 媒体库同步任务状态（与 LTX 扫描任务锁、进度条完全隔离）
_refresh_lock = threading.Lock()
_refresh_job: dict = {
    "running": False,
    "started_at": 0,
    "finished_at": 0,
    "phase": "",
    "current": 0,
    "total": 0,
    "detail": "",
    "result": None,
}


def _norm_mode(raw) -> str:
    """``full`` 全量（重扫整库） / ``incr`` 增量（只看状态里没有的新条目）。"""
    text = str(raw or "").strip().lower()
    return "incr" if text in ("incr", "incremental", "delta", "增量") else "full"


def _job_worker(
    lib_id: str,
    trigger: str,
    dry_run: bool | None,
    mode: str = "full",
    auto_submit: bool | None = None,
) -> None:
    try:
        res = ltx.run_library_task(
            lib_id, trigger=trigger, dry_run=dry_run, mode=mode, auto_submit=auto_submit
        )
    except Exception as e:  # noqa: BLE001
        logger.error(f"🧩 [LTX] 扫描任务异常: {e}")
        res = {"ok": False, "error": str(e), "library_id": lib_id}
        progress.finish("ltx", ok=False, message=str(e))
    finally:
        # 兜底：任何分支漏了 finish 都不至于让进度条永远卡在 running
        if progress.is_running("ltx"):
            progress.finish(
                "ltx",
                ok=bool(res.get("ok")) if "res" in locals() else False,
                message=(res.get("error") or "") if ("res" in locals() and res.get("ok") is False) else "",
            )
        ltx.clear_scan_stop()
        with _job_lock:
            _job.update(
                {
                    "running": False,
                    "stopping": False,
                    "result": res if "res" in locals() else {"ok": False, "error": "任务异常中断", "library_id": lib_id},
                    "finished_at": time.time(),
                }
            )


def _start_job(
    lib_id: str,
    trigger: str,
    dry_run: bool | None,
    mode: str = "full",
    auto_submit: bool | None = None,
) -> tuple[bool, str]:
    with _job_lock:
        if _job.get("running"):
            return False, "已有扫描任务正在运行"
        lib = ltx_store.find_library(lib_id)
        if not lib:
            return False, f"媒体库 {lib_id} 不存在"
        ltx.clear_scan_stop()
        _job.update(
            {
                "running": True,
                "stopping": False,
                "library_id": lib_id,
                "library_name": lib.get("name") or lib_id,
                "started_at": time.time(),
                "finished_at": 0,
                "trigger": trigger,
                "mode": mode,
                "result": None,
            }
        )
    t = threading.Thread(
        target=_job_worker,
        args=(lib_id, trigger, dry_run, mode, auto_submit),
        name="ltx-scan",
        daemon=True,
    )
    t.start()
    return True, ""


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
@bp.route("/config", methods=["GET"])
def get_config():
    cfg = ltx_store.current_ltx_config()
    return jsonify(
        {
            "ok": True,
            "config": ltx_store.masked_config(),
            "scheduler": ltx_store.scheduler_status(),
            "defaults": {
                "judge_modes": list(ltx_store.JUDGE_MODES),
                "default_judge": ltx_store.DEFAULT_JUDGE,
                "mark_keywords": ltx_store.DEFAULT_LTX_CONFIG["MARK_KEYWORDS"],
                "sections": ltx_store.DEFAULT_LTX_CONFIG["SECTIONS"],
                "source_sites": ltx_store.DEFAULT_LTX_CONFIG["SOURCE_SITES"],
                "site_priority": ltx_store.DEFAULT_LTX_CONFIG["SITE_PRIORITY"],
                "cron_examples": [
                    "0 3 * * *",
                    "*/30 * * * *",
                    "0 */6 * * *",
                    "0 4 * * 1",
                ],
            },
            "has_token": bool(cfg.get("AVDB_TOKEN")),
            "has_key": bool(cfg.get("EMBY_KEY")),
            "has_ltxlib_cookie": bool(cfg.get("LTXLIB_COOKIE")),
            "ltxlib_cookie_info": ltxlib_client.parse_cookie_info(str(cfg.get("LTXLIB_COOKIE") or "")),
            "ltxlib_cd2_source": ltxlib_client.resolve_cd2_config(cfg)[1],
            "ltxlib_proxy_source": ltxlib_client.resolve_proxy_config(cfg)[1],
            "refresh": ltx_store.refresh_result(),
            "refresh_job": _refresh_job_snapshot(),
        }
    )


_SECRET_CONFIG_KEYS = (
    "EMBY_KEY",
    "AVDB_TOKEN",
    "AVDB_PASS",
    "LTXLIB_COOKIE",
    "LTXLIB_CD2_PASS",
    "LTXLIB_CD2_TOKEN",
)


@bp.route("/config", methods=["POST"])
def save_config():
    data = request.get_json(silent=True) or {}
    cur = ltx_store.current_ltx_config()

    # 凭据留空 = 沿用旧值（前端回显的是打码串，不能被写回）
    merged = dict(cur)
    for key in (
        "EMBY_BASE",
        "EMBY_KEY",
        "AVDB_BASE",
        "AVDB_TOKEN",
        "AVDB_USER",
        "AVDB_PASS",
        "AVDB_DOWNLOADER",
        "AVDB_SAVE_PATH",
        "LTXLIB_BASE",
        "LTXLIB_PROXY",
        "LTXLIB_COOKIE",
        "LTXLIB_CD2_OFFLINE_DIR",
        "LTXLIB_CD2_BASE",
        "LTXLIB_CD2_USER",
        "LTXLIB_CD2_PASS",
        "LTXLIB_CD2_TOKEN",
    ):
        if key in data:
            raw = data.get(key)
            if raw is None:
                continue
            raw = str(raw)
            if key in _SECRET_CONFIG_KEYS and (raw == "" or raw.startswith("*")):
                continue  # 保留旧值
            merged[key] = raw
    for key in (
        "MARK_KEYWORDS",
        "SECTIONS",
        "SOURCE_SITES",
        "SITE_PRIORITY",
        "MAX_PER_RUN",
        "DRY_RUN",
        "AVDB_AUTO_EXTRACT",
        "AVDB_EXTRACT_MIN_SIZE_GB",
        "EMBY_REFRESH_CRON",
        "LIBRARIES",
        "LTXLIB_FALLBACK_ENABLED",
        "LTXLIB_GAP",
    ):
        if key in data:
            merged[key] = data[key]

    ok, res = ltx_store.save_ltx_config(merged)
    if not ok:
        # cron 写错属于用户输入问题，返回 400 让前端直接显示原因
        logger.warning(f"🧩 [LTX] 配置未保存: {res}")
        return jsonify({"ok": False, "error": res}), 400

    ltxlib_client.clear_crypto_sessions()
    libs = res.get("LIBRARIES") or []
    logger.info(
        f"🧩 [LTX] 配置已保存：媒体库 {len(libs)} 个，"
        f"模拟运行={'是' if res.get('DRY_RUN') else '否'}，"
        f"板块={'/'.join(res.get('SECTIONS') or []) or '不限'}，单次上限={res.get('MAX_PER_RUN')}，"
        f"自动提取={'开' if res.get('AVDB_AUTO_EXTRACT') else '关'}，"
        f"LTXLib兜底={'开' if res.get('LTXLIB_FALLBACK_ENABLED') else '关'}。"
    )
    return jsonify(
        {
            "ok": True,
            "config": ltx_store.masked_config(),
            "scheduler": ltx_store.scheduler_status(),
            "ltxlib_cookie_info": ltxlib_client.parse_cookie_info(str(res.get("LTXLIB_COOKIE") or "")),
            "ltxlib_cd2_source": ltxlib_client.resolve_cd2_config(res)[1],
            "ltxlib_proxy_source": ltxlib_client.resolve_proxy_config(res)[1],
        }
    )


# ---------------------------------------------------------------------------
# 探测 / 媒体库
# ---------------------------------------------------------------------------
@bp.route("/selftest", methods=["POST"])
def selftest():
    data = request.get_json(silent=True) or {}
    cfg = ltx_store.current_ltx_config()
    merged = dict(cfg)
    # 允许用页面上尚未保存的值直接测试
    for key in (
        "EMBY_BASE",
        "EMBY_KEY",
        "AVDB_BASE",
        "AVDB_TOKEN",
        "AVDB_USER",
        "AVDB_PASS",
        "AVDB_DOWNLOADER",
        "AVDB_SAVE_PATH",
        "LTXLIB_BASE",
        "LTXLIB_PROXY",
        "LTXLIB_COOKIE",
        "LTXLIB_CD2_OFFLINE_DIR",
        "LTXLIB_CD2_BASE",
        "LTXLIB_CD2_USER",
        "LTXLIB_CD2_PASS",
        "LTXLIB_CD2_TOKEN",
    ):
        raw = data.get(key)
        if raw is None:
            continue
        raw = str(raw)
        if key in _SECRET_CONFIG_KEYS and (raw == "" or raw.startswith("*")):
            continue
        merged[key] = raw
    if "LTXLIB_FALLBACK_ENABLED" in data:
        merged["LTXLIB_FALLBACK_ENABLED"] = bool(data.get("LTXLIB_FALLBACK_ENABLED"))
    res = ltx.selftest(merged)
    return jsonify({"ok": True, "result": res})


@bp.route("/libraries", methods=["GET", "POST"])
def libraries():
    cfg = ltx_store.current_ltx_config()
    libs, err = ltx.emby_libraries(cfg)
    saved = {lib["id"]: lib for lib in cfg.get("LIBRARIES") or []}
    for lib in libs:
        lib["saved"] = lib["id"] in saved
    return jsonify({"ok": not err, "error": err, "libraries": libs})


@bp.route("/sections", methods=["GET", "POST"])
def sections():
    """读取 avdb 的全部资源板块列表（POST 支持携带页面上尚未保存的凭据试读）。"""
    cfg = ltx_store.current_ltx_config()
    merged = dict(cfg)
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        for key in ("AVDB_BASE", "AVDB_TOKEN", "AVDB_USER", "AVDB_PASS"):
            raw = data.get(key)
            if raw is None:
                continue
            raw = str(raw)
            if key in ("AVDB_TOKEN", "AVDB_PASS") and (raw == "" or raw.startswith("*")):
                continue
            merged[key] = raw
    items, err = ltx.avdb_sections(merged)
    return jsonify({"ok": not err, "error": err, "sections": items})


# ---------------------------------------------------------------------------
# 扫描
# ---------------------------------------------------------------------------
@bp.route("/scan", methods=["POST"])
def scan():
    """手动扫描单个媒体库：只扫描、不自动下载（下载走卡片「下载」或「批量下载」）。"""
    data = request.get_json(silent=True) or {}
    lib_id = str(data.get("library_id") or "").strip()
    if not lib_id:
        return jsonify({"ok": False, "error": "缺少 library_id"}), 400
    dry_run = data.get("dry_run")
    if dry_run is not None:
        dry_run = bool(dry_run)
    mode = _norm_mode(data.get("mode"))
    ok, err = _start_job(lib_id, "manual", dry_run, mode, auto_submit=False)
    if not ok:
        return jsonify({"ok": False, "error": err}), 409
    return jsonify({"ok": True, "job": _job_snapshot()})


@bp.route("/scan_all", methods=["POST"])
def scan_all():
    """按当前选中的标签与媒体库执行扫描，只扫描、不自动下载。

    - ``only=""``（全部）：从 Emby 拉取影片并执行判定 + 查源（若指定 ``library_id`` 则只扫该库，否则扫所有启用库）。
    - ``only`` 为 ``todo`` / ``none`` / ``submitted`` / ``failed`` / ``already``：
      仅对该标签（及可选 ``library_id``）下的影片重新查询 LTX 资源并更新状态。
    """
    data = request.get_json(silent=True) or {}
    only = str(data.get("only") or "").strip().lower()
    if only not in ltx.TAB_LABELS:
        return jsonify({"ok": False, "error": f"不支持的筛选标签：{only}"}), 400
    library_id = str(data.get("library_id") or "").strip()
    dry_run = data.get("dry_run")
    if dry_run is not None:
        dry_run = bool(dry_run)

    cfg = ltx_store.current_ltx_config()
    tab_label = ltx.TAB_LABELS[only]

    if only:
        lib_meta = ltx_store.find_library(library_id) if library_id else None
        scope_name = (lib_meta.get("name") or library_id) if library_id else "全部媒体库"

        def tab_worker():
            res = None
            try:
                res = ltx.run_tab_scan(
                    only=only, library_id=library_id, trigger="manual", dry_run=dry_run
                )
            except Exception as e:  # noqa: BLE001
                logger.error(f"🧩 [LTX] 「{tab_label}」扫描异常: {e}")
                res = {"ok": False, "error": str(e), "scan_scope": "tab", "only": only, "tab_label": tab_label}
                progress.finish("ltx", ok=False, message=str(e))
            finally:
                if progress.is_running("ltx"):
                    progress.finish(
                        "ltx",
                        ok=bool(res and res.get("ok")),
                        message=(res.get("error") or "") if (res and res.get("ok") is False) else "",
                    )
                ltx.clear_scan_stop()
                with _job_lock:
                    _job.update({"running": False, "stopping": False, "result": res, "finished_at": time.time()})

        with _job_lock:
            if _job.get("running"):
                return jsonify({"ok": False, "error": "已有扫描任务正在运行"}), 409
            ltx.clear_scan_stop()
            _job.update(
                {
                    "running": True,
                    "stopping": False,
                    "library_id": library_id,
                    "library_name": f"{tab_label} · {scope_name}",
                    "started_at": time.time(),
                    "finished_at": 0,
                    "trigger": "manual",
                    "mode": f"tab:{only}",
                    "only": only,
                    "tab_label": tab_label,
                    "result": None,
                }
            )
        threading.Thread(target=tab_worker, name="ltx-scan-tab", daemon=True).start()
        return jsonify({"ok": True, "job": _job_snapshot()})

    if library_id:
        lib = ltx_store.find_library(library_id)
        if not lib:
            return jsonify({"ok": False, "error": f"媒体库 {library_id} 不存在"}), 409
        targets = [lib]
        job_name = lib.get("name") or library_id
    else:
        targets = [lib for lib in cfg.get("LIBRARIES") or [] if lib.get("enabled")]
        if not targets:
            return jsonify({"ok": False, "error": "没有启用的媒体库"}), 400
        job_name = f"全部（{len(targets)} 个库）"

    def worker():
        last_res = None
        try:
            for lib in targets:
                if ltx.is_scan_stop_requested():
                    break
                try:
                    last_res = ltx.run_library_task(
                        lib["id"], trigger="manual", dry_run=dry_run, mode="full", auto_submit=False
                    )
                except Exception as e:  # noqa: BLE001
                    logger.error(f"🧩 [LTX] 媒体库「{lib.get('name') or lib['id']}」失败: {e}")
                if (last_res and last_res.get("stopped")) or ltx.is_scan_stop_requested():
                    break
        finally:
            if progress.is_running("ltx"):
                progress.finish(
                    "ltx",
                    ok=bool(last_res and last_res.get("ok")),
                    message=(last_res.get("error") or "") if (last_res and last_res.get("ok") is False) else "",
                )
            ltx.clear_scan_stop()
            with _job_lock:
                _job.update({"running": False, "stopping": False, "result": last_res, "finished_at": time.time()})

    with _job_lock:
        if _job.get("running"):
            return jsonify({"ok": False, "error": "已有扫描任务正在运行"}), 409
        ltx.clear_scan_stop()
        _job.update(
            {
                "running": True,
                "stopping": False,
                "library_id": library_id,
                "library_name": job_name,
                "started_at": time.time(),
                "finished_at": 0,
                "trigger": "manual",
                "mode": "full",
                "only": "",
                "tab_label": "全部",
                "result": None,
            }
        )
    threading.Thread(target=worker, name="ltx-scan-all", daemon=True).start()
    return jsonify({"ok": True, "job": _job_snapshot()})


@bp.route("/scan/stop", methods=["POST"])
def stop_scan():
    """请求停止当前正在运行的 LTX 扫描任务（幂等）。"""
    with _job_lock:
        running = bool(_job.get("running")) or progress.is_running("ltx")
        if not running:
            return jsonify(
                {
                    "ok": True,
                    "running": False,
                    "stopping": False,
                    "message": "当前没有正在运行的扫描任务",
                    "job": dict(_job),
                }
            )
        if _job.get("running"):
            _job["stopping"] = True
        snap = dict(_job)
    ltx.request_scan_stop()
    if progress.is_running("ltx"):
        progress.update("ltx", phase="正在停止扫描…")
    logger.info("🧩 [LTX] 收到手动停止请求，正在中止当前扫描任务...")
    return jsonify({"ok": True, "running": True, "stopping": True, "job": snap})


def _job_snapshot() -> dict:
    with _job_lock:
        return dict(_job)


def _refresh_job_snapshot() -> dict:
    with _refresh_lock:
        return dict(_refresh_job)


@bp.route("/refresh_emby", methods=["GET"])
def refresh_emby_status():
    """查询独立的 Emby 同步刷新状态与最近一次结果。"""
    return jsonify(
        {
            "ok": True,
            "refresh_job": _refresh_job_snapshot(),
            "refresh": ltx_store.refresh_result(),
        }
    )


@bp.route("/refresh_emby", methods=["POST"])
def refresh_emby_now():
    """手动立即同步 Emby 全部媒体库的影片与海报缓存（完全不涉及 LTX 洗版）。"""
    cfg = ltx_store.current_ltx_config()
    if not str(cfg.get("EMBY_BASE") or "").strip():
        return jsonify({"ok": False, "error": "未填写 Emby 地址"}), 400
    if not str(cfg.get("EMBY_KEY") or "").strip():
        return jsonify({"ok": False, "error": "未填写 Emby API Key"}), 400

    with _refresh_lock:
        if _refresh_job.get("running"):
            return jsonify({"ok": False, "error": "Emby 同步刷新正在运行中"}), 409
        _refresh_job.update(
            {
                "running": True,
                "started_at": time.time(),
                "finished_at": 0,
                "phase": "准备同步 Emby…",
                "current": 0,
                "total": 0,
                "detail": "",
                "result": None,
            }
        )

    def _on_progress(**info):
        with _refresh_lock:
            for k in ("phase", "current", "total", "detail"):
                if k in info and info[k] is not None:
                    _refresh_job[k] = info[k]

    def worker():
        try:
            res = ltx.refresh_emby(trigger="manual", on_progress=_on_progress)
        except Exception as e:  # noqa: BLE001
            emby_logger.error(f"📺 [Emby 同步] 手动刷新异常: {e}")
            res = {"ok": False, "error": str(e)}
        with _refresh_lock:
            _refresh_job.update(
                {
                    "running": False,
                    "phase": "同步完成" if res.get("ok") else "同步失败",
                    "result": res,
                    "finished_at": time.time(),
                }
            )

    threading.Thread(target=worker, name="emby-refresh", daemon=True).start()
    return jsonify({"ok": True, "refresh_job": _refresh_job_snapshot()})


@bp.route("/job", methods=["GET"])
def job():
    return jsonify({"ok": True, "job": _job_snapshot()})


# ---------------------------------------------------------------------------
# 候选 / 历史
# ---------------------------------------------------------------------------
def _row_of(key: str, it: dict) -> dict:
    return {
        "fanhao": key,
        "title": it.get("title", ""),
        "path": it.get("path", ""),
        "emby_id": it.get("emby_id", ""),
        "library_id": it.get("library_id", ""),
        "library_name": it.get("library_name", ""),
        "is_ltx": bool(it.get("is_ltx")),
        "judge_hits": it.get("judge_hits") or [],
        "source_state": it.get("source_state", ""),
        "source_count": it.get("source_count", 0),
        "source_title": it.get("source_title", ""),
        "source_site": it.get("source_site", ""),
        "source_section": it.get("source_section", ""),
        "source_provider": it.get("source_provider", ""),
        "source_size": it.get("source_size", ""),
        "source_size_bytes": int(it.get("source_size_bytes") or 0),
        "source_file_count": int(it.get("source_file_count") or 0),
        "source_post_tid": int(it.get("source_post_tid") or 0),
        "local_size": it.get("local_size", ""),
        "local_size_bytes": int(it.get("local_size_bytes") or 0),
        "source_link_pending": bool(it.get("source_link_pending")),
        "source_link_status": it.get("source_link_status", ""),
        "source_note": it.get("source_note", ""),
        "download_state": it.get("download_state", ""),
        "download_note": it.get("download_note", ""),
        "has_cover": bool(it.get("emby_id") or it.get("path")),
        "cover_sig": it.get("cover_sig", ""),
        "updated_at": it.get("updated_at", 0),
    }


def _filter_rows(only: str, q: str, library_id: str) -> list[dict]:
    """按筛选条件取全部候选行（按最近更新时间倒序）。"""
    only = (only or "").strip().lower()
    needle = (q or "").strip().lower()
    rows = []
    for key, it in ltx_store.all_items().items():
        if library_id and it.get("library_id") != library_id:
            continue
        if not ltx_store.item_matches_tab(it, only):
            continue
        if needle:
            hay = f"{key} {it.get('title', '')}".lower()
            if needle not in hay:
                continue
        rows.append(_row_of(key, it))
    rows.sort(key=lambda r: r["updated_at"], reverse=True)
    return rows


def _counts(library_id: str = "") -> dict:
    total = pending = already = found = submitted = none = failed = todo = dry_run = link_pending = 0
    for _key, it in ltx_store.all_items().items():
        if library_id and it.get("library_id") != library_id:
            continue
        total += 1
        if it.get("is_ltx"):
            already += 1
        else:
            pending += 1
            if it.get("download_state") == "submitted":
                submitted += 1
            elif it.get("download_state") == "dry_run":
                dry_run += 1
            # 「可补」= 有资源、还没真实提交过（模拟运行不算提交，关掉模拟后还能补）
            if it.get("download_state") != "submitted" and it.get("source_state") == "found":
                todo += 1
                if it.get("source_link_pending"):
                    link_pending += 1
            # 「暂无资源」= 非 LTX、未真实提交且扫描后未找到任何资源
            if it.get("download_state") != "submitted" and it.get("source_state") == "none":
                none += 1
        if it.get("source_state") == "found":
            found += 1
        if it.get("download_state") == "failed":
            failed += 1
    return {
        "total": total,
        "pending": pending,
        "already": already,
        "found": found,
        "none": none,
        "submitted": submitted,
        "dry_run": dry_run,
        "failed": failed,
        "todo": todo,
        "ready": todo,
        "link_pending": link_pending,
    }


@bp.route("/items", methods=["GET"])
def items():
    only = str(request.args.get("only") or "").strip().lower()
    q = str(request.args.get("q") or "").strip()
    library_id = str(request.args.get("library_id") or "").strip()

    page_size = request.args.get("page_size", type=int) or request.args.get("limit", type=int) or 50
    page_size = max(10, min(500, page_size))
    page = request.args.get("page", type=int) or 1
    page = max(1, page)

    rows = _filter_rows(only, q, library_id)
    total = len(rows)
    pages = max(1, (total + page_size - 1) // page_size)
    if page > pages:
        page = pages
    start = (page - 1) * page_size

    scans = {}
    for lib in ltx_store.current_ltx_config().get("LIBRARIES") or []:
        scans[lib["id"]] = ltx_store.scan_result(lib["id"])

    return jsonify(
        {
            "ok": True,
            "items": rows[start : start + page_size],
            "total": total,
            "page": page,
            "pages": pages,
            "page_size": page_size,
            "filtered": bool(only or q or library_id),
            "counts": _counts(library_id),
            "scans": scans,
        }
    )


@bp.route("/cover/<path:fanhao>", methods=["GET"])
def cover(fanhao: str):
    """代理返回影片封面图（避免把 Emby API Key 暴露给浏览器）。"""
    got = ltx.fetch_cover(fanhao)
    if got is None:
        return Response(b"", status=404, headers={"Cache-Control": "private, max-age=120"})
    data, mime = got
    return Response(
        data,
        status=200,
        mimetype=mime,
        headers={"Cache-Control": "private, max-age=3600"},
    )


@bp.route("/download", methods=["POST"])
def download_one():
    """手动为单个番号提交下载（会重新去 avdb 查一次）。"""
    data = request.get_json(silent=True) or {}
    fanhao = str(data.get("fanhao") or "").strip()
    if not fanhao:
        return jsonify({"ok": False, "error": "缺少 fanhao"}), 400
    dry_run = data.get("dry_run")
    if dry_run is not None:
        dry_run = bool(dry_run)
    allow_extract = data.get("allow_extract")
    if allow_extract is not None:
        allow_extract = bool(allow_extract)
    raw_tids = data.get("tids")
    selected_tids = None
    if isinstance(raw_tids, list):
        selected_tids = [int(t) for t in raw_tids if str(t).isdigit() and int(t) > 0]
    res = ltx.download_by_fanhao(
        fanhao, dry_run=dry_run, allow_extract=allow_extract, selected_tids=selected_tids
    )
    return jsonify(res), (200 if res.get("ok") else 400)


# ---------------------------------------------------------------------------
# 批量下载
# ---------------------------------------------------------------------------
MAX_BATCH = 200
_batch_lock = threading.Lock()
_batch: dict = {
    "running": False,
    "total": 0,
    "done": 0,
    "ok": 0,
    "failed": 0,
    "current": "",
    "dry_run": False,
    "started_at": 0,
    "finished_at": 0,
    "items": [],
    "error": "",
}


def _batch_worker(fanhaos: list[str], dry_run: bool | None, allow_extract: bool = False) -> None:
    for idx, fanhao in enumerate(fanhaos, 1):
        with _batch_lock:
            if not _batch.get("running"):
                break
            _batch["current"] = fanhao
            _batch["done"] = idx - 1
        try:
            res = ltx.download_by_fanhao(fanhao, dry_run=dry_run, allow_extract=allow_extract)
        except Exception as e:  # noqa: BLE001
            logger.error(f"   [-] ❌ [批量] {fanhao} 异常: {e}")
            res = {"ok": False, "error": str(e)}
        ok = bool(res.get("ok"))
        with _batch_lock:
            _batch["ok" if ok else "failed"] += 1
            _batch["done"] = idx
            _batch["items"].append(
                {
                    "fanhao": fanhao,
                    "ok": ok,
                    "note": str(res.get("note") or res.get("error") or "")[:200],
                }
            )
    with _batch_lock:
        _batch["running"] = False
        _batch["current"] = ""
        _batch["finished_at"] = time.time()
    logger.info(
        f"🧩 [LTX] 批量下载结束：成功 {_batch['ok']} 个，失败 {_batch['failed']} 个。"
    )


def _batch_snapshot() -> dict:
    with _batch_lock:
        snap = dict(_batch)
        snap["items"] = list(_batch["items"])[-200:]
    return snap


def _below_extract_min_size(row: dict, min_size_gb: float) -> bool:
    if min_size_gb <= 0 or not row.get("source_link_pending"):
        return False
    sb = int(row.get("source_size_bytes") or 0)
    return sb > 0 and sb < min_size_gb * (1024**3)


def _eligible(row: dict, auto_extract: bool = False, min_size_gb: float = 0.0) -> bool:
    """是否还值得去补下载：已经是 LTX、已经**真实**提交过、或已明确无资源的跳过。

    模拟运行留下的 ``dry_run`` 状态不算提交过——关掉模拟之后应当还能补下，
    否则「模拟扫描一次」就会把这批番号永久标成已完成。
    ``auto_extract=False`` 时，跳过 ``source_link_pending`` 条目防止误扣 Jasna 额度。
    """
    if row.get("is_ltx"):
        return False
    if row.get("source_state") == "none":
        return False
    if row.get("download_state") == "submitted":
        return False
    if row.get("source_link_pending") and not auto_extract:
        return False
    if auto_extract and _below_extract_min_size(row, min_size_gb):
        return False
    return True


@bp.route("/batch", methods=["GET"])
def batch_status():
    return jsonify({"ok": True, "batch": _batch_snapshot()})


@bp.route("/download_batch", methods=["POST"])
def download_batch():
    """按筛选条件或指定番号批量补下载（支持 preview=true 预检，后台串行跑）。"""
    data = request.get_json(silent=True) or {}
    raw_list = data.get("fanhaos")
    preview = bool(data.get("preview"))
    dry_run = data.get("dry_run")
    if dry_run is not None:
        dry_run = bool(dry_run)

    with _batch_lock:
        if _batch.get("running"):
            return jsonify({"ok": False, "error": "已有批量下载在运行"}), 409
        if _job.get("running"):
            return jsonify({"ok": False, "error": "扫描任务正在运行，请稍后再试"}), 409

    cfg = ltx_store.current_ltx_config()
    auto_extract = bool(cfg.get("AVDB_AUTO_EXTRACT", False))
    try:
        min_size_gb = float(cfg.get("AVDB_EXTRACT_MIN_SIZE_GB") or 0.0)
    except (TypeError, ValueError):
        min_size_gb = 0.0
    skipped = 0
    skipped_submitted = 0
    skipped_ltx = 0
    skipped_none = 0
    skipped_pending = 0
    skipped_small = 0
    pending_count = 0
    if isinstance(raw_list, list) and raw_list:
        wanted = list(dict.fromkeys(str(x or "").strip() for x in raw_list if str(x or "").strip()))[
            : MAX_BATCH * 4
        ]
        wanted_set = set(wanted)
        rows = {x["fanhao"]: x for x in _filter_rows("", "", "") if x["fanhao"] in wanted_set}
        fanhaos = [
            x
            for x in wanted
            if rows.get(x) and _eligible(rows[x], auto_extract=auto_extract, min_size_gb=min_size_gb)
        ][:MAX_BATCH]
        pending_count = sum(1 for x in fanhaos if rows.get(x, {}).get("source_link_pending"))
        skipped = len(wanted) - len(fanhaos)
        for x in wanted:
            row = rows.get(x)
            if not row:
                continue
            if row.get("is_ltx"):
                skipped_ltx += 1
            elif row.get("download_state") == "submitted":
                skipped_submitted += 1
            elif row.get("source_state") == "none":
                skipped_none += 1
            elif row.get("source_link_pending") and not auto_extract:
                skipped_pending += 1
            elif auto_extract and _below_extract_min_size(row, min_size_gb):
                skipped_small += 1
    else:
        try:
            limit = int(data.get("limit") or cfg.get("MAX_PER_RUN") or 30)
        except (TypeError, ValueError):
            limit = 30
        limit = max(1, min(MAX_BATCH, limit))
        rows = _filter_rows(
            str(data.get("only") or "todo"),
            str(data.get("q") or ""),
            str(data.get("library_id") or ""),
        )
        pool = [r for r in rows if _eligible(r, auto_extract=auto_extract, min_size_gb=min_size_gb)]
        chosen = pool[:limit]
        fanhaos = [r["fanhao"] for r in chosen]
        pending_count = sum(1 for r in chosen if r.get("source_link_pending"))
        skipped = len(rows) - len(fanhaos)
        for r in rows:
            if r.get("is_ltx"):
                skipped_ltx += 1
            elif r.get("download_state") == "submitted":
                skipped_submitted += 1
            elif r.get("source_state") == "none":
                skipped_none += 1
            elif r.get("source_link_pending") and not auto_extract:
                skipped_pending += 1
            elif auto_extract and _below_extract_min_size(r, min_size_gb):
                skipped_small += 1

    if not fanhaos:
        why = []
        if skipped_submitted:
            why.append(f"{skipped_submitted} 个已提交过")
        if skipped_ltx:
            why.append(f"{skipped_ltx} 个已是 LTX")
        if skipped_none:
            why.append(f"{skipped_none} 个暂无资源")
        if skipped_pending:
            why.append(f"{skipped_pending} 个待提取链接（未开启自动提取）")
        if skipped_small:
            why.append(f"{skipped_small} 个待提取体积低于门槛 {min_size_gb:g} GB")
        tail = f"（{'、'.join(why)}）" if why else ""
        return (
            jsonify(
                {
                    "ok": False,
                    "error": f"当前筛选里没有还需要补下载的番号{tail}",
                    "skipped": skipped,
                    "skipped_submitted": skipped_submitted,
                    "skipped_ltx": skipped_ltx,
                    "skipped_none": skipped_none,
                    "skipped_pending": skipped_pending,
                    "skipped_small": skipped_small,
                    "pending_count": pending_count,
                }
            ),
            400,
        )

    if preview:
        eff_dry = bool(cfg.get("DRY_RUN", True)) if dry_run is None else bool(dry_run)
        return jsonify(
            {
                "ok": True,
                "preview": True,
                "total": len(fanhaos),
                "skipped": skipped,
                "skipped_submitted": skipped_submitted,
                "skipped_ltx": skipped_ltx,
                "skipped_none": skipped_none,
                "skipped_pending": skipped_pending,
                "skipped_small": skipped_small,
                "pending_count": pending_count,
                "auto_extract": auto_extract,
                "dry_run": eff_dry,
            }
        )

    with _batch_lock:
        if _batch.get("running"):
            return jsonify({"ok": False, "error": "已有批量下载在运行"}), 409
        if _job.get("running"):
            return jsonify({"ok": False, "error": "扫描任务正在运行，请稍后再试"}), 409
        _batch.update(
            {
                "running": True,
                "total": len(fanhaos),
                "done": 0,
                "ok": 0,
                "failed": 0,
                "current": "",
                "dry_run": bool(dry_run),
                "started_at": time.time(),
                "finished_at": 0,
                "items": [],
                "error": "",
            }
        )

    logger.info(
        f"🧩 [LTX] 批量下载开始：共 {len(fanhaos)} 个番号"
        f"（待提取 {pending_count} 个；跳过 {skipped} 个："
        f"已提交 {skipped_submitted}、已是 LTX {skipped_ltx}、暂无资源 {skipped_none}、待提取 {skipped_pending}）。"
    )
    t = threading.Thread(
        target=_batch_worker,
        args=(fanhaos, dry_run, auto_extract),
        name="ltx-batch",
        daemon=True,
    )
    t.start()
    return jsonify(
        {
            "ok": True,
            "total": len(fanhaos),
            "skipped": skipped,
            "skipped_submitted": skipped_submitted,
            "skipped_ltx": skipped_ltx,
            "skipped_none": skipped_none,
            "skipped_pending": skipped_pending,
            "pending_count": pending_count,
        }
    )


@bp.route("/reset", methods=["POST"])
def reset():
    """清空 LTX 候选状态（不动配置与独立的 Emby 影片/海报缓存）。"""
    ltx_store.clear_state()
    logger.info("🧩 [LTX] 候选状态已清空（保留 Emby 海报缓存）。")
    return jsonify({"ok": True})


@bp.route("/state", methods=["GET"])
def state():
    snap = _job_snapshot()
    return jsonify(
        {
            "ok": True,
            "job": snap,
            "scan_running": bool(snap.get("running") or progress.is_running("ltx")),
            "scheduler": ltx_store.scheduler_status(),
            "refresh": ltx_store.refresh_result(),
            "scans": {
                lib["id"]: ltx_store.scan_result(lib["id"])
                for lib in ltx_store.current_ltx_config().get("LIBRARIES") or []
            },
        }
    )
