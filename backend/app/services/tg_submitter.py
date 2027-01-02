"""LTX 频道投稿：Telegram Userbot（Telethon）登录与投稿 Bot 状态机。

设计要点：
- 独立后台 ``asyncio`` 事件循环线程运行 ``TelegramClient``，适配 Flask/gunicorn 单 worker 多线程模型。
- 查重与投稿共用全局互斥锁 ``_bot_lock``，严格串行，防止同一 Bot 会话串台。
- 回复解析全部拆为纯函数（``parse_check_reply`` / ``parse_verify_reply`` / ``parse_success_reply``），
  按预期特征文本与番号匹配，自动忽略用户平时用同账号取链触发的无关消息。
- 任一步命中风控/暂停/封禁文案立刻触发熔断（``ltx_submit_store.set_paused(True, reason)``）。
"""

from __future__ import annotations

import asyncio
import os
import random
import re
import threading
import time
from urllib.parse import urlparse

from ..logging_setup import categorized
from . import fanhao as fanhao_svc
from . import javdb_crawler, ltx_submit_store

logger = categorized("submit")

try:
    from telethon import TelegramClient
    from telethon.errors import (
        FloodWaitError,
        PasswordHashInvalidError,
        PhoneCodeInvalidError,
        SessionPasswordNeededError,
    )
except ImportError:  # pragma: no cover
    TelegramClient = None  # type: ignore[assignment]
    FloodWaitError = Exception  # type: ignore[assignment]
    PasswordHashInvalidError = Exception  # type: ignore[assignment]
    PhoneCodeInvalidError = Exception  # type: ignore[assignment]
    SessionPasswordNeededError = Exception  # type: ignore[assignment]

try:
    import segno
except ImportError:  # pragma: no cover
    segno = None  # type: ignore[assignment]

try:
    import socks
except ImportError:  # pragma: no cover
    socks = None  # type: ignore[assignment]

# 全局 Bot 会话互斥锁（查重与投稿串行）
_bot_lock = threading.Lock()

# Bot 单步回复默认等待超时（秒）；该 Bot 后台查重常需 20~35s
DEFAULT_BOT_REPLY_TIMEOUT = 90.0


def _resolve_bot_timeout(cfg: dict | None, timeout: float | None = None) -> float:
    """解析 Bot 等待超时：显式传参优先，否则读取配置 BOT_REPLY_TIMEOUT；0 表示不限制。"""
    if timeout is not None:
        val = float(timeout)
        return 0.0 if val <= 0 else max(0.1, val)
    raw = (cfg or {}).get("BOT_REPLY_TIMEOUT")
    if raw is not None and str(raw).strip() != "":
        try:
            val = float(raw)
            return 0.0 if val <= 0 else max(10.0, min(600.0, val))
        except (TypeError, ValueError):
            pass
    return DEFAULT_BOT_REPLY_TIMEOUT


def _bounded_sub_timeout(wait_timeout: float, cap: float) -> float:
    """辅助探活/返回面板/立即发布等子等待的上限超时，避免主超时为 0 时无响应死锁。"""
    return float(cap) if wait_timeout <= 0 else min(float(wait_timeout), float(cap))


def _brief_text(text: str, max_len: int = 240) -> str:
    """将多行消息折叠为单行摘要，便于日志排查。"""
    s = re.sub(r"\s*\n+\s*", " / ", str(text or "")).strip()
    if len(s) > max_len:
        return s[:max_len] + "…"
    return s


def _brief_buttons(buttons) -> str:
    flat = _flatten_buttons(buttons)
    return "[" + ", ".join(flat[:12]) + "]" if flat else "[]"


# 风控 / 封禁 / 违规关键词（移除裸词「24 小时」，改为上下文正则 _RISK_24H_RE 防止误杀正常提示）
_RISK_KEYWORDS = (
    "暂停 Bot",
    "暂停取链",
    "暂停使用",
    "暂停投稿",
    "禁止使用",
    "禁止投稿",
    "封禁",
    "已被封",
    "已被禁",
    "违规",
    "操作过于频繁",
    "请求过于频繁",
    "额度不足",
    "触发限制",
    "账户受限",
    "账号受限",
    "限制使用",
    "FloodWait",
)

_RISK_24H_RE = re.compile(
    r"(?:暂停|封禁|禁言|限制|冻结|拉黑|处罚|惩罚)[^\n]{0,24}24\s*小时"
    r"|24\s*小时[^\n]{0,16}(?:内禁止|内暂停|内无法使用|内不可使用|后解封|后恢复)",
    re.IGNORECASE,
)

# Jasna 新旧取链余额回执（如「剩余 0 点」「本次需 1 点，剩余 0 点」）
_JASNA_POINT_RECEIPT_RE = re.compile(r"剩余\s*\d+(?:\.\d+)?\s*点")

# 查重「阻塞 / 已收录」判断词
_DUP_BLOCK_KEYWORDS = (
    "已收录相同文件",
    "找到相同文件",
    "已存在相同文件",
    "已经收录",
    "重复投稿",
    "已有相同投稿",
    "正在等待发布",
    "已提交此稿",
)


# ---------------------------------------------------------------------------
# 通用工具（纯函数）
# ---------------------------------------------------------------------------
def parse_proxy_url(proxy_url: str):
    """将 ``http://`` / ``socks5://`` / ``socks4://`` URL 转为 Telethon 兼容代理元组。"""
    text = str(proxy_url or "").strip()
    if not text:
        return None
    if socks is None:
        return None
    parsed = urlparse(text)
    scheme = (parsed.scheme or "").lower()
    host = parsed.hostname
    port = parsed.port
    if not host or not port:
        return None
    if scheme in ("socks5", "socks5h"):
        ptype = socks.SOCKS5
    elif scheme in ("socks4", "socks4a"):
        ptype = socks.SOCKS4
    elif scheme in ("http", "https"):
        ptype = socks.HTTP
    else:
        return None
    rdns = True
    if parsed.username is not None:
        return (ptype, host, int(port), rdns, parsed.username, parsed.password or "")
    return (ptype, host, int(port), rdns)


def detect_risk_or_ban(text: str) -> str:
    """检测 Bot 回复中是否含暂停/封禁/违规/限流等高危文案。命中返回原因，否则空串。"""
    body = str(text or "")
    if not body:
        return ""
    # 正常引导/核对/成功面板直接放行，防止影片标题或常规说明触发误熔断
    if "搬运投稿" in body and "请提交搬运资源对应的网站链接" in body:
        return ""
    if "色花堂投稿" in body and ("请提交色花堂" in body or "帖子链接" in body):
        return ""
    if "核对投稿番号" in body:
        return ""
    if "投稿成功" in body and "发布队列" in body:
        return ""

    filtered_lines: list[str] = []
    for line in body.splitlines():
        if not line.strip():
            continue
        if any(p in line for p in ("若被举报", "如被举报", "仅适用于非新资源", "为了保护投稿人")):
            continue
        filtered_lines.append(line)
    effective_body = "\n".join(filtered_lines)
    if not effective_body:
        return ""

    low_body = effective_body.lower()
    for kw in _RISK_KEYWORDS:
        if kw.lower() in low_body:
            # 同账号取链额度不足提示（投稿反而赚取额度），不是风控或封禁
            if kw == "额度不足" and (
                "成功投稿可获得额度" in body
                or "未扣额度" in body
                or ("本次需" in body and "剩余额度" in body)
                or (("本次需" in body or "需 " in body or "需" in body) and _JASNA_POINT_RECEIPT_RE.search(body))
            ):
                continue
            return f"Bot 返回疑似风控/限制文案（命中「{kw}」）"

    m_24 = _RISK_24H_RE.search(effective_body)
    if m_24:
        return f"Bot 返回疑似风控/限制文案（命中「{m_24.group(0).strip()}」）"
    return ""


def _norm_fanhao(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).upper()


def _flatten_buttons(buttons) -> list[str]:
    out: list[str] = []
    if not buttons:
        return out
    for item in buttons:
        if isinstance(item, (list, tuple)):
            out.extend(_flatten_buttons(item))
        elif hasattr(item, "text"):
            out.append(str(getattr(item, "text") or "").strip())
        else:
            t = str(item or "").strip()
            if t:
                out.append(t)
    return out


def find_button_text(buttons, keyword: str) -> str:
    """在按钮文本列表中查找包含 keyword 的按钮，返回原始按钮文本；找不到返回空串。"""
    kw = str(keyword or "").strip().lower()
    if not kw:
        return ""
    flat = _flatten_buttons(buttons)
    # 优先精确匹配（去除 emoji 与空白后比较）
    for btn in flat:
        cleaned = re.sub(r"[\s✅☑️📌🏠🌸🏷️⬜☐]+", "", btn).lower()
        if cleaned == kw:
            return btn
    for btn in flat:
        if kw in btn.lower():
            return btn
    return ""


# 查重「报错快返」关键词（如缺少扩展名/格式错误）
_FATAL_CHECK_KEYWORDS = (
    "缺少可识别的扩展名",
    "资源文件缺少",
    "ed2k 格式",
    "ed2k格式",
    "链接无效",
    "格式错误",
)

