"""LTX 洗版 API。"""

from __future__ import annotations

import threading
import time

from flask import Blueprint, jsonify, request

from ..logging_setup import categorized
from ..services import ltx, ltx_store

bp = Blueprint("ltx_api", __name__, url_prefix="/api/ltx")

logger = categorized("ltx")

# 同一时间只允许一个扫描任务在跑（Emby/avdb 都是自家服务，没必要并发）
_job_lock = threading.Lock()
_job: dict = {"running": False, "library_id": "", "library_name": "", "started_at": 0, "trigger": "", "result": None}


def _job_worker(lib_id: str, trigger: str, dry_run: bool | None) -> None:
    try:
        res = ltx.run_library_task(lib_id, trigger=trigger, dry_run=dry_run)
    except Exception as e:  # noqa: BLE001
        logger.error(f"🧩 [LTX] 扫描任务异常: {e}")
        res = {"ok": False, "error": str(e), "library_id": lib_id}
    with _job_lock:
        _job.update({"running": False, "result": res, "finished_at": time.time()})


def _start_job(lib_id: str, trigger: str, dry_run: bool | None) -> tuple[bool, str]:
    with _job_lock:
        if _job.get("running"):
            return False, "已有扫描任务正在运行"
        lib = ltx_store.find_library(lib_id)
        if not lib:
            return False, f"媒体库 {lib_id} 不存在"
        _job.update(
            {
                "running": True,
                "library_id": lib_id,
                "library_name": lib.get("name") or lib_id,
                "started_at": time.time(),
                "finished_at": 0,
                "trigger": trigger,
                "result": None,
            }
        )
    t = threading.Thread(
        target=_job_worker,
        args=(lib_id, trigger, dry_run),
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
                "source_sites": ltx_store.DEFAULT_LTX_CONFIG["SOURCE_SITES"],
            },
            "has_token": bool(cfg.get("AVDB_TOKEN")),
            "has_key": bool(cfg.get("EMBY_KEY")),
        }
    )


