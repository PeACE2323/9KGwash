"""频道投稿：本地 CD2 挂载视频定位、ffprobe 元数据探测、ffmpeg 抽帧与四角裁切、安全清理。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time

from ..logging_setup import categorized
from . import cd2_client

logger = categorized("submit")

VIDEO_EXTS = (".mp4", ".mkv", ".avi", ".wmv", ".mov", ".ts", ".m2ts", ".flv", ".m4v", ".webm")


def _parse_fps(raw: str) -> float:
    text = str(raw or "").strip()
    if not text or text in ("0/0", "N/A"):
        return 0.0
    if "/" in text:
        a, b = text.split("/", 1)
        try:
            fa, fb = float(a), float(b)
            return round(fa / fb, 2) if fb else 0.0
        except ValueError:
            return 0.0
    try:
        return round(float(text), 2)
    except ValueError:
        return 0.0


_CN_SUB_LANGS = {"chi", "zho", "chs", "cht", "zh", "zh-cn", "zh-tw"}
_CN_SUB_TITLE_RE = re.compile(r"(中文字幕|中文|简体|繁体|繁中|简中|\bchs\b|\bcht\b|\bchi\b)", re.IGNORECASE)


def parse_ffprobe_json(payload: dict) -> dict:
    """从 ffprobe JSON 输出提取分辨率、帧率、时长、4K/60帧 预判及中文字幕流探测。"""
    width = 0
    height = 0
    fps = 0.0
    duration = 0.0
    codec = ""
    has_cn_sub_stream = False
    if isinstance(payload, dict):
        fmt = payload.get("format") or {}
        try:
            duration = float(fmt.get("duration") or 0.0)
        except (TypeError, ValueError):
            duration = 0.0
        got_video = False
        for st in payload.get("streams") or []:
            if not isinstance(st, dict):
                continue
            ctype = st.get("codec_type")
            if ctype == "video" and not got_video:
                got_video = True
                try:
                    width = int(st.get("width") or 0)
                    height = int(st.get("height") or 0)
                except (TypeError, ValueError):
                    width, height = 0, 0
                fps = _parse_fps(st.get("avg_frame_rate") or "") or _parse_fps(st.get("r_frame_rate") or "")
                codec = str(st.get("codec_name") or "")
                if not duration:
                    try:
                        duration = float(st.get("duration") or 0.0)
                    except (TypeError, ValueError):
                        pass
            elif ctype == "subtitle" and not has_cn_sub_stream:
                tags = st.get("tags") or {}
                lang = str(tags.get("language") or "").strip().lower()
                title = str(tags.get("title") or "").strip()
                if lang in _CN_SUB_LANGS or _CN_SUB_TITLE_RE.search(title):
                    has_cn_sub_stream = True
    is_4k = (width >= 3840) or (height >= 2160)
    is_60fps = fps >= 55.0
    return {
        "width": width,
        "height": height,
        "fps": fps,
        "duration": round(duration, 2),
        "codec": codec,
        "is_4k": bool(is_4k),
        "is_60fps": bool(is_60fps),
        "has_cn_sub_stream": bool(has_cn_sub_stream),
    }


def probe_video(video_path: str, timeout: float = 30.0) -> tuple[dict, str]:
    """调用 ffprobe 探测本地视频元数据。返回 ``(probe_dict, error)``。"""
    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        video_path,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError:
        return {}, "容器内未安装 ffprobe（请确保镜像已包含 ffmpeg）"
    except subprocess.TimeoutExpired:
        return {}, "ffprobe 探测超时"
    except Exception as e:  # noqa: BLE001
        return {}, f"ffprobe 异常: {e}"
    if proc.returncode != 0:
        return {}, f"ffprobe 返回码 {proc.returncode}: {(proc.stderr or '')[:160]}"
    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as e:
        return {}, f"ffprobe JSON 解析失败: {e}"
    return parse_ffprobe_json(payload), ""


def compute_timestamps(duration: float) -> list[float]:
    """生成 4 个代表性抽帧时间点：片头 30s、20%、50%、80%。"""
    dur = float(duration or 0.0)
    if dur <= 0:
        return [30.0, 120.0, 300.0, 600.0]
    if dur > 60.0:
        return [
            round(min(30.0, dur * 0.05), 2),
            round(dur * 0.20, 2),
            round(dur * 0.50, 2),
            round(dur * 0.80, 2),
        ]
    return [round(dur * p, 2) for p in (0.10, 0.35, 0.60, 0.85)]


def extract_frames(video_path: str, out_dir: str, duration: float = 0.0, timeout: float = 45.0) -> tuple[list[str], list[str], str]:
    """抽取 4 帧并基于第 2 帧（20% 处）裁切 4 张角落放大图。

    返回 ``(frame_filenames, corner_filenames, error)``。
    """
    os.makedirs(out_dir, exist_ok=True)
    timestamps = compute_timestamps(duration)
    frames: list[str] = []
    errors: list[str] = []

    for idx, ts in enumerate(timestamps):
        fname = f"frame_{idx}.jpg"
        fpath = os.path.join(out_dir, fname)
        cmd = [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-ss",
            str(ts),
            "-i",
            video_path,
            "-frames:v",
            "1",
            "-vf",
            "scale='min(1280,iw)':-2",
            "-q:v",
            "4",
            fpath,
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
            if proc.returncode == 0 and os.path.exists(fpath) and os.path.getsize(fpath) > 0:
                frames.append(fname)
            else:
                errors.append(f"t={ts}: {(proc.stderr or '')[:80]}")
        except FileNotFoundError:
            return [], [], "容器内未安装 ffmpeg"
        except subprocess.TimeoutExpired:
            errors.append(f"t={ts}: 超时")
        except Exception as e:  # noqa: BLE001
            errors.append(f"t={ts}: {e}")

    if not frames:
        return [], [], "未能抽取任何视频帧: " + "; ".join(errors[:2])

    # 以正片 20% 处（frame_1）为主生成四角放大图，不存在则回退第一张
    src_name = "frame_1.jpg" if "frame_1.jpg" in frames else frames[0]
    src_path = os.path.join(out_dir, src_name)
    corners: list[str] = []
    crop_specs = (
        ("corner_tl.jpg", "iw*0.28:ih*0.24:0:0"),
        ("corner_tr.jpg", "iw*0.28:ih*0.24:iw*0.72:0"),
        ("corner_bl.jpg", "iw*0.28:ih*0.24:0:ih*0.76"),
        ("corner_br.jpg", "iw*0.28:ih*0.24:iw*0.72:ih*0.76"),
    )
    for cname, crop_expr in crop_specs:
        cpath = os.path.join(out_dir, cname)
        cmd = [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-i",
            src_path,
            "-vf",
            f"crop={crop_expr}",
            "-q:v",
            "3",
            cpath,
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
            if proc.returncode == 0 and os.path.exists(cpath) and os.path.getsize(cpath) > 0:
                corners.append(cname)
        except Exception:  # noqa: BLE001
            continue

    return frames, corners, ""


def _iter_candidate_videos(local_dir: str) -> list[tuple[str, str, int]]:
    """扫描目录及直接子目录下的视频文件，返回 ``[(abs_path, name, size)]``。"""
    found: list[tuple[str, str, int]] = []
    if not os.path.isdir(local_dir):
        return found
    try:
        entries = list(os.scandir(local_dir))
    except OSError:
        return found
    for ent in entries:
        try:
            if ent.is_file(follow_symlinks=False):
                if ent.name.lower().endswith(VIDEO_EXTS):
                    found.append((ent.path, ent.name, ent.stat().st_size))
            elif ent.is_dir(follow_symlinks=False):
                for sub in os.scandir(ent.path):
                    if sub.is_file(follow_symlinks=False) and sub.name.lower().endswith(VIDEO_EXTS):
                        found.append((sub.path, sub.name, sub.stat().st_size))
        except OSError:
            continue
    return found


def _match_video(
    candidates: list[tuple[str, str, int]],
    expected_filename: str,
    expected_size: int = 0,
    fanhao: str = "",
) -> str:
    if not candidates:
        return ""
    exp_low = str(expected_filename or "").strip().lower()
    exp_stem = os.path.splitext(exp_low)[0]
    fh_low = re.sub(r"\s+", "", str(fanhao or "")).lower()

    # 1) 文件名精确匹配
    if exp_low:
        for path, name, _sz in candidates:
            if name.lower() == exp_low:
                return path
    # 2) 文件大小接近（±2%）
    if expected_size and expected_size > 0:
        for path, _name, sz in candidates:
            if abs(sz - expected_size) <= max(1024 * 1024, int(expected_size * 0.02)):
                return path
    # 3) 含相同主干或番号的大文件（>20MB）
    for path, name, sz in candidates:
        nlow = name.lower()
        if sz < 20 * 1024 * 1024:
            continue
        if exp_stem and exp_stem in nlow:
            return path
        if fh_low and fh_low in nlow.replace("_", "").replace(" ", ""):
            return path
    return ""


def find_offline_file(
    local_dir: str,
    expected_filename: str,
    expected_size: int = 0,
    fanhao: str = "",
    wait_seconds: int = 180,
    poll_interval: float = 3.0,
    client=None,
    cd2_offline_dir: str = "",
    ed2k_url: str = "",
    stop_event=None,
) -> tuple[str, str]:
    """轮询本地挂载目录等待离线文件出现。``wait_seconds <= 0`` 表示不限时等待。"""
    wait_n = int(wait_seconds or 0)
    deadline = None if wait_n <= 0 else (time.monotonic() + max(5.0, float(wait_n)))
    last_cd2_check = 0.0
    ed2k_hash = ""
    parts = str(ed2k_url or "").split("|")
    if len(parts) >= 5:
        ed2k_hash = parts[4].strip().upper()

    while True:
        if stop_event is not None and stop_event.is_set():
            return "", f"等待离线文件被停止：{expected_filename}"
        cands = _iter_candidate_videos(local_dir)
        matched = _match_video(cands, expected_filename, expected_size, fanhao)
        if matched:
            return matched, ""

        now = time.monotonic()
        if client is not None and cd2_offline_dir and (now - last_cd2_check >= 6.0):
            last_cd2_check = now
            try:
                lst = client.list_offline_files(cd2_offline_dir, force_refresh=False)
                for of in lst.get("offline_files") or []:
                    of_url = str(of.get("url") or "").upper()
                    of_name = str(of.get("name") or "").lower()
                    hit = bool(
                        (ed2k_hash and ed2k_hash in of_url)
                        or (expected_filename and of_name == expected_filename.lower())
                    )
                    if hit and int(of.get("status", cd2_client.OFFLINE_UNKNOWN)) == cd2_client.OFFLINE_ERROR:
                        return "", f"CD2 离线任务失败：{of.get('name') or expected_filename}"
            except Exception:  # noqa: BLE001
                pass

        if deadline is not None and time.monotonic() >= deadline:
            seen_names = [name for _p, name, _sz in cands[:5]]
            extra = f"（当前目录视频：{', '.join(seen_names)}）" if seen_names else "（当前目录无视频文件）"
            logger.warning(f"📮 [投稿] 等待离线文件超时（{wait_n}s）：{expected_filename} {extra}")
            return "", f"等待离线文件超时（{wait_n}s）：{expected_filename}"
        time.sleep(max(0.2, float(poll_interval)))


def cleanup_temp_file(
    local_file: str,
    local_root: str,
    client=None,
    cd2_offline_dir: str = "",
) -> tuple[bool, str]:
    """安全删除临时离线文件（严格限制在 ``local_root`` 内）。"""
    if not local_file or not local_root:
        return False, "缺少路径参数"
    root_real = os.path.realpath(local_root)
    file_real = os.path.realpath(local_file)
    if not file_real.startswith(root_real + os.sep):
        return False, f"拒绝越界删除：{local_file}"

    try:
        if os.path.exists(file_real):
            os.remove(file_real)
            # 若位于离线目录的子目录内且子目录已空，顺手清理空目录
            parent = os.path.dirname(file_real)
            if parent != root_real and parent.startswith(root_real + os.sep):
                try:
                    if not os.listdir(parent):
                        os.rmdir(parent)
                except OSError:
                    pass
            return True, "local"
        return True, "gone"
    except Exception as e:  # noqa: BLE001
        local_err = str(e)

    # 回退通过 CD2 接口删除
    if client is not None and cd2_offline_dir:
        try:
            rel = os.path.relpath(file_real, root_real).replace("\\", "/")
            cd2_path = cd2_offline_dir.rstrip("/") + "/" + rel.lstrip("/")
            res = client.delete_file(cd2_path, permanent=True)
            if res.get("success"):
                return True, "cd2"
            return False, res.get("error_message") or local_err
        except Exception as e:  # noqa: BLE001
            return False, f"{local_err}; CD2 回退失败: {e}"
    return False, local_err