# 查重「需要补发番号」关键词（图一）
_NEED_FANHAO_KEYWORDS = (
    "未能确定唯一番号",
    "请直接发送番号",
    "发送番号查看",
)


def parse_check_reply(
    text: str,
    buttons=None,
    fanhao: str = "",
    *,
    expect_fanhao_status: bool = False,
) -> dict:
    """解析图 1 / 图 2 风格的「ED2K 查重」或「番号状态」回复。

    ``expect_fanhao_status=True`` 时仅匹配「番号状态」面板，忽略纯「ED2K 查重」消息。
    返回 ``{"matched": bool, "can_submit": bool, "need_fanhao": bool, "fatal_error": str, "reason": str, "risk": str}``。
    """
    body = str(text or "")
    flat_btns = _flatten_buttons(buttons)
    risk = detect_risk_or_ban(body)
    if risk:
        return {
            "matched": True,
            "can_submit": False,
            "need_fanhao": False,
            "fatal_error": "",
            "reason": risk,
            "risk": risk,
        }

    # 明确报错快返（如 ❌ 资源文件缺少可识别的扩展名），避免死等超时
    if "❌" in body or any(kw.lower() in body.lower() for kw in _FATAL_CHECK_KEYWORDS):
        err_msg = body.strip()[:160]
        return {
            "matched": True,
            "can_submit": False,
            "need_fanhao": False,
            "fatal_error": err_msg,
            "reason": err_msg,
            "risk": "",
        }

    if expect_fanhao_status:
        is_check_msg = "番号状态" in body
    else:
        is_check_msg = ("ED2K 查重" in body) or ("ED2K查重" in body) or ("番号状态" in body)
    if not is_check_msg:
        return {
            "matched": False,
            "can_submit": False,
            "need_fanhao": False,
            "fatal_error": "",
            "reason": "",
            "risk": "",
        }

    # 若指定了番号且消息明确写着别的番号，判定为不匹配（防串台）
    if fanhao:
        target = _norm_fanhao(fanhao)
        m_code = re.search(r"([A-Za-z0-9]{1,12}(?:-[A-Za-z0-9]+)+)\s*[·・]\s*番号状态", body)
        if m_code and _norm_fanhao(m_code.group(1)) != target:
            return {
                "matched": False,
                "can_submit": False,
                "need_fanhao": False,
                "fatal_error": "",
                "reason": "",
                "risk": "",
            }

    # 检查「进行中：...」是否不是「暂无」
    m_prog = re.search(r"进行中[:：]\s*([^\n]+)", body)
    if m_prog:
        prog_val = m_prog.group(1).strip()
        if prog_val and "暂无" not in prog_val and prog_val not in ("无", "0"):
            return {
                "matched": True,
                "can_submit": False,
                "need_fanhao": False,
                "fatal_error": "",
                "reason": f"已有进行中投稿：{prog_val[:60]}",
                "risk": "",
            }

    # 明确未找到相同文件 / 未收录
    no_same_file = (
        ("未在已收录资源或有效投稿中找到相同文件" in body)
        or ("未找到相同文件" in body)
        or ("没查询到此稿" in body)
        or ("暂未收录" in body)
        or ("未收录" in body and "暂未收录" in body)
    )
    if not no_same_file:
        for kw in _DUP_BLOCK_KEYWORDS:
            if kw in body:
                return {
                    "matched": True,
                    "can_submit": False,
                    "need_fanhao": False,
                    "fatal_error": "",
                    "reason": f"查重命中：{kw}",
                    "risk": "",
                }

    # 额外检查收录状态行
    m_col = re.search(r"收录状态[:：]\s*([^\n]+)", body)
    if m_col:
        col_val = m_col.group(1).strip()
        if "已收录" in col_val and "暂未收录" not in col_val and "未收录" not in col_val:
            return {
                "matched": True,
                "can_submit": False,
                "need_fanhao": False,
                "fatal_error": "",
                "reason": f"频道已收录：{col_val[:60]}",
                "risk": "",
            }

    has_submit_btn = bool(find_button_text(flat_btns, "进行投稿"))
    if not has_submit_btn:
        asks_fanhao = any(kw in body for kw in _NEED_FANHAO_KEYWORDS) or (
            no_same_file and ("ED2K 查重" in body or "ED2K查重" in body)
        )
        if asks_fanhao:
            return {
                "matched": True,
                "can_submit": False,
                "need_fanhao": True,
                "fatal_error": "",
                "reason": "未能确定唯一番号，需要发送番号查询",
                "risk": "",
            }
        return {
            "matched": True,
            "can_submit": False,
            "need_fanhao": False,
            "fatal_error": "",
            "reason": "查重回复中未出现「进行投稿」按钮",
            "risk": "",
        }

    if not no_same_file:
        return {
            "matched": True,
            "can_submit": False,
            "need_fanhao": False,
            "fatal_error": "",
            "reason": "未确认资源未被收录（保守跳过）",
            "risk": "",
        }

    return {
        "matched": True,
        "can_submit": True,
        "need_fanhao": False,
        "fatal_error": "",
        "reason": "未收录，可投稿",
        "risk": "",
    }


_SEHUATANG_REJECT_KEYWORDS = (
    "仅接收色花堂",
    "Jansa-LTX",
    "AI专区",
    "AI 专区",
    "标题前分类",
)

_FATAL_VERIFY_KEYWORDS = (
    "链接无效",
    "帖子不存在",
    "未找到帖子",
    "解析失败",
    "仅接收色花堂",
    "Jansa-LTX",
    "标题前分类",
)


def parse_verify_reply(text: str, buttons=None, expected_fanhao: str = "") -> dict:
    """解析图 4 风格的「核对投稿番号」回复。"""
    body = str(text or "")
    flat_btns = _flatten_buttons(buttons)
    risk = detect_risk_or_ban(body)
    if risk:
        return {
            "matched": True,
            "fanhao": "",
            "fanhao_ok": False,
            "fatal_error": "",
            "sehuatang_rejected": False,
            "buttons": flat_btns,
            "risk": risk,
        }

    if "❌" in body or any(kw.lower() in body.lower() for kw in _FATAL_VERIFY_KEYWORDS):
        sht_rejected = any(kw.lower() in body.lower() for kw in _SEHUATANG_REJECT_KEYWORDS)
        return {
            "matched": True,
            "fanhao": "",
            "fanhao_ok": False,
            "fatal_error": body.strip()[:160],
            "sehuatang_rejected": sht_rejected,
            "buttons": flat_btns,
            "risk": "",
        }

    if "核对投稿番号" not in body:
        return {
            "matched": False,
            "fanhao": "",
            "fanhao_ok": False,
            "fatal_error": "",
            "sehuatang_rejected": False,
            "buttons": flat_btns,
            "risk": "",
        }

    m = re.search(r"番号[:：]\s*([A-Za-z0-9._-]+)", body)
    got = _norm_fanhao(m.group(1)) if m else ""
    if expected_fanhao:
        exp = _norm_fanhao(expected_fanhao)
        ok = bool(got and got == exp)
    else:
        ok = bool(got)
    return {
        "matched": True,
        "fanhao": got,
        "fanhao_ok": ok,
        "fatal_error": "",
        "sehuatang_rejected": False,
        "buttons": flat_btns,
        "risk": "",
    }


def parse_success_reply(text: str) -> dict:
    """解析图 5 风格的最终投稿结果回复。

    返回 ``{"matched": bool, "ok": bool, "dup": bool, "reason": str, "risk": str}``。
    """
    body = str(text or "")
    risk = detect_risk_or_ban(body)
    if risk:
        return {"matched": True, "ok": False, "dup": False, "reason": risk, "risk": risk}

    if "投稿成功" in body or "已进入发布队列" in body or "ED2K 查重已通过" in body:
        return {"matched": True, "ok": True, "dup": False, "reason": "投稿成功", "risk": ""}

    for kw in ("重复", "已收录", "已存在", "已有提交", "正在等待发布"):
        if kw in body:
            return {"matched": True, "ok": False, "dup": True, "reason": f"提交阶段提示重复（{kw}）", "risk": ""}

    for kw in ("失败", "取消", "超时", "无效", "格式错误", "不支持"):
        if kw in body:
            return {"matched": True, "ok": False, "dup": False, "reason": body.strip()[:160], "risk": ""}

    return {"matched": False, "ok": False, "dup": False, "reason": "", "risk": ""}


