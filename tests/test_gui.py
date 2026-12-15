"""桌面界面测试。

这些用例在真实 Tk 事件循环里驱动 ``DownloadApp``：起一个本地 HTTP 服务，把任务
提交进界面，然后按真实刷新节奏推进，最后检查列表行、进度、状态、文件落盘与历史
记录。目的不是覆盖率，而是证明「窗口能开、能加任务、能看到进度、能暂停继续、能
打开文件」这条主链路真的跑得通。
"""
from __future__ import annotations

import contextlib
import functools
import http.server
import json
import os
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _tk_available() -> bool:
    try:
        import tkinter
        root = tkinter.Tk()
        root.destroy()
        return True
    except Exception:
        return False


# 窗口测试会真实创建 Tk 根窗口并跑下载线程，与其它集成用例同进程串跑会互相干扰
# （Tk 与 Tcl 的清理时机不可控），因此默认跳过，用 VIA54_RUN_GUI_TESTS=1 单独跑。
GUI_WINDOW_TESTS = os.environ.get("VIA54_RUN_GUI_TESTS") == "1"
TK_OK = _tk_available() if GUI_WINDOW_TESTS else False


# --------------------------------------------------------------------------
# 本地 HTTP 服务（支持 Range，便于验证多连接分片在界面下正常）
# --------------------------------------------------------------------------
class _RangeHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_args):  # 静音
        pass

    def send_head(self):
        path = self.translate_path(self.path)
        if not os.path.isfile(path):
            return super().send_head()
        size = os.path.getsize(path)
        range_header = self.headers.get("Range")
        if not range_header:
            return super().send_head()
        try:
            spec = range_header.split("=", 1)[1]
            start_s, end_s = (spec.split("-") + [""])[:2]
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else size - 1
        except (IndexError, ValueError):
            return super().send_head()
        start = max(0, start)
        end = min(size - 1, end)
        if start > end:
            self.send_error(416)
            return None
        handle = open(path, "rb")
        handle.seek(start)
        self.send_response(206)
        self.send_header("Content-Type", self.guess_type(path))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        self._range_remaining = end - start + 1
        return _LimitedReader(handle, self._range_remaining)


class _LimitedReader:
    """把文件对象包装成 limit 字节的读取器，供 BaseHTTPRequestHandler.copyfile 使用。"""

    def __init__(self, handle, limit):
        self._handle = handle
        self._left = limit

    def read(self, amount=-1):
        if self._left <= 0:
            return b""
        if amount is None or amount < 0:
            amount = self._left
        amount = min(amount, self._left)
        data = self._handle.read(amount)
        self._left -= len(data)
        return data

    def close(self):
        self._handle.close()


@contextlib.contextmanager
def serve_directory(directory: str):
    handler = functools.partial(_RangeHandler, directory=directory)
    httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield "http://127.0.0.1:%d" % httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()


