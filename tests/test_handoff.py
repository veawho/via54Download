"""浏览器接管（handoff）回归测试：参数校验、去重、带会话头真实下载。"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler
from via54dl.api_server import _QuietThreadingHTTPServer as ThreadingHTTPServer

from via54dl.handoff import (HandoffError, HandoffRegistry, parse_handoff,
                             sanitize_filename)
from via54dl.manager import TaskManager

COMPLETED = "completed"


# ---------------- 需要 Cookie 才能下载的源 ----------------
class _CookieState:
    data = b""
    sha256 = ""
    cookie = "SESSION=via54"
    hits = 0
    hits_plain = 0
    lock = threading.Lock()


class _CookieHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        return

    def do_GET(self):  # noqa: N802
        got = self.headers.get("Cookie") or ""
        if _CookieState.cookie not in got:
            with _CookieState.lock:
                _CookieState.hits_plain += 1
            body = b"forbidden"
            self.send_response(403)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        data = _CookieState.data
        total = len(data)
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            start_s, _, end_s = rng[6:].partition("-")
            start = int(start_s or 0)
            end = int(end_s) if end_s else total - 1
            end = min(end, total - 1)
            chunk = data[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(chunk)))
            self.send_header("Content-Type", "application/octet-stream")
            self.end_headers()
            with _CookieState.lock:
                _CookieState.hits += 1
            self.wfile.write(chunk)
            return
        self.send_response(200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(total))
        self.end_headers()
        self.wfile.write(data)


class HandoffParseTest(unittest.TestCase):
    def test_rejects_bad_scheme(self):
        for bad in ("file:///etc/passwd", "ftp://x/y", "javascript:alert(1)",
                    "data:text/plain,hi", "blob:http://x/y"):
            with self.assertRaises(HandoffError, msg=bad):
                parse_handoff({"url": bad})

    def test_requires_url(self):
        with self.assertRaises(HandoffError):
            parse_handoff({})
        with self.assertRaises(HandoffError):
            parse_handoff({"url": "   "})

    def test_filename_sanitized(self):
        self.assertEqual(sanitize_filename("../../etc/passwd"), "passwd")
        self.assertEqual(sanitize_filename("a/b\\c.mp4"), "c.mp4")
        self.assertEqual(sanitize_filename("..."), "download.bin")

    def test_headers_assembled_and_filtered(self):
        req = parse_handoff({
            "url": "https://example.com/f.zip",
            "filename": "f.zip",
            "referer": "https://example.com/",
            "cookie": "a=1; b=2",
            "userAgent": "UA/1.0",
            "headers": {"Range": "bytes=0-1", "Host": "evil", "X-Extra": "v",
                        "Accept-Encoding": "gzip"},
        })
        h = req.headers()
        self.assertEqual(h["Cookie"], "a=1; b=2")
        self.assertEqual(h["Referer"], "https://example.com/")
        self.assertEqual(h["User-Agent"], "UA/1.0")
        self.assertEqual(h["X-Extra"], "v")
        for dropped in ("Range", "Host", "Accept-Encoding"):
            self.assertNotIn(dropped, h)

    def test_size_parsed(self):
        req = parse_handoff({"url": "https://e.com/a", "size": "2048"})
        self.assertEqual(req.size, 2048)
        self.assertEqual(req.filename, "a")


class HandoffRegistryTest(unittest.TestCase):
    def test_dedupe_window(self):
        reg = HandoffRegistry(ttl=0.3)
        key = ("https://e.com/a.zip", "a.zip")
        self.assertIsNone(reg.check(key))
        reg.remember(key, "dl_1")
        self.assertEqual(reg.check(key), "dl_1")
        time.sleep(0.4)
        self.assertIsNone(reg.check(key))

    def test_evicts_when_full(self):
        reg = HandoffRegistry(ttl=10, max_entries=3)
        for i in range(5):
            reg.remember((f"https://e.com/{i}", f"{i}.bin"), f"dl_{i}")
        self.assertLessEqual(reg.size(), 3)


class HandoffEndToEndTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sz = 512 * 1024
        _CookieState.data = bytes((i * 7 + 3) % 256 for i in range(sz))
        _CookieState.sha256 = hashlib.sha256(_CookieState.data).hexdigest()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _CookieHandler)
        cls.httpd.daemon_threads = True
        cls.port = cls.httpd.server_address[1]
        cls.th = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.th.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="via54-ho-")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_plain_download_blocked_without_cookie(self):
        mgr = TaskManager(default_dir=self.dir)
        snap = mgr.submit(f"http://127.0.0.1:{self.port}/secret.bin", timeout=30)
        final = mgr.wait(snap.id, timeout=30)
        self.assertNotEqual(final.status, COMPLETED)

    def test_handoff_carries_session_and_downloads(self):
        mgr = TaskManager(default_dir=self.dir)
        req = parse_handoff({
            "url": f"http://127.0.0.1:{self.port}/secret.bin",
            "filename": "secret.bin",
            "cookie": "SESSION=via54",
            "referer": f"http://127.0.0.1:{self.port}/page",
            "userAgent": "Mozilla/5.0 via54dl-test",
        })
        snap = mgr.submit(req.url, out_path=os.path.join(self.dir, req.filename),
                          headers=req.headers(), timeout=60)
        final = mgr.wait(snap.id, timeout=60)
        self.assertEqual(final.status, COMPLETED, final.error)
        with open(final.out_path, "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), _CookieState.sha256)


class HandoffApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sz = 256 * 1024
        _CookieState.data = bytes((i * 11 + 5) % 256 for i in range(sz))
        _CookieState.sha256 = hashlib.sha256(_CookieState.data).hexdigest()
        cls.src = ThreadingHTTPServer(("127.0.0.1", 0), _CookieHandler)
        cls.src.daemon_threads = True
        cls.src_port = cls.src.server_address[1]
        threading.Thread(target=cls.src.serve_forever, daemon=True).start()

        from via54dl.api_server import DownloadHTTPServer
        cls.dir = tempfile.mkdtemp(prefix="via54-api-ho-")
        cls.mgr = TaskManager(default_dir=cls.dir)
        cls.srv = DownloadHTTPServer(cls.mgr, "127.0.0.1", 0)
        cls.host, cls.port = cls.srv.start(background=True)
        cls.base = f"http://{cls.host}:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()
        cls.src.shutdown()
        cls.src.server_close()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def _post(self, payload):
        req = urllib.request.Request(
            f"{self.base}/v1/handoff",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST")
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())

    def test_get_handoff_info(self):
        with urllib.request.urlopen(f"{self.base}/v1/handoff", timeout=10) as resp:
            data = json.loads(resp.read().decode())
        self.assertTrue(data["ok"])
        self.assertEqual(data["data"]["takeover_protocol"], "browser-handoff/1")
        self.assertTrue(data["data"]["endpoint"].endswith("/v1/handoff"))
        self.assertEqual(data["data"]["token_header"], "X-API-Token")

    def test_post_handoff_creates_task(self):
        body = self._post({
            "url": f"http://127.0.0.1:{self.src_port}/browser.bin",
            "filename": "browser.bin",
            "cookie": "SESSION=via54",
            "referer": f"http://127.0.0.1:{self.src_port}/p",
            "userAgent": "Mozilla/5.0 via54dl-test",
        })
        self.assertTrue(body["ok"], body)
        task = body["data"]
        self.assertIn("id", task)
        self.assertFalse(task["deduped"])
        self.assertEqual(task["handoff"]["filename"], "browser.bin")
        self.assertTrue(task["handoff"]["has_cookie"])
        # 该任务应能访问带 Cookie 的源
        final = self.mgr.wait(task["id"], timeout=60)
        self.assertEqual(final.status, COMPLETED, final.error)

    def test_duplicate_handoff_deduped(self):
        payload = {
            "url": f"http://127.0.0.1:{self.src_port}/dup.bin",
            "filename": "dup.bin",
            "cookie": "SESSION=via54",
        }
        first = self._post(payload)["data"]
        second = self._post(payload)["data"]
        self.assertEqual(first["id"], second["id"])
        self.assertTrue(second["deduped"])
        self.mgr.wait(first["id"], timeout=60)

    def test_bad_request_rejected(self):
        req = urllib.request.Request(
            f"{self.base}/v1/handoff",
            data=json.dumps({"url": "file:///c:/windows/win.ini"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST")
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(ctx.exception.code, 400)

    def test_cors_allows_extension_origin(self):
        req = urllib.request.Request(f"{self.base}/v1/handoff",
                                     headers={"Origin": "chrome-extension://abcdef"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "*")
            self.assertIn("X-API-Token",
                          resp.headers.get("Access-Control-Allow-Headers") or "")

    def test_collision_renames_output_file(self):
        import os
        p1 = os.path.join(self.mgr.default_dir, "collide.bin")
        with open(p1, "wb") as fh:
            fh.write(b"existing")
        res = self._post({
            "url": f"http://127.0.0.1:{self.src_port}/collide.bin",
            "filename": "collide.bin",
            "cookie": "SESSION=via54",
        })
        self.assertTrue(res["ok"], res)
        task = res["data"]
        self.assertTrue(task["out_path"].endswith("collide (1).bin"), task["out_path"])
        final = self.mgr.wait(task["id"], timeout=60)
        self.assertEqual(final.status, COMPLETED, final.error)
        self.assertTrue(os.path.exists(p1))


class ProxyBypassAndUIControlTest(unittest.TestCase):
    def test_loopback_and_lan_bypass_env_proxy(self):
        import os
        from unittest import mock
        from via54dl.netutil import resolve_proxy

        fake_env = {
            "HTTP_PROXY": "http://127.0.0.1:49642",
            "HTTPS_PROXY": "http://127.0.0.1:49642",
        }
        with mock.patch.dict(os.environ, fake_env, clear=False):
            for local_url in (
                "http://127.0.0.1:8770/health",
                "http://localhost:8080/test.zip",
                "http://10.0.0.197:5000/share.iso",
                "http://192.168.1.10/file.bin",
                "http://my-nas.local/data.tar",
            ):
                self.assertIsNone(resolve_proxy(local_url, use_system=False), local_url)
            ext_spec = resolve_proxy("http://example.com/archive.zip", use_system=False)
            self.assertIsNotNone(ext_spec)
            self.assertEqual(ext_spec.port, 49642)
            explicit_spec = resolve_proxy("http://127.0.0.1:9000/x",
                                          explicit="http://127.0.0.1:8888",
                                          use_system=False)
            self.assertIsNotNone(explicit_spec)
            self.assertEqual(explicit_spec.port, 8888)

    def test_ui_show_and_settings_provider(self):
        import tempfile
        from via54dl.api_server import DownloadHTTPServer
        from via54dl.manager import TaskManager

        events = []
        shown = []
        with tempfile.TemporaryDirectory() as tmp:
            mgr = TaskManager(default_dir=tmp)
            srv = DownloadHTTPServer(
                mgr,
                host="127.0.0.1",
                port=0,
                settings_provider=lambda: {"connections": 4, "rate_limit_kb": 128},
                on_handoff=lambda d: events.append(d),
                on_show_ui=lambda act: shown.append(act),
            )
            host, port = srv.start(background=True)
            base = f"http://{host}:{port}"
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(f"{base}/health", timeout=5) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(health["data"]["ui_control"])

                req = urllib.request.Request(
                    f"{base}/v1/ui/show",
                    data=json.dumps({"action": "show"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(req, timeout=5) as resp:
                    ui_res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(ui_res["ok"])
                self.assertTrue(ui_res["data"]["ui_attached"])
                self.assertEqual(shown, ["show"])
            finally:
                srv.stop()
                mgr.cleanup()

    def test_mime_extension_inference_and_unicode_names(self) -> None:
        from via54dl.handoff import parse_handoff

        r_mp3 = parse_handoff({
            "url": "https://music.example/stream?id=99",
            "filename": "周杰伦 - 稻香",
            "mime": "audio/mpeg",
        })
        self.assertEqual(r_mp3.filename, "周杰伦 - 稻香.mp3")

        r_webp = parse_handoff({
            "url": "https://img.example/photo",
            "mime": "image/webp",
        })
        self.assertEqual(r_webp.filename, "photo.webp")

        r_noname_pdf = parse_handoff({
            "url": "https://doc.example/",
            "mime": "application/pdf",
        })
        self.assertEqual(r_noname_pdf.filename, "download.pdf")

        r_explicit = parse_handoff({
            "url": "https://cdn.example/data",
            "filename": "archive.bin",
            "mime": "video/mp4",
        })
        self.assertEqual(r_explicit.filename, "archive.bin")

    def test_extensionless_out_path_not_nested_directory(self) -> None:
        import http.server
        import os
        import tempfile
        import threading
        from via54dl.api_server import DownloadHTTPServer
        from via54dl.engine import COMPLETED
        from via54dl.manager import TaskManager

        png_payload = b"\x89PNG\r\n\x1a\n" + b"\x00" * 512

        class ImgHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass
            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Content-Length", str(len(png_payload)))
                self.end_headers()
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", str(len(png_payload)))
                self.end_headers()
                self.wfile.write(png_payload)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ImgHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                mgr = TaskManager(default_dir=tmp)
                api = DownloadHTTPServer(mgr, host="127.0.0.1", port=0)
                host, port = api.start(background=True)
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                try:
                    req = urllib.request.Request(
                        f"http://{host}:{port}/v1/handoff",
                        data=json.dumps({
                            "url": f"http://127.0.0.1:{srv.server_address[1]}/modules/514499033",
                            "filename": "514499033",
                        }).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with opener.open(req, timeout=10) as resp:
                        res = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(res["ok"], res)
                    expected_path = os.path.join(tmp, "514499033")
                    self.assertEqual(os.path.abspath(res["data"]["out_path"]), os.path.abspath(expected_path))
                    final = mgr.wait(res["data"]["id"], timeout=15)
                    self.assertEqual(final.status, COMPLETED, final.error)
                    self.assertTrue(os.path.isfile(expected_path))
                finally:
                    api.stop()
                    mgr.cleanup()
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
