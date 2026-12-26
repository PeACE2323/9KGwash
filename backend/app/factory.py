"""Flask 应用工厂。"""

from __future__ import annotations

import os

from flask import Flask, request

from . import config
from .logging_setup import setup_logging
from .routers.deliver_api import bp as deliver_bp
from .routers.ltx_api import bp as ltx_bp
from .routers.ltx_submit_api import bp as ltx_submit_bp
from .routers.main import VERSION_LABEL, bp


def _print_banner() -> None:
    from .logging_setup import logger

    logger.info("===================================================")
    logger.info(f"🌸 9KGwash 洗板网关启动 ({VERSION_LABEL})")
    logger.info(f"📡 DB online 目标地址: {config.get_db_webhook() or '未配置'}")
    logger.info(f"📡 STRM 触发目标地址: {config.get_strm_webhook() or '未配置'}")
    logger.info(f"🛡️ Dry Run 模式: {'开启 (模拟)' if config.get_dry_run() else '关闭 (危险实弹)'}")
    ignore = config.get_ignore_leading_digits()
    logger.info(f"✂️ 忽略番号前置数字: {'开启 (跨番号通吃+去前缀转发)' if ignore else '关闭 (精确匹配)'}")

    from .services import deliver_store

    dcfg = deliver_store.current_deliver_config()
    groups = dcfg.get("GROUPS") or []
    child_total = sum(len(g.get("children") or []) for g in groups)
    enabled_groups = sum(1 for g in groups if g.get("enabled", True))
    logger.info(
        f"📦 文件投递: {'启用' if dcfg.get('ENABLED') else '未启用'} | "
        f"监控目录={dcfg.get('SCAN_DIR') or '未设置'} | "
        f"规则组={len(groups)} 个（启用 {enabled_groups}）· 子规则 {child_total} 条"
    )
    from .services import ltx_store

    lcfg = ltx_store.current_ltx_config()
    libs = lcfg.get("LIBRARIES") or []
    scheduled = sum(
        1
        for lib in libs
        if (lib.get("cron_full") or "").strip() or (lib.get("cron_incr") or "").strip()
    )
    logger.info(
        f"🧩 LTX 洗版: Emby={'已配置' if lcfg.get('EMBY_KEY') else '未配置'} | "
        f"avdb={'已配置' if (lcfg.get('AVDB_TOKEN') or lcfg.get('AVDB_USER')) else '未配置'} | "
        f"媒体库={len(libs)} 个 | 补全定时={scheduled} 个 | "
        f"Emby 刷新={lcfg.get('EMBY_REFRESH_CRON') or '关闭'} | "
        f"模拟运行={'是' if lcfg.get('DRY_RUN') else '否'}"
    )
    logger.info("🌐 WebUI 控制台地址: 见宿主机映射端口")
    logger.info("===================================================")


def _start_deliver_watcher() -> None:
    """启动后台投递监控线程（daemon，不影响进程退出）。"""
    try:
        from .services import deliver_store

        deliver_store.start_watcher()
    except Exception as e:  # noqa: BLE001
        from .logging_setup import logger

        logger.error(f"📦 投递监控线程启动失败: {e}")


def _start_ltx_scheduler() -> None:
    """启动 LTX 定时扫描线程与频道投稿后台线程（daemon）。"""
    try:
        from .services import ltx_store

        ltx_store.start_scheduler()
    except Exception as e:  # noqa: BLE001
        from .logging_setup import logger

        logger.error(f"🧩 LTX 定时线程启动失败: {e}")

    try:
        from .services import ltx_submit_pipeline, ltx_submit_store

        ltx_submit_store.start_scheduler()
        ltx_submit_pipeline.start_worker()
    except Exception as e:  # noqa: BLE001
        from .logging_setup import logger

        logger.error(f"📮 频道投稿后台线程启动失败: {e}")


def create_app() -> Flask:
    config.init_config()
    setup_logging()

    app = Flask(__name__, static_folder="static", template_folder="templates")
    app.json.ensure_ascii = False

    @app.after_request
    def _no_stale_cache(resp):
        if request.path.startswith("/api/ltx/cover/") or request.path.startswith("/api/ltx/submit/frame/"):
            return resp
        if request.path.startswith("/static/"):
            resp.headers["Cache-Control"] = "no-cache, must-revalidate, max-age=0"
        else:
            resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            resp.headers["CDN-Cache-Control"] = "no-store"
            resp.headers["Surrogate-Control"] = "no-store"
            resp.headers["Pragma"] = "no-cache"
            resp.headers["Expires"] = "0"
        return resp

    app.register_blueprint(bp)
    app.register_blueprint(deliver_bp)
    app.register_blueprint(ltx_bp)
    app.register_blueprint(ltx_submit_bp)

    if os.environ.get("XIBAN_PRINT_BANNER", "1") != "0":
        _print_banner()

    if os.environ.get("XIBAN_DISABLE_WATCHER", "0") != "1":
        _start_deliver_watcher()

    if os.environ.get("XIBAN_DISABLE_LTX_SCHEDULER", "0") != "1":
        _start_ltx_scheduler()

    return app
