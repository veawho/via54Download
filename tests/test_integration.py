"""v2.2 全链路集成回归（零第三方依赖）。

覆盖：
- HTTP 引擎与 BT 引擎同进程混跑，事件总线同时推送两类任务；
- REST 全接口：health / openapi / 列表 / 单查 / 暂停 / 续传 / 删除 / stats / 鉴权；
- MCP 真实调用：initialize 版本、tools/list、tools/call download 落盘；
- 打包一致性：零依赖声明、console_scripts、扩展清单版本。
"""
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

from tests import range_server
from tests.bt_seeder import Seeder, build_torrent

from via54dl import __version__, config
from via54dl.api_server import (DownloadHTTPServer,
                                _QuietThreadingHTTPServer as ThreadingHTTPServer)
from via54dl.engine import COMPLETED
from via54dl.manager import TaskManager
from via54dl.mcp_server import TOOLS, McpServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

HTTP_SIZE = 3 * 1024 * 1024
BT_SIZE = 256 * 1024
BT_PIECE = 32 * 1024


class LocalFixtures(unittest.TestCase):
    """自带 Range 镜像与 BT seeder 的基类。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="via54int_")
        self.out = os.path.join(self.tmp, "out")
        os.makedirs(self.out, exist_ok=True)
        self._http_srv = None
        self._seeder = None
        self.manager = None
        self.api = None

    def tearDown(self) -> None:
        if self.api is not None:
            self.api.stop()
        if self._seeder is not None:
            self._seeder.stop()
        if self._http_srv is not None:
            self._http_srv.shutdown()
            self._http_srv.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def start_http(self, limit: int = 0) -> str:
        range_server.build_data(HTTP_SIZE, seed=20261205)
        range_server.STATE["limit"] = limit
        srv = ThreadingHTTPServer(("127.0.0.1", 0), range_server.Handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self._http_srv = srv
        return "http://127.0.0.1:%d/payload.bin" % srv.server_address[1]

    def start_seeder(self) -> str:
        data = bytes((i * 7 + 3) % 256 for i in range(BT_SIZE))
        info, torrent = build_torrent(data, BT_PIECE, "bt.bin")
        path = os.path.join(self.tmp, "bt.torrent")
        with open(path, "wb") as fh:
            fh.write(torrent)
        self._seeder = Seeder(info, data, BT_PIECE).start()
        self.bt_sha = hashlib.sha256(data).hexdigest()
        return path

    def new_manager(self, max_concurrent: int = 4) -> TaskManager:
        self.manager = TaskManager(default_dir=self.out, max_concurrent=max_concurrent)
        return self.manager


class MixedEngineTest(LocalFixtures):
    def test_http_and_bt_run_concurrently(self) -> None:
        """两类引擎同进程混跑：都完成、协议标识正确、事件总线覆盖两者。"""
        mgr = self.new_manager()
        events = []
        stop = threading.Event()
        q = mgr.subscribe()

        def drain() -> None:
            while not stop.is_set():
                try:
                    ev = q.get(timeout=0.2)
                except Exception:
                    continue
                if ev:
                    events.append(ev)

        th = threading.Thread(target=drain, daemon=True)
        th.start()

        http_url = self.start_http(limit=512 * 1024)
        torrent = self.start_seeder()
        a = mgr.submit(http_url, out_path=os.path.join(self.out, "a.bin"),
                       use_system_proxy=False)
        b = mgr.submit(torrent, out_path=os.path.join(self.out, "bt"),
                       peer_hint=[self._seeder.addr], use_dht=False)
        finals = mgr.wait_all(timeout=180)
        stop.set()
        th.join(2)

        status = {s.id: s.status for s in finals}
        self.assertEqual(status.get(a.id), COMPLETED)
        self.assertEqual(status.get(b.id), COMPLETED)
        protocols = {s.protocol for s in finals}
        self.assertEqual(protocols, {"http", "torrent"})
        self.assertEqual(os.path.getsize(os.path.join(self.out, "a.bin")), HTTP_SIZE)
        with open(os.path.join(self.out, "bt", "bt.bin"), "rb") as fh:
            self.assertEqual(hashlib.sha256(fh.read()).hexdigest(), self.bt_sha)
        # 事件总线：两类任务都推送过
        pushed = {ev["task"]["id"] for ev in events if isinstance(ev, dict)}
        self.assertIn(a.id, pushed)
        self.assertIn(b.id, pushed)


class RestFullFlowTest(LocalFixtures):
    def setUp(self) -> None:
        super().setUp()
        self.mgr = self.new_manager()
        self.api = DownloadHTTPServer(self.mgr, "127.0.0.1", 0)
        self.api.start(background=True)
        self.base = "http://127.0.0.1:%d" % self.api.port

    def _get(self, path: str):
        req = urllib.request.Request(self.base + path)
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return resp.status, payload.get("data")

    def _post(self, path: str, body: dict, timeout: float = 30):
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return resp.status, payload.get("data")

    def _delete(self, path: str):
        req = urllib.request.Request(self.base + path, method="DELETE")
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return resp.status, payload.get("data")

    def test_health_and_openapi_complete(self) -> None:
        _, health = self._get("/health")
        expected = {"bittorrent", "magnet", "metalink", "sse-progress",
                    "browser-handoff", "bt-upload", "bt-seeding", "bt-pex",
                    "bt-dht", "bt-sparse-files"}
        self.assertTrue(expected.issubset(set(health["capabilities"])),
                        set(health["capabilities"]) ^ expected)
        self.assertEqual(health["version"], __version__)

        _, spec = self._get("/openapi.json")
        paths = spec["paths"]
        for path in ("/v1/downloads", "/v1/downloads/{id}", "/v1/stats",
                     "/v1/events", "/v1/downloads/{id}/events", "/v1/handoff",
                     "/v1/probe"):
            self.assertIn(path, paths)
        self.assertEqual(spec["info"]["version"], __version__)

    def test_full_task_lifecycle_over_rest(self) -> None:
        url = self.start_http(limit=256 * 1024)
        target = os.path.join(self.out, "rest.bin")
        _, created = self._post("/v1/downloads", {
            "url": url, "out_path": target, "connections": 4,
            "use_system_proxy": False})
        tid = created["id"]
        self.assertTrue(tid)

        # 暂停后再续传，最终完成
        _, paused = self._post("/v1/downloads/%s/pause" % tid, {})
        self.assertIn(paused["status"], ("paused", "completed"))
        resumed = None
        if paused["status"] == "paused":
            _, resumed = self._post("/v1/downloads/%s/resume" % tid, {})
            self.assertIn(resumed["status"], ("downloading", "pending", "completed"))

        deadline = time.time() + 180
        snap = None
        while time.time() < deadline:
            _, snap = self._get("/v1/downloads/%s" % tid)
            if snap["status"] in ("completed", "error"):
                break
            time.sleep(0.3)
        self.assertEqual(
            snap["status"], COMPLETED,
            "status=%r error=%r mode=%r paused=%r resumed=%r size=%r ctl=%r" % (
                snap.get("status"), snap.get("error"), snap.get("mode"),
                paused.get("status"), (resumed or {}).get("status"),
                os.path.getsize(target) if os.path.exists(target) else None,
                os.path.exists(target + ".via54ctl")))
        self.assertEqual(os.path.getsize(target), HTTP_SIZE)

        _, listed = self._get("/v1/downloads")
        self.assertIn(tid, [t["id"] for t in listed])
        _, stats = self._get("/v1/stats")
        self.assertGreaterEqual(stats["tasks"], 1)

        code, _ = self._delete("/v1/downloads/%s" % tid)
        self.assertEqual(code, 200)
        _, after = self._get("/v1/downloads")
        self.assertNotIn(tid, [t["id"] for t in after])

    def test_cancel_with_delete_file_over_rest(self) -> None:
        """REST cancel 传 delete_file 时 HTTP 任务也必须清理产物（曾因签名不匹配 500）。"""
        url = self.start_http(limit=2 * 1024 * 1024)
        target = os.path.join(self.out, "rest_cancel.bin")
        _, created = self._post("/v1/downloads", {
            "url": url, "out_path": target, "connections": 4,
            "use_system_proxy": False})
        tid = created["id"]
        deadline = time.time() + 20
        while time.time() < deadline:
            _, snap = self._get("/v1/downloads/%s" % tid)
            if snap["downloaded"] > 0:
                break
            time.sleep(0.05)
        _, canceled = self._post("/v1/downloads/%s/cancel" % tid, {"delete_file": True})
        self.assertTrue(canceled["canceled"])
        self.assertEqual(self.mgr.get(tid).status, "canceled")
        self.assertFalse(os.path.exists(target))

    def test_unknown_route_and_unauthorized(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/v1/nope")
        self.assertEqual(ctx.exception.code, 404)

        strict = DownloadHTTPServer(self.mgr, "127.0.0.1", 0, token="s3cret")
        strict.start(background=True)
        try:
            req = urllib.request.Request("http://127.0.0.1:%d/v1/stats" % strict.port)
            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                urllib.request.urlopen(req, timeout=10)
            self.assertEqual(ctx2.exception.code, 401)
            # health 与 openapi 免鉴权
            with urllib.request.urlopen(
                    "http://127.0.0.1:%d/health" % strict.port, timeout=10) as resp:
                self.assertEqual(resp.status, 200)
        finally:
            strict.stop()


class McpRealCallTest(LocalFixtures):
    def setUp(self) -> None:
        super().setUp()
        self.mgr = self.new_manager()
        self.server = McpServer(self.mgr)

    def _rpc(self, method: str, params: dict, msg_id: int = 1):
        return self.server.handle({"jsonrpc": "2.0", "id": msg_id,
                                   "method": method, "params": params})

    def test_initialize_reports_package_version(self) -> None:
        res = self._rpc("initialize", {})
        info = res["result"]["serverInfo"]
        self.assertEqual(info["version"], __version__)
        self.assertEqual(info["name"], "via54dl")

    def test_tools_list_covers_all_capabilities(self) -> None:
        res = self._rpc("tools/list", {})
        names = {t["name"] for t in res["result"]["tools"]}
        self.assertEqual(names, {t["name"] for t in TOOLS})
        for name in ("download", "handoff_download", "probe_url",
                     "list_downloads", "get_download", "pause_download"):
            self.assertIn(name, names)

    def test_tools_call_download_writes_file(self) -> None:
        url = self.start_http()
        target = os.path.join(self.out, "mcp.bin")
        res = self._rpc("tools/call", {"name": "download", "arguments": {
            "url": url, "out_path": target, "wait": True, "timeout": 120,
            "use_system_proxy": False}})
        self.assertFalse(res["result"]["isError"], res["result"]["content"])
        text = res["result"]["content"][0]["text"]
        self.assertIn("completed", text)
        self.assertEqual(os.path.getsize(target), HTTP_SIZE)

        listed = self._rpc("tools/call", {"name": "list_downloads", "arguments": {}})
        self.assertFalse(listed["result"]["isError"])
        self.assertIn("completed", listed["result"]["content"][0]["text"])


class HandleReleaseTest(LocalFixtures):
    """取消/删除后必须释放文件句柄，否则 Windows 下删除会失败。"""

    def test_http_cancel_releases_handle(self) -> None:
        url = self.start_http(limit=2 * 1024 * 1024)
        self.manager = TaskManager(default_dir=self.out)
        target = os.path.join(self.out, "h.bin")
        snap = self.manager.submit(url=url, out_path=target, connections=4,
                                   use_system_proxy=False)
        deadline = time.time() + 20
        while time.time() < deadline:
            if self.manager.get(snap.id).downloaded > 0:
                break
            time.sleep(0.05)
        self.assertGreater(self.manager.get(snap.id).downloaded, 0)
        # delete_file=True 与 BT 任务保持同一语义：取消并清理产物
        self.manager.cancel(snap.id, delete_file=True)
        self.assertEqual(self.manager.get(snap.id).status, "canceled")
        self.assertFalse(os.path.exists(target))
        self.assertFalse(os.path.exists(target + ".via54ctl"))

    def test_http_cancel_then_manual_remove(self) -> None:
        """不带 delete_file 的取消只释放句柄，文件仍可被外部删除。"""
        url = self.start_http(limit=2 * 1024 * 1024)
        self.manager = TaskManager(default_dir=self.out)
        target = os.path.join(self.out, "h2.bin")
        snap = self.manager.submit(url=url, out_path=target, connections=4,
                                   use_system_proxy=False)
        deadline = time.time() + 20
        while time.time() < deadline:
            if self.manager.get(snap.id).downloaded > 0:
                break
            time.sleep(0.05)
        self.manager.cancel(snap.id)
        self.assertTrue(os.path.exists(target))
        os.remove(target)   # 句柄未释放时 Windows 抛 PermissionError
        self.assertFalse(os.path.exists(target))

    def test_bt_cancel_delete_file(self) -> None:
        torrent = self.start_seeder()
        self.manager = TaskManager(default_dir=self.out)
        out_dir = os.path.join(self.out, "bt")
        os.makedirs(out_dir, exist_ok=True)
        snap = self.manager.submit(url=torrent, out_path=out_dir,
                                   peer_hint=[self._seeder.addr],
                                   seed_time=0, use_dht=False)
        final = self.manager.wait(snap.id, timeout=90)
        self.assertEqual(final.status, COMPLETED)
        self.assertEqual(final.protocol, "torrent")
        self.manager.cancel(snap.id, delete_file=True)
        self.assertFalse(os.path.exists(os.path.join(out_dir, "bt.bin")))


class PackagingConsistencyTest(unittest.TestCase):
    def _read(self, rel: str) -> str:
        with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
            return fh.read()

    def test_zero_dependency_declaration(self) -> None:
        pyproject = self._read("pyproject.toml")
        self.assertIn("dependencies = []", pyproject)
        self.assertIn("[project.scripts]", pyproject)
        self.assertIn('via54dl = "via54dl.cli:main"', pyproject)
        self.assertIn("version = \"%s\"" % __version__, pyproject)

    def test_browser_extension_manifest_version(self) -> None:
        manifest = json.loads(self._read(os.path.join("browser-extension",
                                                     "manifest.json")))
        self.assertEqual(manifest["manifest_version"], 3)
        self.assertEqual(manifest["version"], __version__)

    def test_config_sane(self) -> None:
        self.assertGreaterEqual(config.MAX_CONNECTIONS, config.DEFAULT_CONNECTIONS)
        self.assertLessEqual(config.DEFAULT_CONNECTIONS, 32)
        self.assertGreater(config.BT_MAX_PEERS, 0)
        self.assertTrue(config.BT_LISTEN_PORT > 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
