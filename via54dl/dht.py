"""BEP 5 主网 DHT 最小实现：bootstrap → find_node 迭代收敛 → get_peers 取 peer。

设计取舍（与 aria2 / Transmission 的 DHT 简化版对齐）：
- 不做完整路由表维护与节点老化，只保留单次查询的最优 K 个候选；
- 不做被动应答（本端不监听 UDP 时无法充当 DHT 节点，与 BT_LISTEN_PORT 共用开关）；
- 只用 IPv4 主网，不参与 IPv6 DHT 与 bootstrap 应答校验；
- 查询有总预算（BT_DHT_TIMEOUT），超时即返回已知 peer，宁可少不可卡。
"""

from __future__ import annotations

import os
import random
import socket
import time
from typing import Dict, List, Optional, Tuple

from . import config
from .bencode import decode, encode

K = 8                      # 单轮保留的最优节点数（BEP 5 建议值）
ALPHA = 3                  # 一轮并发查询数


class DhtError(RuntimeError):
    """DHT 查询失败。"""


def node_id(seed: Optional[bytes] = None) -> bytes:
    return seed or os.urandom(20)


def _xor_distance(a: bytes, b: bytes) -> int:
    return int.from_bytes(bytes(x ^ y for x, y in zip(a, b)), "big")


def _parse_compact_nodes(raw: bytes) -> List[Tuple[bytes, Tuple[str, int]]]:
    """解析 26 字节一组的 compact node 信息：20 字节 id + 4 字节 IP + 2 字节端口。"""
    out: List[Tuple[bytes, Tuple[str, int]]] = []
    if not isinstance(raw, (bytes, bytearray)):
        return out
    for off in range(0, len(raw) - 26 + 1, 26):
        chunk = raw[off:off + 26]
        try:
            ip = socket.inet_ntop(socket.AF_INET, chunk[20:24])
        except (OSError, ValueError):
            continue
        port = int.from_bytes(chunk[24:26], "big")
        if 0 < port <= 65535:
            out.append((bytes(chunk[:20]), (ip, port)))
    return out


def _parse_compact_peers(raw: bytes) -> List[Tuple[str, int]]:
    """解析 6 字节一组的 compact peer：4 字节 IP + 2 字节端口。"""
    out: List[Tuple[str, int]] = []
    if not isinstance(raw, (bytes, bytearray)):
        return out
    for off in range(0, len(raw) - 6 + 1, 6):
        chunk = raw[off:off + 6]
        try:
            ip = socket.inet_ntop(socket.AF_INET, chunk[:4])
        except (OSError, ValueError):
            continue
        port = int.from_bytes(chunk[4:6], "big")
        if 0 < port <= 65535:
            out.append((ip, port))
    return out


