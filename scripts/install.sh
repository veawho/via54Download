#!/bin/sh
# via54Download — Linux / macOS 安装脚本
#
# 用法：
#   sh install.sh                        # 安装同目录下的 via54dl-<ver>-<platform>-<arch> 或 via54dl.pyz
#   sh install.sh <产物文件> [安装目录]   # 指定产物与安装目录（默认 ~/.local/bin）
#
# 说明：
#   * 平台二进制（via54dl-<ver>-linux-x86_64 等）不依赖 Python，直接复制并 chmod +x；
#   * via54dl-<ver>.pyz 需要目标机有 python3（3.9+），会写入带 shebang 的可执行封装。
set -eu

SRC=""
DEST="${HOME}/.local/bin"

if [ "${1:-}" != "" ] && [ -f "${1}" ]; then
  SRC="$1"
  if [ "${2:-}" != "" ]; then DEST="$2"; fi
fi

if [ -z "$SRC" ]; then
  for candidate in ./via54dl-*-linux-* ./via54dl-*-macos-* ./via54dl.pyz ./via54dl-*.pyz; do
    if [ -f "$candidate" ]; then SRC="$candidate"; break; fi
  done
fi

if [ -z "$SRC" ] || [ ! -f "$SRC" ]; then
  echo "未找到安装产物。请先执行：python scripts/build_release.py --binary" >&2
  exit 1
fi

mkdir -p "$DEST"
TARGET="$DEST/via54dl"

case "$SRC" in
  *.pyz)
    if ! command -v python3 >/dev/null 2>&1; then
      echo "该产物是 zipapp，需要 python3（3.9+）；未检测到 python3。" >&2
      exit 1
    fi
    cp "$SRC" "$TARGET"
    chmod 755 "$TARGET"
    ;;
  *)
    cp "$SRC" "$TARGET"
    chmod 755 "$TARGET"
    ;;
esac

echo "已安装：$TARGET"
"$TARGET" --version || true

case ":$PATH:" in
  *":$DEST:"*) : ;;
  *)
    echo
    echo "提示：$DEST 不在 PATH 中，可加入 shell 配置："
    echo "  echo 'export PATH=\"\$HOME/.local/bin:\$PATH\"' >> ~/.profile"
    ;;
esac