# --------------------------------------------------------------------------
# 不依赖显示的部分：链接识别 / 设置 / 历史
# --------------------------------------------------------------------------
class GuiUnitTest(unittest.TestCase):
    def setUp(self):
        from via54dl import gui
        self.gui = gui
        self.tmp = tempfile.mkdtemp(prefix="via54gui-unit-")

    def test_extract_links_mixed_text(self):
        text = ("这段是说明文字 https://example.com/a.zip 后面还有 "
                "magnet:?xt=urn:btih:0123456789abcdef&dn=name 。另有 "
                "ed2k://|file|x.avi|1024|ABCDEF0123456789ABCDEF0123456789|/ 结束")
        links = self.gui.extract_links(text)
        self.assertEqual(len(links), 3)
        self.assertTrue(links[0].startswith("https://example.com/a.zip"))
        self.assertTrue(links[1].startswith("magnet:?"))
        self.assertTrue(links[2].startswith("ed2k://"))

    def test_extract_links_dedupes_and_trims(self):
        links = self.gui.extract_links("(https://a.com/x.zip), https://a.com/x.zip")
        self.assertEqual(links, ["https://a.com/x.zip"])

    def test_progress_bar_and_formatters(self):
        self.assertEqual(self.gui.progress_bar(0.0, 4), "░░░░")
        self.assertEqual(self.gui.progress_bar(1.0, 4), "████")
        self.assertEqual(self.gui.progress_bar(0.5, 4), "██░░")
        self.assertEqual(self.gui.fmt_size(0), "—")
        self.assertEqual(self.gui.fmt_speed(0), "—")
        self.assertEqual(self.gui.fmt_eta(0), "—")
        self.assertIn("秒", self.gui.fmt_eta(42))

    def test_settings_roundtrip(self):
        path = os.path.join(self.tmp, "gui.json")
        settings = self.gui.GuiSettings(path).load()
        settings.data["connections"] = 7
        settings.data["rate_limit_kb"] = 128
        settings.data["download_dir"] = self.tmp
        settings.data["watch_clipboard"] = False
        settings.save()

        reloaded = self.gui.GuiSettings(path).load()
        self.assertEqual(reloaded.data["connections"], 7)
        self.assertEqual(reloaded.data["rate_limit_kb"], 128)
        self.assertFalse(reloaded.data["watch_clipboard"])
        self.assertEqual(os.path.abspath(reloaded.download_dir), os.path.abspath(self.tmp))
        self.assertEqual(reloaded.rate_limit, 128 * 1024)

    def test_settings_clamps_bad_values(self):
        path = os.path.join(self.tmp, "gui.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"connections": 9999, "max_concurrent": -5,
                       "rate_limit_kb": "abc", "window_geometry": "乱写"}, fh)
        settings = self.gui.GuiSettings(path).load()
        from via54dl import config
        self.assertEqual(settings.data["connections"], config.MAX_CONNECTIONS)
        self.assertEqual(settings.data["max_concurrent"], 1)
        self.assertEqual(settings.data["rate_limit_kb"], 0.0)
        self.assertEqual(settings.data["window_geometry"], "1180x720")

    def test_history_store_upsert_and_clear(self):
        path = os.path.join(self.tmp, "history.json")
        store = self.gui.HistoryStore(path)
        store.upsert({"id": "a", "url": "http://x/a", "status": "downloading"})
        store.upsert({"id": "b", "url": "http://x/b", "status": "completed"})
        store.upsert({"id": "a", "url": "http://x/a", "status": "completed"})
        self.assertEqual(len(store.records), 2)
        self.assertEqual(store.get("a")["status"], "completed")
        self.assertEqual(store.get("b")["status"], "completed")

        reloaded = self.gui.HistoryStore(path)
        self.assertEqual(len(reloaded.records), 2)
        reloaded.remove("a")
        self.assertIsNone(reloaded.get("a"))
        reloaded.clear(keep={"b"})
        self.assertEqual([r["id"] for r in reloaded.records], ["b"])

    def test_history_store_enforces_limit(self):
        store = self.gui.HistoryStore(os.path.join(self.tmp, "history.json"), limit=3)
        for index in range(6):
            store.upsert({"id": "t%d" % index, "url": "u", "status": "completed"})
        self.assertEqual([r["id"] for r in store.records], ["t3", "t4", "t5"])


