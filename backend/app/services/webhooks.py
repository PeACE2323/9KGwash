"""Webhook 处理器：CD2(CMS) 通关 + Emby 中转与幽灵删除防御。

``handle_cd2``      -> 对应原 /webhook：等待挂载同步 -> 分盘缓冲 -> 洗板
``handle_emby``     -> 对应原 /emby_webhook：拦截/放行删除通知并转发给 DB online
"""

from __future__ import annotations

import copy
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

from .. import config
from ..logging_setup import categorized
from ..services import fs, history, meta_backup, naming, washer
from ..services.fanhao import get_weight_and_fanhao, is_jav, parse_fanhao_info

# 本模块日志统一打上分类标签，供前端「活动日志」按标签页筛选
logger = categorized("emby")


# ---------------------------------------------------------------------------
# CD2 通知的异步执行
#
# handle_cd2 会同步等待挂载刷出（最多 60s），分盘还要再等 20s。
# 若直接在请求线程里跑，8 个并发 webhook 就能占满 gunicorn 的全部线程，
# 导致 Web UI 完全无响应。
# 这里改为「立即返回 + 后台线程池处理」，并限制排队上限防止内存无限增长。
# ---------------------------------------------------------------------------
_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="cd2-wash")
_pending = 0
_pending_guard = threading.Lock()
_MAX_PENDING = 30


def _run_cd2(payload) -> None:
    global _pending
    try:
        handle_cd2(payload)
    except Exception as e:  # noqa: BLE001
        logger.error(f"🚀 [通关] 后台处理异常: {e}")
    finally:
        with _pending_guard:
            _pending = max(0, _pending - 1)


def enqueue_cd2(payload) -> bool:
    """把 CD2 通知丢到后台线程池，立即返回。

    返回 False 表示队列已满、本次通知被丢弃（会写日志提醒）。
    """
    global _pending
    with _pending_guard:
        if _pending >= _MAX_PENDING:
            logger.warning(
                f"⚠️ [通关] 待处理通知已达上限 {_MAX_PENDING} 个，本次通知已丢弃，"
                f"请检查挂载是否正常或降低 CD2 推送频率。"
            )
            return False
        _pending += 1
    _pool.submit(_run_cd2, payload)
    return True


def pending_count() -> int:
    with _pending_guard:
        return _pending


# ---------------------------------------------------------------------------
# CD2 / CMS 新增文件通知
# ---------------------------------------------------------------------------
def _resolve_cd2_path(file_rel_path: str, mount_base: str, watched: list[str]):
    """由 CD2 传来的相对路径解析出「对应监听目录的相对子路径」。

    CD2/CMS 传的是网盘内的相对路径，可能有两种写法：
      A) 含网盘根内的顶层目录： /115open/9KG/STRM/xxx
      B) 与网盘根平级：         /9KG/STRM/xxx

    而配置里的监听目录也可能被归一成任意一种写法。
    这里做双向兼容：找到最匹配的监听目录，然后把「监听目录之后的部分」
    作为相对尾巴返回，避免把网盘根重复拼接两遍。

    返回 (命中的监听目录, 相对尾巴)；未命中返回 ("", "")。
    """
    rel = "/" + str(file_rel_path or "").lstrip("/")

    best_w, best_tail = "", ""
    for w in watched:
        w = "/" + str(w or "").lstrip("/").rstrip("/")
        if not w or w == "/":
            continue

        # 写法 A：路径以监听目录开头 -> 尾巴是监听目录之后的部分
        if rel == w or rel.startswith(w + "/"):
            tail = rel[len(w):]
            # 选最长匹配（避免 /9KG 抢先匹配 /9KG/STRM）
            if len(w) > len(best_w):
                best_w, best_tail = w, tail
            continue

        # 写法 B：监听目录出现在路径中（如 /9KG/STRM 出现在 /115open/9KG/STRM/x）
        marker = w + "/"
        pos = rel.find(marker)
        if pos > 0:
            tail = rel[pos + len(w):]
            if len(w) > len(best_w):
                best_w, best_tail = w, tail
            continue

        # 写法 C：路径正好以监听目录结尾（无后续文件），尾巴为空
        if rel.endswith(w):
            pos = rel.rfind(w)
            if pos > 0:
                tail = rel[pos + len(w):]
                if len(w) > len(best_w):
                    best_w, best_tail = w, tail

    return best_w, best_tail


