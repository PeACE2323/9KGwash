"""频道投稿：双引擎画面识图模块（OpenAI 兼容 VLM 优先 + 本地 RapidOCR 回退）。

检测目标：
1. 画面四角是否出现 ``98Tang.com`` / 98T / 98堂 / 色花堂 水印；
2. 画面底部是否存在硬嵌中文字幕（并合并 ``ffprobe`` 的软字幕流探测结果）。
"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import threading
from urllib.parse import urlparse

import requests

from ..logging_setup import categorized

logger = categorized("submit")

_ocr_lock = threading.Lock()
_ocr_instance = None
_ocr_import_error = ""

_WM_98T_RE = re.compile(
    r"(98\s*t[a4]n[gq9]|98\s*tang[\s.,_]*c[o0]m|98t[\s._-]*com|98\s*堂|sehuatang|色花堂)",
    re.IGNORECASE,
)
_WM_NOISE_RE = re.compile(
    r"(98\s*t[a4]n[gq9]|98\s*tang[\s.,_]*c[o0]m|98t[\s._-]*com|98\s*堂|sehuatang|色花堂|[a-z0-9-]+\.(?:com|net|org|tv|cc|me|xyz))",
    re.IGNORECASE,
)
_HAN_RE = re.compile(r"[\u4e00-\u9fff]")

_VLM_SYSTEM_PROMPT = (
    "你是严谨的视频截图审核助手。请仔细检查用户提供的视频关键帧与四角放大图：\n"
    "1. 检查四个角落是否出现 98Tang.com、98T、98堂、sehuatang、色花堂 水印（包括半透明/模糊/小号文字）。\n"
    "2. 检查画面是否有其它明显网站水印。\n"
    "3. 检查画面底部是否有中文字幕（硬嵌中文对白字幕）。\n"
    "请严格只输出一个 JSON 对象，不要包含额外说明，字段格式如下：\n"
    '{"has_98t_watermark": false, "watermark_text": "", "has_other_watermark": false, '
    '"has_chinese_subtitle": false, "confidence": "high", "reason": "简短中文说明"}'
)


def _is_private_host(url: str) -> bool:
    """判断 API 地址是否指向回环/局域网，内网地址默认不走外部代理。"""
    try:
        host = (urlparse(str(url or "")).hostname or "").strip().lower()
    except Exception:  # noqa: BLE001
        return False
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback or ip.is_link_local
    except ValueError:
        return False


def _apply_proxy(sess: requests.Session, api_base: str, cfg: dict | None) -> None:
    proxy_url = str((cfg or {}).get("PROXY_URL") or "").strip()
    if proxy_url and not _is_private_host(api_base):
        sess.proxies = {"http": proxy_url, "https": proxy_url}


def detect_98t_in_texts(texts: list[str]) -> tuple[bool, str]:
    """在 OCR 文本列表中匹配 98Tang.com / 98T / 98堂 / 色花堂特征。"""
    for raw in texts or []:
        text = str(raw or "").strip()
        if not text:
            continue
        m = _WM_98T_RE.search(text)
        if m:
            return True, m.group(0)
        compact = re.sub(r"\s+", "", text)
        m2 = _WM_98T_RE.search(compact)
        if m2:
            return True, m2.group(0)
    return False, ""


def detect_cn_sub_in_texts(texts: list[str]) -> tuple[bool, str]:
    """在底部字幕区 OCR 文本中检测是否存在硬嵌中文字幕（剔除常见水印域名）。"""
    matched_snippets: list[str] = []
    total_han = 0
    for raw in texts or []:
        cleaned = _WM_NOISE_RE.sub("", str(raw or "")).strip()
        han_chars = _HAN_RE.findall(cleaned)
        if len(han_chars) >= 2:
            return True, cleaned[:40]
        if han_chars:
            total_han += len(han_chars)
            matched_snippets.append(cleaned)
    if total_han >= 2:
        return True, " ".join(matched_snippets)[:40]
    return False, ""


def parse_vlm_json_response(raw_text: str) -> dict | None:
    """从 VLM 回复文本中提取 JSON（兼容 Markdown ```json 代码块）。"""
    text = str(raw_text or "").strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.IGNORECASE | re.DOTALL)
    candidate = fenced.group(1) if fenced else ""
    if not candidate:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            candidate = text[start : end + 1]
    if not candidate:
        return None
    try:
        data = json.loads(candidate)
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None

    conf = str(data.get("confidence") or "medium").strip().lower()
    if conf not in ("high", "medium", "low"):
        conf = "medium"
    wm_text = str(data.get("watermark_text") or "").strip()[:80]
    has_98t = bool(data.get("has_98t_watermark", False))
    if not has_98t and wm_text:
        hit, _ = detect_98t_in_texts([wm_text])
        if hit:
            has_98t = True
    return {
        "has_98t_watermark": has_98t,
        "watermark_text": wm_text,
        "has_other_watermark": bool(data.get("has_other_watermark", False)),
        "has_chinese_subtitle": bool(data.get("has_chinese_subtitle", False)),
        "confidence": conf,
        "reason": str(data.get("reason") or "").strip()[:160],
    }


def _encode_image_data_uri(path: str) -> str:
    with open(path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def _build_chat_url(api_base: str) -> str:
    base = str(api_base or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1") or re.search(r"/v\d+$", base):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def _build_models_url(api_base: str) -> str:
    base = str(api_base or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/chat/completions"):
        return base[: -len("/chat/completions")] + "/models"
    if base.endswith("/v1") or re.search(r"/v\d+$", base):
        return base + "/models"
    return base + "/v1/models"


def inspect_frames_vlm(
    frames_dir: str,
    frames: list[str],
    corners: list[str],
    cfg: dict,
    *,
    session=None,
    timeout: float = 45.0,
) -> dict:
    """调用 OpenAI 兼容视觉大模型 API 识别 98Tang 水印与中文字幕。"""
    api_base = str((cfg or {}).get("VLM_API_BASE") or "").strip()
    api_key = str((cfg or {}).get("VLM_API_KEY") or "").strip()
    model = str((cfg or {}).get("VLM_MODEL") or "").strip()
    if not api_base or not model:
        return {"ok": False, "engine": "vlm", "error": "未配置 VLM_API_BASE 或 VLM_MODEL"}

    # 优先发送四角放大图与正片帧（避免体积过大，最多 7 张）
    ordered_names: list[str] = []
    for name in list(corners or [])[:4]:
        if name not in ordered_names:
            ordered_names.append(name)
    prefer_frames = [f for f in ("frame_1.jpg", "frame_2.jpg", "frame_3.jpg", "frame_0.jpg") if f in (frames or [])]
    for name in prefer_frames + list(frames or []):
        if name not in ordered_names:
            ordered_names.append(name)
        if len(ordered_names) >= 7:
            break

    content: list[dict] = [
        {"type": "text", "text": "请检查以下视频截屏与四角放大图，判断是否有 98Tang.com 水印及中文字幕。"}
    ]
    img_count = 0
    for fname in ordered_names:
        fpath = os.path.join(frames_dir, fname)
        if not os.path.isfile(fpath):
            continue
        try:
            content.append({"type": "image_url", "image_url": {"url": _encode_image_data_uri(fpath)}})
            img_count += 1
        except OSError:
            continue

    if img_count == 0:
        return {"ok": False, "engine": "vlm", "error": "未找到可供识图的帧图片"}

    url = _build_chat_url(api_base)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": _VLM_SYSTEM_PROMPT},
            {"role": "user", "content": content},
        ],
        "temperature": 0.0,
        "max_tokens": 300,
    }

    sess = session or requests.Session()
    if session is None:
        _apply_proxy(sess, api_base, cfg)
    try:
        resp = sess.post(url, headers=headers, json=payload, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "engine": "vlm", "error": f"VLM 请求失败: {e}"}

    if resp.status_code != 200:
        body_preview = (getattr(resp, "text", "") or "")[:160]
        return {"ok": False, "engine": "vlm", "error": f"VLM HTTP {resp.status_code}: {body_preview}"}

    try:
        data = resp.json()
        raw_content = data["choices"][0]["message"]["content"]
        if isinstance(raw_content, list):
            raw_content = "".join(str(part.get("text") or "") for part in raw_content if isinstance(part, dict))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "engine": "vlm", "error": f"VLM 响应解析异常: {e}"}

    parsed = parse_vlm_json_response(str(raw_content))
    if not parsed:
        return {"ok": False, "engine": "vlm", "error": f"VLM 返回非有效 JSON: {str(raw_content)[:120]}"}

    wm_label = f"含98T水印({parsed['watermark_text'] or '98Tang'})" if parsed["has_98t_watermark"] else (
        f"含其他水印({parsed['watermark_text'] or '未知'})" if parsed["has_other_watermark"] else "无98T水印"
    )
    sub_label = "有中字" if parsed["has_chinese_subtitle"] else "无中字"
    summary = f"VLM: {wm_label} · {sub_label}"
    if parsed["reason"]:
        summary += f"（{parsed['reason']}）"
    return {
        "ok": True,
        "engine": "vlm",
        **parsed,
        "summary": summary[:180],
    }


def _get_ocr_engine():
    global _ocr_instance, _ocr_import_error
    with _ocr_lock:
        if _ocr_instance is not None:
            return _ocr_instance, ""
        if _ocr_import_error:
            return None, _ocr_import_error
        try:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]

            _ocr_instance = RapidOCR()
            return _ocr_instance, ""
        except ImportError as e:
            _ocr_import_error = f"未安装 rapidocr-onnxruntime: {e}"
            return None, _ocr_import_error
        except Exception as e:  # noqa: BLE001
            return None, f"初始化 RapidOCR 失败: {e}"


def _run_ocr_texts(engine, img_input) -> list[str]:
    try:
        res = engine(img_input)
    except Exception:  # noqa: BLE001
        return []
    rows = res[0] if isinstance(res, tuple) else res
    out: list[str] = []
    for row in rows or []:
        if isinstance(row, (list, tuple)) and len(row) >= 2 and isinstance(row[1], str):
            text = row[1].strip()
            if text:
                out.append(text)
    return out


def inspect_frames_ocr(
    frames_dir: str,
    frames: list[str],
    corners: list[str],
    *,
    ocr_engine=None,
) -> dict:
    """使用本地 RapidOCR 检查多帧四角 98Tang 水印与底部硬嵌中文字幕。"""
    engine = ocr_engine
    if engine is None:
        engine, err = _get_ocr_engine()
        if err or engine is None:
            return {"ok": False, "engine": "ocr", "error": err or "RapidOCR 不可用"}

    try:
        import numpy as np  # type: ignore[import-not-found]
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError as e:
        return {"ok": False, "engine": "ocr", "error": f"缺少图像处理依赖: {e}"}

    corner_texts: list[str] = []
    sub_texts: list[str] = []

    # 1) 检查已有四角放大图
    for cname in corners or []:
        cpath = os.path.join(frames_dir, cname)
        if os.path.isfile(cpath):
            corner_texts.extend(_run_ocr_texts(engine, cpath))

    # 2) 对正片帧（优先 frame_1/2/3）做四角与底部字幕带裁切识别
    target_frames = [f for f in ("frame_1.jpg", "frame_2.jpg", "frame_3.jpg") if f in (frames or [])]
    if not target_frames:
        target_frames = list(frames or [])[:3]

    scanned = 0
    for fname in target_frames:
        fpath = os.path.join(frames_dir, fname)
        if not os.path.isfile(fpath):
            continue
        try:
            with Image.open(fpath) as im:
                rgb = im.convert("RGB")
                w, h = rgb.size
                if w <= 0 or h <= 0:
                    continue
                scanned += 1
                cw = max(1, int(w * 0.30))
                ch = max(1, int(h * 0.24))
                boxes = (
                    (0, 0, cw, ch),
                    (w - cw, 0, w, ch),
                    (0, h - ch, cw, h),
                    (w - cw, h - ch, w, h),
                )
                for box in boxes:
                    crop_arr = np.array(rgb.crop(box))
                    corner_texts.extend(_run_ocr_texts(engine, crop_arr))

                sub_box = (int(w * 0.05), int(h * 0.74), int(w * 0.95), int(h * 0.99))
                sub_arr = np.array(rgb.crop(sub_box))
                sub_texts.extend(_run_ocr_texts(engine, sub_arr))
        except Exception:  # noqa: BLE001
            continue

    if scanned == 0 and not corner_texts:
        return {"ok": False, "engine": "ocr", "error": "未找到可供 OCR 的视频帧"}

    has_98t, wm_hit = detect_98t_in_texts(corner_texts)
    has_cn, sub_hit = detect_cn_sub_in_texts(sub_texts)
    wm_label = f"含98T水印({wm_hit})" if has_98t else "四角未检出98T水印"
    sub_label = f"有中字({sub_hit[:18]})" if has_cn else "未检出硬嵌中字"
    return {
        "ok": True,
        "engine": "ocr",
        "has_98t_watermark": bool(has_98t),
        "watermark_text": wm_hit,
        "has_other_watermark": False,
        "has_chinese_subtitle": bool(has_cn),
        "confidence": "medium",
        "reason": f"OCR 扫描 {scanned} 帧",
        "summary": f"OCR: {wm_label} · {sub_label}",
    }


def inspect_item_frames(
    frames_dir: str,
    frames: list[str],
    corners: list[str],
    probe: dict | None = None,
    filename: str = "",
    cfg: dict | None = None,
    *,
    vlm_fn=None,
    ocr_fn=None,
) -> dict:
    """双引擎统一识图入口：VLM 优先，失败或未配置时自动回退本地 RapidOCR，并合并软字幕流探测。"""
    cfg = cfg or {}
    probe = probe or {}
    has_soft_sub = bool(probe.get("has_cn_sub_stream", False))

    vlm_configured = bool(str(cfg.get("VLM_API_BASE") or "").strip() and str(cfg.get("VLM_MODEL") or "").strip())
    result: dict | None = None
    vlm_err = ""

    if vlm_configured or vlm_fn is not None:
        fn_vlm = vlm_fn or inspect_frames_vlm
        v_res = fn_vlm(frames_dir, frames, corners, cfg)
        if isinstance(v_res, dict) and v_res.get("ok"):
            result = dict(v_res)
        else:
            vlm_err = str((v_res or {}).get("error") or "VLM 调用失败")
            logger.warning(f"📮 [投稿] VLM 识图失败，自动回退本地 OCR：{vlm_err}")

    if result is None:
        fn_ocr = ocr_fn or inspect_frames_ocr
        o_res = fn_ocr(frames_dir, frames, corners)
        if isinstance(o_res, dict) and o_res.get("ok"):
            result = dict(o_res)
            if vlm_err:
                result["fallback_from_vlm"] = vlm_err
        else:
            ocr_err = str((o_res or {}).get("error") or "OCR 不可用")
            reason = f"VLM: {vlm_err}; OCR: {ocr_err}" if vlm_err else ocr_err
            return {
                "ok": False,
                "engine": "none",
                "has_98t_watermark": False,
                "watermark_text": "",
                "has_other_watermark": False,
                "has_chinese_subtitle": has_soft_sub,
                "has_hard_subtitle": False,
                "has_soft_subtitle": has_soft_sub,
                "confidence": "low",
                "reason": reason[:180],
                "summary": f"识图不可用（{reason[:100]}）",
            }

    result["has_hard_subtitle"] = bool(result.get("has_chinese_subtitle", False))
    result["has_soft_subtitle"] = bool(has_soft_sub)
    if has_soft_sub and not result.get("has_chinese_subtitle"):
        result["has_chinese_subtitle"] = True
        result["summary"] = (str(result.get("summary") or "") + " + 软字幕流").strip()

    return result


def test_inspector(cfg: dict | None = None, *, session=None) -> dict:
    """自检本地 RapidOCR 与可选 VLM 视觉模型接口连通性。"""
    cfg = cfg or {}
    ocr_engine, ocr_err = _get_ocr_engine()
    ocr_ok = ocr_engine is not None and not ocr_err

    api_base = str(cfg.get("VLM_API_BASE") or "").strip()
    api_key = str(cfg.get("VLM_API_KEY") or "").strip()
    model = str(cfg.get("VLM_MODEL") or "").strip()
    vlm_configured = bool(api_base and model)
    vlm_ok = False
    vlm_msg = "未配置（将使用本地 RapidOCR）"

    if vlm_configured:
        sess = session or requests.Session()
        if session is None:
            _apply_proxy(sess, api_base, cfg)
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        models_url = _build_models_url(api_base)
        try:
            r = sess.get(models_url, headers=headers, timeout=10.0)
            if r.status_code == 200:
                vlm_ok = True
                vlm_msg = f"连通正常（模型 {model}）"
            elif r.status_code in (401, 403):
                vlm_msg = f"鉴权失败（HTTP {r.status_code}），请检查 VLM API Key"
            else:
                vlm_msg = f"HTTP {r.status_code}，请确认 VLM 地址兼容 OpenAI API"
        except Exception as e:  # noqa: BLE001
            vlm_msg = f"连接失败: {e}"

    ok = (vlm_ok if vlm_configured else ocr_ok)
    return {
        "ok": bool(ok),
        "ocr_ok": ocr_ok,
        "ocr_error": ocr_err,
        "vlm_configured": vlm_configured,
        "vlm_ok": vlm_ok,
        "vlm_message": vlm_msg,
        "error": "" if ok else (vlm_msg if vlm_configured else ocr_err),
    }
