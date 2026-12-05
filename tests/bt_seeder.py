"""最小 BT seeder（仅用于本地回归测试）。

支持：握手、bitfield、unchoke、piece 请求应答、扩展握手与 ut_metadata 数据提供。
不实现 choke 策略与上传限速，只保证「客户端能完整下完并校验通过」。
"""
from __future__ import annotations

import hashlib
import socket
import struct
import threading
from typing import List, Optional

from via54dl.bencode import BencodeError, bdecode, encode

PROTOCOL = b"BitTorrent protocol"
BLOCK = 16 * 1024


def _frame(msg_id: int, payload: bytes = b"") -> bytes:
    """标准帧：4字节长度(=1+len(payload)) + 1字节消息号 + payload。"""
    return struct.pack("!I", 1 + len(payload)) + bytes([msg_id]) + payload


class Seeder:
    def __init__(self, info_bytes: bytes, data: bytes, piece_length: int,
                 host: str = "127.0.0.1", port: int = 0):
        self.info_bytes = info_bytes
        self.data = data
        self.piece_length = piece_length
        self.info_hash = hashlib.sha1(info_bytes).hexdigest()
        self.piece_count = (len(data) + piece_length - 1) // piece_length
        self.peer_id = b"-VS0001-" + b"seedseedseed"
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((host, port))
        self._sock.listen(16)
        self.host, self.port = self._sock.getsockname()
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []
        self.requests_served = 0
        self._lock = threading.Lock()
        # v2.2：反向请求能力，用于验证客户端的「上传应答」链路
        self.clients: List[socket.socket] = []
        self.uploaded_pieces = {}          # (index, begin) -> bytes
        self.upload_event = threading.Event()
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)

    @property
    def addr(self) -> str:
        return f"{self.host}:{self.port}"

    def start(self) -> "Seeder":
        self._accept_thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass

    def __enter__(self) -> "Seeder":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    # ---------------- 内部 ----------------
    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._sock.accept()
            except OSError:
                return
            th = threading.Thread(target=self._serve, args=(client,), daemon=True)
            self._threads.append(th)
            th.start()

    def _serve(self, sock: socket.socket) -> None:
        sock.settimeout(30)
        try:
            head = self._recv_exact(sock, 68)
            if not head or head[0] != 19 or head[1:20] != PROTOCOL:
                return
            if head[28:48] != bytes.fromhex(self.info_hash):
                return
            reserved = bytearray(8)
            reserved[5] |= 0x10
            sock.sendall(bytes([19]) + PROTOCOL + bytes(reserved)
                         + bytes.fromhex(self.info_hash) + self.peer_id)
            sock.sendall(_frame(5, bytes([0xFF] * ((self.piece_count + 7) // 8))))
            with self._lock:
                self.clients.append(sock)
            while not self._stop.is_set():
                msg = self._read_message(sock)
                if msg is None:
                    return
                msg_id, payload = msg
                if msg_id == 2:      # interested
                    sock.sendall(_frame(1))   # unchoke
                elif msg_id == 6:    # request
                    index, begin, length = struct.unpack("!III", payload[:12])
                    chunk = self._block(index, begin, length)
                    sock.sendall(_frame(7, struct.pack("!II", index, begin) + chunk))
                    with self._lock:
                        self.requests_served += 1
                elif msg_id == 7:    # 客户端上传给我们的 piece
                    index, begin = struct.unpack("!II", payload[:8])
                    with self._lock:
                        self.uploaded_pieces[(index, begin)] = payload[8:]
                    self.upload_event.set()
                elif msg_id == 20:
                    self._handle_extended(sock, payload)
                elif msg_id == 0:
                    continue
        except (OSError, struct.error):
            return
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _handle_extended(self, sock: socket.socket, payload: bytes) -> None:
        if not payload:
            return
        ext_id = payload[0]
        body = payload[1:]
        if ext_id == 0:
            try:
                bdecode(body)
            except BencodeError:
                return
            reply = encode({b"m": {b"ut_metadata": 1},
                            b"metadata_size": len(self.info_bytes),
                            b"v": b"via54-seeder 1.0"})
            sock.sendall(_frame(20, b"\x00" + reply))
            return
        # 客户端请求元数据分片
        try:
            root = bdecode(body)
        except BencodeError:
            return
        if int(root.get(b"msg_type", -1)) != 0:
            return
        piece = int(root.get(b"piece", 0))
        start = piece * BLOCK
        chunk = self.info_bytes[start:start + BLOCK]
        head = encode({b"msg_type": 1, b"piece": piece, b"total_size": len(self.info_bytes)})
        sock.sendall(_frame(20, b"\x01" + head + chunk))

    def _block(self, index: int, begin: int, length: int) -> bytes:
        start = index * self.piece_length + begin
        return self.data[start:start + length]

    def request_from_peers(self, index: int = 0, begin: int = 0,
                           length: int = BLOCK) -> int:
        """向所有已连接客户端发起 REQUEST，用于验证对方的上传应答。"""
        sent = 0
        with self._lock:
            targets = list(self.clients)
        for sock in targets:
            try:
                sock.sendall(_frame(6, struct.pack("!III", index, begin, length)))
                sent += 1
            except OSError:
                continue
        return sent

    @staticmethod
    def _recv_exact(sock: socket.socket, n: int) -> Optional[bytes]:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                return None
            buf += chunk
        return bytes(buf)

    def _read_message(self, sock: socket.socket):
        head = self._recv_exact(sock, 4)
        if head is None:
            return None
        length = struct.unpack("!I", head)[0]
        if length == 0:
            return 0, b""
        body = self._recv_exact(sock, length)
        if body is None:
            return None
        return body[0], body[1:]


def build_torrent(data: bytes, piece_length: int, name: str) -> tuple:
    """构造单文件种子的 info 字节与完整种子字节。"""
    pieces = b"".join(hashlib.sha1(data[i:i + piece_length]).digest()
                      for i in range(0, len(data), piece_length))
    info = {
        b"name": name.encode(),
        b"piece length": piece_length,
        b"pieces": pieces,
        b"length": len(data),
    }
    info_bytes = encode(info)
    torrent_bytes = encode({b"info": info, b"announce": b"http://127.0.0.1:1/announce"})
    return info_bytes, torrent_bytes
