"""Peer Wire Protocol（BEP 3）+ 扩展协议握手与 ut_metadata（BEP 10 / BEP 9）。

只实现下载侧必需的消息：
    choke/unchoke/interested/not_interested/have/bitfield/request/piece/cancel/extended
每连接一个线程，请求采用「块级流水线」：同时挂 N 个 16 KB 块请求，收到即补位。
"""
from __future__ import annotations
import logging as _dl_logging
_dl_logger = _dl_logging.getLogger(__name__)

import errno
import socket
import struct
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .bencode import decode, BencodeError, bdecode, encode
from . import config

PROTOCOL = b"BitTorrent protocol"
BLOCK_SIZE = 16 * 1024
METADATA_PIECE_SIZE = 16 * 1024

CHOKE = 0
UNCHOKE = 1
INTERESTED = 2
NOT_INTERESTED = 3
HAVE = 4
BITFIELD = 5
REQUEST = 6
PIECE = 7
CANCEL = 8
EXTENDED = 20

UT_METADATA = b"ut_metadata"
UT_PEX = b"ut_pex"


class PeerError(Exception):
    pass


@dataclass
class PeerStats:
    ip: str
    port: int
    status: str = "new"
    downloaded: int = 0
    uploaded: int = 0
    pieces: int = 0
    choked: bool = True
    error: str = ""
    last_seen: float = field(default_factory=time.time)


