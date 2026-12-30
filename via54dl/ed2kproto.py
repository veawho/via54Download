"""eD2K 线协议（eDonkey 服务器 + eMule 客户端）核心子集。

范围声明（重要）：
- 本模块按公开的 eDonkey/eMule 协议表实现「服务器取源 + 客户端分块下载」所需的最小
  指令集：登录、取源（GetFileSources）、取服务器列表、客户端握手、文件请求、
  分块请求（REQUESTPARTS）与分块数据（SENDINGPART）；
- 不实现：UDP 源交换、Kad 网络、加密混淆连接（obfuscation）、压缩传输、
  AICH 递归校验、上传/排队应答（QUEUE_RANK 等）——这些都不影响「把文件下下来」，
  但会影响与开启了强制混淆的对端互通；
- 帧格式为 eD2K 通用帧：1 字节 opcode + 4 字节小端长度 + 负载。

与真实公网的互通性以实网为准；本仓库的自动化测试用同构的假服务器/假 peer 验证
帧编解码、状态机、分块调度与校验逻辑。
"""
from __future__ import annotations
import logging as _dl_logging
_dl_logger = _dl_logging.getLogger(__name__)

import os
import select
import socket
import struct
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

# ---------------- 服务器 → 客户端 ----------------
SRV_LOGIN_REQUEST = 0x01
SRV_GET_SERVER_LIST = 0x14
SRV_FOUND_SOURCES = 0x15
SRV_GET_SOURCES = 0x19
SRV_CALLBACK_REQUEST = 0x1C
SRV_SERVER_LIST = 0x32
SRV_SERVER_STATUS = 0x34
SRV_SERVER_MESSAGE = 0x38
SRV_ID_CHANGE = 0x40

# ---------------- 客户端 ↔ 客户端 ----------------
CLI_HELLO = 0x01
CLI_FILE_REQUEST = 0x02
CLI_REQUEST_PARTS = 0x47
CLI_SENDING_PART = 0x46
CLI_FOUND_SOURCES = 0x4A
CLI_HELLO_ANSWER = 0x4C
CLI_GLOBAL_SERVER_ERROR = 0x4D
CLI_FILE_REQUEST_ANSWER = 0x59

# ---------------- Tag ----------------
TAG_NAME = 0x01
TAG_FILESIZE = 0x02
TAG_FILETYPE = 0x03
TAG_VERSION = 0x11
TAG_PORT = 0x0F

TAG_TYPE_STRING = 0x01
TAG_TYPE_INT = 0x02
TAG_TYPE_STRING_LONG = 0x03
TAG_TYPE_INT_LONG = 0x11

MAX_PACKET = 16 * 1024 * 1024
CLIENT_VERSION = 0x3C          # 0.60
CLIENT_NAME = b"via54dl"


class Ed2kProtoError(RuntimeError):
    pass


# ---------------- Tag 编解码 ----------------
def encode_tag(name_id: int, value, tag_type: Optional[int] = None) -> bytes:
    if isinstance(value, str):
        raw = value.encode("utf-8", "replace")
        if tag_type is None:
            tag_type = TAG_TYPE_STRING if len(raw) < 0x10000 else TAG_TYPE_STRING_LONG
        if tag_type == TAG_TYPE_STRING_LONG:
            return struct.pack("<BH", tag_type, name_id) + struct.pack("<I", len(raw)) + raw
        return struct.pack("<BH", tag_type, name_id) + struct.pack("<H", len(raw)) + raw
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        return struct.pack("<BH", TAG_TYPE_STRING_LONG, name_id) + struct.pack("<I", len(raw)) + raw
    if tag_type is None:
        tag_type = TAG_TYPE_INT
    if tag_type == TAG_TYPE_INT_LONG:
        return struct.pack("<BH", tag_type, name_id) + struct.pack("<Q", int(value))
    return struct.pack("<BH", tag_type, name_id) + struct.pack("<I", int(value) & 0xFFFFFFFF)


def encode_tags(tags: List[Tuple[int, object]]) -> bytes:
    out = bytearray(struct.pack("<I", len(tags)))
    for name_id, value in tags:
        out += encode_tag(name_id, value)
    return bytes(out)


def decode_tags(data: bytes, count: int) -> Dict[int, object]:
    out: Dict[int, object] = {}
    pos = 0
    for _ in range(max(0, count)):
        if pos + 3 > len(data):
            break
        tag_type = data[pos]
        name_id = struct.unpack_from("<H", data, pos + 1)[0]
        pos += 3
        # 兼容 eMule 的 1 字节 name_id 变体：把字符串类型当作标记，其余按 2 字节处理
        if tag_type in (TAG_TYPE_STRING,):
            if pos + 2 > len(data):
                break
            ln = struct.unpack_from("<H", data, pos)[0]
            pos += 2
            out[name_id] = data[pos:pos + ln].decode("utf-8", "replace")
            pos += ln
        elif tag_type == TAG_TYPE_STRING_LONG:
            if pos + 4 > len(data):
                break
            ln = struct.unpack_from("<I", data, pos)[0]
            pos += 4
            out[name_id] = data[pos:pos + ln].decode("utf-8", "replace")
            pos += ln
        elif tag_type == TAG_TYPE_INT:
            if pos + 4 > len(data):
                break
            out[name_id] = struct.unpack_from("<I", data, pos)[0]
            pos += 4
        elif tag_type == TAG_TYPE_INT_LONG:
            if pos + 8 > len(data):
                break
            out[name_id] = struct.unpack_from("<Q", data, pos)[0]
            pos += 8
        else:
            break
    return out


