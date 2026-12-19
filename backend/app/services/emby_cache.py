"""Emby 媒体库同步缓存（独立于 LTX 洗版状态）。

数据独立存于 ``/config/emby_cache.json``，仅保存从 Emby 同步下来的媒体库列表、
影片条目元数据与最近一次刷新摘要。LTX 洗版可单向读取这里的封面/条目信息，
但 Emby 刷新本身不触发、也不污染 LTX 候选与判定状态。
"""

from __future__ import annotations

import json
import os
import threading
import time

from .. import config as app_config
from ..logging_setup import categorized

emby_logger = categorized("emby")

# 安全阀：与 ltx_store 对齐，防止极端情况下缓存文件无限膨胀
MAX_CACHE_ITEMS = 200000

_lock = threading.RLock()
_cache: dict | None = None
_cache_path: str | None = None


def cache_file() -> str:
    """动态返回缓存文件路径，便于运行期/测试切换 ``XIBAN_CONFIG_DIR``。"""
    return os.path.join(app_config.CONFIG_DIR, "emby_cache.json")


def _empty_cache() -> dict:
    return {"libraries": {}, "items": {}, "refresh": {}}


def _atomic_write_json(path: str, data, indent: int = 2) -> None:
    """临时文件 + fsync + os.replace，避免容器强杀时留下截断文件。"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp_path = path + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=indent)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


def _read_json(path: str, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, type(default)) else default
    except Exception as e:  # noqa: BLE001
        backup = f"{path}.broken-{int(time.time())}"
        try:
            with open(path, "r", encoding="utf-8-sig") as src, open(backup, "w", encoding="utf-8") as dst:
                dst.write(src.read())
            emby_logger.warning(f"📺 [Emby 同步] 缓存文件解析失败: {e}，已备份为 {os.path.basename(backup)}")
        except OSError:
            emby_logger.warning(f"📺 [Emby 同步] 缓存文件解析失败: {e}，本次使用空缓存。")
        return default


def load_cache() -> dict:
    global _cache, _cache_path
    with _lock:
        path = cache_file()
        if _cache is not None and _cache_path == path:
            return _cache
        raw = _read_json(path, {})
        st = _empty_cache()
        for key in st:
            if isinstance(raw.get(key), type(st[key])):
                st[key] = raw[key]
        _cache = st
        _cache_path = path
        return _cache


def save_cache() -> None:
    with _lock:
        path = cache_file()
        st = load_cache()
        items = st.get("items") or {}
        if len(items) > MAX_CACHE_ITEMS:
            keep = sorted(items.items(), key=lambda kv: kv[1].get("updated_at", 0), reverse=True)
            st["items"] = dict(keep[:MAX_CACHE_ITEMS])
        try:
            _atomic_write_json(path, st)
        except Exception as e:  # noqa: BLE001
            emby_logger.warning(f"📺 [Emby 同步] 缓存写入失败: {e}")


def reset_cache() -> None:
    """仅清空内存缓存对象（下次读取会重新加载磁盘文件）。"""
    global _cache, _cache_path
    with _lock:
        _cache = None
        _cache_path = None


def clear_cache() -> None:
    """清空内存与磁盘上的 Emby 同步缓存。"""
    global _cache, _cache_path
    with _lock:
        _cache = _empty_cache()
        _cache_path = cache_file()
        save_cache()


def upsert_library(lib_id: str, **fields) -> dict:
    lib_id = str(lib_id or "").strip()
    if not lib_id:
        return {}
    with _lock:
        libs = load_cache().setdefault("libraries", {})
        cur = dict(libs.get(lib_id) or {})
        cur.update({k: v for k, v in fields.items() if v is not None})
        cur["id"] = lib_id
        cur["updated_at"] = time.time()
        libs[lib_id] = cur
        return dict(cur)


def all_libraries() -> dict:
    with _lock:
        return {k: dict(v) for k, v in (load_cache().get("libraries") or {}).items()}


def upsert_item(emby_id: str, **fields) -> dict:
    """按 ``emby_id`` 写入或更新一条 Emby 影片缓存记录。"""
    eid = str(emby_id or "").strip()
    if not eid:
        return {}
    with _lock:
        items = load_cache().setdefault("items", {})
        cur = dict(items.get(eid) or {})
        cur.update({k: v for k, v in fields.items() if v is not None})
        cur["emby_id"] = eid
        cur["updated_at"] = time.time()
        items[eid] = cur
        return dict(cur)


def get_item(emby_id: str) -> dict:
    eid = str(emby_id or "").strip()
    if not eid:
        return {}
    with _lock:
        return dict((load_cache().get("items") or {}).get(eid) or {})


def all_items() -> dict:
    with _lock:
        return {k: dict(v) for k, v in (load_cache().get("items") or {}).items()}


def find_by_fanhao(fanhao_key: str) -> dict:
    """按番号反查 Emby 缓存中的一条记录（供 LTX 单向复用封面缓存）。"""
    needle = str(fanhao_key or "").strip().upper()
    if not needle:
        return {}
    with _lock:
        best: dict | None = None
        for it in (load_cache().get("items") or {}).values():
            if str(it.get("fanhao") or "").strip().upper() != needle:
                continue
            if best is None or float(it.get("updated_at") or 0) > float(best.get("updated_at") or 0):
                best = it
        return dict(best) if best else {}


def remove_items(emby_ids: list[str]) -> int:
    removed = 0
    with _lock:
        items = load_cache().get("items") or {}
        for eid in emby_ids:
            key = str(eid or "").strip()
            if key and key in items:
                items.pop(key, None)
                removed += 1
    return removed


def set_refresh_result(**fields) -> None:
    """记录最近一次 Emby 同步刷新的结果摘要。"""
    with _lock:
        cur = dict(fields)
        cur["at"] = time.time()
        load_cache()["refresh"] = cur


def refresh_result() -> dict:
    with _lock:
        return dict(load_cache().get("refresh") or {})