def handle_cd2(payload) -> None:
    if not payload or "data" not in payload:
        return

    mount_base = config.mount_base_path().rstrip("/")
    watched = config.watched_dirs()

    for item in payload["data"]:
        if item.get("action") in ["create", "rename"] and str(item.get("is_dir", "false")).lower() == "false":
            file_rel_path = item.get("destination_file") or item.get("source_file", "")

            hit_dir, tail = _resolve_cd2_path(file_rel_path, mount_base, watched)
            if not hit_dir:
                # 不属于监听目录：不处理，但留下痕迹，避免以后排查时「毫无日志」
                logger.info(
                    f"⏭️ [跳过] 不属于任何监听目录: {file_rel_path} "
                    f"(当前监听目录: {', '.join(watched) or '未配置'})"
                )
                continue

            # 用「监听目录对应的网盘绝对路径 + 尾巴」拼出真实本地路径，
            # 这样无论 CD2 传的是哪种写法，都不会把网盘根重复拼接。
            local_file_path = config.mount_path_for(hit_dir) + tail
            basename = os.path.basename(local_file_path)

            # 自动洗板总开关：关闭时不等待挂载、不洗板、不删任何文件，
            # 但仍然记录日志，方便确认「通知收到了，只是按设置跳过」。
            # 查重页的「一键洗板清理」是手动操作，不走这里，不受影响。
            if not config.get_wash_enabled():
                logger.info(
                    f"⏸️ [洗板已关闭] 收到新文件通知 [{basename}]，"
                    f"按「自动洗板」开关设置跳过，未做任何改动。"
                )
                continue

            logger.info(f"🚀 [通关] 新增目标视频 [{basename}]，开始智能等待挂载同步...")

            waited = 0
            found = False
            while waited < 60:
                if os.path.exists(local_file_path):
                    found = True
                    break
                time.sleep(5)
                waited += 5

            if not found:
                logger.warning(f"⚠️ [失败] 等待超时，本地未刷出该文件: {local_file_path}")
                continue

            _, _, target_is_part = get_weight_and_fanhao(basename)
            if target_is_part:
                logger.info(
                    f"⏳ [分盘缓冲] 发现分盘文件 [{basename}]，延迟挂起 20 秒，等待同阵列其余分盘完全落盘..."
                )
                time.sleep(20)

            washer.process_xiban(local_file_path)


# ---------------------------------------------------------------------------
# Emby 删除通知中转
# ---------------------------------------------------------------------------
def _drop_backup_for_deleted(item_path: str, item_name: str, fanhao: str, basename: str) -> None:
    """影片被真正删除时，把元数据备份里对应的那份快照也删掉。

    内部用 ``require_missing=True``：只有元数据目录确实已经不存在才删，
    避免刮削重建目录的瞬间把还需要的快照误删。
    """
    if not meta_backup.is_enabled():
        return
    label = basename or item_name
    r: dict = {}
    # Emby 有时先发通知、再删文件，这里给最多 ~5 秒的宽限，
    # 等元数据目录真的消失后再确认「确实删了」。
    for attempt in range(3):
        try:
            r = meta_backup.drop_for_deleted_item(
                item_path, item_name=basename or item_name, fanhao=fanhao
            )
        except Exception as e:  # noqa: BLE001
            logger.error(f"🗂️ [备份清理] ❌ 异常: {e}")
            return
        if r.get("ok"):
            logger.info(
                f"🗂️ [备份清理] 影片 {label} 已确认真实删除，"
                f"同步删除备份快照: {r.get('removed') or r.get('dir') or ''}"
            )
            return
        if r.get("reason") != "kept":
            break
        if attempt < 2:
            time.sleep(1.5)

    if r.get("reason") not in ("disabled", "no_backup", "kept"):
        logger.warning(f"🗂️ [备份清理] ⚠️ 跳过（{r.get('reason')}）: {label}")


def _swap_western_date(text: str, src: str, dst: str) -> str:
    """把 ``text`` 里的日期串 ``src`` 换成 ``dst``（要求两侧不是数字）。

    不能用 ``str.replace``：``2026.11.07`` 里本身就含有 ``26.11.07``，
    直接替换会得到 ``202026.11.07``。加上数字边界后，四位年份里的那截
    「26.11.07」前面紧邻 ``0``，会被边界挡掉。
    """
    pattern = re.compile(r"(?<!\d)" + re.escape(src) + r"(?!\d)")
    return pattern.sub(lambda _m: dst, text)


def _db_notify_payloads(payload, western: bool) -> list[dict]:
    """为 DB online 生成转发负载，欧美番号同时给出两种日期写法。

    媒体库里的记录有可能是按 ``Blackedraw.2026.11.07`` 建的，也有可能是按
    ``Blackedraw.26.11.07`` 建的；删除通知只带一种写法会漏删另一条记录。
    这里对 ``Item.Name`` / ``Item.Path`` 做日期段替换，得到两份负载分别发送。

    非欧美影片、或名称里识别不到「厂牌.年.月.日」时，原样返回单份负载。
    """
    if not western:
        return [payload]

    item = payload.get("Item")
    if not isinstance(item, dict):
        return [payload]

    name = item.get("Name") if isinstance(item.get("Name"), str) else ""
    path = item.get("Path") if isinstance(item.get("Path"), str) else ""

    forms = naming.western_date_forms(path) or naming.western_date_forms(name)
    if len(forms) != 2:
        return [payload]
    full, short = forms

    out: list[dict] = []
    for src, dst in ((short, full), (full, short)):
        clone = copy.deepcopy(payload)
        fwd_item = clone.get("Item")
        if isinstance(fwd_item, dict):
            for key in ("Name", "Path"):
                value = fwd_item.get(key)
                if isinstance(value, str):
                    fwd_item[key] = _swap_western_date(value, src, dst)
        out.append(clone)
    return out


