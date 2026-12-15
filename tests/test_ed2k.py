"""eD2K 协议支持的全链路测试。

覆盖：MD4 向量、ed2k 链接解析/构造、分块几何、eD2K 文件哈希（单块/多块）、
Tag 与帧编解码、假服务器 + 假 peer 的端到端下载、断点续传、哈希校验失败、
暂停/取消、TaskManager 路由以及 API/MCP/CLI 接线。
"""
import json
import os
import shutil
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest import mock

from via54dl import ed2klink
from via54dl.ed2klink import (Ed2kFile, build_ed2k_link, ed2k_hash_bytes,
                              ed2k_hash_file, is_ed2k_server_source, is_ed2k_source,
                              parse_ed2k_link, parse_ed2k_server_link, part_count,
                              part_offset, part_size)
from via54dl.ed2kproto import (CLI_FILE_REQUEST, CLI_FILE_REQUEST_ANSWER, CLI_HELLO,
                               CLI_HELLO_ANSWER, CLI_REQUEST_PARTS, CLI_SENDING_PART,
                               SRV_FOUND_SOURCES, SRV_GET_SERVER_LIST, SRV_GET_SOURCES,
                               SRV_ID_CHANGE, SRV_LOGIN_REQUEST, SRV_SERVER_LIST,
                               ServerClient,
                               decode_tags, encode_source, encode_tags, parse_sources,
                               recv_packet, send_packet)
from via54dl.md4 import md4, md4_hex

BLOCK = ed2klink.BLOCK_SIZE


# ---------------------------------------------------------------- 假服务端
def _payload_sources(items):
    body = struct.pack("<I", len(items))
    for host, port in items:
        body += encode_source(host, port)
    return body


class FakeEd2kServer(threading.Thread):
    """最小 eDonkey 服务器：应答登录与 GetFileSources，并记录被查询次数。"""

    def __init__(self, sources):
        super().__init__(daemon=True)
        self.sources = list(sources)
        self.query_count = 0
        self._stop_evt = threading.Event()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.host, self.port = self.sock.getsockname()

    @property
    def endpoint(self):
        return "%s:%d" % (self.host, self.port)

    def run(self):
        while not self._stop_evt.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve_conn, args=(conn,), daemon=True).start()

    def _serve_conn(self, conn):
        try:
            while True:
                pkt = recv_packet(conn)
                if pkt.opcode == SRV_LOGIN_REQUEST:
                    send_packet(conn, SRV_ID_CHANGE, struct.pack("<I", 0x0A0B0C0D))
                elif pkt.opcode == SRV_GET_SOURCES:
                    self.query_count += 1
                    send_packet(conn, SRV_FOUND_SOURCES, _payload_sources(self.sources))
                elif pkt.opcode == SRV_GET_SERVER_LIST:
                    send_packet(conn, SRV_SERVER_LIST, struct.pack("<I", 0))
        except Exception:  # noqa: BLE001 对端断开
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        self._stop_evt.set()
        try:
            self.sock.close()
        except OSError:
            pass


