#!/usr/bin/env python3
"""via54Download 跨平台发布构建脚本。

产出（默认写入 dist/）：

* ``via54download-<ver>-py3-none-any.whl``  通用 wheel，Windows/Linux/macOS 任一平台的
  Python 3.9+ 均可 ``pip install``，装完得到 ``via54dl`` 命令。
* ``via54download-<ver>.tar.gz``            源码分发包（sdist）。
* ``via54dl-<ver>.pyz`` / ``via54dl.pyz``    单文件 zipapp：只需目标机有 Python 3.9+，
  三平台都能跑；Linux/macOS 上带 shebang，可 ``chmod +x`` 后直接执行。
* ``SHA256SUMS.txt``                        全部产物的校验和。

可选 ``--binary [cli|gui|all]``：额外调用 PyInstaller 生成**当前平台**的免 Python 可执行。
默认 ``all``，同时产出桌面 GUI（``--windowed``，无控制台窗口）与命令行两个可执行
（Windows: ``via54dl-gui-<ver>-windows-x86_64.exe`` / ``via54dl-<ver>-windows-x86_64.exe``）。
PyInstaller 不支持交叉编译，Linux/macOS 产物需在对应平台或 CI 上构建
（见 .github/workflows/release.yml）。

用法::

    python scripts/build_release.py                # wheel + sdist + pyz
    python scripts/build_release.py --binary       # 再加 GUI + CLI 可执行（含桌面界面）
    python scripts/build_release.py --binary gui   # 只加桌面 GUI 可执行
    python scripts/build_release.py --clean        # 先清空 dist/
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipapp
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _console import force_utf8_console  # noqa: E402  (scripts/ 下同级模块)

force_utf8_console()

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
SCRIPTS = Path(__file__).resolve().parent
EXCLUDE_DIRS = {"__pycache__", "dist", "build", ".git"}

ZIPAPP_BOOTSTRAP = '''"""via54dl 单文件入口（zipapp 引导）。"""
import sys

from via54dl.cli import main

if __name__ == "__main__":
    sys.exit(main())
'''


def read_version() -> str:
    text = (ROOT / "via54dl" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    if not match:
        raise SystemExit("无法从 via54dl/__init__.py 解析 __version__")
    return match.group(1)


def run(cmd: list[str], cwd: Path = ROOT) -> None:
    print("+ " + " ".join(cmd))
    subprocess.run(cmd, cwd=str(cwd), check=True)


def _has_build_backend() -> bool:
    """--no-build-isolation 要求当前解释器自带 setuptools 与 wheel。"""
    import importlib.util

    return all(importlib.util.find_spec(name) is not None for name in ("setuptools", "wheel"))


def build_wheel(dist_dir: Path) -> Path:
    """用 pip 的 PEP 517 前端构建 wheel。

    解释器已具备 setuptools + wheel 时走 ``--no-build-isolation``（离线可构建）；
    缺依赖时退回隔离构建（需要能访问包索引）。
    """
    before = set(dist_dir.glob("*.whl"))
    cmd = [sys.executable, "-m", "pip", "wheel", ".", "--no-deps",
           "--wheel-dir", str(dist_dir)]
    if _has_build_backend():
        cmd.append("--no-build-isolation")
    else:
        print("提示：当前解释器缺少 setuptools/wheel，改用隔离构建；"
              "若需离线构建请先 pip install setuptools wheel")
    run(cmd)
    after = set(dist_dir.glob("*.whl"))
    new = sorted(after - before)
    if not new:
        candidates = sorted(after)
        if not candidates:
            raise SystemExit("wheel 构建后未在 dist/ 找到 .whl")
        return candidates[-1]
    return new[-1]


def build_sdist(dist_dir: Path) -> Path:
    """调用 setuptools 后端直接生成 sdist（无需额外的 build 包）。"""
    code = (
        "import sys\n"
        "from setuptools import build_meta\n"
        "print(build_meta.build_sdist(sys.argv[1]))\n"
    )
    result = subprocess.run([sys.executable, "-c", code, str(dist_dir)],
                            cwd=str(ROOT), capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit("sdist 构建失败：\n" + (result.stderr or result.stdout))
    name = (result.stdout or "").strip().splitlines()[-1].strip()
    path = dist_dir / name
    if not path.is_file():
        raise SystemExit("sdist 构建后未找到 %s" % path)
    return path


def build_zipapp(dist_dir: Path, version: str) -> list[Path]:
    """生成单文件 zipapp，三平台共用（需目标机有 Python 3.9+）。"""
    staging = Path(tempfile.mkdtemp(prefix="via54dl-pyz-"))
    try:
        shutil.copytree(ROOT / "via54dl", staging / "via54dl",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
        (staging / "__main__.py").write_text(ZIPAPP_BOOTSTRAP, encoding="utf-8")
        versioned = dist_dir / f"via54dl-{version}.pyz"
        zipapp.create_archive(str(staging), str(versioned),
                              interpreter="/usr/bin/env python3", compressed=True)
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    stable = dist_dir / "via54dl.pyz"
    shutil.copyfile(versioned, stable)
    for path in (versioned, stable):
        try:
            os.chmod(path, 0o755)
        except OSError:
            pass
    return [versioned, stable]


def write_checksums(dist_dir: Path) -> Path:
    lines = []
    for path in sorted(dist_dir.iterdir()):
        if not path.is_file() or path.name == "SHA256SUMS.txt":
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        lines.append(f"{digest}  {path.name}")
    target = dist_dir / "SHA256SUMS.txt"
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="via54Download 跨平台发布构建")
    parser.add_argument("--clean", action="store_true", help="构建前清空 dist/")
    parser.add_argument("--binary", nargs="?", const="all", default=None,
                        choices=["cli", "gui", "all"],
                        help="额外用 PyInstaller 构建当前平台的免 Python 可执行"
                             "（默认 all：桌面 GUI + 命令行）")
    parser.add_argument("--out", default=str(DIST), help="输出目录，默认 dist/")
    args = parser.parse_args(argv)

    dist_dir = Path(args.out).resolve()
    if args.clean and dist_dir.exists():
        shutil.rmtree(dist_dir)
    dist_dir.mkdir(parents=True, exist_ok=True)

    version = read_version()
    print(f"via54Download {version} → {dist_dir}")

    wheel = build_wheel(dist_dir)
    sdist = build_sdist(dist_dir)
    pyz = build_zipapp(dist_dir, version)

    artifacts = [wheel, sdist, *pyz]

    if args.binary:
        sys.path.insert(0, str(SCRIPTS))
        import build_binary  # noqa: WPS433 (延迟导入便于 --binary 缺省时不要求 PyInstaller)
        wanted = {"all": [False, True], "cli": [False], "gui": [True]}[args.binary]
        for gui_flag in wanted:
            binary = build_binary.build(dist_dir, gui=gui_flag)
            if binary is not None:
                artifacts.append(binary)

    sums = write_checksums(dist_dir)

    print("\n构建完成：")
    for path in artifacts:
        size = path.stat().st_size / 1024.0
        print(f"  {path.name:<48} {size:>10.1f} KiB")
    print(f"  {sums.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