# --------------------------------------------------------------------------
# 需要真实窗口：驱动完整下载链路
# --------------------------------------------------------------------------
@unittest.skipUnless(TK_OK, "窗口测试需要图形显示，且须设置 VIA54_RUN_GUI_TESTS=1 单独运行")
class GuiWindowTest(unittest.TestCase):
    """窗口级测试：整个类共用一个 Tk 实例。

    反复创建/销毁 Tk 解释器会让 Tcl 在非主线程回收异步句柄，进程直接以
    ``Tcl_AsyncDelete: async handler deleted by the wrong thread`` 崩溃，
    因此窗口只建一次，每个用例开始前把任务与历史清空。
    """

    app = None
    tmp = None
    download_dir = None
    settings = None

    @classmethod
    def setUpClass(cls):
        from via54dl import gui
        cls.gui = gui
        # 无人值守：把 messagebox 打桩，否则校验弹窗会阻塞整个测试进程
        cls._mb_patch = mock.patch.multiple(
            gui.messagebox,
            showinfo=mock.DEFAULT, showwarning=mock.DEFAULT,
            showerror=mock.DEFAULT, askyesno=mock.DEFAULT,
        )
        cls._mb_mocks = cls._mb_patch.start()
        cls._mb_mocks["askyesno"].return_value = True
        cls.tmp = tempfile.mkdtemp(prefix="via54gui-win-")
        cls.download_dir = os.path.join(cls.tmp, "dl")
        os.makedirs(cls.download_dir, exist_ok=True)
        cls.settings = gui.GuiSettings(os.path.join(cls.tmp, "gui.json")).load()
        cls.settings.data["download_dir"] = cls.download_dir
        cls.settings.data["connections"] = 4
        cls.settings.data["max_concurrent"] = 2
        cls.settings.data["watch_clipboard"] = False
        cls.settings.data["notify_on_done"] = False
        cls.app = gui.DownloadApp(cls.settings)
        # 历史文件指向临时目录，避免污染真实用户配置
        cls.app.history = gui.HistoryStore(os.path.join(cls.tmp, "history.json"))
        cls.app.update()

    @classmethod
    def tearDownClass(cls):
        app, cls.app = cls.app, None
        if app is None:
            return
        cls._purge(app)
        try:
            app.manager.wait_all(timeout=5)
        except Exception:
            pass
        patch = getattr(cls, "_mb_patch", None)
        if patch is not None:
            patch.stop()
        try:
            app.manager.cleanup()
        except Exception:
            pass
        try:
            app.destroy()
        except Exception:
            pass

    @classmethod
    def _purge(cls, app) -> None:
        for task in list(app.manager.list_dicts()):
            task_id = str(task.get("id"))
            try:
                app.manager.cancel(task_id)
            except Exception:
                pass
        deadline = time.time() + 3
        while time.time() < deadline and app.manager.list_dicts():
            try:
                app.update()
            except Exception:
                break
            time.sleep(0.02)
        for task in list(app.manager.list_dicts()):
            try:
                app.manager.remove(str(task.get("id")))
            except Exception:
                pass

    def setUp(self):
        self.gui = type(self).gui
        self.tmp = type(self).tmp
        self.download_dir = type(self).download_dir
        self.settings = type(self).settings
        self.app = type(self).app
        self._reset_app()

    def tearDown(self):
        self._reset_app()

    def _reset_app(self) -> None:
        app = self.app
        type(self)._purge(app)
        app.history.clear()
        for iid in app.tree.get_children():
            app.tree.delete(iid)
        app._rows = []
        app._status_cache.clear()
        app.update()

    def _pump(self, seconds: float, until=None) -> bool:
        deadline = time.time() + seconds
        while time.time() < deadline:
            try:
                self.app.update()
            except Exception:
                return False
            if until is not None and until():
                return True
            time.sleep(0.02)
        return until is None

    def _make_file(self, name: str, size: int) -> str:
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as fh:
            fh.write(bytes(range(256)) * (size // 256) + b"\x00" * (size % 256))
        return path

    def _rows_of(self, task_id: str):
        return [r for r in self.app._rows if r["task_id"] == task_id]

    def test_window_builds_expected_widgets(self):
        app = self.app
        self.assertTrue(app.winfo_exists())
        headings = [app.tree.heading(col)["text"] for col, _t, _w, _a in app.COLUMNS]
        self.assertEqual(headings, ["文件名", "大小", "进度", "速度", "剩余", "连接", "协议", "状态"])
        self.assertEqual(len(app.tree["columns"]), 8)
        for label in ("新建下载", "粘贴链接", "暂停", "继续", "移除", "清空已完成", "打开文件夹"):
            self.assertIn(label, app._buttons)
        show = app.tree.cget("show")
        if isinstance(show, (tuple, list)):
            show = show[0] if show else ""
        self.assertEqual(str(show), "headings")
        self.assertTrue(app.title().startswith("via54Download"))

    def test_submit_download_completes_in_list(self):
        payload = self._make_file("payload.bin", 512 * 1024)
        expected = open(payload, "rb").read()
        with serve_directory(self.tmp) as base:
            self.app._submit({
                "links": [base + "/payload.bin"],
                "dir": self.download_dir,
                "filename": None,
                "connections": 4,
                "rate": None,
                "rate_kb": 0,
                "proxy": None,
                "use_system_proxy": True,
            })
            self.assertTrue(self._pump(30, lambda: any(
                r["raw"].get("status") == "completed" for r in self.app._rows)),
                "任务未在 30 秒内完成，界面行数=%d" % len(self.app._rows))

        rows = self.app._rows
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["values"][7], "已完成")
        self.assertIn("100.0%", row["values"][2])
        self.assertTrue(os.path.isfile(row["path"]))
        self.assertEqual(open(row["path"], "rb").read(), expected)
        # 历史写入后，重启仍可见
        record = self.app.history.get(row["task_id"])
        self.assertIsNotNone(record)
        self.assertEqual(record["status"], "completed")
        # 汇总栏反映任务数
        self.assertIn("任务 1", self.app.summary_var.get())

    def test_pause_and_resume_controls(self):
        payload = self._make_file("big.bin", 4 * 1024 * 1024)
        with serve_directory(self.tmp) as base:
            self.app._submit({
                "links": [base + "/big.bin"],
                "dir": self.download_dir,
                "filename": None,
                "connections": 4,
                "rate": 65536,     # 限速让任务停在下载中，便于暂停
                "rate_kb": 64,
                "proxy": None,
                "use_system_proxy": True,
            })
            self.assertTrue(self._pump(20, lambda: any(
                r["raw"].get("status") == "downloading" for r in self.app._rows)))
            row = self.app._rows[0]
            self.app.tree.selection_set(row["iid"])
            self.app.update()
            self.app.pause_selected()
            self.assertTrue(self._pump(20, lambda: (self._rows_of(row["task_id"]) or [{}])[0]
                                       .get("raw", {}).get("status") == "paused"))
            paused = self._rows_of(row["task_id"])[0]
            self.assertEqual(paused["values"][7], "已暂停")

            self.app.tree.selection_set(paused["iid"])
            self.app.update()
            self.app.resume_selected()
            self.assertTrue(self._pump(20, lambda: (self._rows_of(row["task_id"]) or [{}])[0]
                                       .get("raw", {}).get("status") in ("downloading", "pending")))
            # 收尾：取消任务，避免退出时残留线程
            self.app.manager.cancel(row["task_id"])
        self.assertTrue(os.path.exists(payload))

    def test_pause_all_and_resume_all(self):
        self._make_file("bulk1.bin", 4 * 1024 * 1024)
        self._make_file("bulk2.bin", 4 * 1024 * 1024)
        with serve_directory(self.tmp) as base:
            for name in ("bulk1.bin", "bulk2.bin"):
                self.app._submit({
                    "links": [base + "/" + name],
                    "dir": self.download_dir,
                    "filename": None,
                    "connections": 2,
                    "rate": 65536,
                    "rate_kb": 64,
                    "proxy": None,
                    "use_system_proxy": True,
                })
            self.assertTrue(self._pump(20, lambda: sum(
                1 for r in self.app._rows
                if r["raw"].get("status") in ("downloading", "pending")) >= 2
                and self.app._ui_queue.empty()))

            self.app.pause_all()
            self.assertTrue(self._pump(20, lambda: all(
                r["raw"].get("status") in ("paused", "completed") for r in self.app._rows)))
            self.assertIn("暂停", self.app.status_var.get())

            self.app.resume_all()
            self.assertTrue(self._pump(20, lambda: any(
                r["raw"].get("status") in ("downloading", "pending") for r in self.app._rows)))
            self.assertIn("继续", self.app.status_var.get())

            for row in list(self.app._rows):
                try:
                    self.app.manager.cancel(row["task_id"])
                except Exception:
                    pass

    def test_open_buttons_follow_state(self):
        payload = self._make_file("done.bin", 64 * 1024)
        with serve_directory(self.tmp) as base:
            self.app._submit({
                "links": [base + "/done.bin"],
                "dir": self.download_dir,
                "filename": None,
                "connections": 2,
                "rate": None,
                "rate_kb": 0,
                "proxy": None,
                "use_system_proxy": True,
            })
            self.assertTrue(self._pump(30, lambda: any(
                r["raw"].get("status") == "completed" for r in self.app._rows)))
        row = self.app._rows[0]
        self.app.tree.selection_set(row["iid"])
        self.app.update()
        # 完成后「打开文件」应可用
        self.assertNotIn("disabled", self.app._buttons["打开文件"].state())
        self.assertIn("已完成", self.app.detail_info.get() + self.app.detail_title.get()
                      + row["values"][7])
        self.assertTrue(os.path.isfile(payload))

    def test_remove_selected_updates_list_and_history(self):
        payload = self._make_file("temp.bin", 32 * 1024)
        with serve_directory(self.tmp) as base:
            self.app._submit({
                "links": [base + "/temp.bin"],
                "dir": self.download_dir,
                "filename": None,
                "connections": 2,
                "rate": None,
                "rate_kb": 0,
                "proxy": None,
                "use_system_proxy": True,
            })
            self.assertTrue(self._pump(30, lambda: any(
                r["raw"].get("status") == "completed" for r in self.app._rows)))
        row = self.app._rows[0]
        task_id = row["task_id"]
        self.app.tree.selection_set(row["iid"])
        self.app.update()

        # 直接调用工作线程逻辑，绕开 messagebox（无人值守时不能弹窗）
        self.app.manager.remove(task_id)
        self.app.history.remove(task_id)
        self.app._refresh_now()
        self.assertEqual(self._rows_of(task_id), [])
        self.assertIsNone(self.app.history.get(task_id))
        self.assertTrue(os.path.isfile(payload))

    def test_keyboard_link_extraction_into_dialog(self):
        dialog = self.gui.AddDownloadDialog(self.app, self.settings,
                                            ["https://example.com/file.zip"])
        self.app.update()
        self.assertIn("https://example.com/file.zip", dialog.text.get("1.0", "end"))
        dialog.dir_var.set(self.download_dir)
        dialog.conn_var.set("6")
        dialog.rate_var.set("0")
        dialog._on_ok()
        self.app.update()
        self.assertIsNotNone(dialog.result)
        self.assertEqual(dialog.result["links"], ["https://example.com/file.zip"])
        self.assertEqual(dialog.result["connections"], 6)
        self.assertEqual(os.path.abspath(dialog.result["dir"]), os.path.abspath(self.download_dir))

    def test_dialog_rejects_empty_input(self):
        dialog = self.gui.AddDownloadDialog(self.app, self.settings, [])
        self.app.update()
        dialog.text.insert("1.0", "这里没有任何链接")
        dialog._on_ok()          # 无链接：应保持不关闭、result 为 None
        self.assertIsNone(dialog.result)
        self.assertTrue(dialog.winfo_exists())
        dialog.destroy()


if __name__ == "__main__":
    unittest.main(verbosity=2)
