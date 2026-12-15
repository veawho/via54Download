"""HLS (.m3u8) 解析、AES-128-CBC 解密、浏览器 handoff 与取消清理测试。"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from via54dl.api_server import DownloadHTTPServer
from via54dl.engine import CANCELED, COMPLETED, DOWNLOADING, PAUSED
from via54dl.hlsengine import (_aes128_cbc_decrypt, is_hls_source,
                              normalize_hls_filename, parse_m3u8)
from via54dl.manager import TaskManager


def _win_aes128_cbc_encrypt(plaintext: bytes, key: bytes, iv: bytes) -> bytes:
    """使用 Windows CNG bcrypt.dll 加密测试分片（PKCS#7 padding）。"""
    bcrypt = ctypes.windll.bcrypt
    BCRYPT_ALG_HANDLE = ctypes.c_void_p
    BCRYPT_KEY_HANDLE = ctypes.c_void_p
    NTSTATUS = ctypes.c_long
    BCRYPT_BLOCK_PADDING = 0x00000001

    bcrypt.BCryptOpenAlgorithmProvider.argtypes = [
        ctypes.POINTER(BCRYPT_ALG_HANDLE), wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.ULONG
    ]
    bcrypt.BCryptOpenAlgorithmProvider.restype = NTSTATUS
    bcrypt.BCryptCloseAlgorithmProvider.argtypes = [BCRYPT_ALG_HANDLE, wintypes.ULONG]
    bcrypt.BCryptCloseAlgorithmProvider.restype = NTSTATUS
    bcrypt.BCryptSetProperty.argtypes = [
        ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_void_p, wintypes.ULONG, wintypes.ULONG
    ]
    bcrypt.BCryptSetProperty.restype = NTSTATUS
    bcrypt.BCryptGetProperty.argtypes = [
        ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_void_p, wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG), wintypes.ULONG
    ]
    bcrypt.BCryptGetProperty.restype = NTSTATUS
    bcrypt.BCryptGenerateSymmetricKey.argtypes = [
        BCRYPT_ALG_HANDLE, ctypes.POINTER(BCRYPT_KEY_HANDLE),
        ctypes.c_void_p, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG, wintypes.ULONG
    ]
    bcrypt.BCryptGenerateSymmetricKey.restype = NTSTATUS
    bcrypt.BCryptDestroyKey.argtypes = [BCRYPT_KEY_HANDLE]
    bcrypt.BCryptDestroyKey.restype = NTSTATUS
    bcrypt.BCryptEncrypt.argtypes = [
        BCRYPT_KEY_HANDLE, ctypes.c_void_p, wintypes.ULONG, ctypes.c_void_p,
        ctypes.c_void_p, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG), wintypes.ULONG
    ]
    bcrypt.BCryptEncrypt.restype = NTSTATUS

    alg = BCRYPT_ALG_HANDLE()
    hkey = BCRYPT_KEY_HANDLE()
    try:
        assert bcrypt.BCryptOpenAlgorithmProvider(ctypes.byref(alg), "AES", None, 0) >= 0
        mode_buf = ctypes.create_unicode_buffer("ChainingModeCBC")
        assert bcrypt.BCryptSetProperty(alg, "ChainingMode", mode_buf, ctypes.sizeof(mode_buf), 0) >= 0
        obj_len = wintypes.ULONG(0)
        cb_res = wintypes.ULONG(0)
        assert bcrypt.BCryptGetProperty(
            alg, "ObjectLength", ctypes.byref(obj_len), ctypes.sizeof(obj_len), ctypes.byref(cb_res), 0
        ) >= 0
        key_obj = (ctypes.c_ubyte * obj_len.value)()
        key_buf = (ctypes.c_ubyte * len(key)).from_buffer_copy(key)
        assert bcrypt.BCryptGenerateSymmetricKey(
            alg, ctypes.byref(hkey), key_obj, obj_len.value, key_buf, len(key), 0
        ) >= 0
        src = (ctypes.c_ubyte * len(plaintext)).from_buffer_copy(plaintext)
        iv1 = (ctypes.c_ubyte * 16).from_buffer_copy(iv)
        out_len = wintypes.ULONG(0)
        assert bcrypt.BCryptEncrypt(
            hkey, src, len(plaintext), None, iv1, 16, None, 0, ctypes.byref(out_len), BCRYPT_BLOCK_PADDING
        ) >= 0
        dst = (ctypes.c_ubyte * out_len.value)()
        iv2 = (ctypes.c_ubyte * 16).from_buffer_copy(iv)
        written = wintypes.ULONG(0)
        assert bcrypt.BCryptEncrypt(
            hkey, src, len(plaintext), None, iv2, 16, dst, out_len.value, ctypes.byref(written), BCRYPT_BLOCK_PADDING
        ) >= 0
        return bytes(dst[:written.value])
    finally:
        if hkey:
            bcrypt.BCryptDestroyKey(hkey)
        if alg:
            bcrypt.BCryptCloseAlgorithmProvider(alg, 0)


