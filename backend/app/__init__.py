"""9KGwash —— 9KG 媒体库自动洗板网关（容器化版本）。"""

from datetime import datetime, timedelta, timezone
import os

# 基础语义版本号：功能有迭代时手动递增
BASE_VERSION = "9.32.1"

__version__ = BASE_VERSION


def _build_info() -> dict:
    """读取构建期注入的信息（commit、构建时间）。

    镜像构建时通过环境变量写入：
        XIBAN_BUILD_COMMIT     git 短 commit
        XIBAN_BUILD_TIME       ISO 时间
    本地开发时读不到，返回空值，界面只显示版本号。
    """
    return {
        "commit": (os.environ.get("XIBAN_BUILD_COMMIT") or "").strip(),
        "build_time": (os.environ.get("XIBAN_BUILD_TIME") or "").strip(),
    }


def _build_date(btime: str) -> str:
    """将 ISO-8601 构建时间转换为当前时区（默认 Asia/Shanghai）的 YYYY-MM-DD。"""
    raw = (btime or "").strip()
    if not raw:
        return ""
    try:
        iso = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is not None:
            tz_name = (os.environ.get("TZ") or "Asia/Shanghai").strip()
            target_tz = None
            try:
                from zoneinfo import ZoneInfo

                target_tz = ZoneInfo(tz_name)
            except Exception:
                if tz_name in ("Asia/Shanghai", "Asia/Chongqing", "Asia/Hong_Kong", "Asia/Taipei", "PRC"):
                    target_tz = timezone(timedelta(hours=8))
            dt = dt.astimezone(target_tz) if target_tz is not None else dt.astimezone()
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        return raw[:10]


def version_full() -> str:
    """完整版本字符串，用于界面右下角展示。

    形如： v9.21.0+1b2ab11 · 2026-12-05
    没有构建信息时退化为 v9.21.0。
    """
    info = _build_info()
    commit = info["commit"]
    btime = info["build_time"]

    ver = f"v{__version__}"
    if commit:
        ver += f"+{commit[:7]}"

    # 构建时间按本地/TZ 时区取日期部分
    date = _build_date(btime)
    if date:
        return f"{ver} · {date}"
    return ver


def cache_key() -> str:
    """静态资源缓存键，形如 ``9.26.0-8aa2890``。

    升级镜像后浏览器若仍用旧的 app.js / app.css，界面看起来就像"没更新"；
    模板里给静态文件加 ``?v=<cache_key>`` 可以直接破掉这种缓存。
    """
    commit = _build_info()["commit"][:7]
    return f"{__version__}-{commit}" if commit else __version__


def create_app():
    """延迟导入，避免 ``python -m app`` 与包 ``app`` 同名冲突。"""
    from .factory import create_app as _create_app

    return _create_app()
