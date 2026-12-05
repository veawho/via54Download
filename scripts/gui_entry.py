#!/usr/bin/env python3
"""via54Download 桌面 GUI 的打包入口。

PyInstaller 用 ``--windowed`` 打包本入口，Windows 上启动不弹黑色控制台窗口。
无控制台时 stdout/stderr 不可见，因此这里做两层兜底：

* 未捕获异常写入 ``%LOCALAPPDATA%\\via54dl\\gui-error.log``；
* 同时用系统消息框提示用户，避免双击后「什么都没发生」。
"""
from __future__ import annotations

import os
import sys
import traceback


def _log_path() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    target = os.path.join(base, "via54dl")
    os.makedirs(target, exist_ok=True)
    return os.path.join(target, "gui-error.log")


def _report(exc: BaseException) -> None:
    detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    try:
        with open(_log_path(), "a", encoding="utf-8") as fh:
            fh.write(detail + "\n")
    except Exception:
        pass
    try:  # 无控制台时把错误摆到用户面前
        import ctypes

        ctypes.windll.user32.MessageBoxW(  # type: ignore[attr-defined]
            None,
            "via54Download 启动失败：\n\n%s\n\n详细日志：%s" % (exc, _log_path()),
            "via54Download",
            0x10,
        )
    except Exception:
        pass


def main(argv=None) -> int:
    try:
        from via54dl.gui import main as gui_main

        args = list(sys.argv[1:] if argv is None else argv)
        return gui_main(args)
    except SystemExit:
        raise
    except BaseException as exc:  # 打包后没有控制台，必须落盘 + 弹框
        _report(exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