# ---------------------------------------------------------------------------
# 后台 Telethon 客户端管理器
# ---------------------------------------------------------------------------
class _TGManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._client = None
        self._client_key: tuple | None = None
        self._qr_login = None
        self._phone = ""
        self._phone_code_hash = ""
        self._auth_state: dict = {
            "login_state": "idle",  # idle / qr_pending / code_pending / need_2fa / authorized / error
            "authorized": False,
            "user": None,
            "qr_svg_data_uri": "",
            "error": "",
        }

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop and self._loop.is_running():
                return self._loop
            ready = threading.Event()

            def _runner():
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                self._loop = loop
                ready.set()
                loop.run_forever()

            self._thread = threading.Thread(target=_runner, name="tg-submit-loop", daemon=True)
            self._thread.start()
            ready.wait(timeout=5)
            if self._loop is None:
                raise RuntimeError("Telegram 事件循环启动失败")
            return self._loop

    def _run_coro(self, coro, timeout: float = 60.0):
        loop = self._ensure_loop()
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        return fut.result(timeout=timeout)

    def _set_auth(self, **kwargs) -> None:
        with self._lock:
            self._auth_state.update(kwargs)

    def snapshot_auth(self) -> dict:
        with self._lock:
            snap = dict(self._auth_state)
            snap["telethon_installed"] = TelegramClient is not None
            snap["segno_installed"] = segno is not None
            snap["session_exists"] = os.path.exists(ltx_submit_store.TG_SESSION_BASE + ".session")
            return snap

    async def _get_or_create_client(self, cfg: dict):
        if TelegramClient is None:
            raise RuntimeError("缺少依赖 telethon，请重新构建镜像或安装 requirements.txt")
        api_id_raw = str(cfg.get("TG_API_ID") or "").strip()
        api_hash = str(cfg.get("TG_API_HASH") or "").strip()
        if not api_id_raw.isdigit() or not api_hash:
            raise RuntimeError("请先填写有效的 Telegram API ID 与 API Hash")
        proxy_url = str(cfg.get("PROXY_URL") or "").strip()
        key = (int(api_id_raw), api_hash, proxy_url, ltx_submit_store.TG_SESSION_BASE)

        if self._client is not None and self._client_key != key:
            try:
                await self._client.disconnect()
            except Exception:  # noqa: BLE001
                pass
            self._client = None

        if self._client is None:
            os.makedirs(os.path.dirname(ltx_submit_store.TG_SESSION_BASE) or ".", exist_ok=True)
            proxy = parse_proxy_url(proxy_url)
            self._client = TelegramClient(
                ltx_submit_store.TG_SESSION_BASE,
                int(api_id_raw),
                api_hash,
                proxy=proxy,
                connection_retries=3,
                retry_delay=2,
            )
            self._client_key = key

        if not self._client.is_connected():
            await self._client.connect()
        return self._client

    async def _refresh_me(self, cfg: dict) -> dict:
        client = await self._get_or_create_client(cfg)
        if await client.is_user_authorized():
            me = await client.get_me()
            user = {
                "id": me.id,
                "username": getattr(me, "username", "") or "",
                "first_name": getattr(me, "first_name", "") or "",
            }
            self._set_auth(
                login_state="authorized",
                authorized=True,
                user=user,
                qr_svg_data_uri="",
                error="",
            )
            return self.snapshot_auth()
        self._set_auth(authorized=False, user=None)
        if self._auth_state.get("login_state") in ("authorized", "error"):
            self._set_auth(login_state="idle", error="")
        return self.snapshot_auth()

    def refresh_status(self, cfg: dict) -> dict:
        if TelegramClient is None:
            self._set_auth(login_state="error", authorized=False, error="未安装 telethon")
            return self.snapshot_auth()
        session_exists = os.path.exists(ltx_submit_store.TG_SESSION_BASE + ".session")
        if not cfg.get("TG_API_ID") or not cfg.get("TG_API_HASH"):
            if session_exists:
                self._set_auth(
                    login_state="error",
                    authorized=False,
                    user=None,
                    error="本地已有会话文件，但尚未保存 API ID / API Hash，请填写后保存配置",
                )
            else:
                self._set_auth(authorized=False, user=None)
                if self._auth_state.get("login_state") in ("authorized", "error"):
                    self._set_auth(login_state="idle", error="")
            return self.snapshot_auth()
        # 登录流程中不打断 qr_pending / code_pending / need_2fa
        if self._auth_state.get("login_state") in ("qr_pending", "code_pending", "need_2fa"):
            return self.snapshot_auth()
        if not session_exists:
            self._set_auth(authorized=False, user=None)
            return self.snapshot_auth()
        try:
            return self._run_coro(self._refresh_me(cfg), timeout=20.0)
        except Exception as e:  # noqa: BLE001
            self._set_auth(login_state="error", authorized=False, error=f"连接 Telegram 失败: {e}")
            return self.snapshot_auth()

    async def _wait_qr_result(self, qr_login, cfg: dict) -> None:
        try:
            await qr_login.wait(timeout=120)
            await self._refresh_me(cfg)
            logger.info("📮 [投稿] Telegram 扫码登录成功。")
        except SessionPasswordNeededError:
            self._set_auth(login_state="need_2fa", qr_svg_data_uri="", error="账号已开启两步验证，请输入 2FA 密码")
            logger.info("📮 [投稿] Telegram 扫码已确认，等待输入 2FA 密码。")
        except asyncio.TimeoutError:
            self._set_auth(login_state="error", qr_svg_data_uri="", error="二维码已过期，请重新点击扫码登录")
        except Exception as e:  # noqa: BLE001
            self._set_auth(login_state="error", qr_svg_data_uri="", error=f"扫码登录失败: {e}")
        finally:
            self._qr_login = None

    async def _start_qr(self, cfg: dict) -> dict:
        client = await self._get_or_create_client(cfg)
        if await client.is_user_authorized():
            return await self._refresh_me(cfg)
        qr_login = await client.qr_login()
        self._qr_login = qr_login
        svg_uri = ""
        if segno is not None:
            svg_uri = segno.make(qr_login.url).svg_data_uri(scale=6, border=2)
        self._set_auth(
            login_state="qr_pending",
            authorized=False,
            user=None,
            qr_svg_data_uri=svg_uri,
            error="" if svg_uri else "缺少 segno 依赖，无法渲染二维码",
        )
        asyncio.create_task(self._wait_qr_result(qr_login, dict(cfg)))
        return self.snapshot_auth()

    def start_qr_login(self, cfg: dict) -> tuple[bool, dict | str]:
        try:
            res = self._run_coro(self._start_qr(cfg), timeout=30.0)
            return True, res
        except Exception as e:  # noqa: BLE001
            self._set_auth(login_state="error", error=str(e), qr_svg_data_uri="")
            return False, str(e)

    async def _send_phone(self, cfg: dict, phone: str) -> dict:
        client = await self._get_or_create_client(cfg)
        if await client.is_user_authorized():
            return await self._refresh_me(cfg)
        sent = await client.send_code_request(phone)
        self._phone = phone
        self._phone_code_hash = sent.phone_code_hash
        self._set_auth(login_state="code_pending", authorized=False, qr_svg_data_uri="", error="")
        return self.snapshot_auth()

    def start_phone_login(self, cfg: dict, phone: str) -> tuple[bool, dict | str]:
        phone = str(phone or "").strip()
        if not phone:
            return False, "请输入手机号（含国际区号，如 +8613800138000）"
        try:
            return True, self._run_coro(self._send_phone(cfg, phone), timeout=30.0)
        except Exception as e:  # noqa: BLE001
            self._set_auth(login_state="error", error=str(e))
            return False, str(e)

    async def _verify_code(self, cfg: dict, code: str) -> dict:
        client = await self._get_or_create_client(cfg)
        try:
            await client.sign_in(phone=self._phone, code=code, phone_code_hash=self._phone_code_hash)
            return await self._refresh_me(cfg)
        except SessionPasswordNeededError:
            self._set_auth(login_state="need_2fa", error="账号已开启两步验证，请输入 2FA 密码")
            return self.snapshot_auth()
        except PhoneCodeInvalidError:
            self._set_auth(error="验证码错误，请重试")
            raise RuntimeError("验证码错误，请重试")

    def verify_phone_code(self, cfg: dict, code: str) -> tuple[bool, dict | str]:
        code = str(code or "").strip()
        if not code:
            return False, "请输入验证码"
        try:
            return True, self._run_coro(self._verify_code(cfg, code), timeout=30.0)
        except Exception as e:  # noqa: BLE001
            return False, str(e)

    async def _verify_2fa(self, cfg: dict, password: str) -> dict:
        client = await self._get_or_create_client(cfg)
        try:
            await client.sign_in(password=password)
            return await self._refresh_me(cfg)
        except PasswordHashInvalidError:
            self._set_auth(error="2FA 密码错误，请重试")
            raise RuntimeError("2FA 密码错误，请重试")

    def verify_2fa(self, cfg: dict, password: str) -> tuple[bool, dict | str]:
        if not password:
            return False, "请输入两步验证（2FA）密码"
        try:
            return True, self._run_coro(self._verify_2fa(cfg, password), timeout=30.0)
        except Exception as e:  # noqa: BLE001
            return False, str(e)

    async def _logout(self) -> None:
        if self._client is not None:
            try:
                if not self._client.is_connected():
                    await self._client.connect()
                await self._client.log_out()
            except Exception:  # noqa: BLE001
                pass
            try:
                await self._client.disconnect()
            except Exception:  # noqa: BLE001
                pass
            self._client = None
            self._client_key = None
        for suffix in (".session", ".session-journal"):
            p = ltx_submit_store.TG_SESSION_BASE + suffix
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        self._set_auth(login_state="idle", authorized=False, user=None, qr_svg_data_uri="", error="")

    def logout(self) -> tuple[bool, dict | str]:
        try:
            self._run_coro(self._logout(), timeout=20.0)
            return True, self.snapshot_auth()
        except Exception as e:  # noqa: BLE001
            return False, str(e)

    # -----------------------------------------------------------------------
    # Telethon 传输层适配器（供 Bot 状态机调用）
    # -----------------------------------------------------------------------
    def create_transport(self, cfg: dict) -> "_TelethonTransport":
        bot_username = str(cfg.get("TG_BOT_USERNAME") or "").strip().lstrip("@")
        if not bot_username:
            raise RuntimeError("请先配置目标投稿 Bot 用户名")
        return _TelethonTransport(self, cfg, bot_username)


