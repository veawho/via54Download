#!/usr/bin/env python3
"""PyInstaller 打包入口：把 via54Download 打成**当前平台**的免 Python 单文件可执行。

PyInstaller 不支持交叉编译，所以：
  * Windows 上产出 .exe
  * Linux 上产出无扩展名可执行（需 glibc 环境，建议在目标发行版或 CI 容器内构建）
  * macOS 上产出可执行（若同时装了 pyinstaller，可做 ad-hoc 签名/公证）

用法::

    python scripts/build_binary.py            # 单文件（onefile）CLI，输出到 dist/
    python scripts/build_binary.py --onedir    # 目录形式，启动更快
    python scripts/build_binary.py --gui       # 打包桌面 GUI（Windows 无控制台窗口）
    python scripts/build_binary.py --all       # CLI 与 GUI 两个产物都打
"""
from __future__ import annotations

import argparse
import os
import platform
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _console import force_utf8_console  # noqa: E402  (scripts/ 下同级模块)

force_utf8_console()

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
ENTRY = Path(__file__).resolve().parent / "cli_entry.py"
GUI_ENTRY = Path(__file__).resolve().parent / "gui_entry.py"


def read_version() -> str:
    import re
    text = (ROOT / "via54dl" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    if not match:
        raise SystemExit("无法从 via54dl/__init__.py 解析 __version__")
    return match.group(1)


def platform_tag() -> tuple[str, str]:
    system = platform.system().lower()
    name = {"windows": "windows", "linux": "linux", "darwin": "macos"}.get(system, system)
    machine = platform.machine().lower()
    arch = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "arm64",
            "aarch64": "aarch64", "i386": "x86", "i686": "x86"}.get(machine, machine or "unknown")
    if arch.startswith("arm64"):  # macOS 统一叫 arm64，Linux 叫 aarch64
        arch = "arm64" if name == "macos" else "aarch64"
    return name, arch


# 各平台 PyInstaller 接受的图标格式（传错格式会直接报错，例如 macOS 只认 .icns）
ICON_CANDIDATES = {
    "windows": ("via54Download.ico", "via54Download.png"),
    "macos": ("via54Download.icns", "via54Download.png"),
    "linux": ("via54Download.png", "via54Download.ico"),
}


def pick_icon(platform_name: str, assets_dir: Path) -> Path | None:
    """按平台挑选存在的图标文件；一个都没有时返回 None（PyInstaller 使用默认图标）。"""
    for name in ICON_CANDIDATES.get(platform_name, ("via54Download.png",)):
        candidate = assets_dir / name
        if candidate.exists():
            return candidate
    return None


def build(dist_dir: Path | None = None, onefile: bool = True, gui: bool = False,
          strict: bool = False) -> Path | None:
    dist_dir = Path(dist_dir or DIST).resolve()
    dist_dir.mkdir(parents=True, exist_ok=True)

    try:
        import PyInstaller.__main__ as pyinstaller_main
    except ImportError:
        message = "未安装 PyInstaller，跳过二进制构建。安装方式：pip install pyinstaller"
        if strict:
            # CI 场景：缺少打包器必须让流水线失败，而不是"成功但没产物"
            raise SystemExit(message)
        print(message, file=sys.stderr)
        return None

    version = read_version()
    platform_name, arch = platform_tag()
    exe_suffix = ".exe" if platform_name == "windows" else ""
    entry = GUI_ENTRY if gui else ENTRY
    name = "via54dl-gui" if gui else "via54dl"
    assets_dir = ROOT / "via54dl" / "assets"
    icon_path = pick_icon(platform_name, assets_dir)
    sep = ";" if platform_name == "windows" else ":"
    work = Path(tempfile.mkdtemp(prefix="via54dl-pyinstaller-"))
    root_str = str(ROOT)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    existing_pypath = os.environ.get("PYTHONPATH", "")
    pypath_parts = [p for p in existing_pypath.split(os.pathsep) if p] if existing_pypath else []
    if root_str not in pypath_parts:
        os.environ["PYTHONPATH"] = os.pathsep.join([root_str, *pypath_parts]) if pypath_parts else root_str
    submodules = sorted(
        f"via54dl.{p.stem}"
        for p in (ROOT / "via54dl").glob("*.py")
        if p.stem not in {"__init__", "__main__"}
    )
    try:
        args = [
            str(entry),
            "--name", name,
            "--distpath", str(work / "dist"),
            "--workpath", str(work / "build"),
            "--specpath", str(work),
            "--paths", str(ROOT),
            "--collect-submodules", "via54dl",
        ]
        for mod in submodules:
            args += ["--hidden-import", mod]
        args += [
            "--windowed" if gui else "--console",
            "--noconfirm",
            "--clean",
            "--onefile" if onefile else "--onedir",
        ]
        if icon_path is not None:
            args += ["--icon", str(icon_path)]
        if assets_dir.exists():
            args += ["--add-data", f"{assets_dir}{sep}via54dl/assets"]
        pyinstaller_main.run(args)
        produced = work / "dist" / f"{name}{exe_suffix}"
        if not produced.exists():
            raise SystemExit(f"PyInstaller 未生成预期产物：{produced}")
        target = dist_dir / f"{name}-{version}-{platform_name}-{arch}{exe_suffix}"
        shutil.copy2(produced, target)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    print(f"已生成免 Python 可执行：{target}")
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建当前平台的 via54Download 单文件可执行")
    parser.add_argument("--onedir", action="store_true", help="使用目录模式而非单文件")
    parser.add_argument("--gui", action="store_true", help="只构建桌面 GUI（Windows 无控制台窗口）")
    parser.add_argument("--all", action="store_true", help="同时构建 CLI 与 GUI 两个产物")
    parser.add_argument("--strict", action="store_true",
                        help="严格模式：缺少 PyInstaller 或产物缺失时以非零码退出（CI 使用）")
    parser.add_argument("--out", default=str(DIST), help="输出目录，默认 dist/")
    args = parser.parse_args(argv)
    onefile = not args.onedir
    if args.all:
        results = [
            build(Path(args.out), onefile=onefile, gui=False, strict=args.strict),
            build(Path(args.out), onefile=onefile, gui=True, strict=args.strict),
        ]
        missing = [str(r) for r in results if r is None]
        if args.strict and missing:
            print(f"严格模式下缺少产物：{', '.join(missing) if missing else '未知'}", file=sys.stderr)
            return 1
    else:
        produced = build(Path(args.out), onefile=onefile, gui=args.gui, strict=args.strict)
        if args.strict and produced is None:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
