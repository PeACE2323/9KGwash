"""CloudDrive2 纯 Python gRPC-Web 客户端（零 C 扩展依赖）。

严格对齐官方 ``clouddrive.proto`` 的字段编号与枚举定义：
- Service: ``/clouddrive.CloudDriveFileSrv/``
- ``GetToken(GetTokenRequest) -> JWTToken``
- ``GetSystemInfo(Empty) -> CloudDriveSystemInfo``
- ``AddOfflineFiles(AddOfflineFileRequest) -> FileOperationResult``
- ``ListOfflineFilesByPath(FileRequest) -> OfflineFileListResult``
- ``DeleteFile(FileRequest) -> FileOperationResult``
- ``DeleteFilePermanently(FileRequest) -> FileOperationResult``
"""

from __future__ import annotations

import os
import struct
import threading
import time
from urllib.parse import unquote

import requests

from .. import config as app_config

SERVICE_PREFIX = "/clouddrive.CloudDriveFileSrv"

OFFLINE_INIT = 0
OFFLINE_DOWNLOADING = 1
OFFLINE_FINISHED = 2
OFFLINE_ERROR = 3
OFFLINE_UNKNOWN = 4


# ---------------------------------------------------------------------------
# Minimal Protobuf wire codec（仅覆盖本客户端用到的类型）
# ---------------------------------------------------------------------------
def _encode_varint(n: int) -> bytes:
    n = int(n)
    if n < 0:
        n &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    end = len(buf)
    while pos < end:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift > 70:
            raise ValueError("protobuf varint 过长")
    raise ValueError("protobuf varint 截断")


def pb_str(field_no: int, value: str) -> bytes:
    if not value:
        return b""
    raw = value.encode("utf-8")
    return _encode_varint((field_no << 3) | 2) + _encode_varint(len(raw)) + raw


def pb_bool(field_no: int, value: bool) -> bytes:
    if not value:
        return b""
    return _encode_varint((field_no << 3) | 0) + b"\x01"


def pb_uint64(field_no: int, value: int) -> bytes:
    v = int(value or 0)
    if v == 0:
        return b""
    return _encode_varint((field_no << 3) | 0) + _encode_varint(v)


def pb_parse(buf: bytes) -> dict[int, list[tuple[int, object]]]:
    """解析 protobuf wire bytes → ``{field_no: [(wire_type, raw_value), ...]}``。"""
    out: dict[int, list[tuple[int, object]]] = {}
    pos = 0
    end = len(buf)
    while pos < end:
        tag, pos = _decode_varint(buf, pos)
        field_no = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            val, pos = _decode_varint(buf, pos)
        elif wire_type == 1:
            if pos + 8 > end:
                raise ValueError("protobuf fixed64 截断")
            val = buf[pos : pos + 8]
            pos += 8
        elif wire_type == 2:
            length, pos = _decode_varint(buf, pos)
            if pos + length > end:
                raise ValueError("protobuf bytes 截断")
            val = buf[pos : pos + length]
            pos += length
        elif wire_type == 5:
            if pos + 4 > end:
                raise ValueError("protobuf fixed32 截断")
            val = buf[pos : pos + 4]
            pos += 4
        else:
            raise ValueError(f"不支持的 protobuf wire_type: {wire_type}")
        out.setdefault(field_no, []).append((wire_type, val))
    return out


def _get_str(fields: dict, no: int, default: str = "") -> str:
    items = fields.get(no)
    if not items:
        return default
    wt, raw = items[-1]
    if wt == 2 and isinstance(raw, (bytes, bytearray)):
        return raw.decode("utf-8", errors="replace")
    return default


def _get_strs(fields: dict, no: int) -> list[str]:
    out: list[str] = []
    for wt, raw in fields.get(no) or []:
        if wt == 2 and isinstance(raw, (bytes, bytearray)):
            out.append(raw.decode("utf-8", errors="replace"))
    return out


def _get_uint(fields: dict, no: int, default: int = 0) -> int:
    items = fields.get(no)
    if not items:
        return default
    wt, raw = items[-1]
    return int(raw) if wt == 0 else default


