"""v2.2 新增能力回归：上传应答、做种、PEX、DHT 兜底。

覆盖范围：
1. 上传：本端作为 seeder，向已连接对端应答 REQUEST 并回 PIECE（真实 socket 链路）；
2. 上传边界：未持有 / 越界的 piece 请求必须静默忽略，不得返回脏数据；
3. 做种：seed_time > 0 时 completed 后仍维持连接，seed_time == 0 时立即结束；
4. PEX：send_pex / parse_pex 编解码往返，_ingest_pex 去重与上限；
5. DHT：本地假 KRPC 节点，find_peers 能解析 compact peer；关闭开关时不发外网包。
"""
from __future__ import annotations

import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from via54dl import bencode, config                        # noqa: E402
from via54dl.btengine import BittorrentTask               # noqa: E402
from via54dl.btpeer import PeerConnection                 # noqa: E402
from via54dl.dht import (DhtClient, _parse_compact_nodes,  # noqa: E402
                         _parse_compact_peers, find_peers_via_dht)
from via54dl.engine import COMPLETED                      # noqa: E402
from tests.bt_seeder import Seeder, build_torrent         # noqa: E402

PIECE = 256 * 1024
SIZE = 768 * 1024 + 4321


class DhtParseTest(unittest.TestCase):
    def test_compact_peers(self):
        raw = socket.inet_aton("1.2.3.4") + struct.pack("!H", 6881)
        self.assertEqual(_parse_compact_peers(raw), [("1.2.3.4", 6881)])
        self.assertEqual(_parse_compact_peers(b"\x01\x02"), [])
        # 端口为 0 视为无效
        self.assertEqual(_parse_compact_peers(socket.inet_aton("1.2.3.4") + b"\x00\x00"), [])

    def test_compact_nodes(self):
        node = b"n" * 20 + socket.inet_aton("5.6.7.8") + struct.pack("!H", 7012)
        parsed = _parse_compact_nodes(node)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0][1], ("5.6.7.8", 7012))
        self.assertEqual(_parse_compact_nodes(node[:-1]), [])
        self.assertEqual(_parse_compact_nodes(None), [])