# ---------------- 帧 ----------------
@dataclass
class Packet:
    opcode: int
    payload: bytes


def send_packet(sock: socket.socket, opcode: int, payload: bytes = b"") -> None:
    if len(payload) > MAX_PACKET:
        raise Ed2kProtoError("数据包过大")
    sock.sendall(struct.pack("<BI", opcode, len(payload)) + payload)


def recv_exact(sock: socket.socket, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise Ed2kProtoError("连接被对端关闭")
        buf += chunk
    return bytes(buf)


def recv_packet(sock: socket.socket) -> Packet:
    head = recv_exact(sock, 5)
    opcode, length = struct.unpack("<BI", head)
    if length > MAX_PACKET:
        raise Ed2kProtoError(f"数据包长度异常：{length}")
    payload = recv_exact(sock, length) if length else b""
    return Packet(opcode, payload)


def pack_ipv4(host: str) -> bytes:
    try:
        return socket.inet_aton(host)
    except OSError as exc:
        raise Ed2kProtoError(f"非法 IPv4 地址：{host}") from exc


def unpack_ipv4(raw: bytes) -> str:
    return socket.inet_ntoa(raw)


def encode_source(host: str, port: int) -> bytes:
    return pack_ipv4(host) + struct.pack("<H", port)


def parse_sources(payload: bytes) -> List[Tuple[str, int]]:
    if len(payload) < 4:
        return []
    count = struct.unpack_from("<I", payload, 0)[0]
    out: List[Tuple[str, int]] = []
    pos = 4
    for _ in range(count):
        if pos + 6 > len(payload):
            break
        host = unpack_ipv4(payload[pos:pos + 4])
        port = struct.unpack_from("<H", payload, pos + 4)[0]
        pos += 6
        if port:
            out.append((host, port))
    return out


# ---------------- 服务器客户端 ----------------
class ServerClient:
    """向 eDonkey/eMule 服务器登录并索取文件源。"""

    def __init__(self, host: str, port: int, timeout: float = 10.0,
                 user_hash: bytes = b"\x00" * 16, listen_port: int = 4662):
        self.host = host
        self.port = int(port)
        self.timeout = timeout
        self.user_hash = user_hash
        self.listen_port = listen_port
        self.client_id = 0
        self.sock: Optional[socket.socket] = None

    def connect(self) -> None:
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.settimeout(self.timeout)
        self.sock = sock
        payload = (self.user_hash
                   + struct.pack("<IH", 0, self.listen_port)
                   + encode_tags([(TAG_NAME, CLIENT_NAME), (TAG_VERSION, CLIENT_VERSION),
                                  (TAG_PORT, self.listen_port)]))
        send_packet(sock, SRV_LOGIN_REQUEST, payload)
        deadline_packet = recv_packet(sock)
        if deadline_packet.opcode == SRV_ID_CHANGE and len(deadline_packet.payload) >= 4:
            self.client_id = struct.unpack_from("<I", deadline_packet.payload, 0)[0]
        elif deadline_packet.opcode == SRV_SERVER_MESSAGE:
            self.client_id = 0
        else:
            raise Ed2kProtoError(f"登录被拒绝（opcode=0x{deadline_packet.opcode:02X}）")

    def get_sources(self, file_hash: bytes, size: int,
                    wait: float = 8.0) -> List[Tuple[str, int]]:
        if self.sock is None:
            raise Ed2kProtoError("尚未连接服务器")
        send_packet(self.sock, SRV_GET_SOURCES, file_hash + struct.pack("<I", size))
        deadline = _now() + wait
        sources: List[Tuple[str, int]] = []
        idle_window = 0.4
        while _now() < deadline:
            # 收到首包后只再等一小段空闲窗口，避免把 wait 整段耗在等第二个包上
            budget = idle_window if sources else max(0.1, deadline - _now())
            ready, _, _ = select.select([self.sock], [], [], min(budget, max(0.0, deadline - _now())))
            if not ready:
                if sources:
                    break
                continue
            try:
                pkt = recv_packet(self.sock)
            except (Ed2kProtoError, socket.timeout, OSError):
                break
            if pkt.opcode == SRV_FOUND_SOURCES:
                sources.extend(parse_sources(pkt.payload))
            elif pkt.opcode == SRV_SERVER_MESSAGE:
                continue
        return sources

    def get_server_list(self) -> List[Tuple[str, int]]:
        if self.sock is None:
            raise Ed2kProtoError("尚未连接服务器")
        send_packet(self.sock, SRV_GET_SERVER_LIST, b"")
        pkt = recv_packet(self.sock)
        if pkt.opcode != SRV_SERVER_LIST:
            return []
        return parse_sources(pkt.payload)

    def close(self) -> None:
        sock, self.sock = self.sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError as exc:
                _dl_logger.debug("ignored: %s", exc)


# ---------------- 客户端对客户端 ----------------
class PeerConnection:
    """eMule 客户端连接：握手 → 请求文件 → 请求分块区间 → 收数据。"""

    def __init__(self, host: str, port: int, file_hash: bytes, size: int,
                 timeout: float = 15.0, user_hash: bytes = b"\x00" * 16,
                 listen_port: int = 4662, client_id: int = 0):
        self.host = host
        self.port = int(port)
        self.file_hash = file_hash
        self.size = size
        self.timeout = timeout
        self.user_hash = user_hash
        self.listen_port = listen_port
        self.client_id = client_id
        self.sock: Optional[socket.socket] = None
        self.remote_name = ""
        self.pending_sources: List[Tuple[str, int]] = []

    # ---------------- 握手 ----------------
    def connect(self) -> None:
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.settimeout(self.timeout)
        self.sock = sock
        payload = (self.user_hash
                   + struct.pack("<IH", self.client_id, self.listen_port)
                   + encode_tags([(TAG_NAME, CLIENT_NAME), (TAG_VERSION, CLIENT_VERSION),
                                  (TAG_PORT, self.listen_port)]))
        send_packet(sock, CLI_HELLO, payload)
        pkt = recv_packet(sock)
        if pkt.opcode == CLI_HELLO_ANSWER:
            tags = decode_tags(pkt.payload[20:], struct.unpack_from("<I", pkt.payload, 20)[0]
                               if len(pkt.payload) >= 24 else 0) if len(pkt.payload) >= 24 else {}
            name = tags.get(TAG_NAME)
            self.remote_name = name if isinstance(name, str) else f"{self.host}:{self.port}"
        elif pkt.opcode == CLI_GLOBAL_SERVER_ERROR:
            raise Ed2kProtoError("对端回报全局服务器错误")
        else:
            raise Ed2kProtoError(f"客户端握手失败（opcode=0x{pkt.opcode:02X}）")
        send_packet(sock, CLI_FILE_REQUEST, self.file_hash)
        pkt = recv_packet(sock)
        if pkt.opcode == CLI_FILE_REQUEST_ANSWER:
            if pkt.payload[:16] != self.file_hash:
                raise Ed2kProtoError("对端返回的文件哈希不匹配")
        elif pkt.opcode == CLI_GLOBAL_SERVER_ERROR:
            raise Ed2kProtoError("对端没有该文件")
        # 其它 opcode 视为对端附加信息，忽略

    # ---------------- 分块 ----------------
    def request_range(self, part_index: int, start: int, end: int) -> None:
        """请求某一分块内的 [start, end) 字节区间（偏移相对分块起点）。"""
        if self.sock is None:
            raise Ed2kProtoError("尚未连接对端")
        if not 0 <= part_index <= 0xFFFF:
            raise Ed2kProtoError("分块下标越界")
        if not 0 <= start <= end <= 0xFFFFFF:
            raise Ed2kProtoError("分块区间越界")
        payload = (self.file_hash
                   + part_index.to_bytes(2, "little")
                   + start.to_bytes(3, "little")
                   + end.to_bytes(3, "little"))
        send_packet(self.sock, CLI_REQUEST_PARTS, payload)

    def recv_part(self) -> Optional[Tuple[int, int, int, bytes]]:
        """读取一个 SENDINGPART，返回 (part_index, start, end, data)。"""
        if self.sock is None:
            raise Ed2kProtoError("尚未连接对端")
        pkt = recv_packet(self.sock)
        if pkt.opcode == CLI_SENDING_PART:
            payload = pkt.payload
            if len(payload) < 16 + 2 + 3 + 3:
                raise Ed2kProtoError("分块数据包过短")
            digest = payload[:16]
            if digest != self.file_hash:
                raise Ed2kProtoError("分块数据的文件哈希不匹配")
            part_index = struct.unpack_from("<H", payload, 16)[0]
            start = int.from_bytes(payload[18:21], "little")
            end = int.from_bytes(payload[21:24], "little")
            return part_index, start, end, payload[24:]
        if pkt.opcode == CLI_FOUND_SOURCES:
            self.pending_sources.extend(parse_sources(pkt.payload))
            return None
        if pkt.opcode == CLI_GLOBAL_SERVER_ERROR:
            raise Ed2kProtoError("对端中断了下载")
        return None

    def close(self) -> None:
        sock, self.sock = self.sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError as exc:
                _dl_logger.debug("ignored: %s", exc)


def _now() -> float:
    import time
    return time.time()


def make_user_hash(seed: Optional[bytes] = None) -> bytes:
    """生成本机客户端标识（ed2k 的 user hash，非文件哈希）。"""
    return (seed or os.urandom(16))[:16].ljust(16, b"\x00")
