"""Metalink 多源聚合 + SSE 进度流回归测试（零第三方依赖）。"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
import urllib.request
from via54dl.api_server import _QuietThreadingHTTPServer as ThreadingHTTPServer

from tests import range_server
from via54dl import config
from via54dl.api_server import DownloadHTTPServer
from via54dl.engine import COMPLETED
from via54dl.manager import TaskManager
from via54dl.metalink import (MetalinkError, build_metalink, is_metalink_source,
                              load_metalink, parse_metalink_text)


def _serve(data: bytes, limit: int = 0):
    """启动一个支持 Range 的本地镜像，返回 (server, port)。"""
    range_server.build_data(len(data), seed=20261205)
    range_server.STATE["limit"] = limit
    srv = ThreadingHTTPServer(("127.0.0.1", 0), range_server.Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


class MetalinkParseTest(unittest.TestCase):
    def test_parse_v4(self):
        xml = build_metalink("a.bin", ["https://m2/a.bin", "https://m1/a.bin"],
                             size=1024, sha256="a" * 64)
        info = parse_metalink_text(xml)
        self.assertEqual(info.filename, "a.bin")
        self.assertEqual(info.size, 1024)
        self.assertEqual(info.sha256, "a" * 64)
        self.assertEqual(len(info.urls), 2)
        # priority 小的排前面
        self.assertEqual(info.urls[0], "https://m2/a.bin")

    def test_https_preferred(self):
        xml = build_metalink("b.bin", ["http://plain/b.bin", "https://secure/b.bin"])
        info = parse_metalink_text(xml)
        self.assertTrue(info.urls[0].startswith("https://"))

    def test_source_detection(self):
        self.assertTrue(is_metalink_source("C:/tmp/x.meta4"))
        self.assertTrue(is_metalink_source("https://example.com/a.metalink?x=1"))
        self.assertFalse(is_metalink_source("https://example.com/a.iso"))
        self.assertFalse(is_metalink_source("magnet:?xt=urn:btih:" + "0" * 40))

    def test_bad_input(self):
        with self.assertRaises(MetalinkError):
            parse_metalink_text("<html><body>404</body></html>")
        with self.assertRaises(MetalinkError):
            parse_metalink_text('<?xml version="1.0"?><metalink><nofile/></metalink>')


class MetalinkDownloadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="via54ml_")
        self.size = 256 * 1024
        self.srv1, self.port1 = _serve(bytes(self.size), limit=512 * 1024)
        # 限速源自带确定性数据，以其 sha256 作为校验基准
        self.sha256 = range_server.STATE["sha256"]
        self.data = range_server.STATE["data"]
        self.srv2, self.port2 = _serve(self.data)
        self.meta_path = os.path.join(self.tmp, "file.meta4")
        xml = build_metalink(
            "payload.bin",
            [f"http://127.0.0.1:{self.port1}/payload.bin",
             f"http://127.0.0.1:{self.port2}/payload.bin"],
            size=len(self.data), sha256=self.sha256)
        with open(self.meta_path, "w", encoding="utf-8") as fh:
            fh.write(xml)

    def tearDown(self):
        for srv in (self.srv1, self.srv2):
            srv.shutdown()
            srv.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_local_metalink_roundtrip(self):
        info = load_metalink(self.meta_path)
        self.assertEqual(info.filename, "payload.bin")
        self.assertEqual(info.size, len(self.data))

    def test_manager_downloads_via_metalink(self):
        mgr = TaskManager(default_dir=os.path.join(self.tmp, "out"), max_concurrent=2)
        snap = mgr.submit(self.meta_path, wait=True, timeout=120)
        self.assertEqual(snap.status, COMPLETED, snap.error)
        self.assertEqual(snap.total_size, len(self.data))
        with open(snap.out_path, "rb") as fh:
            got = fh.read()
        self.assertEqual(hashlib.sha256(got).hexdigest(), self.sha256)
        # 两个镜像都被用到（多源聚合）
        used = range_server.STATE["stats"]["requests"]
        self.assertGreaterEqual(used, 2)


class SSEStreamTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="via54sse_")
        self.data = bytes((i * 13 + 7) % 256 for i in range(512 * 1024))
        self.srv, self.port = _serve(self.data, limit=256 * 1024)
        self.manager = TaskManager(default_dir=os.path.join(self.tmp, "out"),
                                   max_concurrent=2)
        self.api = DownloadHTTPServer(self.manager, "127.0.0.1", 0)
        self.api.start(background=True)

    def tearDown(self):
        self.api.stop()
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _read_events(self, path, stop, sink):
        """后台读取 SSE：收集事件名与数据。"""
        url = f"http://127.0.0.1:{self.api.port}{path}"
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=30) as resp:
            self.assertEqual(resp.headers.get("Content-Type", "").split(";")[0],
                             "text/event-stream")
            while not stop.is_set():
                line = resp.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if text.startswith("event:"):
                    sink.append(("event", text[6:].strip()))
                elif text.startswith("data:"):
                    sink.append(("data", text[5:].strip()))

    def test_global_stream_pushes_progress(self):
        events: list = []
        stop = threading.Event()
        th = threading.Thread(target=self._read_events, args=("/v1/events", stop, events),
                              daemon=True)
        th.start()
        time.sleep(0.5)
        snap = self.manager.submit(f"http://127.0.0.1:{self.port}/payload.bin",
                                   timeout=120)
        self.manager.wait(snap.id, timeout=120)
        got = self.manager.get(snap.id)
        final = got.snapshot() if hasattr(got, "snapshot") else got
        self.assertEqual(final.status, COMPLETED, final.error)
        deadline = time.time() + 10
        while time.time() < deadline:
            if any((json.loads(v).get("task") or {}).get("id") == snap.id
                   for k, v in events if k == "data"):
                break
            time.sleep(0.1)
        stop.set()
        th.join(timeout=5)
        names = [v for k, v in events if k == "event"]
        self.assertIn("hello", names)
        self.assertIn("progress", names)
        payloads = [json.loads(v) for k, v in events if k == "data"]
        task_payloads = [p["task"] for p in payloads
                         if (p.get("task") or {}).get("id") == snap.id]
        self.assertTrue(task_payloads, "未收到该任务的进度事件")
        self.assertTrue(any(t["status"] == COMPLETED for t in task_payloads))

    def test_task_stream_filters_other_tasks(self):
        first = self.manager.submit(f"http://127.0.0.1:{self.port}/a.bin", timeout=120)
        events: list = []
        stop = threading.Event()
        th = threading.Thread(
            target=self._read_events,
            args=(f"/v1/downloads/{first.id}/events", stop, events), daemon=True)
        th.start()
        time.sleep(0.3)
        second = self.manager.submit(f"http://127.0.0.1:{self.port}/b.bin", timeout=120)
        self.manager.wait(first.id, timeout=120)
        self.manager.wait(second.id, timeout=120)
        time.sleep(1.0)
        stop.set()
        th.join(timeout=5)
        payloads = [json.loads(v) for k, v in events if k == "data"]
        ids = {(p.get("task") or {}).get("id") for p in payloads if p.get("task")}
        self.assertTrue(ids <= {first.id}, f"漏入其它任务事件：{ids - {first.id}}")
        self.assertIn(first.id, ids)

    def test_cors_headers_present(self):
        req = urllib.request.Request(f"http://127.0.0.1:{self.api.port}/v1/stats")
        with urllib.request.urlopen(req, timeout=10) as resp:
            self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "*")
            body = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(body["ok"])

    def test_health_declares_new_capabilities(self):
        req = urllib.request.Request(f"http://127.0.0.1:{self.api.port}/health")
        with urllib.request.urlopen(req, timeout=10) as resp:
            caps = json.loads(resp.read().decode("utf-8"))["data"]["capabilities"]
        for cap in ("sse-progress", "bittorrent", "magnet", "metalink",
                    "browser-handoff", "bt-upload", "bt-seeding",
                    "bt-pex", "bt-dht", "bt-sparse-files"):
            self.assertIn(cap, caps)


if __name__ == "__main__":
    unittest.main()