class _FakeDhtNode:
    """最小 KRPC 应答节点：find_node 回空 nodes，get_peers 回一个假 peer。"""

    def __init__(self, peer=("93.184.216.34", 6881)):
        self.peer = peer
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.5)
        self.addr = self.sock.getsockname()
        self._stop = threading.Event()
        self.queries = []
        self._th = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self._th.start()
        return self

    def stop(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass

    def _loop(self):
        while not self._stop.is_set():
            try:
                data, src = self.sock.recvfrom(4096)
            except (socket.timeout, OSError):
                continue
            try:
                root, _end = bencode.decode(data, 0)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(root, dict):
                continue
            method = root.get(b"q")
            self.queries.append(method)
            if method == b"find_node":
                payload = {b"id": b"i" * 20, b"nodes": b""}
            elif method == b"get_peers":
                payload = {b"id": b"i" * 20,
                           b"values": socket.inet_aton(self.peer[0])
                           + struct.pack("!H", self.peer[1]),
                           b"token": b"tk"}
            else:
                payload = {b"id": b"i" * 20}
            reply = bencode.encode({b"t": root.get(b"t", b"\x00\x00"),
                                    b"y": b"r", b"r": payload})
            try:
                self.sock.sendto(reply, src)
            except OSError:
                pass


class DhtClientTest(unittest.TestCase):
    def setUp(self):
        self.node = _FakeDhtNode().start()

    def tearDown(self):
        self.node.stop()

    def test_find_peers_from_local_node(self):
        client = DhtClient(bootstrap=[f"{self.node.addr[0]}:{self.node.addr[1]}"],
                           query_timeout=1.0, total_timeout=5.0)
        try:
            peers = client.find_peers("ab" * 20)
        finally:
            client.close()
        self.assertEqual(peers, [("93.184.216.34", 6881)])
        self.assertIn(b"get_peers", self.node.queries)

    def test_disabled_returns_empty(self):
        origin = config.BT_DHT_ENABLED
        config.BT_DHT_ENABLED = False
        try:
            self.assertEqual(find_peers_via_dht("ab" * 20), [])
        finally:
            config.BT_DHT_ENABLED = origin
        self.assertEqual(self.node.queries, [])


def _pair() -> tuple:
    """建立一对已连接 socket，供 PeerConnection 收发测试。"""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    srv.settimeout(5)
    cli = socket.create_connection(srv.getsockname(), timeout=5)
    conn, _ = srv.accept()
    srv.close()
    return cli, conn


def _fake_peer(sock: socket.socket, ut_pex=1) -> PeerConnection:
    peer = PeerConnection("127.0.0.1", 1, b"\x11" * 20, b"-V54001-" + b"t" * 12)
    peer.sock = sock
    peer.supports_extended = True
    peer.remote_ut_pex = ut_pex
    return peer


class PexTest(unittest.TestCase):
    def test_send_then_handle_roundtrip(self):
        a, b = _pair()
        sender = _fake_peer(a)
        receiver = _fake_peer(b)
        try:
            sender.send_pex([("93.184.216.34", 6881), ("1.1.1.1", 51413)])
            head = receiver._recv_exact(4)
            length = struct.unpack("!I", head)[0]
            body = receiver._recv_exact(length)
            self.assertEqual(body[0], 20)          # EXTENDED
            info = receiver.handle_extended(body[1:])
        finally:
            a.close()
            b.close()
        self.assertIsInstance(info, dict)
        self.assertEqual(info["pex"], [("93.184.216.34", 6881), ("1.1.1.1", 51413)])

    def test_parse_pex_ignores_truncated(self):
        # 不足 6 字节无法组成一个 compact peer，必须丢弃而非硬解析
        self.assertEqual(PeerConnection.parse_pex(bencode.encode({b"added": b"\x09\x09\x09\x09\x09"})), [])
        raw = socket.inet_aton("9.9.9.9") + struct.pack("!H", 6881)
        self.assertEqual(PeerConnection.parse_pex(bencode.encode({b"added": raw})),
                         [("9.9.9.9", 6881)])

    def test_send_pex_noop_without_support(self):
        a, b = _pair()
        sender = _fake_peer(a, ut_pex=None)
        try:
            self.assertIsNone(sender.send_pex([("1.2.3.4", 6881)]))
            b.settimeout(0.3)
            with self.assertRaises(socket.timeout):
                b.recv(4)
        finally:
            a.close()
            b.close()


class IngestPexTest(unittest.TestCase):
    def test_dedup_and_cap(self):
        task = BittorrentTask(source="magnet:?xt=urn:btih:" + "cd" * 20,
                              out_dir=tempfile.gettempdir())
        added = []
        task._add_workers = lambda peers, limit=None: added.extend(peers)  # type: ignore
        cap = config.BT_MAX_PEX_PEERS
        try:
            config.BT_MAX_PEX_PEERS = 4
            task._ingest_pex([("1.1.1.1", 1), ("1.1.1.1", 1), ("0.0.0.0", 0),
                              ("2.2.2.2", 2), ("3.3.3.3", 3), ("4.4.4.4", 4)])
            self.assertEqual(sorted(task._pex_peers), [("1.1.1.1", 1), ("2.2.2.2", 2),
                                                      ("3.3.3.3", 3), ("4.4.4.4", 4)])
            self.assertNotIn(("0.0.0.0", 0), task._pex_peers)
            self.assertEqual(task.peer_count, len(task._pex_peers))
            self.assertTrue(added)
            # 超过上限后只保留最新的一批
            task._ingest_pex([("5.5.5.5", 5), ("6.6.6.6", 6)])
            self.assertEqual(len(task._pex_peers), 4)
            self.assertEqual(task._pex_peers[-1], ("6.6.6.6", 6))
            # 已收录的 peer 不重复入池
            task._ingest_pex([("1.1.1.1", 1)])
            self.assertEqual(len(task._pex_peers), 4)
        finally:
            config.BT_MAX_PEX_PEERS = cap


class SeedAndUploadTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="via54seed_")
        self.data = os.urandom(SIZE)
        self.info_bytes, torrent_bytes = build_torrent(self.data, PIECE, "share.bin")
        self.torrent_path = os.path.join(self.dir, "share.torrent")
        with open(self.torrent_path, "wb") as fh:
            fh.write(torrent_bytes)
        self.out_dir = os.path.join(self.dir, "out")
        self.seeder = Seeder(self.info_bytes, self.data, PIECE)
        self.task = None

    def tearDown(self):
        if self.task is not None:
            self.task.cancel()
        self.seeder.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _download(self, **kw):
        self.seeder.start()
        params = {"seed_time": 30.0, "upload_rate": 0.0}
        params.update(kw)
        task = BittorrentTask(source=self.torrent_path, out_dir=self.out_dir,
                              peer_hint=[self.seeder.addr], **params)
        task.start(wait=True, timeout=90)
        self.task = task
        snap = task.snapshot()
        self.assertEqual(snap.status, COMPLETED, snap.error)
        return task, snap

    def _wait_seeding(self, task, timeout=10.0):
        """做种窗口由下载线程在完成瞬间开启，这里轮询等待，避免抢跑。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            snap = task.snapshot()
            if snap.adaptive["seeding"]:
                return snap
            time.sleep(0.1)
        return task.snapshot()

    def test_serves_requested_piece(self):
        task, _snap = self._download()
        snap = self._wait_seeding(task)
        self.assertEqual(snap.adaptive["seeding"], True)
        self.assertGreater(snap.adaptive["seed_remaining"], 0)
        # 下载完成后由对端反向请求 piece 0，客户端必须回传正确数据
        self.assertGreater(self.seeder.request_from_peers(0, 0, 16 * 1024), 0)
        self.assertTrue(self.seeder.upload_event.wait(15), "对端未收到上传的 PIECE")
        sent = self.seeder.uploaded_pieces[(0, 0)]
        self.assertEqual(sent, self.data[:len(sent)])
        self.assertEqual(len(sent), 16 * 1024)
        after = task.snapshot()
        self.assertEqual(after.adaptive["served_requests"], 1)
        self.assertEqual(after.adaptive["uploaded"], len(sent))

    def test_ignores_unknown_piece(self):
        task, _snap = self._download()
        self.seeder.upload_event.clear()
        self.seeder.request_from_peers(task.meta.piece_count + 5, 0, 16 * 1024)
        self.assertFalse(self.seeder.upload_event.wait(2.0),
                         "越界 piece 不应被上传")
        self.assertEqual(task.snapshot().adaptive["served_requests"], 0)

    def test_no_seeding_when_seed_time_zero(self):
        task, snap = self._download(seed_time=0.0)
        self.assertFalse(snap.adaptive["seeding"])
        self.assertFalse(task._seeding_active())
        time.sleep(0.5)
        self.assertEqual(task.snapshot().adaptive["uploaded"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
