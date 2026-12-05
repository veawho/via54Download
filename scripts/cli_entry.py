"""PyInstaller 打包入口（仅构建期使用，不随包分发）。"""
import sys

from via54dl.cli import main

if __name__ == "__main__":
    sys.exit(main())