class PeerConnection:
    """一个 TCP 连接的编解码层（不含业务调度）。"""

    def __init__(self, ip: str, port: int, info_hash: bytes, peer_id: bytes,
                 timeout: float = 20.0, family: int = socket.AF_INET):
        self.ip = ip
        self.port = port
        self.info_hash = info_hash
        self.peer_id = peer_id
        self.timeout = timeout
        self.family = family
        self.sock: Optional[socket.socket] = None
        self._buf = bytearray()
        self.stats = PeerStats(ip=ip, port=port)
        # 对端扩展：ut_metadata / ut_pex 的扩展 id
        self.remote_ut_metadata: Optional[int] = None
        self.remote_ut_pex: Optional[int] = None
        self.remote_metadata_size: int = 0
        self.supports_extended = False
        self.pex_peers: List[Tuple[str, int]] = []   # BEP 11 累积的 peer 列表

    # -------- 连接与握手 --------
    def connect(self) -> None:
        last_exc: Optional[Exception] = None
        addrs: List[Tuple] = []
        try:
            infos = socket.getaddrinfo(self.ip, self.port, self.family, socket.SOCK_STREAM)
            addrs = [i[4] for i in infos] or [(self.ip, self.port)]
        except socket.gaierror:
            addrs = [(self.ip, self.port)]
        for addr in addrs:
            sock = socket.socket(self.family, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF,
                                    config.SOCKET_RCVBUF)
                except OSError as exc:
                    _dl_logger.debug("ignored: %s", exc)
                sock.connect(addr)
                self.sock = sock
                break
            except OSError as exc:
                last_exc = exc
                try:
                    sock.close()
                except OSError as exc:
                    _dl_logger.debug("ignored: %s", exc)
        if self.sock is None:
            raise PeerError(f"连接 {self.ip}:{self.port} 失败：{last_exc}")
        self._handshake()

    def _handshake(self) -> None:
        reserved = bytearray(8)
        reserved[5] |= 0x10          # BEP 10 扩展协议
        pkt = bytes([len(PROTOCOL)]) + PROTOCOL + bytes(reserved) + self.info_hash + self.peer_id
        self.sock.sendall(pkt)
        # 必须走缓冲区，避免 recv 多读的对端消息字节被丢弃导致后续流错位
        self._fill(68)
        data = bytes(self._buf[:68])
        del self._buf[:68]
        if data[0] != 19 or data[1:20] != PROTOCOL:
            raise PeerError("对端握手协议头非法")
        if data[28:48] != self.info_hash:
            raise PeerError("对端 info_hash 不匹配")
        self.remote_peer_id = data[48:68]
        self.supports_extended = bool(data[25] & 0x10)
        self.stats.status = "handshaked"
        if self.supports_extended:
            self._send_extended_handshake()

    def _send_extended_handshake(self) -> None:
        mapping = {UT_METADATA: 1}
        if getattr(config, "BT_PEX_ENABLED", True):
            mapping[UT_PEX] = 2
        payload = encode({
            b"m": mapping,
            b"v": b"via54dl 2.2",
            b"p": getattr(config, "BT_LISTEN_PORT", 6881),
            b"reqq": 128,
        })
        self.send_message(EXTENDED, b"\x00" + payload)

    # -------- 收发 --------
    def _recv_exact(self, n: int) -> bytes:
        out = bytearray()
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise PeerError("对端关闭连接")
            out += chunk
        return bytes(out)

    def _fill(self, need: int) -> None:
        while len(self._buf) < need:
            chunk = self.sock.recv(max(need - len(self._buf), 4096))
            if not chunk:
                raise PeerError("对端关闭连接")
            self._buf += chunk

    def send_message(self, msg_id: int, payload: bytes = b"") -> None:
        if self.sock is None:
            raise PeerError("连接未建立")
        self.sock.sendall(struct.pack("!IB", len(payload) + 1, msg_id) + payload)

    def send_keepalive(self) -> None:
        if self.sock is not None:
            self.sock.sendall(b"\x00\x00\x00\x00")

    def read_message(self, timeout: Optional[float] = None) -> Optional[Tuple[int, bytes]]:
        """返回 (msg_id, payload)；keepalive 返回 (None, b"")。"""
        if self.sock is None:
            raise PeerError("连接未建立")
        old = self.sock.gettimeout()
        if timeout is not None:
            self.sock.settimeout(timeout)
        try:
            try:
                self._fill(4)
            except socket.timeout:
                return None, b""
            length = struct.unpack("!I", self._buf[:4])[0]
            if length == 0:
                del self._buf[:4]
                return None, b""
            if length > 2 * 1024 * 1024:
                raise PeerError(f"消息长度异常：{length}")
            try:
                self._fill(4 + length)
            except socket.timeout:
                return None, b""
            msg_id = self._buf[4]
            payload = bytes(self._buf[5:4 + length])
            del self._buf[:4 + length]
            return msg_id, payload
        finally:
            if timeout is not None and self.sock is not None:
                self.sock.settimeout(old)

    # -------- 消息构造 --------
    @staticmethod
    def msg_request(index: int, begin: int, length: int) -> bytes:
        return struct.pack("!III", index, begin, length)

    @staticmethod
    def parse_request(payload: bytes) -> Tuple[int, int, int]:
        return struct.unpack("!III", payload[:12])

    @staticmethod
    def msg_piece(index: int, begin: int, data: bytes) -> bytes:
        """上传用：构造 PIECE 消息负载（index + begin + 数据）。"""
        return struct.pack("!II", index, begin) + data

    @staticmethod
    def parse_piece(payload: bytes) -> Tuple[int, int, bytes]:
        index, begin = struct.unpack("!II", payload[:8])
        return index, begin, payload[8:]

    @staticmethod
    def parse_have(payload: bytes) -> int:
        return struct.unpack("!I", payload[:4])[0]

    @staticmethod
    def build_bitfield(have, piece_count: int) -> bytes:
        bits = bytearray((piece_count + 7) // 8)
        for idx in have:
            if 0 <= idx < piece_count:
                bits[idx // 8] |= 1 << (7 - (idx % 8))
        return bytes(bits)

    @staticmethod
    def parse_bitfield(payload: bytes, piece_count: int):
        out = []
        for idx in range(piece_count):
            byte = idx // 8
            if byte >= len(payload):
                break
            if payload[byte] & (1 << (7 - (idx % 8))):
                out.append(idx)
        return out

    # -------- 扩展（BEP 10）--------
    def handle_extended(self, payload: bytes) -> Optional[dict]:
        """处理扩展消息；返回解析后的 handshake 字典（若为握手）。"""
        if not payload:
            return None
        ext_id = payload[0]
        body = payload[1:]
        if ext_id != 0:
            if self.remote_ut_pex is not None and ext_id == self.remote_ut_pex:
                peers = self.parse_pex(body)
                if peers:
                    self.pex_peers.extend(peers)
                    return {"pex": peers}
            return {"__ext_id__": ext_id, "__body__": body}
        try:
            root = bdecode(body)
        except BencodeError:
            return None
        if not isinstance(root, dict):
            return None
        mapping = root.get(b"m") or {}
        if isinstance(mapping, dict) and UT_METADATA in mapping:
            try:
                self.remote_ut_metadata = int(mapping[UT_METADATA])
            except (TypeError, ValueError):
                self.remote_ut_metadata = None
        if isinstance(mapping, dict) and UT_PEX in mapping:
            try:
                self.remote_ut_pex = int(mapping[UT_PEX])
            except (TypeError, ValueError):
                self.remote_ut_pex = None
        self.remote_metadata_size = int(root.get(b"metadata_size") or 0)
        return {"handshake": root}

    @staticmethod
    def parse_pex(body: bytes) -> List[Tuple[str, int]]:
        """BEP 11：解析 ut_pex 的 added 字段（每 6 字节 = IPv4 + 端口）。"""
        if not body:
            return []
        try:
            root = bdecode(body)
        except BencodeError:
            return []
        if not isinstance(root, dict):
            return []
        out: List[Tuple[str, int]] = []
        for key in (b"added", b"added6"):
            raw = root.get(key)
            if not isinstance(raw, (bytes, bytearray)):
                continue
            step = 6 if key == b"added" else 18
            for off in range(0, len(raw) - step + 1, step):
                chunk = raw[off:off + step]
                try:
                    if step == 6:
                        ip = socket.inet_ntop(socket.AF_INET, chunk[:4])
                    else:
                        ip = socket.inet_ntop(socket.AF_INET6, chunk[:16])
                    port = int.from_bytes(chunk[-2:], "big")
                except (OSError, ValueError):
                    continue
                if 0 < port <= 65535:
                    out.append((ip, port))
        return out

    def send_pex(self, added: List[Tuple[str, int]]) -> None:
        """向对端推送 peer 列表（本端主动 PEX）。"""
        if not self.remote_ut_pex or not added:
            return
        raw = bytearray()
        for ip, port in added[:50]:
            try:
                raw += socket.inet_aton(ip)
            except OSError:
                continue
            raw += int(port).to_bytes(2, "big")
        if not raw:
            return
        payload = encode({b"added": bytes(raw), b"added.f": b"\x00" * (len(raw) // 6)})
        self.send_message(EXTENDED, bytes([self.remote_ut_pex]) + payload)

    def request_metadata_piece(self, piece: int) -> None:
        if not self.remote_ut_metadata:
            raise PeerError("对端不支持 ut_metadata")
        payload = encode({b"msg_type": 0, b"piece": piece})
        self.send_message(EXTENDED, bytes([self.remote_ut_metadata]) + payload)

    @staticmethod
    def parse_metadata_message(body: bytes) -> Tuple[int, int, bytes]:
        """解析 ut_metadata 消息：返回 (msg_type, piece, data)。"""
        if not body:
            raise PeerError("ut_metadata 消息为空")
        try:
            # 用带游标的解码器定位头部字典结束位置，避免 i1e 之类的
            # 整数终止符被误判为字典闭合
            root, end = decode(body)
        except (BencodeError, ValueError) as exc:
            raise PeerError(f"ut_metadata 解析失败：{exc}") from exc
        if not isinstance(root, dict):
            raise PeerError("ut_metadata 头部不是字典")
        msg_type = int(root.get(b"msg_type", -1))
        piece = int(root.get(b"piece", 0))
        return msg_type, piece, body[end:]

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError as exc:
                _dl_logger.debug("ignored: %s", exc)
            self.sock = None