class FakeEd2kPeer(threading.Thread):
    """最小 eMule 客户端对端：握手 + FILE_REQUEST + REQUEST_PARTS 回数据。"""

    def __init__(self, data, file_hash, corrupt_from=None, corrupt_len=0):
        super().__init__(daemon=True)
        self.data = bytes(data)
        self.file_hash = bytes.fromhex(file_hash) if isinstance(file_hash, str) else bytes(file_hash)
        self.corrupt_from = corrupt_from
        self.corrupt_len = corrupt_len
        self.served = 0
        self._stop_evt = threading.Event()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.host, self.port = self.sock.getsockname()

    @property
    def endpoint(self):
        return "%s:%d" % (self.host, self.port)

    def run(self):
        while not self._stop_evt.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve_conn, args=(conn,), daemon=True).start()

    def _serve_conn(self, conn):
        try:
            while True:
                pkt = recv_packet(conn)
                if pkt.opcode == CLI_HELLO:
                    body = (b"\x11" * 16 + struct.pack("<I", 0x0102)
                            + encode_tags([(0x01, "fake-emule"), (0x11, 0x3C),
                                           (0x0F, self.port)]))
                    send_packet(conn, CLI_HELLO_ANSWER, body)
                elif pkt.opcode == CLI_FILE_REQUEST:
                    send_packet(conn, CLI_FILE_REQUEST_ANSWER, self.file_hash)
                elif pkt.opcode == CLI_REQUEST_PARTS:
                    self._serve_part(conn, pkt.payload)
        except Exception:  # noqa: BLE001 对端断开
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _serve_part(self, conn, payload):
        part_index = struct.unpack_from("<H", payload, 16)[0]
        start = int.from_bytes(payload[18:21], "little")
        psize = part_size(len(self.data), part_index)
        base = part_offset(part_index)
        end = min(psize, start + BLOCK)
        if start >= psize:
            return
        chunk = bytearray(self.data[base + start: base + end])
        if self.corrupt_from is not None:
            lo = self.corrupt_from
            hi = lo + self.corrupt_len
            for i in range(len(chunk)):
                absolute = base + start + i
                if lo <= absolute < hi:
                    chunk[i] ^= 0xFF
        self.served += len(chunk)
        head = (self.file_hash + struct.pack("<H", part_index)
                + start.to_bytes(3, "little") + end.to_bytes(3, "little"))
        send_packet(conn, CLI_SENDING_PART, head + bytes(chunk))

    def close(self):
        self._stop_evt.set()
        try:
            self.sock.close()
        except OSError:
            pass


def _make_link(data, name="sample.bin", sources=(), servers=()):
    ef = Ed2kFile(filename=name, size=len(data), file_hash=ed2k_hash_bytes(data),
                  sources=[tuple(s.split(":")) for s in sources],
                  servers=[(h, int(p)) for h, p in servers])
    return build_ed2k_link(ef)


# ---------------------------------------------------------------- MD4
class Md4Tests(unittest.TestCase):
    def test_rfc1320_vectors(self):
        vectors = {
            b"": "31d6cfe0d16ae931b73c59d7e0c089c0",
            b"abc": "a448017aaf21d8525fc10ae87aa6729d",
            b"message digest": "d9130a8164549fe818874806e1c7014b",
            b"abcdefghijklmnopqrstuvwxyz": "d79e1c308aa5bbcdeea8ed63df412da9",
            b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789":
                "043f8582f241db351ce627e153e7f0e4",
            b"12345678901234567890123456789012345678901234567890123456789012345678901234567890":
                "e33b4ddc9c38f2199c3e7b164fcc0536",
        }
        for data, expect in vectors.items():
            self.assertEqual(md4_hex(data), expect)
            self.assertEqual(md4(data).hexdigest(), expect)

    def test_incremental_matches_oneshot(self):
        data = os.urandom(70000)
        h = md4()
        for i in range(0, len(data), 777):
            h.update(data[i:i + 777])
        self.assertEqual(h.hexdigest(), md4_hex(data))