def _get_bool(fields: dict, no: int, default: bool = False) -> bool:
    items = fields.get(no)
    if not items:
        return default
    wt, raw = items[-1]
    return bool(raw) if wt == 0 else default


def _get_double(fields: dict, no: int, default: float = 0.0) -> float:
    items = fields.get(no)
    if not items:
        return default
    wt, raw = items[-1]
    if wt == 1 and isinstance(raw, (bytes, bytearray)) and len(raw) == 8:
        return float(struct.unpack("<d", raw)[0])
    return default


# ---------------------------------------------------------------------------
# gRPC-Web 帧封包与解包
# ---------------------------------------------------------------------------
def grpc_web_encode(payload: bytes) -> bytes:
    """打包单条 gRPC-Web 数据帧（flag=0x00 + 4 字节大端长度 + payload）。"""
    return b"\x00" + struct.pack(">I", len(payload)) + payload


def grpc_web_decode(body: bytes) -> tuple[bytes, dict[str, str]]:
    """解包 gRPC-Web 响应，返回 ``(message_payload, trailers)``。"""
    msg = bytearray()
    trailers: dict[str, str] = {}
    pos = 0
    end = len(body)
    while pos + 5 <= end:
        flag = body[pos]
        length = struct.unpack(">I", body[pos + 1 : pos + 5])[0]
        pos += 5
        if pos + length > end:
            raise ValueError("gRPC-Web 帧长度超出响应体")
        chunk = body[pos : pos + length]
        pos += length
        if flag & 0x80:
            text = chunk.decode("utf-8", errors="replace")
            for line in text.replace("\r\n", "\n").split("\n"):
                if ":" in line:
                    k, v = line.split(":", 1)
                    trailers[k.strip().lower()] = v.strip()
        else:
            msg.extend(chunk)
    return bytes(msg), trailers


# ---------------------------------------------------------------------------
# 业务消息解码
# ---------------------------------------------------------------------------
def decode_jwt_token(payload: bytes) -> dict:
    f = pb_parse(payload)
    return {
        "success": _get_bool(f, 1),
        "error_message": _get_str(f, 2),
        "token": _get_str(f, 3),
    }


def decode_system_info(payload: bytes) -> dict:
    f = pb_parse(payload)
    return {
        "is_login": _get_bool(f, 1),
        "username": _get_str(f, 2),
        "system_ready": _get_bool(f, 3),
        "system_message": _get_str(f, 4),
    }


def decode_file_op_result(payload: bytes) -> dict:
    f = pb_parse(payload)
    return {
        "success": _get_bool(f, 1),
        "error_message": _get_str(f, 2),
        "result_file_paths": _get_strs(f, 3),
    }


def decode_offline_file(payload: bytes) -> dict:
    f = pb_parse(payload)
    return {
        "name": _get_str(f, 1),
        "size": _get_uint(f, 2),
        "url": _get_str(f, 3),
        "status": _get_uint(f, 4, OFFLINE_UNKNOWN),
        "info_hash": _get_str(f, 5),
        "file_id": _get_str(f, 6),
        "add_time": _get_uint(f, 7),
        "parent_id": _get_str(f, 8),
        "percent_done": _get_double(f, 9),
        "peers": _get_uint(f, 10),
    }


def decode_offline_file_list(payload: bytes) -> dict:
    f = pb_parse(payload)
    files: list[dict] = []
    for wt, raw in f.get(1) or []:
        if wt == 2 and isinstance(raw, (bytes, bytearray)):
            files.append(decode_offline_file(bytes(raw)))
    quota = 0
    total = 0
    st_items = f.get(2) or []
    if st_items and st_items[-1][0] == 2:
        sf = pb_parse(bytes(st_items[-1][1]))  # type: ignore[arg-type]
        quota = _get_uint(sf, 1)
        total = _get_uint(sf, 2)
    return {"offline_files": files, "quota": quota, "total": total}


