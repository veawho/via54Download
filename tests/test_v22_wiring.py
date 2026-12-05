"""v2.2 接线回归：配置透传（manager / API / CLI / MCP）与版本一致性。"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.request

from via54dl import __version__ as pkg_version
from via54dl import config
from via54dl.api_server import DownloadHTTPServer
from via54dl.cli import build_parser
from via54dl.manager import TaskManager
from via54dl.mcp_server import TOOLS

from tests.bt_seeder import Seeder, build_torrent

PIECE = 256 * 1024
SIZE = 700 * 1024 + 321


class WiringBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp(prefix="via54_wire_")
        cls.data = bytes((i * 7 + 11) % 251 for i in range(SIZE))
        cls.info_bytes, cls.torrent = build_torrent(cls.data, PIECE, "wire.bin")
        cls.torrent_path = os.path.join(cls.dir, "wire.torrent")
        with open(cls.torrent_path, "wb") as fh:
            fh.write(cls.torrent)
        cls.seeder = Seeder(cls.info_bytes, cls.data, PIECE)
        cls.seeder.start()

    @classmethod
    def tearDownClass(cls):
        cls.seeder.stop()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def _out_dir(self, name):
        path = os.path.join(self.dir, name)
        os.makedirs(path, exist_ok=True)
        return path


class ManagerWiringTest(WiringBase):
    def test_seed_and_dht_params_reach_task(self):
        mgr = TaskManager(default_dir=self._out_dir("m1"))
        snap = mgr.submit(self.torrent_path, out_path=os.path.join(self.dir, "m1"),
                          connections=2, peer_hint=[self.seeder.addr],
                          seed_time=0.0, use_dht=False, upload_enabled=False,
                          upload_rate=0.0)
        task = mgr._tasks.get(snap.id)  # noqa: SLF001
        self.assertIsNotNone(task)
        self.assertEqual(task.seed_time, 0.0)
        self.assertFalse(task.use_dht)
        self.assertFalse(task._upload_enabled)  # noqa: SLF001
        mgr.wait(snap.id, timeout=120)
        mgr.wait_all(5)

    def test_defaults_follow_config(self):
        mgr = TaskManager(default_dir=self._out_dir("m2"))
        snap = mgr.submit(self.torrent_path, out_path=os.path.join(self.dir, "m2"),
                          connections=2, peer_hint=[self.seeder.addr])
        task = mgr._tasks.get(snap.id)  # noqa: SLF001
        self.assertEqual(task.seed_time, config.BT_SEED_TIME)
        self.assertEqual(task.use_dht, config.BT_DHT_ENABLED)
        self.assertEqual(task._upload_enabled, config.BT_UPLOAD_ENABLED)  # noqa: SLF001
        mgr.wait(snap.id, timeout=120)

    def test_out_path_with_extension_falls_back_to_parent(self):
        mgr = TaskManager(default_dir=self._out_dir("m3"))
        bogus = os.path.join(self.dir, "m3", "should_not_be_dir.torrent")
        snap = mgr.submit(self.torrent_path, out_path=bogus,
                          connections=1, peer_hint=[self.seeder.addr], seed_time=0.0)
        task = mgr._tasks.get(snap.id)  # noqa: SLF001
        self.assertEqual(task.out_dir, os.path.join(self.dir, "m3"))
        self.assertFalse(os.path.isdir(bogus), "误把文件名当成目录创建")
        mgr.wait(snap.id, timeout=120)


class ApiWiringTest(WiringBase):
    def setUp(self):
        self.mgr = TaskManager(default_dir=self._out_dir("api"))
        self.api = DownloadHTTPServer(self.mgr, "127.0.0.1", 0)
        self.api.start(background=True)

    def tearDown(self):
        self.api.stop()
        self.mgr.wait_all(5)

    def _post(self, path, body):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.api.port}{path}",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_health_reports_v22(self):
        req = urllib.request.Request(f"http://127.0.0.1:{self.api.port}/health")
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8"))["data"]
        self.assertEqual(payload["version"], pkg_version)
        self.assertIn("bt-seeding", payload["capabilities"])

    def test_post_accepts_bt_options(self):
        out = self._out_dir("api-out")
        data = self._post("/v1/downloads", {
            "url": self.torrent_path,
            "out_path": out,
            "connections": 2,
            "peers": [self.seeder.addr],
            "seed_time": 0,
            "upload_enabled": False,
            "use_dht": False,
        })
        self.assertTrue(data.get("ok", True) or data.get("data"), data)
        snap = data.get("data") or data
        adaptive = snap.get("adaptive") or {}
        self.assertEqual(adaptive.get("upload_enabled"), False)
        self.assertEqual(adaptive.get("dht_enabled"), False)
        self.mgr.wait(snap["id"], timeout=120)


class CliWiringTest(unittest.TestCase):
    def test_new_flags_parsed(self):
        parser = build_parser()
        args = parser.parse_args([
            "download", "magnet:?xt=urn:btih:" + "a" * 40,
            "--seed-time", "30", "--no-dht", "--no-upload",
            "--upload-rate", "1024", "--peer", "1.2.3.4:6881",
        ])
        self.assertEqual(args.seed_time, 30.0)
        self.assertTrue(args.no_dht)
        self.assertTrue(args.no_upload)
        self.assertEqual(args.upload_rate, 1024.0)
        self.assertEqual(args.peer, ["1.2.3.4:6881"])

    def test_defaults_are_none(self):
        parser = build_parser()
        args = parser.parse_args(["download", "http://127.0.0.1/x.bin"])
        self.assertIsNone(args.seed_time)
        self.assertIsNone(args.upload_rate)
        self.assertFalse(args.no_dht)
        self.assertFalse(args.no_upload)
        self.assertIsNone(args.peer)

    def test_tasks_expose_progress_callback_setter(self):
        """CLI 会调用 task.set_progress_callback，HTTP/BT 两类任务都必须有。"""
        from via54dl.engine import DownloadTask
        from via54dl.btengine import BittorrentTask
        for cls in (DownloadTask, BittorrentTask):
            self.assertTrue(callable(getattr(cls, "set_progress_callback", None)), cls)

    def test_cli_download_hands_callback_to_task(self):
        """cmd_download 对 BT 任务挂回调并做种等待，全部动作被真实调用。"""
        import via54dl.cli as cli

        calls = {"cb": 0, "seed": 0}

        class FakeTask:
            def set_progress_callback(self, cb):
                calls["cb"] += 1
                self.cb = cb

            def snapshot(self):
                class S:
                    adaptive = {"seeding": False, "seed_remaining": 0.0, "uploaded": 0}
                return S()

        class FakeMgr:
            def __init__(self, **kw):
                self._tasks = {}

            def submit(self, *a, **kw):
                self._tasks["t1"] = FakeTask()

                class Snap:
                    id = "t1"
                return Snap()

            def wait(self, tid, timeout=None):
                class Fin:
                    status = "completed"
                    error = None
                    out_path = os.path.join(os.getcwd(), "x.bin")
                    total_size = 1
                    elapsed = 0.1
                    downloaded = 1
                return Fin()

        orig_mgr, orig_seed = cli.TaskManager, cli._await_seeding
        cli.TaskManager = FakeMgr

        def fake_seed(task, seed_time):
            calls["seed"] += 1
        cli._await_seeding = fake_seed
        try:
            parser = build_parser()
            args = parser.parse_args([
                "download", "magnet:?xt=urn:btih:" + "b" * 40,
                "--seed-time", "1.5", "-d", os.getcwd(),
            ])
            rc = cli.cmd_download(args)
        finally:
            cli.TaskManager, cli._await_seeding = orig_mgr, orig_seed
        self.assertEqual(rc, 0)
        self.assertEqual(calls["cb"], 1)
        self.assertEqual(calls["seed"], 1)


class McpWiringTest(unittest.TestCase):
    def test_download_schema_has_bt_fields(self):
        tool = next(t for t in TOOLS if t["name"] == "download")
        props = tool["inputSchema"]["properties"]
        for key in ("peers", "seed_time", "upload_enabled", "upload_rate", "use_dht"):
            self.assertIn(key, props)


class VersionConsistencyTest(unittest.TestCase):
    def test_versions_aligned(self):
        from via54dl.api_server import API_VERSION
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "pyproject.toml"), encoding="utf-8") as fh:
            pyproject = fh.read()
        self.assertRegex(pkg_version, r"^\d+\.\d+\.\d+$")
        self.assertEqual(API_VERSION, pkg_version)
        self.assertIn(f'version = "{pkg_version}"', pyproject)


if __name__ == "__main__":
    unittest.main(verbosity=2)
