"""via54Download 引擎回归测试。

覆盖：
- 单连接 / 多连接吞吐（限速源下验证多连接聚合）；
- 自适应并发不越过用户上限；
- 断点续传（暂停 + 新进程续传）后哈希一致；
- 不支持 Range 的源自动退化为单连接；
- 多源镜像聚合。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from via54dl import DownloadTask  # noqa: E402

SIZE = 16 * 1024 * 1024
PER_CONN = 1024 * 1024  # 每连接 1MB/s
PORT = 8913
BASE = f"http://127.0.0.1:{PORT}"


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


class ServerMixin:
    expected = ""
    proc = None
    limit = PER_CONN

    @classmethod
    def setUpClass(cls) -> None:
        cls.proc = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "range_server.py"),
             "--port", str(PORT), "--size", str(SIZE), "--limit", str(cls.limit)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                body = urllib.request.urlopen(f"{BASE}/sha256", timeout=2).read()
                cls.expected = json.loads(body)["sha256"]
                if cls.expected:
                    return
            except Exception:
                time.sleep(0.2)
        raise RuntimeError("测试服务器启动失败")

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.proc:
            cls.proc.terminate()
            try:
                cls.proc.wait(5)
            except subprocess.TimeoutExpired:
                cls.proc.kill()

    def _tmp(self, name: str) -> str:
        d = tempfile.mkdtemp(prefix="v54dl_")
        return os.path.join(d, name)

    def _run(self, target: str, connections: int, adaptive: bool = True, **kw):
        task = DownloadTask(f"{BASE}/file.bin", target, connections=connections,
                            adaptive=adaptive, use_system_proxy=False, **kw)
        t0 = time.monotonic()
        task.start(wait=True, timeout=300)
        return task, time.monotonic() - t0


class TestThroughput(ServerMixin, unittest.TestCase):
    def test_single_connection_baseline(self) -> None:
        target = self._tmp("c1.bin")
        task, sec = self._run(target, 1, adaptive=False)
        self.assertEqual(task.snapshot().status, "completed")
        self.assertEqual(os.path.getsize(target), SIZE)
        self.assertEqual(sha256(target), self.expected)
        # 单连接应被服务器限速在 1MB/s 附近
        self.assertLess(SIZE / sec / 1024 / 1024, 1.6)

    def test_multi_connection_speedup(self) -> None:
        target = self._tmp("c16.bin")
        task, sec = self._run(target, 16, adaptive=True)
        snap = task.snapshot()
        self.assertEqual(snap.status, "completed")
        self.assertEqual(sha256(target), self.expected)
        self.assertLessEqual(snap.connections, 16, "自适应不得越过用户设定上限")
        self.assertGreater(SIZE / sec / 1024 / 1024, 4.0, "16 连接相对单连接应有明显聚合")


class TestResume(ServerMixin, unittest.TestCase):
    limit = PER_CONN

    def test_pause_then_resume(self) -> None:
        target = self._tmp("resume.bin")
        first = DownloadTask(f"{BASE}/file.bin", target, connections=1,
                             adaptive=False, use_system_proxy=False)
        first.start()
        time.sleep(2.0)
        first.pause()
        first.wait(timeout=30)
        paused_snap = first.snapshot()
        done = paused_snap.downloaded
        self.assertGreater(done, 0, "暂停前应已写入部分数据")
        self.assertLess(done, SIZE, "暂停时不应已完成")
        self.assertTrue(os.path.exists(target + ".via54ctl"), "暂停后应保留断点控制文件")

        second = DownloadTask(f"{BASE}/file.bin", target, connections=8,
                              adaptive=True, use_system_proxy=False)
        second.start(wait=True, timeout=300)
        self.assertEqual(second.snapshot().status, "completed")
        self.assertEqual(sha256(target), self.expected)


class TestFallback(ServerMixin, unittest.TestCase):
    limit = 0

    def test_no_range_falls_back_to_single(self) -> None:
        target = self._tmp("norange.bin")
        task = DownloadTask(f"{BASE}/norange", target, connections=16,
                            adaptive=True, use_system_proxy=False)
        task.start(wait=True, timeout=300)
        snap = task.snapshot()
        self.assertEqual(snap.status, "completed")
        self.assertFalse(snap.range_supported, "Accept-Ranges: none 的源应退化为单连接")
        self.assertEqual(sha256(target), self.expected)


class TestMultiSource(ServerMixin, unittest.TestCase):
    limit = PER_CONN

    def test_two_mirrors_aggregate(self) -> None:
        target = self._tmp("multi.bin")
        task = DownloadTask(f"{BASE}/file.bin", target, connections=8, adaptive=True,
                            use_system_proxy=False, sources=[f"{BASE}/mirror.bin"])
        task.start(wait=True, timeout=300)
        snap = task.snapshot()
        self.assertEqual(snap.status, "completed")
        self.assertEqual(sha256(target), self.expected)


if __name__ == "__main__":
    unittest.main(verbosity=2)