class DhtClient:
    """极简 KRPC 客户端：只覆盖找到 peer 所需的最小消息集。"""

    def __init__(self, bootstrap: Optional[List[str]] = None,
                 query_timeout: float = config.BT_DHT_QUERY_TIMEOUT,
                 total_timeout: float = config.BT_DHT_TIMEOUT,
                 node: Optional[bytes] = None):
        self.bootstrap = list(bootstrap or config.BT_DHT_BOOTSTRAP)
        self.query_timeout = query_timeout
        self.total_timeout = total_timeout
        self.self_id = node or node_id()
        self._tid = 0
        self.sock: Optional[socket.socket] = None

    # -------- 基础 IO --------
    def _open(self) -> None:
        if self.sock is None:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(self.query_timeout)
            self.sock = s

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            finally:
                self.sock = None

    def _next_tid(self) -> bytes:
        self._tid = (self._tid + 1) & 0xFFFF
        return self._tid.to_bytes(2, "big")

    def _query(self, addr: Tuple[str, int], method: str,
               args: Dict[str, object]) -> Optional[dict]:
        """发送一次 KRPC query 并等待应答；超时或异常返回 None。"""
        self._open()
        assert self.sock is not None
        tid = self._next_tid()
        msg = encode({
            b"t": tid,
            b"y": b"q",
            b"q": method.encode(),
            b"a": {k.encode(): v for k, v in args.items()},
        })
        try:
            self.sock.sendto(msg, addr)
        except OSError:
            return None
        deadline = time.time() + self.query_timeout
        while True:
            remain = deadline - time.time()
            if remain <= 0:
                return None
            self.sock.settimeout(remain)
            try:
                data, _src = self.sock.recvfrom(4096)
            except (socket.timeout, OSError):
                return None
            try:
                root, _end = decode(data, 0)
            except Exception:  # noqa: BLE001 非 bencode 报文直接丢弃
                continue
            if not isinstance(root, dict):
                continue
            if root.get(b"t") != tid:
                continue          # 迟到的其他事务应答
            if root.get(b"y") == b"r":
                r = root.get(b"r") or {}
                return r if isinstance(r, dict) else None
            return None           # error 应答视为该节点不可用

    # -------- 引导与迭代 --------
    def bootstrap_nodes(self) -> List[Tuple[bytes, Tuple[str, int]]]:
        nodes: List[Tuple[bytes, Tuple[str, int]]] = []
        for entry in self.bootstrap:
            host, _, port_s = entry.partition(":")
            try:
                port = int(port_s or 6881)
                infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_DGRAM)
            except (OSError, ValueError):
                continue
            if not infos:
                continue
            addr = infos[0][4]
            r = self._query(addr, "find_node",
                            {"id": self.self_id, "target": self.self_id})
            if r:
                nodes.extend(_parse_compact_nodes(r.get(b"nodes")))
                nodes.append((b"\x00" * 20, addr))
            else:
                nodes.append((b"\x00" * 20, addr))   # 应答失败也留着，后续 get_peers 可能成功
        return nodes

    def find_peers(self, info_hash: str, budget: Optional[float] = None) -> List[Tuple[str, int]]:
        """通过 DHT 找到给定 info_hash 的 peer 列表（去重）。"""
        target = bytes.fromhex(info_hash)
        start = time.time()
        budget = budget or self.total_timeout
        candidates = self.bootstrap_nodes()
        if not candidates:
            return []
        known: Dict[Tuple[str, int], bytes] = {}
        for nid, addr in candidates:
            known[addr] = nid
        seen_nodes = set()
        peers: List[Tuple[str, int]] = []
        seen_peers = set()

        for _round in range(4):
            if time.time() - start > budget:
                break
            frontier = [a for a in known if a not in seen_nodes]
            if not frontier:
                break
            frontier.sort(key=lambda a: _xor_distance(known.get(a, b"\x00" * 20), target))
            batch = frontier[:ALPHA]
            progressed = False
            for addr in batch:
                seen_nodes.add(addr)
                r = self._query(addr, "get_peers", {"id": self.self_id, "info_hash": target})
                if not r:
                    continue
                progressed = True
                for peer in _parse_compact_peers(r.get(b"values") or b""):
                    if peer not in seen_peers:
                        seen_peers.add(peer)
                        peers.append(peer)
                if r.get(b"id") and addr in known:
                    known[addr] = bytes(r[b"id"])
                for nid, naddr in _parse_compact_nodes(r.get(b"nodes") or b""):
                    if naddr not in known and len(known) < K * 4:
                        known[naddr] = nid
                if peers:
                    return peers
                if time.time() - start > budget:
                    break
            if not progressed:
                break
        return peers

    def announce(self, info_hash: str, port: int,
                 token_nodes: Optional[Dict[Tuple[str, int], bytes]] = None) -> int:
        """向已获得的节点 announce 本端端口；返回成功次数（无 token 时自动 get_peers 取 token）。"""
        target = bytes.fromhex(info_hash)
        ok = 0
        candidates = list((token_nodes or {}).items())
        if not candidates:
            for nid, addr in self.bootstrap_nodes()[:ALPHA]:
                r = self._query(addr, "get_peers", {"id": self.self_id, "info_hash": target})
                if r and isinstance(r.get(b"token"), (bytes, bytearray)):
                    candidates.append((addr, bytes(r[b"token"])))
        for addr, token in candidates:
            r = self._query(addr, "announce_peer", {
                "id": self.self_id,
                "info_hash": target,
                "port": int(port),
                "token": token,
                "implied_port": 0,
            })
            if r is not None:
                ok += 1
        return ok


def find_peers_via_dht(info_hash: str, budget: Optional[float] = None) -> List[Tuple[str, int]]:
    """便捷入口：一次 DHT 查询，异常一律降级为空列表。"""
    if not config.BT_DHT_ENABLED:
        return []
    client = DhtClient()
    try:
        return client.find_peers(info_hash, budget=budget)
    except Exception:  # noqa: BLE001 DHT 只是加速手段，失败不影响主流程
        return []
    finally:
        client.close()


__all__ = ["DhtClient", "DhtError", "find_peers_via_dht", "node_id"]
