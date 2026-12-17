#!/usr/bin/env python3
"""从 ``via54dl/assets/via54Download.ico`` 生成 macOS 版 PyInstaller 所需的 ``.icns``。

背景：PyInstaller 的 ``--icon`` 是平台相关的——Windows 用 ``.ico``，macOS 只接受
``.icns``（传 .ico 会直接抛 ``ValueError: ... only ('icns',) images may be used as icons``），
Linux 用 ``.png``。仓库里此前只有 .ico，于是 macOS 平台构建必然失败。

本脚本用纯标准库解析 ICO 容器（本项目 ico 内部各尺寸均为 PNG 载荷），再封装成 ICNS，
因此可在任意平台（含 CI 的 Linux/Windows）离线生成，不需要 macOS 的 iconutil，
也不依赖 Pillow。

用法::

    python scripts/make_icns.py            # 生成 via54dl/assets/via54Download.icns
    python scripts/make_icns.py --check    # 只校验已有 icns 是否可用
"""
from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _console import force_utf8_console  # noqa: E402  (scripts/ 下同级模块)

force_utf8_console()

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "via54dl" / "assets"
ICO = ASSETS / "via54Download.ico"
ICNS = ASSETS / "via54Download.icns"

# 像素尺寸 -> ICNS 块类型（RFC/Apple 图标规范）
#   icp4=16  icp5=32  icp6=64  ic07=128  ic08=256  ic09=512  ic10=1024
SIZE_TO_TYPE = {16: b"icp4", 32: b"icp5", 64: b"icp6", 128: b"ic07", 256: b"ic08"}


def read_ico_pngs(path: Path) -> dict[int, bytes]:
    """解析 ICO，返回 {边长: PNG 字节}；只收录 PNG 载荷。"""
    data = path.read_bytes()
    reserved, image_type, count = struct.unpack("<HHH", data[:6])
    if reserved != 0 or image_type != 1:
        raise SystemExit(f"{path} 不是合法的 ICO 文件")
    entries: dict[int, bytes] = {}
    for index in range(count):
        cursor = 6 + index * 16
        width, height, _colors, _res, _planes, _bpp, size, offset = struct.unpack(
            "<BBBBHHII", data[cursor:cursor + 16])
        side = width or 256
        payload = data[offset:offset + size]
        if payload[:8] == b"\x89PNG\r\n\x1a\n":
            entries[side] = payload
    if not entries:
        raise SystemExit(f"{path} 中没有 PNG 载荷，无法生成 icns")
    return entries


def build_icns(pngs: dict[int, bytes]) -> bytes:
    """把 {尺寸: PNG} 封装成 ICNS 容器。"""
    body = b""
    for side in sorted(SIZE_TO_TYPE):
        if side not in pngs:
            continue
        png = pngs[side]
        body += SIZE_TO_TYPE[side] + struct.pack(">I", len(png) + 8) + png
    if not body:
        raise SystemExit("没有可用的尺寸块（需要 16/32/64/128/256 之一）")
    return b"icns" + struct.pack(">I", len(body) + 8) + body


def check(path: Path) -> int:
    if not path.exists():
        print(f"缺少 {path.name}", file=sys.stderr)
        return 1
    data = path.read_bytes()
    if data[:4] != b"icns":
        print(f"{path.name} magic 不是 icns", file=sys.stderr)
        return 1
    total = struct.unpack(">I", data[4:8])[0]
    if total != len(data):
        print(f"{path.name} 长度字段 {total} 与实际 {len(data)} 不符", file=sys.stderr)
        return 1
    pos, found = 8, []
    while pos < len(data):
        kind = data[pos:pos + 4]
        length = struct.unpack(">I", data[pos + 4:pos + 8])[0]
        found.append(kind.decode("ascii", "replace"))
        pos += length
    print(f"{path.name} 校验通过，块：{', '.join(found)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 macOS .icns 图标")
    parser.add_argument("--check", action="store_true", help="只校验已有 icns")
    args = parser.parse_args(argv)
    if args.check:
        return check(ICNS)
    pngs = read_ico_pngs(ICO)
    icns = build_icns(pngs)
    ICNS.write_bytes(icns)
    print(f"已生成 {ICNS}（{len(icns)} 字节，源尺寸 {sorted(pngs)}）")
    return check(ICNS)


if __name__ == "__main__":
    raise SystemExit(main())
