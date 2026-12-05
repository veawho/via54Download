"""Tracker 协议：HTTP(S) announce（BEP 3）与 UDP announce（BEP 15）。

只做下载侧：started / completed / stopped 事件，compact 响应优先。
任何 tracker 失败都被收敛为「返回空列表 + 记录错误」，绝不抛给上层打断下载。
"""
from __future__ import annotations

import random
import socket
import struct
import string
import time
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote_from_bytes, urlparse

from .bencode import BencodeError, bdecode
from .httpclient import Fetcher
from .netutil import resolve_proxy

PEER_ID_PREFIX = b"-V54001-"
UDP_PROTOCOL_ID = 0x41727101980
MAX_PEERS_PER_ANNOUNCE = 100


def make_peer_id() -> bytes:
    # Azureus 风格：8 字节前缀 + 12 字节随机，总长必须为 20 字节（BEP 3 握手定长）
    tail = "".join(random.choices(string.ascii_letters + string.digits, k=12))
    return PEER_ID_PREFIX + tail.encode("ascii")


def _compact_peers(blob: bytes) -> List[Tuple[str, int]]:
    out = []
    for i in range(0, len(blob) - 5, 6):
        ip = ".".join(str(b) for b in blob[i:i + 4])
        port = struct.unpack("!H", blob[i + 4:i + 6])[0]
        if port:
            out.append((ip, port))
    return out


def _peers_from_response(root: dict) -> List[Tuple[str, int]]:
    peers = root.get(b"peers")
    out: List[Tuple[str, int]] = []
    if isinstance(peers, bytes):
        out = _compact_peers(peers)
    elif isinstance(peers, list):
        for item in peers:
            if isinstance(item, dict):
                ip = item.get(b"ip", b"").decode("utf-8", "replace")
                port = int(item.get(b"port") or 0)
                if ip and port:
                    out.append((ip, port))
    # BEP 7：IPv6 peer 列表
    peers6 = root.get(b"peers6")
    if isinstance(peers6, bytes):
        for i in range(0, len(peers6) - 17, 18):
            raw = peers6[i:i + 16]
            try:
                ip = socket.inet_ntop(socket.AF_INET6, raw)
            except OSError:
                continue
            port = struct.unpack("!H", peers6[i + 16:i + 18])[0]
            if port:
                out.append((ip, port))
    return out


class TrackerClient:
    def __init__(self, peer_id: bytes, listen_port: int = 6881,
                 proxy: Optional[str] = None, use_system_proxy: bool = True,
                 timeout: float = 15.0):
        self.peer_id = peer_id
        self.listen_port = listen_port
        self.proxy = proxy
        self.use_system_proxy = use_system_proxy
        self.timeout = timeout
        self.errors: Dict[str, str] = {}

    # -------- HTTP --------
    def announce_http(self, url: str, info_hash: bytes, left: int,
                      event: str = "started", downloaded: int = 0,
                      num_want: int = MAX_PEERS_PER_ANNOUNCE) -> List[Tuple[str, int]]:
        sep = "&" if "?" in url else "?"
        query = (
            f"info_hash={quote_from_bytes(info_hash)}"
            f"&peer_id={quote_from_bytes(self.peer_id)}"
            f"&port={self.listen_port}&uploaded=0&downloaded={downloaded}"
            f"&left={left}&compact=1&numwant={num_want}&event={event}"
        )
        full = url + sep + query
        fetcher = None
        try:
            spec = resolve_proxy(full, self.proxy, self.use_system_proxy)
            fetcher = Fetcher(full, {"Accept-Encoding": "identity"}, spec, self.timeout)
            body = b"".join(fetcher.iter_full())
            root = bdecode(body)
            if not isinstance(root, dict):
                raise RuntimeError("响应不是字典")
            if b"failure reason" in root:
                raise RuntimeError(root[b"failure reason"].decode("utf-8", "replace"))
            peers = _peers_from_response(root)
            self.errors.pop(url, None)
            return peers
        except (BencodeError, OSError, RuntimeError, ValueError) as exc:
            self.errors[url] = f"{type(exc).__name__}: {exc}"
            return []
        finally:
            if fetcher is not None:
                fetcher.close()

    # -------- UDP --------
    def announce_udp(self, url: str, info_hash: bytes, left: int,
                     event: str = "started", downloaded: int = 0,
                     num_want: int = MAX_PEERS_PER_ANNOUNCE) -> List[Tuple[str, int]]:
        parsed = urlparse(url)
        host = parsed.hostname
        port = parsed.port or 80
        if not host:
            self.errors[url] = "UDP tracker 缺少主机名"
            return []
        event_code = {"started": 2, "completed": 1, "stopped": 3}.get(event, 0)
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(self.timeout)
                tid = random.randint(0, 0x7FFFFFFF)
                sock.sendto(struct.pack("!QII", UDP_PROTOCOL_ID, 0, tid), (host, port))
                data, _ = sock.recvfrom(4096)
                action, r_tid, conn_id = struct.unpack("!IIQ", data[:16])
                if action != 0 or r_tid != tid:
                    raise RuntimeError("connect 响应异常")
                tid = random.randint(0, 0x7FFFFFFF)
                pkt = struct.pack("!QII", conn_id, 1, tid)
                pkt += info_hash + self.peer_id
                pkt += struct.pack("!QQQ", downloaded, left, 0)
                pkt += struct.pack("!IIIiH", event_code, 0, random.randint(0, 0xFFFF),
                                   num_want, self.listen_port)
                sock.sendto(pkt, (host, port))
                data, _ = sock.recvfrom(8192)
                action, r_tid = struct.unpack("!II", data[:8])
                if action == 3:
                    raise RuntimeError(data[8:].decode("utf-8", "replace") or "tracker error")
                if action != 1 or r_tid != tid:
                    raise RuntimeError("announce 响应异常")
                peers = _compact_peers(data[20:20 + 6 * num_want])
                self.errors.pop(url, None)
                return peers
        except (OSError, RuntimeError, struct.error) as exc:
            self.errors[url] = f"{type(exc).__name__}: {exc}"
            return []

    # -------- 统一入口 --------
    def announce(self, trackers: List[str], info_hash: bytes, left: int,
                 event: str = "started", downloaded: int = 0,
                 budget: float = 20.0) -> List[Tuple[str, int]]:
        """并发向多个 tracker 询问，去重返回。"""
        import threading

        found: List[Tuple[str, int]] = []
        lock = threading.Lock()
        deadline = time.time() + budget

        def work(url: str) -> None:
            if time.time() > deadline:
                return
            peers = (self.announce_udp(url, info_hash, left, event, downloaded)
                     if url.startswith("udp://")
                     else self.announce_http(url, info_hash, left, event, downloaded))
            if peers:
                with lock:
                    found.extend(peers)

        threads = [threading.Thread(target=work, args=(u,), daemon=True)
                   for u in trackers[:12]]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=max(1.0, deadline - time.time()))
        seen = set()
        unique = []
        with lock:
            for p in found:
                if p not in seen:
                    seen.add(p)
                    unique.append(p)
        return unique


def parse_peer_arg(value: str) -> Optional[Tuple[str, int]]:
    """把 "ip:port" 或 "[v6]:port" 解析成 (ip, port)。"""
    value = value.strip()
    if not value:
        return None
    if value.startswith("["):
        host, _, rest = value[1:].partition("]")
        port = rest.lstrip(":")
    elif ":" in value:
        host, _, port = value.rpartition(":")
    else:
        return None
    try:
        p = int(port)
    except ValueError:
        return None
    if not host or not (0 < p < 65536):
        return None
    return host, p