class _TelethonTransport:
    """将 Telethon 异步消息收发/点击包装成同步阻塞接口，便于与 Mock Transport 统一。"""

    def __init__(self, manager: _TGManager, cfg: dict, bot_username: str, *, poll_interval: float = 1.0) -> None:
        self._mgr = manager
        self._cfg = dict(cfg)
        self._bot_username = bot_username
        self._entity = None
        self._cursor_id = 0
        self._last_msg = None
        self._poll_interval = max(0.01, float(poll_interval))
        self._edit_watch_id: int | None = None
        self._edit_watch_sig: tuple[str, tuple[str, ...]] | None = None
        self.last_seen_replies: list[str] = []

    @staticmethod
    def _msg_sig(msg_obj) -> tuple[str, tuple[str, ...]]:
        text = str(getattr(msg_obj, "raw_text", "") or getattr(msg_obj, "text", "") or "")
        btns = tuple(_flatten_buttons(getattr(msg_obj, "buttons", None)))
        return (text, btns)

    async def _ensure_ready(self):
        client = await self._mgr._get_or_create_client(self._cfg)  # noqa: SLF001
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram 账号未登录")
        if self._entity is None:
            self._entity = await client.get_entity(self._bot_username)
            latest = await client.get_messages(self._entity, limit=1)
            if latest:
                self._cursor_id = max(self._cursor_id, int(latest[0].id))
        return client

    async def _send_and_cursor(self, text: str) -> None:
        client = await self._ensure_ready()
        sent = await client.send_message(self._entity, text)
        self._cursor_id = max(self._cursor_id, int(sent.id))
        # 发送新文本后严格等待后续新消息，禁止重读上一条 _last_msg 或继续监听旧消息编辑
        self._last_msg = None
        self._edit_watch_id = None
        self._edit_watch_sig = None

    async def _fetch_message(self, msg_id: int) -> dict | None:
        mid = int(msg_id or 0)
        if mid <= 0:
            return None
        client = await self._ensure_ready()
        m = await client.get_messages(self._entity, ids=mid)
        if m is None:
            return None
        text, btns_tuple = self._msg_sig(m)
        return {"id": int(m.id), "text": text, "buttons": list(btns_tuple), "_raw": m}

    async def _click(self, msg_obj, btn_text: str, msg_id: int = 0) -> str:
        client = await self._ensure_ready()
        target_msg = msg_obj
        if target_msg is None and int(msg_id or 0) > 0:
            target_msg = await client.get_messages(self._entity, ids=int(msg_id))
        if target_msg is None:
            target_msg = self._last_msg
        if target_msg is None:
            raise RuntimeError(f"没有可点击按钮的消息：{btn_text}")
        # Telethon 点击前先刷新一次消息以防 InlineKeyboard 已更新
        fresh = await client.get_messages(self._entity, ids=target_msg.id)
        if fresh is not None:
            target_msg = fresh
        # 推进游标到最新消息，避免点击前到达的无关消息被误当成点击响应
        latest = await client.get_messages(self._entity, limit=1)
        if latest:
            self._cursor_id = max(self._cursor_id, int(latest[0].id))
        # 记录点击前快照，仅在该消息发生原地编辑变化时才允许放行
        self._edit_watch_id = int(target_msg.id)
        self._edit_watch_sig = self._msg_sig(target_msg)
        ans = await target_msg.click(text=btn_text)
        return str(getattr(ans, "message", "") or "").strip()

    async def _wait_reply(self, predicate, timeout: float = DEFAULT_BOT_REPLY_TIMEOUT) -> dict | None:
        client = await self._ensure_ready()
        deadline = None if float(timeout or 0) <= 0 else (time.monotonic() + max(0.1, float(timeout)))
        seen_sigs: dict[int, tuple[str, tuple[str, ...]]] = {}
        self.last_seen_replies = []
        while deadline is None or time.monotonic() < deadline:
            msgs = list(await client.get_messages(self._entity, limit=15) or [])
            if self._edit_watch_id is not None and not any(int(m.id) == self._edit_watch_id for m in msgs):
                watched = await client.get_messages(self._entity, ids=self._edit_watch_id)
                if watched is not None:
                    msgs.append(watched)
            # 从旧到新检查；仅放行新消息，或点击按钮后发生原地编辑变化的目标消息
            for m in reversed(msgs):
                if getattr(m, "out", False):
                    continue
                mid = int(m.id)
                sig = self._msg_sig(m)
                is_new = mid > self._cursor_id
                is_edited = (
                    self._edit_watch_id is not None
                    and mid == self._edit_watch_id
                    and sig != self._edit_watch_sig
                )
                if not is_new and not is_edited:
                    continue
                if seen_sigs.get(mid) == sig:
                    continue
                seen_sigs[mid] = sig
                text, btns_tuple = sig
                btns = list(btns_tuple)
                if predicate(text, btns):
                    self._last_msg = m
                    if mid > self._cursor_id:
                        self._cursor_id = mid
                    self._edit_watch_id = None
                    self._edit_watch_sig = None
                    return {"id": mid, "text": text, "buttons": btns, "_raw": m}
                if len(self.last_seen_replies) < 6:
                    self.last_seen_replies.append(
                        f"msg_id={mid} btns={_brief_buttons(btns)} text={_brief_text(text, 160)}"
                    )
            await asyncio.sleep(self._poll_interval)
        return None

    def fetch_message(self, msg_id: int) -> dict | None:
        return self._mgr._run_coro(self._fetch_message(msg_id), timeout=30.0)  # noqa: SLF001

    def send_text(self, text: str) -> None:
        self._mgr._run_coro(self._send_and_cursor(text), timeout=30.0)  # noqa: SLF001

    def click_button(self, reply: dict, btn_text: str) -> str:
        raw = reply.get("_raw") if isinstance(reply, dict) else None
        mid = int(reply.get("id") or 0) if isinstance(reply, dict) else 0
        return self._mgr._run_coro(self._click(raw, btn_text, msg_id=mid), timeout=30.0)  # noqa: SLF001

    def wait_for(self, predicate, timeout: float = DEFAULT_BOT_REPLY_TIMEOUT) -> dict | None:
        coro_timeout = None if float(timeout or 0) <= 0 else (float(timeout) + 15.0)
        return self._mgr._run_coro(self._wait_reply(predicate, timeout=timeout), timeout=coro_timeout)  # noqa: SLF001


_manager = _TGManager()


def get_auth_status(cfg: dict | None = None) -> dict:
    if cfg is None:
        cfg = ltx_submit_store.current_submit_config()
    return _manager.refresh_status(cfg)


def get_auth_snapshot() -> dict:
    """不触发网络连接，直接返回内存登录态快照（供高频状态轮询）。"""
    return _manager.snapshot_auth()


def start_qr_login(cfg: dict) -> tuple[bool, dict | str]:
    return _manager.start_qr_login(cfg)


def start_phone_login(cfg: dict, phone: str) -> tuple[bool, dict | str]:
    return _manager.start_phone_login(cfg, phone)


def verify_phone_code(cfg: dict, code: str) -> tuple[bool, dict | str]:
    return _manager.verify_phone_code(cfg, code)


def verify_2fa(cfg: dict, password: str) -> tuple[bool, dict | str]:
    return _manager.verify_2fa(cfg, password)


def logout() -> tuple[bool, dict | str]:
    return _manager.logout()


# ---------------------------------------------------------------------------
# 查重与事务化投稿状态机（支持注入 Mock Transport 单测）
# ---------------------------------------------------------------------------
def _sleep_step(cfg: dict) -> None:
    dmin = float(cfg.get("STEP_DELAY_MIN", 1.5) or 0.0)
    dmax = float(cfg.get("STEP_DELAY_MAX", 3.0) or 0.0)
    if dmax <= 0:
        return
    if dmax < dmin:
        dmax = dmin
    time.sleep(random.uniform(dmin, dmax))