# ---------------------------------------------------------------- 链接
class Ed2kLinkTests(unittest.TestCase):
    def test_parse_full_link(self):
        link = ("ed2k://|file|Ubuntu%20Linux.iso|1234567|"
                "31D6CFE0D16AE931B73C59D7E0C089C0|"
                "h=ABCDEF0123456789ABCDEF0123456789|"
                "sources,10.0.0.5:4662,10.0.0.6:4663|"
                "sources,192.168.1.9:5000|/")
        ef = parse_ed2k_link(link)
        self.assertEqual(ef.filename, "Ubuntu Linux.iso")
        self.assertEqual(ef.size, 1234567)
        self.assertEqual(ef.file_hash, "31d6cfe0d16ae931b73c59d7e0c089c0")
        self.assertEqual(len(ef.sources), 3)
        self.assertIn(("10.0.0.5", 4662), ef.sources)
        self.assertIn(("192.168.1.9", 5000), ef.sources)

    def test_parse_link_with_server_fields(self):
        link = ("ed2k://|file|a.bin|10|31d6cfe0d16ae931b73c59d7e0c089c0|"
                "sources,10.0.0.2:5000|/|server|10.0.0.1|4661|/|")
        ef = parse_ed2k_link(link)
        self.assertEqual(ef.filename, "a.bin")
        self.assertIn(("10.0.0.1", 4661), ef.servers)

    def test_build_and_roundtrip(self):
        ef = Ed2kFile(filename="名字 带空格.bin", size=42,
                      file_hash="31d6cfe0d16ae931b73c59d7e0c089c0",
                      sources=[("10.0.0.7", 4662)])
        link = build_ed2k_link(ef)
        back = parse_ed2k_link(link)
        self.assertEqual(back.filename, ef.filename)
        self.assertEqual(back.size, 42)
        self.assertEqual(back.file_hash, ef.file_hash)
        self.assertEqual(back.sources, ef.sources)

    def test_source_detection(self):
        self.assertTrue(is_ed2k_source("ed2k://|file|a|1|" + "0" * 32 + "|/"))
        self.assertFalse(is_ed2k_source("http://a/b"))
        self.assertTrue(is_ed2k_server_source("ed2k://|server|10.0.0.1|4661|/"))
        self.assertFalse(is_ed2k_server_source("ed2k://|file|a|1|" + "0" * 32 + "|/"))

    def test_parse_server_link(self):
        self.assertEqual(parse_ed2k_server_link("ed2k://|server|10.0.0.1|4661|/"),
                         ("10.0.0.1", 4661))

    def test_part_geometry(self):
        one = ed2klink.PART_SIZE
        size = one * 2 + 100
        self.assertEqual(part_count(size), 3)
        self.assertEqual(part_size(size, 0), one)
        self.assertEqual(part_size(size, 2), 100)
        self.assertEqual(part_offset(1), one)


# ---------------------------------------------------------------- 哈希
class Ed2kHashTests(unittest.TestCase):
    def test_single_part_equals_md4(self):
        data = os.urandom(50000)
        self.assertEqual(ed2k_hash_bytes(data), md4_hex(data))

    def test_multi_part_hash(self):
        with mock.patch.object(ed2klink, "PART_SIZE", 5000):
            data = os.urandom(12000)
            parts = [data[0:5000], data[5000:10000], data[10000:]]
            expect = md4_hex(b"".join(md4(p).digest() for p in parts))
            self.assertEqual(ed2k_hash_bytes(data), expect)
            tmp = tempfile.mkdtemp()
            try:
                path = os.path.join(tmp, "multi.bin")
                with open(path, "wb") as fh:
                    fh.write(data)
                self.assertEqual(ed2k_hash_file(path), expect)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)

    def test_hasher_incremental(self):
        with mock.patch.object(ed2klink, "PART_SIZE", 3000):
            data = os.urandom(8000)
            hasher = ed2klink.Ed2kHasher()
            for i in range(0, len(data), 91):
                hasher.update(data[i:i + 91])
            self.assertEqual(hasher.hexdigest(), ed2k_hash_bytes(data))


