"""速度计量、限速、单位格式化等通用小工具。"""
from __future__ import annotations

import threading
import time
from collections import deque
from pathlib import Path
from typing import Deque, Optional, Tuple

from . import config


def human_speed(bps: float) -> str:
    units = ["B/s", "KB/s", "MB/s", "GB/s"]
    v = float(bps)
    for u in units:
        if v < 1024 or u == units[-1]:
            return f"{v:.1f} {u}"
        v /= 1024
    return f"{v:.1f} GB/s"


def human_size(n: Optional[int]) -> str:
    if n is None:
        return "未知"
    v = float(n)
    for u in ["B", "KB", "MB", "GB", "TB"]:
        if v < 1024 or u == "TB":
            return f"{v:.2f} {u}"
        v /= 1024
    return f"{v:.2f} TB"


class SpeedMeter:
    """滑动窗口速度计。"""

    def __init__(self, window: float = config.SPEED_WINDOW):
        self._window = window
        self._samples: Deque[Tuple[float, int]] = deque()

    def speed(self, total_bytes: int) -> float:
        """基于累计字节返回当前速度（字节/秒）。"""
        return self.tick(total_bytes)

    def tick(self, total_bytes: int) -> float:
        now = time.monotonic()
        self._samples.append((now, total_bytes))
        while len(self._samples) > 2 and now - self._samples[0][0] > self._window:
            self._samples.popleft()
        if len(self._samples) < 2:
            return 0.0
        t0, b0 = self._samples[0]
        t1, b1 = self._samples[-1]
        dt = t1 - t0
        if dt <= 0:
            return 0.0
        return max(0.0, (b1 - b0) / dt)


class RateLimiter:
    """令牌桶限速（可选，按任务全局生效）。"""

    def __init__(self, bytes_per_sec: Optional[float]):
        self._rate = bytes_per_sec
        self._lock = threading.Lock()
        self._next_at = time.monotonic()

    @property
    def enabled(self) -> bool:
        return bool(self._rate and self._rate > 0)

    def consume(self, n: int) -> None:
        if not self.enabled or n <= 0:
            return
        with self._lock:
            now = time.monotonic()
            need = n / float(self._rate)  # type: ignore[arg-type]
            start = max(now, self._next_at)
            self._next_at = start + need
            delay = self._next_at - now
        if delay > 0:
            time.sleep(min(delay, 0.5))


def remove_with_retry(path: str, attempts: int = 40, delay: float = 0.1) -> bool:
    """删除文件，句柄释放滞后时短暂重试；返回目标是否已不存在。

    Windows 上下载线程刚退出时文件句柄可能仍被系统短暂持有，
    单次删除失败会造成「取消了但文件还在」，因此这里做重试。
    """
    target = Path(path)
    for i in range(max(1, attempts)):
        try:
            if not target.exists():
                return True
            target.unlink()
            return True
        except OSError:
            if i + 1 >= attempts:
                return not target.exists()
            time.sleep(delay)
    return not target.exists()