# ---------------------------------------------------------------------------
# 路径映射与防穿越
# ---------------------------------------------------------------------------
def resolve_mount_dir(mount_base: str, cd2_offline_dir: str) -> str:
    """把 CD2 逻辑离线目录映射为容器本地挂载路径，严格防止目录穿越。

    当 ``MOUNT_BASE_PATH`` 尾部与 ``cd2_offline_dir`` 头部存在重叠路径段
    （例如 ``/clouddrive/115open`` + ``/115open/9KG/LTX投稿``）且直接拼接目录
    不存在时，自动去重重叠段，避免拼出 ``/clouddrive/115open/115open/...``。
    """
    base = str(mount_base or "").strip()
    rel = str(cd2_offline_dir or "").strip().replace("\\", "/")
    if not base or not rel:
        return ""
    # 拒绝包含 .. 路径段
    parts = [p for p in rel.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        return ""
    base_parts = [p for p in base.replace("\\", "/").split("/") if p and p != "."]
    base_real = os.path.realpath(base)
    direct = os.path.normpath(os.path.join(base, *parts))
    overlap = 0
    for k in range(min(len(base_parts), len(parts)), 0, -1):
        if base_parts[-k:] == parts[:k]:
            overlap = k
            break
    if overlap > 0 and not os.path.isdir(direct):
        dedup_parts = parts[overlap:]
        joined = os.path.normpath(os.path.join(base, *dedup_parts)) if dedup_parts else os.path.normpath(base)
    else:
        joined = direct
    joined_real = os.path.realpath(joined)
    if joined_real != base_real and not joined_real.startswith(base_real + os.sep):
        return ""
    return joined


# ---------------------------------------------------------------------------
# HTTP gRPC-Web 客户端
# ---------------------------------------------------------------------------
_token_cache_lock = threading.Lock()
_token_cache: dict[tuple[str, str], tuple[str, float]] = {}


class CD2Client:
    def __init__(
        self,
        base_url: str,
        username: str = "",
        password: str = "",
        token: str = "",
        timeout: float = 20.0,
    ) -> None:
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.username = str(username or "").strip()
        self.password = str(password or "")
        self.static_token = str(token or "").strip()
        self.timeout = float(timeout)
        self._jwt = ""

    def _call(self, method: str, req_bytes: bytes, auth_token: str = "") -> bytes:
        if not self.base_url:
            raise RuntimeError("未配置 CD2 地址")
        url = f"{self.base_url}{SERVICE_PREFIX}/{method}"
        headers = {
            "Content-Type": "application/grpc-web+proto",
            "X-Grpc-Web": "1",
            "Accept": "application/grpc-web+proto",
        }
        if auth_token:
            headers["Authorization"] = f"Bearer {auth_token}"
        resp = requests.post(url, data=grpc_web_encode(req_bytes), headers=headers, timeout=self.timeout)
        if resp.status_code != 200:
            raise RuntimeError(f"CD2 HTTP {resp.status_code}: {method}")
        # 优先从 HTTP Header 读 grpc-status，再从 trailer 帧读取
        msg_bytes, trailers = grpc_web_decode(resp.content)
        grpc_status = trailers.get("grpc-status") or resp.headers.get("grpc-status") or "0"
        if str(grpc_status) != "0":
            raw_msg = trailers.get("grpc-message") or resp.headers.get("grpc-message") or ""
            raise RuntimeError(f"CD2 gRPC 错误 {grpc_status}: {unquote(raw_msg) or method}")
        return msg_bytes

    def get_system_info(self) -> dict:
        raw = self._call("GetSystemInfo", b"")
        return decode_system_info(raw)

    def login(self, force: bool = False) -> str:
        cache_key = (self.base_url, self.username)
        if not force and self.username:
            with _token_cache_lock:
                cached = _token_cache.get(cache_key)
                if cached and cached[1] > time.time():
                    self._jwt = cached[0]
                    return self._jwt
        if not self.username or not self.password:
            raise RuntimeError("未配置 CD2 账号密码或 API Token")
        req = pb_str(1, self.username) + pb_str(2, self.password)
        raw = self._call("GetToken", req)
        res = decode_jwt_token(raw)
        if not res["success"] or not res["token"]:
            raise RuntimeError(res["error_message"] or "CD2 登录失败")
        self._jwt = res["token"]
        with _token_cache_lock:
            _token_cache[cache_key] = (self._jwt, time.time() + 3600)
        return self._jwt

    def ensure_token(self, force_login: bool = False) -> str:
        if self.static_token and not force_login:
            return self.static_token
        if self._jwt and not force_login:
            return self._jwt
        if self.username and self.password:
            return self.login(force=force_login)
        if self.static_token:
            return self.static_token
        raise RuntimeError("未配置 CD2 Token 或账号密码")

    def _authed_call(self, method: str, req_bytes: bytes) -> bytes:
        tok = self.ensure_token()
        try:
            return self._call(method, req_bytes, auth_token=tok)
        except RuntimeError as e:
            msg = str(e).lower()
            can_retry = bool(self.username and self.password)
            if can_retry and ("unauth" in msg or "401" in msg or "token" in msg or "grpc 错误 16" in msg):
                tok = self.ensure_token(force_login=True)
                return self._call(method, req_bytes, auth_token=tok)
            raise

    def add_offline_files(self, urls: str, to_folder: str, check_after_secs: int = 5) -> dict:
        req = pb_str(1, str(urls or "")) + pb_str(2, str(to_folder or "")) + pb_uint64(3, max(0, int(check_after_secs)))
        raw = self._authed_call("AddOfflineFiles", req)
        return decode_file_op_result(raw)

    def list_offline_files(self, path: str, force_refresh: bool = False) -> dict:
        req = pb_str(1, str(path or "")) + pb_bool(2, bool(force_refresh))
        raw = self._authed_call("ListOfflineFilesByPath", req)
        return decode_offline_file_list(raw)

    def delete_file(self, path: str, permanent: bool = False) -> dict:
        method = "DeleteFilePermanently" if permanent else "DeleteFile"
        req = pb_str(1, str(path or ""))
        raw = self._authed_call(method, req)
        return decode_file_op_result(raw)


def client_from_config(cfg: dict) -> CD2Client:
    return CD2Client(
        base_url=str(cfg.get("CD2_BASE") or ""),
        username=str(cfg.get("CD2_USER") or ""),
        password=str(cfg.get("CD2_PASS") or ""),
        token=str(cfg.get("CD2_TOKEN") or ""),
    )


def test_cd2_and_mount(cfg: dict) -> dict:
    """自检 CD2 连通性、鉴权、离线目录接口以及本地挂载目录读写权限。"""
    result: dict = {
        "ok": False,
        "cd2_ok": False,
        "mount_ok": False,
        "mount_dir": "",
        "error": "",
        "quota": 0,
        "total": 0,
        "username": "",
    }
    base = str(cfg.get("CD2_BASE") or "").strip()
    off_dir = str(cfg.get("CD2_OFFLINE_DIR") or "").strip()
    if not base:
        result["error"] = "请先填写 CD2 地址"
        return result
    if not off_dir:
        result["error"] = "请先填写 CD2 离线目标目录"
        return result

    mount_base = app_config.mount_base_path()
    mount_dir = resolve_mount_dir(mount_base, off_dir)
    result["mount_dir"] = mount_dir
    if not mount_dir:
        result["error"] = f"无法将离线目录 {off_dir} 映射到网盘根目录 {mount_base}"
        return result

    try:
        cli = client_from_config(cfg)
        info = cli.get_system_info()
        result["username"] = info.get("username") or ""
        cli.ensure_token()
        lst = cli.list_offline_files(off_dir)
        result["cd2_ok"] = True
        result["quota"] = lst.get("quota", 0)
        result["total"] = lst.get("total", 0)
    except Exception as e:  # noqa: BLE001
        err_msg = str(e)
        if "grpc 错误 5" in err_msg.lower() and 'under "/"' in err_msg:
            err_msg += "（请填写含 CD2 根目录云盘名的完整逻辑路径，如 /115open/你的目录）"
        result["error"] = f"CD2 连接失败: {err_msg}"
        return result

    if not os.path.isdir(mount_dir):
        result["error"] = f"CD2 连接正常，但容器内未找到挂载目录：{mount_dir}"
        return result
    if not os.access(mount_dir, os.R_OK | os.W_OK):
        result["error"] = f"挂载目录存在但缺少读写权限：{mount_dir}"
        return result

    result["mount_ok"] = True
    result["ok"] = True
    return result