def _trip_circuit(
    reason: str,
    *,
    stage: str = "",
    fanhao: str = "",
    raw_text: str = "",
    buttons=None,
) -> str:
    stage_txt = stage or "未知步骤"
    fh_txt = fanhao or "-"
    raw_brief = _brief_text(raw_text, 400) if raw_text else ""
    btns_brief = _brief_buttons(buttons)
    logger.error(
        f"📮 [投稿] 触发安全熔断并暂停队列｜步骤：{stage_txt}｜番号：{fh_txt}｜原因：{reason}"
        + (f"｜按钮：{btns_brief}" if buttons else "")
        + (f"｜Bot原文：{raw_brief}" if raw_brief else "")
    )
    parts = [reason]
    if stage:
        parts.append(f"步骤：{stage}")
    if fanhao:
        parts.append(f"番号：{fanhao}")
    if raw_text:
        parts.append(f"Bot原文：{_brief_text(raw_text, 180)}")
    full_reason = "｜".join(parts)
    ltx_submit_store.set_paused(True, full_reason)
    try:
        from . import ltx_submit_pipeline  # 惰性导入避免循环依赖

        ltx_submit_pipeline.stop_crawl(f"风控熔断自动停止巡检：{reason}")
    except Exception:  # noqa: BLE001
        pass
    return full_reason


def _resolve_item_fanhao(item: dict) -> str:
    code = str(item.get("fanhao") or "").strip().upper()
    if code:
        return code
    for field in ("raw_filename", "filename", "title"):
        val = str(item.get(field) or "").strip()
        if not val:
            continue
        parsed_fh = fanhao_svc.parse_fanhao_info(val)
        if isinstance(parsed_fh, tuple) and parsed_fh and parsed_fh[0]:
            return str(parsed_fh[0]).strip().upper()
    ed2k_info = javdb_crawler.parse_ed2k(str(item.get("ed2k") or "").strip())
    if ed2k_info:
        for val in (ed2k_info.get("raw_filename"), ed2k_info.get("filename")):
            if not val:
                continue
            parsed_fh = fanhao_svc.parse_fanhao_info(str(val))
            if isinstance(parsed_fh, tuple) and parsed_fh and parsed_fh[0]:
                return str(parsed_fh[0]).strip().upper()
    return ""


def _bot_check_flow(tr, item: dict, cfg: dict, timeout: float | None = None) -> dict:
    """统一二段式查重流程（发优化 ED2K → 若 Bot 要求则补发番号查图二）。

    返回 ``{"ok": bool, "reply": dict|None, "parsed": dict, "bot_reply": str, "reason": str, "risk": str, "fatal": bool}``。
    """
    wait_timeout = _resolve_bot_timeout(cfg, timeout)
    ed2k = javdb_crawler.optimize_ed2k(str(item.get("ed2k") or "").strip())
    code = _resolve_item_fanhao(item)
    if not ed2k:
        return {
            "ok": False,
            "reply": None,
            "parsed": {},
            "bot_reply": "",
            "reason": "缺少 ED2K 链接",
            "risk": "",
            "fatal": True,
        }

    tr.send_text(ed2k)
    logger.info(
        f"📮 [投稿] {code or item.get('id')} [查重] 已发送 ED2K（{len(ed2k)} 字符，"
        f"超时={'不限' if wait_timeout <= 0 else f'{int(round(wait_timeout))}s'}）：{_brief_text(ed2k, 140)}"
    )

    def _pred(text: str, btns: list[str]) -> bool:
        return parse_check_reply(text, btns, fanhao=code)["matched"]

    t0 = time.monotonic()
    r1 = tr.wait_for(_pred, timeout=wait_timeout)
    if not r1:
        seen_tail = getattr(tr, "last_seen_replies", None) or []
        if seen_tail:
            logger.warning(f"📮 [投稿] {code or item.get('id')} [查重] 等待超时，期间未匹配消息：{' || '.join(seen_tail)}")
        return {
            "ok": False,
            "reply": None,
            "parsed": {},
            "bot_reply": "",
            "reason": f"等待 Bot 查重回复超时（已等待 {int(round(time.monotonic() - t0))}s）",
            "risk": "",
            "fatal": True,
        }
    logger.info(
        f"📮 [投稿] {code or item.get('id')} [查重] 收到回复（{time.monotonic() - t0:.1f}s，"
        f"msg_id={r1.get('id') or 0}，按钮={_brief_buttons(r1.get('buttons'))}）：{_brief_text(r1.get('text', ''), 200)}"
    )
    p1 = parse_check_reply(r1.get("text", ""), r1.get("buttons", []), fanhao=code)
    if p1.get("risk"):
        full_risk = _trip_circuit(
            p1["risk"],
            stage="ED2K查重",
            fanhao=code,
            raw_text=r1.get("text", ""),
            buttons=r1.get("buttons", []),
        )
        return {
            "ok": False,
            "reply": r1,
            "parsed": p1,
            "bot_reply": r1.get("text", ""),
            "reason": full_risk,
            "risk": full_risk,
            "fatal": True,
        }
    if p1.get("fatal_error"):
        return {
            "ok": False,
            "reply": r1,
            "parsed": p1,
            "bot_reply": r1.get("text", ""),
            "reason": p1["fatal_error"],
            "risk": "",
            "fatal": True,
        }

    if not p1.get("need_fanhao"):
        return {
            "ok": True,
            "reply": r1,
            "parsed": p1,
            "bot_reply": r1.get("text", ""),
            "reason": p1["reason"],
            "risk": "",
            "fatal": False,
        }

    # 图一：未能确定唯一番号 → 补发番号并等待图二「番号状态」面板
    if not code:
        return {
            "ok": False,
            "reply": r1,
            "parsed": p1,
            "bot_reply": r1.get("text", ""),
            "reason": "Bot 要求发送番号，但当前条目缺少番号",
            "risk": "",
            "fatal": True,
        }
    logger.info(f"📮 [投稿] {code} ED2K 查重未能确定唯一番号，自动补发番号查询。")
    _sleep_step(cfg)
    tr.send_text(code)

    def _pred_fanhao(text: str, btns: list[str]) -> bool:
        return parse_check_reply(text, btns, fanhao=code, expect_fanhao_status=True)["matched"]

    t1 = time.monotonic()
    r2 = tr.wait_for(_pred_fanhao, timeout=wait_timeout)
    if not r2:
        seen_tail = getattr(tr, "last_seen_replies", None) or []
        if seen_tail:
            logger.warning(f"📮 [投稿] {code} [查重-补发番号] 等待超时，期间未匹配消息：{' || '.join(seen_tail)}")
        return {
            "ok": False,
            "reply": None,
            "parsed": {},
            "bot_reply": r1.get("text", ""),
            "reason": f"已补发番号 {code}，等待 Bot 番号状态回复超时（已等待 {int(round(time.monotonic() - t1))}s）",
            "risk": "",
            "fatal": True,
        }
    logger.info(
        f"📮 [投稿] {code} [查重-补发番号] 收到回复（{time.monotonic() - t1:.1f}s，"
        f"msg_id={r2.get('id') or 0}，按钮={_brief_buttons(r2.get('buttons'))}）：{_brief_text(r2.get('text', ''), 200)}"
    )
    p2 = parse_check_reply(r2.get("text", ""), r2.get("buttons", []), fanhao=code, expect_fanhao_status=True)
    combined = (r1.get("text", "") or "") + "\n---\n" + (r2.get("text", "") or "")
    if p2.get("risk"):
        full_risk = _trip_circuit(
            p2["risk"],
            stage="补发番号查重",
            fanhao=code,
            raw_text=r2.get("text", ""),
            buttons=r2.get("buttons", []),
        )
        return {
            "ok": False,
            "reply": r2,
            "parsed": p2,
            "bot_reply": combined,
            "reason": full_risk,
            "risk": full_risk,
            "fatal": True,
        }
    if p2.get("fatal_error"):
        return {
            "ok": False,
            "reply": r2,
            "parsed": p2,
            "bot_reply": combined,
            "reason": p2["fatal_error"],
            "risk": "",
            "fatal": True,
        }
    if p2.get("need_fanhao"):
        return {
            "ok": False,
            "reply": r2,
            "parsed": p2,
            "bot_reply": combined,
            "reason": f"已补发番号 {code}，但 Bot 仍未能确定唯一番号",
            "risk": "",
            "fatal": True,
        }
    return {
        "ok": True,
        "reply": r2,
        "parsed": p2,
        "bot_reply": combined,
        "reason": p2["reason"],
        "risk": "",
        "fatal": False,
    }


