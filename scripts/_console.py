#!/usr/bin/env python3
"""控制台编码保护（内部工具模块）。

Windows 上 Python 的 stdout 默认使用系统 ANSI 代码页（英文版为 cp1252，中文版为
cp936/cp932 视区域而定）。CI 的 windows-latest 运行器是英文环境 cp1252，任何中文
``print`` 都会抛 ``UnicodeEncodeError: 'charmap' codec can't encode characters``，
导致构建步骤以 exit code 1 失败。

本模块把 stdout/stderr 尽力切到 UTF-8 且 ``errors="replace"``，保证日志永不因编码
问题中断构建；调用代价极低、失败静默降级，不影响任何业务逻辑。

用法::

    from _console import force_utf8_console
    force_utf8_console()
"""
from __future__ import annotations

import os
import sys


def force_utf8_console() -> None:
    """把当前解释器的 stdout/stderr 切到 UTF-8；任何异常都静默忽略。"""
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:  # 被重定向到不支持 reconfigure 的对象
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError, AttributeError):
            pass
