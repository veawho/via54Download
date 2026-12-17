#!/usr/bin/env python3
"""发布产物自检：校验 dist/ 里的 wheel / sdist / zipapp 是否可分发。

检查项：
  1. 版本号与 via54dl/__init__.py 一致；
  2. wheel 文件名合法（py3-none-any）、含 console_scripts 入口、含全部子模块；
  3. pyz 能被当前 Python 执行 `--version` 且输出正确版本；
  4. pyz 内无 __pycache__ / .pyc 残留；
  5. 若存在平台二进制，校验可执行权限（Linux/macOS）。

用法::

    python scripts/verify_release.py [--dist dist]
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _console import force_utf8_console  # noqa: E402  (scripts/ 下同级模块)

force_utf8_console()

ROOT = Path(__file__).resolve().parent.parent


def read_version() -> str:
    text = (ROOT / "via54dl" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    if not match:
        raise SystemExit("无法解析 __version__")
    return match.group(1)


def check_wheel(dist: Path, version: str) -> list[str]:
    problems: list[str] = []
    wheels = sorted(dist.glob("*.whl"))
    if not wheels:
        return ["缺少 wheel 产物"]
    wheel = wheels[-1]
    if "py3-none-any" not in wheel.name:
        problems.append(f"wheel 不是通用包名：{wheel.name}")
    expected = f"via54download-{version}-"
    if not wheel.name.startswith(expected):
        problems.append(f"wheel 版本与代码不一致：{wheel.name} != {expected}*")
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        entry = [n for n in names if n.endswith("entry_points.txt")]
        if not entry:
            problems.append("wheel 缺少 entry_points.txt")
        else:
            text = archive.read(entry[0]).decode("utf-8", "replace")
            if "via54dl" not in text:
                problems.append("entry_points.txt 中没有 via54dl 命令")
        py_modules = {n.split("/", 1)[1] for n in names
                      if n.startswith("via54dl/") and n.endswith(".py")}
        local_modules = {p.name for p in (ROOT / "via54dl").glob("*.py")}
        missing = local_modules - py_modules
        if missing:
            problems.append("wheel 缺少模块：" + ", ".join(sorted(missing)))
        if any("__pycache__" in n or n.endswith(".pyc") for n in names):
            problems.append("wheel 内含 __pycache__ / .pyc")
    return problems


def check_sdist(dist: Path, version: str) -> list[str]:
    if not list(dist.glob(f"via54download-{version}*.tar.gz")):
        return ["缺少 sdist 产物"]
    return []


def check_zipapp(dist: Path, version: str) -> list[str]:
    problems: list[str] = []
    pyz = dist / f"via54dl-{version}.pyz"
    if not pyz.is_file():
        return [f"缺少 zipapp：{pyz.name}"]
    with zipfile.ZipFile(pyz) as archive:
        names = archive.namelist()
        if "__main__.py" not in names:
            problems.append("zipapp 缺少根 __main__.py")
        if any("__pycache__" in n or n.endswith(".pyc") for n in names):
            problems.append("zipapp 内含 __pycache__ / .pyc")
    result = subprocess.run([sys.executable, str(pyz), "--version"],
                            capture_output=True, text=True)
    if result.returncode != 0:
        problems.append("zipapp 执行 --version 失败：" + (result.stderr or "")[:300])
    elif version not in result.stdout:
        problems.append(f"zipapp 版本输出异常：{result.stdout.strip()}")
    return problems


def check_binaries(dist: Path, version: str) -> list[str]:
    import platform

    problems: list[str] = []
    host_os = {"windows": "windows", "linux": "linux", "darwin": "macos"}.get(platform.system().lower(), "")
    for path in dist.glob("via54dl-*"):
        if path.suffix in {".pyz", ".whl", ".gz"}:
            continue
        if re.search(r"-(windows|linux|macos)-", path.name) is None:
            continue
        if not path.is_file() or path.stat().st_size < 1024 * 1024:
            problems.append(f"二进制体积异常：{path.name}")
            continue
        if host_os and f"-{host_os}-" in path.name and path.name.startswith(f"via54dl-{version}-"):
            # 单文件可执行首次启动要先解包，实测冷启动可达 20s 以上（叠加杀软扫描），
            # 15s 会对正常产物误报超时；允许用环境变量覆盖。
            exe_timeout = int(os.environ.get("VIA54DL_EXE_TIMEOUT", "180"))
            res = subprocess.run([str(path), "--version"], capture_output=True, text=True, timeout=exe_timeout)
            if res.returncode != 0:
                problems.append(f"CLI 二进制 --version 失败 ({path.name}): {(res.stderr or res.stdout)[:200]}")
            elif version not in res.stdout:
                problems.append(f"CLI 二进制版本异常 ({path.name}): {res.stdout.strip()}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验 via54Download 发布产物")
    parser.add_argument("--dist", default=str(ROOT / "dist"))
    args = parser.parse_args(argv)

    dist = Path(args.dist).resolve()
    version = read_version()
    print(f"校验 {dist}（版本 {version}）")

    problems = (check_wheel(dist, version) + check_sdist(dist, version)
                + check_zipapp(dist, version) + check_binaries(dist, version))
    if problems:
        print("存在问题：")
        for item in problems:
            print("  - " + item)
        return 1
    print("全部检查通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
