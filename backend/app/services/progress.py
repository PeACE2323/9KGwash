"""扫描进度登记表（进程内内存）。

三类耗时扫描（空间猎犬 / 影片查重 / LTX 洗版）共用一个登记表：
扫描方在开始、每次推进、结束时调用 ``begin`` / ``update`` / ``finish``，
前端轮询 ``GET /api/progress`` 就能显示「一共多少个 / 已扫多少个 / 百分比」。

只做进程内内存状态，不落盘——部署是单 worker（gunicorn -w 1），
且进度本身只在扫描进行时有意义，重启丢失无所谓。
"""

from __future__ import annotations

import threading
import time

_lock = threading.RLock()
_state: dict[str, dict] = {}

# 进度条的三个来源，顺序即前端展示顺序
KINDS = ("hound", "dedup", "ltx")

LABELS = {
    "hound": "空间猎犬",
    "dedup": "影片查重",
    "ltx": "LTX 洗版",
}

UNITS = {
    "hound": "个目录",
    "dedup": "个目录",
    "ltx": "个条目",
}


def _blank(kind: str) -> dict:
    return {
        "kind": kind,
        "label": LABELS.get(kind, kind),
        "unit": UNITS.get(kind, ""),
        "running": False,
        "total": 0,
        "current": 0,
        "percent": 0,
        "phase": "",
        "detail": "",
        "elapsed": 0.0,
        "ok": None,
        "message": "",
        "started_at": 0.0,
        "finished_at": 0.0,
    }


def _percent(total: int, current: int) -> int:
    if total <= 0:
        return 0
    return max(0, min(100, int(current * 100 / total)))


def _view(item: dict) -> dict:
    """算好 percent 与 elapsed 再给出去，避免前端各算一遍。"""
    out = dict(item)
    now = time.time()
    started = float(item.get("started_at") or 0.0)
    finished = float(item.get("finished_at") or 0.0)
    if item.get("running"):
        out["percent"] = _percent(int(item.get("total") or 0), int(item.get("current") or 0))
        out["elapsed"] = round(now - started, 1) if started else 0.0
    else:
        out["percent"] = 100 if item.get("ok") and finished else _percent(
            int(item.get("total") or 0), int(item.get("current") or 0)
        )
        out["elapsed"] = round(finished - started, 1) if started and finished else 0.0
    return out


def begin(kind: str, total: int = 0, phase: str = "", detail: str = "") -> dict:
    """标记某类扫描开始（会覆盖上一次的记录）。"""
    item = _blank(kind)
    item.update(
        running=True,
        total=max(0, int(total or 0)),
        current=0,
        phase=phase,
        detail=detail,
        started_at=time.time(),
    )
    with _lock:
        _state[kind] = item
    return _view(item)


def update(
    kind: str,
    current: int | None = None,
    total: int | None = None,
    phase: str | None = None,
    detail: str | None = None,
) -> dict | None:
    """推进进度。扫描已结束（或从未开始）时忽略，不会把旧记录复活。"""
    with _lock:
        item = _state.get(kind)
        if not item or not item.get("running"):
            return None
        if current is not None:
            item["current"] = max(0, int(current))
        if total is not None:
            item["total"] = max(0, int(total))
            # 总数变小（换阶段重算）时别让 current 超过它
            if item["total"] and item["current"] > item["total"]:
                item["current"] = item["total"]
        if phase is not None:
            item["phase"] = phase
        if detail is not None:
            item["detail"] = detail
        return _view(item)


def finish(
    kind: str,
    ok: bool = True,
    message: str = "",
    current: int | None = None,
    total: int | None = None,
) -> dict | None:
    """标记扫描结束，并保留最后一帧供页面显示结果。"""
    with _lock:
        item = _state.get(kind)
        if not item:
            return None
        if current is not None:
            item["current"] = max(0, int(current))
        if total is not None:
            item["total"] = max(0, int(total))
            if item["total"] and item["current"] > item["total"]:
                item["current"] = item["total"]
        item.update(
            running=False,
            ok=bool(ok),
            message=message or "",
            finished_at=time.time(),
        )
        return _view(item)


def is_running(kind: str) -> bool:
    with _lock:
        item = _state.get(kind)
        return bool(item and item.get("running"))


def snapshot(kind: str) -> dict:
    """取某一类扫描的当前状态；从未跑过时返回空态。"""
    with _lock:
        item = _state.get(kind)
        if not item:
            return _blank(kind)
        return _view(item)


def all_snapshots() -> dict:
    return {kind: snapshot(kind) for kind in KINDS}


def any_running() -> bool:
    with _lock:
        return any(bool(it.get("running")) for it in _state.values())


def reset(kind: str | None = None) -> None:
    """清空进度（测试与人工重置用）。"""
    with _lock:
        if kind:
            _state.pop(kind, None)
        else:
            _state.clear()