def check_item_with_bot(
    item: dict,
    cfg: dict | None = None,
    transport=None,
    timeout: float | None = None,
) -> dict:
    """仅向投稿 Bot 发送优化后的 ED2K 执行查重（必要时补发番号），不点击「进行投稿」。

    返回 ``{"ok": bool, "can_submit": bool, "reason": str, "bot_reply": str, "risk": str, "check_msg_id": int, "check_submit_btn": str}``。
    """
    cfg = cfg or ltx_submit_store.current_submit_config()
    wait_timeout = _resolve_bot_timeout(cfg, timeout)
    ed2k = javdb_crawler.optimize_ed2k(str(item.get("ed2k") or "").strip())
    if not ed2k:
        return {
            "ok": False,
            "can_submit": False,
            "reason": "缺少 ED2K 链接",
            "bot_reply": "",
            "risk": "",
            "check_msg_id": 0,
            "check_submit_btn": "",
        }

    with _bot_lock:
        try:
            tr = transport or _manager.create_transport(cfg)
            chk = _bot_check_flow(tr, item, cfg, timeout=wait_timeout)
            if not chk["ok"]:
                return {
                    "ok": False,
                    "can_submit": False,
                    "reason": chk["reason"],
                    "bot_reply": chk["bot_reply"],
                    "risk": chk["risk"],
                    "check_msg_id": 0,
                    "check_submit_btn": "",
                }
            reply = chk.get("reply") or {}
            can_submit = bool(chk["parsed"].get("can_submit"))
            check_msg_id = int(reply.get("id") or 0) if can_submit else 0
            check_submit_btn = find_button_text(reply.get("buttons"), "进行投稿") if can_submit else ""
            return {
                "ok": True,
                "can_submit": can_submit,
                "reason": chk["reason"],
                "bot_reply": chk["bot_reply"],
                "risk": "",
                "check_msg_id": check_msg_id,
                "check_submit_btn": check_submit_btn,
            }
        except FloodWaitError as e:
            sec = getattr(e, "seconds", 60)
            reason = f"Telegram 触发 FloodWait（需等待 {sec} 秒）"
            full_risk = _trip_circuit(reason, stage="查重FloodWait", fanhao=_resolve_item_fanhao(item))
            return {
                "ok": False,
                "can_submit": False,
                "reason": full_risk,
                "bot_reply": "",
                "risk": full_risk,
                "check_msg_id": 0,
                "check_submit_btn": "",
            }
        except Exception as e:  # noqa: BLE001
            return {
                "ok": False,
                "can_submit": False,
                "reason": str(e),
                "bot_reply": "",
                "risk": "",
                "check_msg_id": 0,
                "check_submit_btn": "",
            }