# ---------------------------------------------------------------- 线协议
class Ed2kProtoTests(unittest.TestCase):
    def test_tag_roundtrip(self):
        raw = encode_tags([(0x01, "hello"), (0x0F, 4662), (0x11, 0x3C)])
        count = struct.unpack_from("<I", raw, 0)[0]
        tags = decode_tags(raw[4:], count)
        self.assertEqual(tags[0x01], "hello")
        self.assertEqual(tags[0x0F], 4662)
        self.assertEqual(tags[0x11], 0x3C)

    def test_source_payload_roundtrip(self):
        payload = _payload_sources([("10.0.0.1", 4662), ("10.0.0.2", 5000)])
        self.assertEqual(parse_sources(payload),
                         [("10.0.0.1", 4662), ("10.0.0.2", 5000)])

    def test_packet_framing(self):
        a, b = socket.socketpair()
        try:
            send_packet(a, 0x47, b"payload")
            pkt = recv_packet(b)
            self.assertEqual(pkt.opcode, 0x47)
            self.assertEqual(pkt.payload, b"payload")
        finally:
            a.close()
            b.close()

    def test_get_sources_returns_without_burning_wait(self):
        """取源收到首包后应立即返回，不把 wait 整段耗在等第二个包上。"""
        hash_hex = ed2k_hash_bytes(b"ed2k-latency-probe")
        server = FakeEd2kServer([("127.0.0.1", 4662)])
        server.start()
        self.addCleanup(server.close)
        client = ServerClient(server.host, server.port, timeout=5.0)
        started = time.time()
        try:
            client.connect()
            found = client.get_sources(bytes.fromhex(hash_hex), 4096, wait=5.0)
        finally:
            client.close()
        elapsed = time.time() - started
        self.assertEqual(found, [("127.0.0.1", 4662)])
        self.assertLess(elapsed, 2.0, "取源耗时 %.2fs，接近 wait 上限说明未提前返回" % elapsed)