def handle_emby(payload, incoming_headers) -> tuple[str, str]:
    """返回 (判定结果, 说明)，判定结果用于 HTTP 响应体。"""
    if not payload:
        return "OK", "空负载"

    event_type = payload.get("Event", "")
    item = payload.get("Item", {}) or {}
    item_type = item.get("Type", "")
    item_path = item.get("Path", "")
    item_name = item.get("Name", "")

    canonical_fanhao = ""

    if event_type == "library.deleted":
        if item_type not in ["Movie", "Episode", "Video"]:
            logger.info(f"ℹ️ [忽略] Emby 报告删除了非影视对象 [{item_type}]: {item_name}，直接无视！")
            return "Ignored Non-Media", "非影视对象"

        if item_path:
            time.sleep(2.5)
            if os.path.exists(item_path):
                logger.info(f"👻 [幽灵防御] 拦截虚假删除: {item_name}。物理路径依然存在，直接丢弃！")
                return "Phantom Deletion Ignored", "物理路径仍存在"

        basename = os.path.splitext(os.path.basename(item_path))[0] if item_path else item_name
        canonical_fanhao, raw_fanhao, _ = parse_fanhao_info(basename)

        if not is_jav(canonical_fanhao):
            logger.info(f"⚠️ [放行] 欧美/非 JAV 影片 {basename} 被删，正常放行转发。")
            _drop_backup_for_deleted(item_path, item_name, canonical_fanhao, basename)
        else:
            hist = history.purge_expired()

            if basename in hist:
                logger.info(f"🛡️ [精准拦截] JAV 影片 {basename} 被删。查阅档案确认由洗板网关物理清理，丢弃不转发。")
                return "Intercepted", "命中洗板档案"

            search_fanhao = canonical_fanhao if config.get_ignore_leading_digits() else raw_fanhao
            logger.info(
                f"🕵️ [补充防御] 档案未记录 [{basename}]，启动【本地极速扫描】确认是否为真实物理删除 "
                f"(搜寻特征: {search_fanhao})..."
            )

            folder_still_exists = False
            for w in config.watched_dirs():
                meta_path = config.meta_path_for(w)
                if fs.fast_check_folder_exists(meta_path, search_fanhao):
                    folder_still_exists = True
                    break

            if folder_still_exists:
                logger.info(
                    f"👻 [幽灵拦截] 发现【本地】依然存活包含 [{search_fanhao}] 的物理文件夹！"
                    f"判定为刮削/转移替换产生的虚假删除，直接丢弃通知！"
                )
                return "Phantom Deletion Ignored", "本地目录仍存在"

            logger.info("✅ [核实真删] 本地关联目录确已消失。确认为真实手动删除事件，予以放行转发。")
            _drop_backup_for_deleted(item_path, item_name, canonical_fanhao, basename)

            if config.get_ignore_leading_digits() and raw_fanhao != canonical_fanhao:
                if isinstance(payload.get("Item"), dict):
                    if isinstance(payload["Item"].get("Name"), str):
                        payload["Item"]["Name"] = payload["Item"]["Name"].replace(raw_fanhao, canonical_fanhao)
                    if isinstance(payload["Item"].get("Path"), str):
                        payload["Item"]["Path"] = payload["Item"]["Path"].replace(raw_fanhao, canonical_fanhao)
                logger.info(f"✂️ [通知降噪] 转发删除通知前，已剔除数据内数字前缀: {raw_fanhao} -> {canonical_fanhao}")

    db_webhook = config.get_db_webhook()
    if db_webhook:
        # 欧美番号：库里可能按四位年份建记录、也可能按两位年份建记录，
        # 删除通知两种写法都要发一次（见 _db_notify_payloads）。
        western = event_type == "library.deleted" and not is_jav(canonical_fanhao)
        targets = _db_notify_payloads(payload, western)
        headers = {k: v for k, v in (incoming_headers or {}).items() if k.lower() != "host"}
        for idx, body in enumerate(targets, 1):
            fwd_item = body.get("Item", {}) or {}
            tag = f"（{idx}/{len(targets)}）" if len(targets) > 1 else ""
            logger.info(
                f"📤 [中转转发] 将 Emby 事件 [{event_type}] ({fwd_item.get('Name', '')}) "
                f"转发至 DB online{tag}..."
            )
            try:
                resp = requests.post(db_webhook, json=body, headers=headers, timeout=5)
                logger.info(f"   [反馈] DB online 返回状态码: {resp.status_code}")
            except Exception as e:  # noqa: BLE001
                logger.error(f"   [转发失败] {e}")

    return "Forwarded", "已转发"
