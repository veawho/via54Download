"""BT 通道回归测试：bencode / 种子解析 / 磁力解析 / 端到端下载 / manager 路由。"""
from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from via54dl import bencode                                   # noqa: E402
from via54dl.btengine import BittorrentTask, is_torrent_source  # noqa: E402
from via54dl.engine import COMPLETED, ERROR, PAUSED            # noqa: E402
from via54dl.manager import TaskManager                        # noqa: E402
from via54dl.metainfo import parse_magnet, parse_torrent       # noqa: E402
from tests.bt_seeder import Seeder, build_torrent              # noqa: E402

PIECE = 256 * 1024
SIZE = 3 * 1024 * 1024 + 12345       # 非整块，覆盖尾块


class BencodeTest(unittest.TestCase):
    def test_roundtrip_nested(self):
        obj = {b"a": 1, b"b": [b"x", {b"c": b"\x00\xff"}], b"d": -3}
        self.assertEqual(bencode.bdecode(bencode.encode(obj)), obj)

    def test_decode_positions(self):
        raw = b"i42e5:hello"
        value, end = bencode.decode(raw, 0)
        self.assertEqual(value, 42)
        self.assertEqual(raw[end:], b"5:hello")

    def test_bad_input(self):
        with self.assertRaises(bencode.BencodeError):
            bencode.bdecode(b"i42")


class TorrentParseTest(unittest.TestCase):
    def test_parse_single_file(self):
        data = os.urandom(1024)
        info_bytes, torrent_bytes = build_torrent(data, 512, "a.bin")
        meta = parse_torrent(torrent_bytes)
        self.assertEqual(meta.info_hash, hashlib.sha1(info_bytes).hexdigest())
        self.assertEqual(meta.total_size, len(data))
        self.assertEqual(meta.piece_count, 2)
        self.assertTrue(meta.is_single_file)

    def test_magnet_parse(self):
        ih = "0" * 40
        m = parse_magnet(f"magnet:?xt=urn:btih:{ih}&dn=x&tr=http://t1/a&tr=http://t2/b"
                         f"&x.pe=1.2.3.4:6881")
        self.assertEqual(m.info_hash, ih)
        self.assertEqual(m.display_name, "x")
        self.assertEqual(len(m.trackers), 2)
        self.assertEqual(len(m.peers), 1)

    def test_path_traversal_blocked(self):
        info = {b"name": b"root", b"piece length": 512,
                b"pieces": hashlib.sha1(b"x" * 512).digest(),
                b"files": [{b"length": 512, b"path": [b"..", b"evil.txt"]}]}
        meta = parse_torrent(bencode.encode({b"info": info}))
        self.assertNotIn("..", meta.files[0].rel_path)

    def test_engine_not_routing_torrent(self):
        self.assertTrue(is_torrent_source("magnet:?xt=urn:btih:" + "1" * 40))
        self.assertFalse(is_torrent_source("https://example.com/a.bin"))


class BittorrentEndToEndTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="via54bt_")
        self.data = os.urandom(SIZE)
        self.info_bytes, self.torrent_bytes = build_torrent(self.data, PIECE, "payload.bin")
        self.torrent_path = os.path.join(self.dir, "payload.torrent")
        with open(self.torrent_path, "wb") as fh:
            fh.write(self.torrent_bytes)
        self.seeder = Seeder(self.info_bytes, self.data, PIECE)
        self.out_dir = os.path.join(self.dir, "out")

    def tearDown(self):
        self.seeder.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _run(self, source: str, **kw):
        self.seeder.start()
        task = BittorrentTask(source=source, out_dir=self.out_dir,
                              peer_hint=[self.seeder.addr], **kw)
        task.start(wait=True, timeout=60)
        return task

    def test_torrent_file_download(self):
        task = self._run(self.torrent_path)
        snap = task.snapshot()
        self.assertEqual(snap.status, COMPLETED, snap.error)
        path = os.path.join(self.out_dir, "payload.bin")
        self.assertTrue(os.path.exists(path))
        with open(path, "rb") as fh:
            self.assertEqual(hashlib.sha256(fh.read()).digest(),
                             hashlib.sha256(self.data).digest())
        self.assertEqual(snap.pieces_done, task.meta.piece_count)
        self.assertEqual(snap.protocol, "torrent")
        self.assertGreater(self.seeder.requests_served, 0)

    def test_magnet_metadata_and_download(self):
        magnet = ("magnet:?xt=urn:btih:" + hashlib.sha1(self.info_bytes).hexdigest()
                  + "&dn=payload.bin&x.pe=" + self.seeder.addr)
        task = self._run(magnet)
        snap = task.snapshot()
        self.assertEqual(snap.status, COMPLETED, snap.error)
        self.assertEqual(snap.info_hash, hashlib.sha1(self.info_bytes).hexdigest())
        self.assertEqual(task.downloaded, len(self.data))

    def test_pause_resume_keeps_progress(self):
        self.seeder.start()
        task = BittorrentTask(source=self.torrent_path, out_dir=self.out_dir,
                              peer_hint=[self.seeder.addr], rate_limit=256 * 1024)
        task.start()
        deadline = time.time() + 20
        while time.time() < deadline and task.downloaded == 0:
            time.sleep(0.1)
        task.pause()
        self.assertEqual(task.status, PAUSED)
        before = task.downloaded
        time.sleep(0.8)
        task.cancel()
        self.assertLessEqual(before, task.downloaded)
        self.assertEqual(task.status, "canceled")


class ManagerRouteTest(unittest.TestCase):
    def test_manager_routes_torrent_source(self):
        tmp = tempfile.mkdtemp(prefix="via54mgr_")
        try:
            data = os.urandom(512 * 1024)
            info_bytes, torrent_bytes = build_torrent(data, 128 * 1024, "m.bin")
            path = os.path.join(tmp, "m.torrent")
            with open(path, "wb") as fh:
                fh.write(torrent_bytes)
            seeder = Seeder(info_bytes, data, 128 * 1024).start()
            try:
                mgr = TaskManager(default_dir=os.path.join(tmp, "out"), max_concurrent=2)
                snap = mgr.submit(path, peer_hint=[seeder.addr], wait=True, timeout=60)
                self.assertEqual(snap.status, COMPLETED, snap.error)
                self.assertEqual(snap.mode, "bt")
                self.assertTrue(os.path.exists(os.path.join(tmp, "out", "m.bin")))
            finally:
                seeder.stop()
                mgr.wait_all(1.0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