def submit_item_with_bot(
    item: dict,
    cfg: dict | None = None,
    transport=None,
    timeout: float | None = None,
) -> dict:
    """执行完整事务化投稿流程（支持「搬运」与「色花堂」双来源）。

    返回 ``{"ok": bool, "status": "submitted"|"skipped_dup"|"failed", "reason": str, "bot_reply": str, "dry_run": bool}``。
    """
    cfg = cfg or ltx_submit_store.current_submit_config()
    wait_timeout = _resolve_bot_timeout(cfg, timeout)
    ed2k = javdb_crawler.optimize_ed2k(str(item.get("ed2k") or "").strip())
    javdb_url = str(item.get("javdb_url") or "").strip()
    fanhao = _resolve_item_fanhao(item)
    decision = item.get("decision") or {}
    watermark = str(decision.get("watermark") or "none").strip().lower()
    source = str(decision.get("source") or "").strip().lower()
    if not source:
        source = "sehuatang" if watermark == "98t" else "repost"
    sehuatang_url = str(decision.get("sehuatang_url") or item.get("sehuatang_url") or "").strip()
    custom_wm = str(decision.get("custom_watermark") or "").strip()
    is_4k = bool(decision.get("is_4k", False))
    is_60fps = bool(decision.get("is_60fps", False))
    is_cn_sub = bool(decision.get("is_cn_sub", False))
    sub_type = str(decision.get("sub_type") or "").strip().lower()
    if sub_type not in ("none", "hard", "soft"):
        if (item.get("probe") or {}).get("has_cn_sub_stream"):
            sub_type = "soft"
        elif is_cn_sub:
            sub_type = "hard"
        else:
            sub_type = "none"
    remark = str(decision.get("remark") or "").strip()

    if source == "sehuatang" or watermark == "98t":
        source = "sehuatang"
        if not ed2k or not sehuatang_url:
            return {
                "ok": False,
                "status": "failed",
                "reason": "缺少 ED2K 或色花堂帖子链接",
                "bot_reply": "",
                "dry_run": False,
            }
    else:
        source = "repost"
        if not ed2k or not javdb_url:
            return {"ok": False, "status": "failed", "reason": "缺少 ED2K 或 JavDB 详情页链接", "bot_reply": "", "dry_run": False}
        if watermark not in ("none", "custom"):
            return {"ok": False, "status": "failed", "reason": f"不支持的水印决策: {watermark}", "bot_reply": "", "dry_run": False}

    if cfg.get("DRY_RUN", True):
        src_label = "色花堂" if source == "sehuatang" else "搬运"
        extra = f", 帖子={sehuatang_url}" if source == "sehuatang" else f", 水印={watermark}"
        logger.info(
            f"📮 [投稿] [Dry Run] 模拟投稿 {fanhao or item.get('id')}"
            f"（来源={src_label}{extra}, 字幕={sub_type}, 4K={is_4k}, 60帧={is_60fps}）。"
        )
        return {
            "ok": True,
            "status": "submitted",
            "reason": "Dry Run 模拟投稿完成",
            "bot_reply": "[Dry Run]",
            "dry_run": True,
            "published_immediately": False,
        }

    with _bot_lock:
        try:
            tr = transport or _manager.create_transport(cfg)
            src_btn_kw = "色花堂" if source == "sehuatang" else "搬运"
            check_msg_id = int(item.get("bot_check_msg_id") or 0)
            saved_submit_btn = str(item.get("bot_check_submit_btn") or "").strip()
            r2 = None

            # 1) 优先复用初次查重结果消息（图一），直接点击「进行投稿」，不再重发 ED2K 重走查重
            if check_msg_id > 0:
                reused_reply = None
                if hasattr(tr, "fetch_message"):
                    try:
                        reused_reply = tr.fetch_message(check_msg_id)
                    except FloodWaitError:
                        raise
                    except Exception as e:  # noqa: BLE001
                        logger.warning(f"📮 [投稿] {fanhao or item.get('id')} 拉取历史查重消息({check_msg_id})失败，将回退重新查重: {e}")
                else:
                    reused_reply = {
                        "id": check_msg_id,
                        "text": str(item.get("bot_check_text") or ""),
                        "buttons": [saved_submit_btn or "📮 进行投稿"],
                    }
                if reused_reply and not detect_risk_or_ban(reused_reply.get("text", "")):
                    reused_btn = find_button_text(reused_reply.get("buttons"), "进行投稿")
                    if reused_btn:
                        logger.info(f"📮 [投稿] {fanhao or item.get('id')} 复用初次查重消息({check_msg_id})，直接点击「{reused_btn}」。")
                        reuse_click_ok = True
                        try:
                            _sleep_step(cfg)
                            tr.click_button(reused_reply, reused_btn)
                        except FloodWaitError:
                            raise
                        except Exception as e:  # noqa: BLE001
                            reuse_click_ok = False
                            logger.warning(f"📮 [投稿] {fanhao or item.get('id')} 复用查重消息点击「{reused_btn}」失败，将回退重新查重: {e}")
                        if reuse_click_ok:
                            expired_kws = ("已过期", "已失效", "重新发送", "请先发送")
                            r2_try = tr.wait_for(
                                lambda t, b: bool(detect_risk_or_ban(t))
                                or ("资源来源" in t)
                                or bool(find_button_text(b, src_btn_kw))
                                or any(kw in t for kw in expired_kws),
                                timeout=_bounded_sub_timeout(wait_timeout, 25.0),
                            )
                            if r2_try:
                                risk = detect_risk_or_ban(r2_try["text"])
                                if risk:
                                    full_risk = _trip_circuit(
                                        risk,
                                        stage="复用查重消息点击进行投稿",
                                        fanhao=fanhao,
                                        raw_text=r2_try.get("text", ""),
                                        buttons=r2_try.get("buttons", []),
                                    )
                                    return {"ok": False, "status": "failed", "reason": full_risk, "bot_reply": r2_try["text"], "dry_run": False}
                                if find_button_text(r2_try.get("buttons"), src_btn_kw):
                                    r2 = r2_try
                                else:
                                    logger.warning(f"📮 [投稿] {fanhao or item.get('id')} 复用查重消息已失效（{_brief_text(r2_try.get('text', ''), 120)}），回退重新查重。")
                            else:
                                logger.warning(f"📮 [投稿] {fanhao or item.get('id')} 复用查重消息点击无响应，回退重新查重。")
                    else:
                        logger.warning(f"📮 [投稿] {fanhao or item.get('id')} 历史查重消息({check_msg_id})已无「进行投稿」按钮，回退重新查重。")
                else:
                    logger.warning(f"📮 [投稿] {fanhao or item.get('id')} 未能获取有效历史查重消息({check_msg_id})，回退重新查重。")

            # 若无历史查重消息或复用失败，回退为标准二段式查重 + 点击「进行投稿」
            if r2 is None:
                chk = _bot_check_flow(tr, item, cfg, timeout=wait_timeout)
                if not chk["ok"]:
                    return {
                        "ok": False,
                        "status": "failed",
                        "reason": chk["reason"],
                        "bot_reply": chk["bot_reply"],
                        "dry_run": False,
                    }
                r1 = chk["reply"]
                p1 = chk["parsed"]
                if not p1.get("can_submit"):
                    return {
                        "ok": False,
                        "status": "skipped_dup",
                        "reason": p1["reason"],
                        "bot_reply": chk["bot_reply"],
                        "dry_run": False,
                    }

                btn_start = find_button_text(r1["buttons"], "进行投稿")
                if not btn_start:
                    return {"ok": False, "status": "failed", "reason": "步骤1缺少「进行投稿」按钮", "bot_reply": chk["bot_reply"], "dry_run": False}

                # 2) 点「进行投稿」→ 等待选择资源来源
                _sleep_step(cfg)
                logger.info(f"📮 [投稿] {fanhao or item.get('id')} [步骤2] 点击「{btn_start}」等待资源来源面板。")
                tr.click_button(r1, btn_start)
                r2 = tr.wait_for(
                    lambda t, b: bool(detect_risk_or_ban(t)) or ("资源来源" in t) or bool(find_button_text(b, src_btn_kw)),
                    timeout=wait_timeout,
                )
                if not r2:
                    return {"ok": False, "status": "failed", "reason": "步骤2超时：未收到资源来源面板", "bot_reply": "", "dry_run": False}
                risk = detect_risk_or_ban(r2["text"])
                if risk:
                    full_risk = _trip_circuit(
                        risk,
                        stage="步骤2-资源来源面板",
                        fanhao=fanhao,
                        raw_text=r2.get("text", ""),
                        buttons=r2.get("buttons", []),
                    )
                    return {"ok": False, "status": "failed", "reason": full_risk, "bot_reply": r2["text"], "dry_run": False}

            btn_source = find_button_text(r2["buttons"], src_btn_kw)
            if not btn_source:
                return {"ok": False, "status": "failed", "reason": f"步骤2缺少「{src_btn_kw}」按钮", "bot_reply": r2["text"], "dry_run": False}

            # 3) 点「色花堂」/「搬运」→ 等待提交链接提示
            _sleep_step(cfg)
            logger.info(f"📮 [投稿] {fanhao or item.get('id')} [步骤3] 点击「{btn_source}」等待投稿链接提示。")
            tr.click_button(r2, btn_source)
            if source == "sehuatang":
                r3 = tr.wait_for(
                    lambda t, b: bool(detect_risk_or_ban(t)) or ("色花堂投稿" in t) or ("帖子链接" in t),
                    timeout=wait_timeout,
                )
            else:
                r3 = tr.wait_for(
                    lambda t, b: bool(detect_risk_or_ban(t)) or ("搬运投稿" in t) or ("网站链接" in t),
                    timeout=wait_timeout,
                )
            if not r3:
                return {"ok": False, "status": "failed", "reason": f"步骤3超时：未收到{src_btn_kw}投稿提示", "bot_reply": "", "dry_run": False}
            risk = detect_risk_or_ban(r3["text"])
            if risk:
                full_risk = _trip_circuit(
                    risk,
                    stage=f"步骤3-{src_btn_kw}投稿提示",
                    fanhao=fanhao,
                    raw_text=r3.get("text", ""),
                    buttons=r3.get("buttons", []),
                )
                return {"ok": False, "status": "failed", "reason": full_risk, "bot_reply": r3["text"], "dry_run": False}

            # 4) 发送来源 URL → 等待核对投稿番号（自动跳过「正在检查色花堂来源，请稍候...」）
            _sleep_step(cfg)
            target_url = sehuatang_url if source == "sehuatang" else javdb_url
            logger.info(f"📮 [投稿] {fanhao or item.get('id')} [步骤4] 发送来源链接：{target_url}")
            tr.send_text(target_url)
            r4 = tr.wait_for(lambda t, b: parse_verify_reply(t, b, expected_fanhao=fanhao)["matched"], timeout=wait_timeout)
            if not r4:
                return {"ok": False, "status": "failed", "reason": "步骤4超时：未收到核对投稿番号面板", "bot_reply": "", "dry_run": False}
            logger.info(
                f"📮 [投稿] {fanhao or item.get('id')} [步骤4] 收到核对回复"
                f"（按钮={_brief_buttons(r4.get('buttons'))}）：{_brief_text(r4.get('text', ''), 200)}"
            )
            p4 = parse_verify_reply(r4["text"], r4["buttons"], expected_fanhao=fanhao)
            if p4.get("risk"):
                full_risk = _trip_circuit(
                    p4["risk"],
                    stage="步骤4-核对投稿番号",
                    fanhao=fanhao,
                    raw_text=r4.get("text", ""),
                    buttons=r4.get("buttons", []),
                )
                return {"ok": False, "status": "failed", "reason": full_risk, "bot_reply": r4["text"], "dry_run": False}
            if p4.get("fatal_error"):
                returned_to_panel = False
                btn_back = find_button_text(r4.get("buttons"), "返回面板")
                if btn_back:
                    try:
                        _sleep_step(cfg)
                        tr.click_button(r4, btn_back)
                        panel_kws = ("面板", "主菜单", "已返回", "已取消", "发送", "查重", "投稿")
                        r_back = tr.wait_for(
                            lambda t, b: bool(detect_risk_or_ban(t))
                            or any(kw in t for kw in panel_kws)
                            or not find_button_text(b, "返回面板"),
                            timeout=_bounded_sub_timeout(wait_timeout, 8.0),
                        )
                        if r_back:
                            risk = detect_risk_or_ban(r_back.get("text", ""))
                            if risk:
                                full_risk = _trip_circuit(
                                    risk,
                                    stage="步骤4-返回面板",
                                    fanhao=fanhao,
                                    raw_text=r_back.get("text", ""),
                                    buttons=r_back.get("buttons", []),
                                )
                                return {
                                    "ok": False,
                                    "status": "failed",
                                    "reason": full_risk,
                                    "bot_reply": r_back["text"],
                                    "dry_run": False,
                                    "returned_to_panel": False,
                                }
                            returned_to_panel = True
                    except FloodWaitError:
                        raise
                    except Exception as e:  # noqa: BLE001
                        logger.warning(f"📮 [投稿] {fanhao or item.get('id')} 点击「{btn_back}」异常: {e}")

                if source == "sehuatang" and p4.get("sehuatang_rejected"):
                    logger.info(
                        f"📮 [投稿] {fanhao or item.get('id')} 98T 帖子不符合要求"
                        f"（{p4['fatal_error']}），已{'点击返回面板' if returned_to_panel else '结束当前投稿'}并跳过继续下一条。"
                    )
                    return {
                        "ok": False,
                        "status": "skipped_98t",
                        "reason": p4["fatal_error"],
                        "bot_reply": r4["text"],
                        "dry_run": False,
                        "returned_to_panel": returned_to_panel,
                    }
                return {
                    "ok": False,
                    "status": "failed",
                    "reason": p4["fatal_error"],
                    "bot_reply": r4["text"],
                    "dry_run": False,
                    "returned_to_panel": returned_to_panel,
                }
            if not p4["fanhao_ok"]:
                return {
                    "ok": False,
                    "status": "failed",
                    "reason": f"步骤4番号不匹配：预期 {fanhao}，Bot 返回 {p4['fanhao'] or '空'}",
                    "bot_reply": r4["text"],
                    "dry_run": False,
                }

            cur = r4

            # 5) 搬运来源选择水印；色花堂来源跳过水印步骤
            if source != "sehuatang":
                _sleep_step(cfg)
                if watermark == "none":
                    btn_wm = find_button_text(cur["buttons"], "无水印")
                    if not btn_wm:
                        return {"ok": False, "status": "failed", "reason": "步骤5缺少「无水印」按钮", "bot_reply": cur["text"], "dry_run": False}
                    if "✅" not in btn_wm and "☑" not in btn_wm:
                        tr.click_button(cur, btn_wm)
                        r_wm = tr.wait_for(lambda t, b: ("核对投稿番号" in t and "无水印" in t) or bool(detect_risk_or_ban(t)), timeout=wait_timeout)
                        if r_wm:
                            risk = detect_risk_or_ban(r_wm["text"])
                            if risk:
                                full_risk = _trip_circuit(
                                    risk,
                                    stage="步骤5-选择无水印",
                                    fanhao=fanhao,
                                    raw_text=r_wm.get("text", ""),
                                    buttons=r_wm.get("buttons", []),
                                )
                                return {"ok": False, "status": "failed", "reason": full_risk, "bot_reply": r_wm["text"], "dry_run": False}
                            cur = r_wm
                else:
                    btn_wm = find_button_text(cur["buttons"], "自定义水印")
                    if not btn_wm:
                        return {"ok": False, "status": "failed", "reason": "步骤5缺少「自定义水印」按钮", "bot_reply": cur["text"], "dry_run": False}
                    tr.click_button(cur, btn_wm)
                    r_wm = tr.wait_for(lambda t, b: ("水印" in t) or bool(detect_risk_or_ban(t)), timeout=wait_timeout)
                    if r_wm and custom_wm and ("请输入" in r_wm["text"] or "发送" in r_wm["text"]):
                        _sleep_step(cfg)
                        tr.send_text(custom_wm)
                        r_wm2 = tr.wait_for(lambda t, b: ("核对投稿番号" in t) or bool(detect_risk_or_ban(t)), timeout=wait_timeout)
                        if r_wm2:
                            cur = r_wm2
                    elif r_wm:
                        cur = r_wm

            # 可选勾选 4K / 60帧
            for flag, label in ((is_4k, "4K"), (is_60fps, "60帧")):
                if not flag:
                    continue
                btn_flag = find_button_text(cur["buttons"], label)
                if btn_flag and "✅" not in btn_flag and "☑" not in btn_flag:
                    _sleep_step(cfg)
                    tr.click_button(cur, btn_flag)
                    r_f = tr.wait_for(lambda t, b: "核对投稿番号" in t, timeout=wait_timeout)
                    if r_f:
                        cur = r_f

            # 字幕按钮：优先硬字幕 / 软字幕，搬运旧面板回退「中文字幕」或备注
            if sub_type in ("hard", "soft"):
                target_sub_kw = "硬字幕" if sub_type == "hard" else "软字幕"
                btn_sub = find_button_text(cur["buttons"], target_sub_kw)
                if btn_sub:
                    if "✅" not in btn_sub and "☑" not in btn_sub:
                        _sleep_step(cfg)
                        tr.click_button(cur, btn_sub)
                        r_cn = tr.wait_for(lambda t, b: "核对投稿番号" in t, timeout=wait_timeout)
                        if r_cn:
                            cur = r_cn
                elif source != "sehuatang":
                    btn_cn = ""
                    for kw in ("中文字幕", "中字", "中文", "字幕"):
                        btn_cn = find_button_text(cur["buttons"], kw)
                        if btn_cn:
                            break
                    if btn_cn:
                        if "✅" not in btn_cn and "☑" not in btn_cn:
                            _sleep_step(cfg)
                            tr.click_button(cur, btn_cn)
                            r_cn = tr.wait_for(lambda t, b: "核对投稿番号" in t, timeout=wait_timeout)
                            if r_cn:
                                cur = r_cn
                    elif "中字" not in remark:
                        remark = f"{remark} 中文字幕".strip() if remark else "中文字幕"

            if remark:
                btn_rm = find_button_text(cur["buttons"], "备注")
                if btn_rm:
                    _sleep_step(cfg)
                    tr.click_button(cur, btn_rm)
                    r_rm = tr.wait_for(lambda t, b: ("备注" in t) or ("请输入" in t), timeout=wait_timeout)
                    if r_rm:
                        _sleep_step(cfg)
                        tr.send_text(remark)
                        r_rm2 = tr.wait_for(lambda t, b: "核对投稿番号" in t, timeout=wait_timeout)
                        if r_rm2:
                            cur = r_rm2

            # 6) 点击「确认」→ 等待「已确认番号 / 10 分钟内发送完整 ED2K」
            _sleep_step(cfg)
            btn_ok = find_button_text(cur["buttons"], "确认")
            if not btn_ok:
                return {"ok": False, "status": "failed", "reason": "步骤6缺少「确认」按钮", "bot_reply": cur["text"], "dry_run": False}
            logger.info(f"📮 [投稿] {fanhao or item.get('id')} [步骤6] 点击「{btn_ok}」等待确认番号提示。")
            tr.click_button(cur, btn_ok)
            r6 = tr.wait_for(
                lambda t, b: bool(detect_risk_or_ban(t)) or ("已确认番号" in t) or ("10 分钟" in t) or ("10分钟" in t),
                timeout=wait_timeout,
            )
            if not r6:
                return {"ok": False, "status": "failed", "reason": "步骤6超时：未收到已确认番号提示", "bot_reply": "", "dry_run": False}
            risk = detect_risk_or_ban(r6["text"])
            if risk:
                full_risk = _trip_circuit(
                    risk,
                    stage="步骤6-确认投稿番号",
                    fanhao=fanhao,
                    raw_text=r6.get("text", ""),
                    buttons=r6.get("buttons", []),
                )
                return {"ok": False, "status": "failed", "reason": full_risk, "bot_reply": r6["text"], "dry_run": False}

            # 7) 发送完整 ED2K → 等待投稿成功
            _sleep_step(cfg)
            logger.info(f"📮 [投稿] {fanhao or item.get('id')} [步骤7] 发送完整 ED2K 提交。")
            tr.send_text(ed2k)
            r7 = tr.wait_for(lambda t, b: parse_success_reply(t)["matched"], timeout=wait_timeout)
            if not r7:
                return {"ok": False, "status": "failed", "reason": "步骤7超时：未收到投稿成功确认", "bot_reply": "", "dry_run": False}
            logger.info(
                f"📮 [投稿] {fanhao or item.get('id')} [步骤7] 收到提交结果"
                f"（按钮={_brief_buttons(r7.get('buttons'))}）：{_brief_text(r7.get('text', ''), 200)}"
            )
            p7 = parse_success_reply(r7["text"])
            if p7.get("risk"):
                full_risk = _trip_circuit(
                    p7["risk"],
                    stage="步骤7-提交结果",
                    fanhao=fanhao,
                    raw_text=r7.get("text", ""),
                    buttons=r7.get("buttons", []),
                )
                return {"ok": False, "status": "failed", "reason": full_risk, "bot_reply": r7["text"], "dry_run": False}
            if p7["ok"]:
                bot_reply_text = r7["text"]
                published_immediately = False
                if source == "sehuatang":
                    btn_pub = find_button_text(r7.get("buttons"), "立即发布")
                    if not btn_pub:
                        logger.info(f"📮 [投稿] {fanhao or item.get('id')} 98T 投稿成功，回复中未出现「立即发布」按钮，保持队列延时发布。")
                    else:
                        try:
                            _sleep_step(cfg)
                            cb_msg = str(tr.click_button(r7, btn_pub) or "").strip()
                            pub_wait = _bounded_sub_timeout(wait_timeout, 3.0 if cb_msg else 10.0)
                            pub_kws = ("立即发布", "已发布", "取消延时", "已推送", "已触发", "非新资源", "不支持", "无法", "失败")
                            r_pub = tr.wait_for(
                                lambda t, b: bool(detect_risk_or_ban(t))
                                or any(kw in t for kw in pub_kws)
                                or (
                                    ("投稿成功" in t or "发布队列" in t)
                                    and not find_button_text(b, "立即发布")
                                ),
                                timeout=pub_wait,
                            )
                            pub_risk = ""
                            pub_raw_text = ""
                            pub_btns = None
                            if r_pub:
                                pub_risk = detect_risk_or_ban(r_pub.get("text", ""))
                                if pub_risk:
                                    pub_raw_text = r_pub.get("text", "")
                                    pub_btns = r_pub.get("buttons", [])
                            if not pub_risk and cb_msg:
                                pub_risk = detect_risk_or_ban(cb_msg)
                                if pub_risk:
                                    pub_raw_text = cb_msg
                            if pub_risk:
                                _trip_circuit(
                                    pub_risk,
                                    stage="步骤7-立即发布",
                                    fanhao=fanhao,
                                    raw_text=pub_raw_text,
                                    buttons=pub_btns,
                                )

                            pub_detail = str((r_pub or {}).get("text") or cb_msg or "").strip()
                            deny_kws = ("不支持", "无法", "失败", "仅适用于非新资源", "未满", "❌")
                            if pub_detail and not any(kw in pub_detail for kw in deny_kws):
                                published_immediately = True
                            if pub_detail and pub_detail != str(r7.get("text") or "").strip():
                                bot_reply_text = f"{bot_reply_text}\n---\n[立即发布] {pub_detail}"
                            logger.info(
                                f"📮 [投稿] {fanhao or item.get('id')} 98T 投稿成功，已点击「{btn_pub}」"
                                f"（结果：{_brief_text(pub_detail, 120) if pub_detail else '已触发'}）。"
                            )
                        except FloodWaitError as e:
                            sec = getattr(e, "seconds", 60)
                            fw_reason = f"Telegram 触发 FloodWait（需等待 {sec} 秒）"
                            _trip_circuit(fw_reason, stage="步骤7-立即发布FloodWait", fanhao=fanhao)
                            logger.warning(f"📮 [投稿] {fanhao or item.get('id')} 已投稿成功，但点击「立即发布」触发 FloodWait: {fw_reason}")
                        except Exception as e:  # noqa: BLE001
                            logger.warning(f"📮 [投稿] {fanhao or item.get('id')} 已投稿成功，但点击「立即发布」异常: {e}")
                return {
                    "ok": True,
                    "status": "submitted",
                    "reason": p7["reason"],
                    "bot_reply": bot_reply_text,
                    "dry_run": False,
                    "published_immediately": published_immediately,
                }
            if p7["dup"]:
                return {"ok": False, "status": "skipped_dup", "reason": p7["reason"], "bot_reply": r7["text"], "dry_run": False}
            return {"ok": False, "status": "failed", "reason": p7["reason"], "bot_reply": r7["text"], "dry_run": False}
        except FloodWaitError as e:
            sec = getattr(e, "seconds", 60)
            reason = f"Telegram 触发 FloodWait（需等待 {sec} 秒）"
            full_risk = _trip_circuit(reason, stage="投稿FloodWait", fanhao=fanhao)
            return {"ok": False, "status": "failed", "reason": full_risk, "bot_reply": "", "dry_run": False}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "status": "failed", "reason": str(e), "bot_reply": "", "dry_run": False}