@bp.route("/config", methods=["POST"])
def save_config():
    data = request.get_json(silent=True) or {}
    cur = ltx_store.current_ltx_config()

    # 凭据留空 = 沿用旧值（前端回显的是打码串，不能被写回）
    merged = dict(cur)
    for key in ("EMBY_BASE", "EMBY_KEY", "AVDB_BASE", "AVDB_TOKEN", "AVDB_USER", "AVDB_PASS"):
        if key in data:
            raw = data.get(key)
            if raw is None:
                continue
            raw = str(raw)
            if key in ("EMBY_KEY", "AVDB_TOKEN", "AVDB_PASS") and (raw == "" or raw.startswith("*")):
                continue  # 保留旧值
            merged[key] = raw
    for key in ("MARK_KEYWORDS", "SOURCE_SITES", "MAX_PER_RUN", "DRY_RUN", "LIBRARIES"):
        if key in data:
            merged[key] = data[key]

    ok, res = ltx_store.save_ltx_config(merged)
    if not ok:
        logger.error(f"🧩 [LTX] 配置保存失败: {res}")
        return jsonify({"ok": False, "error": res}), 500

    libs = res.get("LIBRARIES") or []
    logger.info(
        f"🧩 [LTX] 配置已保存：媒体库 {len(libs)} 个，"
        f"模拟运行={'是' if res.get('DRY_RUN') else '否'}，"
        f"站点={'/'.join(res.get('SOURCE_SITES') or [])}，单次上限={res.get('MAX_PER_RUN')}。"
    )
    return jsonify(
        {
            "ok": True,
            "config": ltx_store.masked_config(),
            "scheduler": ltx_store.scheduler_status(),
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
    for key in ("EMBY_BASE", "EMBY_KEY", "AVDB_BASE", "AVDB_TOKEN", "AVDB_USER", "AVDB_PASS"):
        raw = data.get(key)
        if raw is None:
            continue
        raw = str(raw)
        if key in ("EMBY_KEY", "AVDB_TOKEN", "AVDB_PASS") and (raw == "" or raw.startswith("*")):
            continue
        merged[key] = raw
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


# ---------------------------------------------------------------------------
# 扫描
# ---------------------------------------------------------------------------
@bp.route("/scan", methods=["POST"])
def scan():
    data = request.get_json(silent=True) or {}
    lib_id = str(data.get("library_id") or "").strip()
    if not lib_id:
        return jsonify({"ok": False, "error": "缺少 library_id"}), 400
    dry_run = data.get("dry_run")
    if dry_run is not None:
        dry_run = bool(dry_run)
    ok, err = _start_job(lib_id, "manual", dry_run)
    if not ok:
        return jsonify({"ok": False, "error": err}), 409
    return jsonify({"ok": True, "job": _job_snapshot()})


@bp.route("/scan_all", methods=["POST"])
def scan_all():
    """把所有「启用 + 自动下载」的媒体库依次排进任务。"""
    data = request.get_json(silent=True) or {}
    cfg = ltx_store.current_ltx_config()
    targets = [lib for lib in cfg.get("LIBRARIES") or [] if lib.get("enabled")]
    if not targets:
        return jsonify({"ok": False, "error": "没有启用的媒体库"}), 400
    dry_run = data.get("dry_run")
    if dry_run is not None:
        dry_run = bool(dry_run)

    def worker():
        for lib in targets:
            try:
                ltx.run_library_task(lib["id"], trigger="manual", dry_run=dry_run)
            except Exception as e:  # noqa: BLE001
                logger.error(f"🧩 [LTX] 媒体库「{lib.get('name') or lib['id']}」失败: {e}")
        with _job_lock:
            _job.update({"running": False, "finished_at": time.time()})

    with _job_lock:
        if _job.get("running"):
            return jsonify({"ok": False, "error": "已有扫描任务正在运行"}), 409
        _job.update(
            {
                "running": True,
                "library_id": "",
                "library_name": f"全部（{len(targets)} 个）",
                "started_at": time.time(),
                "finished_at": 0,
                "trigger": "manual",
                "result": None,
            }
        )
    threading.Thread(target=worker, name="ltx-scan-all", daemon=True).start()
    return jsonify({"ok": True, "job": _job_snapshot()})


def _job_snapshot() -> dict:
    with _job_lock:
        return dict(_job)


@bp.route("/job", methods=["GET"])
def job():
    return jsonify({"ok": True, "job": _job_snapshot()})


# ---------------------------------------------------------------------------
# 候选 / 历史
# ---------------------------------------------------------------------------
@bp.route("/items", methods=["GET"])
def items():
    limit = request.args.get("limit", type=int) or 200
    only = str(request.args.get("only") or "").strip().lower()

    rows = []
    for key, it in ltx_store.all_items().items():
        if only == "pending" and it.get("is_ltx"):
            continue
        if only == "found" and it.get("source_state") != "found":
            continue
        if only == "submitted" and it.get("download_state") not in ("submitted", "dry_run"):
            continue
        rows.append(
            {
                "fanhao": key,
                "title": it.get("title", ""),
                "path": it.get("path", ""),
                "library_id": it.get("library_id", ""),
                "library_name": it.get("library_name", ""),
                "is_ltx": bool(it.get("is_ltx")),
                "judge_hits": it.get("judge_hits") or [],
                "source_state": it.get("source_state", ""),
                "source_count": it.get("source_count", 0),
                "source_title": it.get("source_title", ""),
                "source_note": it.get("source_note", ""),
                "download_state": it.get("download_state", ""),
                "updated_at": it.get("updated_at", 0),
            }
        )
    rows.sort(key=lambda r: r["updated_at"], reverse=True)

    scans = {}
    for lib in ltx_store.current_ltx_config().get("LIBRARIES") or []:
        scans[lib["id"]] = ltx_store.scan_result(lib["id"])
    return jsonify({"ok": True, "items": rows[: max(1, min(2000, limit))], "scans": scans})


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
    res = ltx.download_by_fanhao(fanhao, dry_run=dry_run)
    return jsonify(res), (200 if res.get("ok") else 400)


@bp.route("/reset", methods=["POST"])
def reset():
    """清空候选状态（不动配置）。"""
    ltx_store.clear_state()
    logger.info("🧩 [LTX] 候选状态已清空。")
    return jsonify({"ok": True})


@bp.route("/state", methods=["GET"])
def state():
    return jsonify(
        {
            "ok": True,
            "job": _job_snapshot(),
            "scheduler": ltx_store.scheduler_status(),
            "scans": {
                lib["id"]: ltx_store.scan_result(lib["id"])
                for lib in ltx_store.current_ltx_config().get("LIBRARIES") or []
            },
        }
    )