# ---------------------------------------------------------------- 引擎端到端
class Ed2kEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="via54dl-ed2k-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _task(self, link, **kwargs):
        from via54dl.ed2kengine import Ed2kTask
        opts = dict(out_dir=os.path.join(self.tmp, kwargs.pop("sub", "out")),
                    connect_timeout=5.0, sys_timeout=2.0)
        opts.update(kwargs)
        return Ed2kTask(source=link, **opts)

    def test_download_via_server_and_peer(self):
        data = os.urandom(300000)
        peer = FakeEd2kPeer(data, ed2k_hash_bytes(data))
        peer.start()
        self.addCleanup(peer.close)
        server = FakeEd2kServer([("127.0.0.1", peer.port)])
        server.start()
        self.addCleanup(server.close)
        link = _make_link(data, servers=())
        task = self._task(link, servers=[server.endpoint], max_peers=4)
        task.start(wait=True, timeout=60)
        snap = task.snapshot()
        self.assertEqual(snap.status, "completed", snap.error)
        self.assertEqual(snap.protocol, "ed2k")
        self.assertEqual(snap.total_size, len(data))
        self.assertEqual(snap.downloaded, len(data))
        self.assertGreaterEqual(server.query_count, 1)
        with open(snap.out_path, "rb") as fh:
            self.assertEqual(fh.read(), data)
        self.assertEqual(snap.adaptive.get("file_hash"), ed2k_hash_bytes(data))
        task.close()

    def test_download_with_link_embedded_sources(self):
        data = os.urandom(120000)
        peer = FakeEd2kPeer(data, ed2k_hash_bytes(data))
        peer.start()
        self.addCleanup(peer.close)
        link = _make_link(data, sources=[peer.endpoint])
        task = self._task(link)
        task.start(wait=True, timeout=60)
        snap = task.snapshot()
        self.assertEqual(snap.status, "completed", snap.error)
        with open(snap.out_path, "rb") as fh:
            self.assertEqual(fh.read(), data)
        task.close()

    def test_multi_part_download(self):
        with mock.patch.object(ed2klink, "PART_SIZE", 70000):
            data = os.urandom(160000)
            digest = ed2k_hash_bytes(data)
            self.assertEqual(part_count(len(data)), 3)
            peer = FakeEd2kPeer(data, digest)
            peer.start()
            self.addCleanup(peer.close)
            link = _make_link(data, sources=[peer.endpoint])
            task = self._task(link)
            task.start(wait=True, timeout=60)
            snap = task.snapshot()
            self.assertEqual(snap.status, "completed", snap.error)
            with open(snap.out_path, "rb") as fh:
                self.assertEqual(fh.read(), data)
            task.close()

    def test_resume_skips_completed_blocks(self):
        data = os.urandom(400000)
        digest = ed2k_hash_bytes(data)
        peer = FakeEd2kPeer(data, digest)
        peer.start()
        self.addCleanup(peer.close)
        link = _make_link(data, sources=[peer.endpoint])
        task = self._task(link, sub="resume")
        out_dir = task.out_dir
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, "sample.bin")
        # 预置：首块数据已下完，其余为零
        with open(out_path, "wb") as fh:
            fh.write(data[:BLOCK] + b"\x00" * (len(data) - BLOCK))
        with open(out_path + ".ed2k.state", "w", encoding="utf-8") as fh:
            json.dump({"hash": digest, "size": len(data), "blocks": 3,
                       "done": [0], "updated_at": time.time()}, fh)
        task.start(wait=True, timeout=60)
        snap = task.snapshot()
        self.assertEqual(snap.status, "completed", snap.error)
        self.assertLess(peer.served, len(data))
        with open(snap.out_path, "rb") as fh:
            self.assertEqual(fh.read(), data)
        task.close()

    def test_hash_mismatch_marks_error(self):
        data = os.urandom(200000)
        digest = ed2k_hash_bytes(data)
        peer = FakeEd2kPeer(data, digest, corrupt_from=1000, corrupt_len=64)
        peer.start()
        self.addCleanup(peer.close)
        link = _make_link(data, sources=[peer.endpoint])
        task = self._task(link)
        task.start(wait=True, timeout=60)
        snap = task.snapshot()
        self.assertEqual(snap.status, "error")
        self.assertIn("哈希校验失败", snap.error or "")
        with open(snap.out_path + ".ed2k.state", encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["done"], [])
        task.close()

    def test_pause_and_cancel(self):
        data = os.urandom(200000)
        peer = FakeEd2kPeer(data, ed2k_hash_bytes(data))
        peer.start()
        self.addCleanup(peer.close)
        link = _make_link(data, sources=[peer.endpoint])
        task = self._task(link)
        task.start(wait=False)
        task.pause()
        time.sleep(0.4)
        self.assertIn(task.snapshot().status, ("paused", "downloading", "completed"))
        task.cancel()
        snap = task.snapshot()
        self.assertEqual(snap.status, "canceled")
        task.close()

    def test_manager_routes_ed2k(self):
        from via54dl.manager import TaskManager
        data = os.urandom(150000)
        peer = FakeEd2kPeer(data, ed2k_hash_bytes(data))
        peer.start()
        self.addCleanup(peer.close)
        server = FakeEd2kServer([("127.0.0.1", peer.port)])
        server.start()
        self.addCleanup(server.close)
        link = _make_link(data)
        mgr = TaskManager(default_dir=self.tmp)
        try:
            snap = mgr.submit(link, out_path=os.path.join(self.tmp, "dl"),
                              ed2k_servers=[server.endpoint], wait=True, timeout=60)
            self.assertEqual(snap.status, "completed", snap.error)
            self.assertEqual(snap.protocol, "ed2k")
            self.assertEqual(snap.mode, "ed2k")
            self.assertTrue(os.path.isfile(snap.out_path))
        finally:
            mgr.cleanup()


# ---------------------------------------------------------------- 接线
class Ed2kWiringTests(unittest.TestCase):
    def test_api_capabilities_declare_ed2k(self):
        from via54dl import api_server
        caps = api_server.CAPABILITIES
        for name in ("ed2k", "edonkey2000", "ed2k-resume", "ed2k-multi-source"):
            self.assertIn(name, caps)

    def test_mcp_schema_has_servers(self):
        from via54dl import mcp_server
        tool = next(t for t in mcp_server.TOOLS if t["name"] == "download")
        self.assertIn("servers", tool["inputSchema"]["properties"])

    def test_cli_accepts_ed2k_server(self):
        from via54dl import cli
        parser = cli.build_parser()
        args = parser.parse_args(["download", "ed2k://|file|a|1|" + "0" * 32 + "|/",
                                  "--ed2k-server", "10.0.0.1:4661"])
        self.assertEqual(args.ed2k_server, ["10.0.0.1:4661"])


if __name__ == "__main__":
    unittest.main()