class HlsUnitAndE2ETest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="via54hls_")
        self.mgr = TaskManager(default_dir=self.tmp, max_concurrent=2, default_connections=4)

    def tearDown(self) -> None:
        for t in self.mgr.list_dicts():
            try:
                self.mgr.cancel(t["id"], delete_file=True)
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_parse_master_and_media_relative_urls(self) -> None:
        self.assertTrue(is_hls_source("https://cdn.example/live/index.m3u8?token=abc"))
        self.assertTrue(is_hls_source("https://cdn.example/play", mime="application/vnd.apple.mpegurl"))
        self.assertFalse(is_hls_source("https://cdn.example/video.mp4", mime="video/mp4"))
        self.assertTrue(normalize_hls_filename("clip.m3u8").endswith((".ts", ".mp4")))
        self.assertEqual(normalize_hls_filename("clip.m3u8", has_init_map=True), "clip.mp4")

        master_txt = (
            "#EXTM3U\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=500000,RESOLUTION=640x360\n"
            "low/list.m3u8\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=2400000,RESOLUTION=1920x1080\n"
            "high/list.m3u8\n"
        )
        mpl = parse_m3u8(master_txt, "https://cdn.example/v/master.m3u8?k=1")
        self.assertTrue(mpl.is_master)
        self.assertEqual(mpl.variants[0][1], "https://cdn.example/v/high/list.m3u8")

        media_txt = (
            "#EXTM3U\n"
            "#EXT-X-MEDIA-SEQUENCE:10\n"
            '#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\n'
            "#EXTINF:4.0,\n"
            "seg0.ts\n"
            "#EXT-X-BYTERANGE:100@50\n"
            "bundle.ts\n"
        )
        pl = parse_m3u8(media_txt, "https://cdn.example/v/high/list.m3u8")
        self.assertFalse(pl.is_master)
        self.assertEqual(len(pl.segments), 2)
        self.assertEqual(pl.segments[0].url, "https://cdn.example/v/high/seg0.ts")
        self.assertEqual(pl.segments[0].key_url, "https://cdn.example/v/high/key.bin")
        self.assertEqual(pl.segments[0].key_iv, (10).to_bytes(16, "big"))
        self.assertEqual(pl.segments[1].byterange, (50, 100))

    def test_aes128_roundtrip(self) -> None:
        if os.name != "nt":
            self.skipTest("CNG AES-128 decrypt test runs on Windows")
        key = b"0123456789abcdef"
        iv = b"fedcba9876543210"
        plain = b"via54dl-aes-128-hls-segment-payload-" * 77
        cipher = _win_aes128_cbc_encrypt(plain, key, iv)
        self.assertEqual(_aes128_cbc_decrypt(cipher, key, iv), plain)

    def test_handoff_master_m3u8_and_encrypted_hls(self) -> None:
        key = b"via54hlstestkey!"
        iv_seq = 5
        segs = [b"SEG0-" * 2048, b"SEG1-" * 2048, b"SEG2-" * 2048]
        expected = b"".join(segs)
        expected_sha = hashlib.sha256(expected).hexdigest()
        enc_segs = [
            _win_aes128_cbc_encrypt(s, key, (iv_seq + idx).to_bytes(16, "big"))
            for idx, s in enumerate(segs)
        ]

        routes = {
            "/master.m3u8": (
                "#EXTM3U\n"
                "#EXT-X-STREAM-INF:BANDWIDTH=400000\n/low.m3u8\n"
                "#EXT-X-STREAM-INF:BANDWIDTH=1800000\n/high/playlist.m3u8\n"
            ).encode("utf-8"),
            "/high/playlist.m3u8": (
                f"#EXTM3U\n"
                f"#EXT-X-MEDIA-SEQUENCE:{iv_seq}\n"
                f'#EXT-X-KEY:METHOD=AES-128,URI="enc.key"\n'
                f"#EXTINF:3.0,\nseg0.ts\n"
                f"#EXTINF:3.0,\nseg1.ts\n"
                f"#EXTINF:3.0,\nseg2.ts\n"
            ).encode("utf-8"),
            "/high/enc.key": key,
            "/high/seg0.ts": enc_segs[0],
            "/high/seg1.ts": enc_segs[1],
            "/high/seg2.ts": enc_segs[2],
        }

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.headers.get("Cookie") != "SESS=hls99":
                    self.send_response(403)
                    self.end_headers()
                    return
                if self.headers.get("Referer") != "https://video.example/watch":
                    self.send_response(403)
                    self.end_headers()
                    return
                path = self.path.split("?", 1)[0]
                data = routes.get(path)
                if data is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        src = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=src.serve_forever, daemon=True).start()
        api = DownloadHTTPServer(self.mgr, host="127.0.0.1", port=0)
        host, api_port = api.start(background=True)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            payload = {
                "url": f"http://127.0.0.1:{src.server_address[1]}/master.m3u8",
                "filename": "movie.m3u8",
                "cookie": "SESS=hls99",
                "referer": "https://video.example/watch",
                "mime": "application/vnd.apple.mpegurl",
                "source": "chrome-media-sniff",
            }
            req = urllib.request.Request(
                f"http://{host}:{api_port}/v1/handoff",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req, timeout=10) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(body["ok"], body)
            task = body["data"]
            self.assertEqual(task["protocol"], "hls")
            self.assertFalse(task["out_path"].endswith(".m3u8"), task["out_path"])
            final = self.mgr.wait(task["id"], timeout=30)
            self.assertIsNotNone(final)
            self.assertEqual(final.status, COMPLETED, final.error)
            with open(final.out_path, "rb") as fh:
                actual_sha = hashlib.sha256(fh.read()).hexdigest()
            self.assertEqual(actual_sha, expected_sha)
        finally:
            api.stop()
            src.shutdown()
            src.server_close()

    def test_hls_pause_resume_and_cancel_delete(self) -> None:
        seg_data = b"T" * 4096
        lines = ["#EXTM3U", "#EXT-X-MEDIA-SEQUENCE:0"]
        for i in range(6):
            lines.extend(["#EXTINF:2.0,", f"s{i}.ts"])
        playlist = ("\n".join(lines) + "\n").encode("utf-8")

        class SlowHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                p = self.path.split("?", 1)[0]
                if p == "/slow.m3u8":
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(playlist)))
                    self.end_headers()
                    self.wfile.write(playlist)
                    return
                if p.startswith("/s") and p.endswith(".ts"):
                    time.sleep(0.15)
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(seg_data)))
                    self.end_headers()
                    self.wfile.write(seg_data)
                    return
                self.send_response(404)
                self.end_headers()

        src = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
        threading.Thread(target=src.serve_forever, daemon=True).start()
        out_path = os.path.join(self.tmp, "pause_test.ts")
        try:
            snap = self.mgr.submit(
                f"http://127.0.0.1:{src.server_address[1]}/slow.m3u8",
                out_path=out_path,
                connections=1,
                use_system_proxy=False,
            )
            deadline = time.time() + 10
            while time.time() < deadline:
                cur = self.mgr.get(snap.id)
                if cur and cur.status == DOWNLOADING and cur.pieces_done >= 1:
                    break
                time.sleep(0.05)
            self.assertTrue(self.mgr.pause(snap.id))
            deadline = time.time() + 5
            while time.time() < deadline:
                cur = self.mgr.get(snap.id)
                if cur and cur.status == PAUSED:
                    break
                time.sleep(0.05)
            self.assertEqual(self.mgr.get(snap.id).status, PAUSED)

            self.assertTrue(self.mgr.resume(snap.id))
            final = self.mgr.wait(snap.id, timeout=20)
            self.assertEqual(final.status, COMPLETED, final.error)
            self.assertEqual(os.path.getsize(out_path), len(seg_data) * 6)

            self.assertTrue(self.mgr.cancel(snap.id, delete_file=True))
            self.assertEqual(self.mgr.get(snap.id).status, CANCELED)
            self.assertFalse(os.path.exists(out_path))
            self.assertFalse(os.path.exists(out_path + ".hls_parts"))
        finally:
            src.shutdown()
            src.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
