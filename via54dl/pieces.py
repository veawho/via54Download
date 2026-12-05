"""分片位图（Piece Map）。

设计来源：aria2 的 Bitfield + PieceStorage + SegmentMan。
- 位图以 PIECE_SIZE 为粒度追踪每个分片的归属：0 空闲 / 1 下载中 / 2 已完成；
- worker 领任务时申请一段"连续空闲分片"，减少随机写；
- 慢连接或断点续传时按分片粒度回收，已落盘的整片不回退；
- 控制文件只保存"已完成区间"，体积与断点数成正比，而非与分片数成正比。
"""
from __future__ import annotations

import threading
from typing import List, Optional, Tuple


class PieceMap:
    """线程安全的分片位图。"""

    def __init__(self, total_size: int, piece_size: int):
        if total_size <= 0:
            raise ValueError("total_size 必须为正")
        self.total = int(total_size)
        self.piece_size = max(1024, int(piece_size))
        self.n = (self.total + self.piece_size - 1) // self.piece_size
        self._state = bytearray(self.n)  # 0 空闲 / 1 下载中 / 2 已完成
        self._lock = threading.Lock()
        self._free = self.n
        self._inflight = 0
        self._done = 0
        self._cursor = 0  # 轮转游标，让各 worker 领到不相邻的分片，避免同段争抢
        self._stamp = 0   # 状态变更计数，供 supervisor 判断是否有进展

    # ---------------- 领任务 ----------------
    def reserve(self, max_bytes: int) -> Optional[Tuple[int, int]]:
        """申请一段连续空闲分片，返回半开字节区间 [start, end)。"""
        want = max(1, int(max_bytes) // self.piece_size)
        with self._lock:
            if self._free <= 0:
                return None
            n = self.n
            best: Optional[Tuple[int, int]] = None  # (start_block, blocks)
            for phase in (0, 1):
                i = self._cursor % n if phase == 0 else 0
                stop = n if phase == 0 else (self._cursor % n)
                while i < stop:
                    if self._state[i] != 0:
                        i += 1
                        continue
                    j = i
                    limit = min(stop, i + want)
                    while j < limit and self._state[j] == 0:
                        j += 1
                    run = j - i
                    if best is None or run > best[1]:
                        best = (i, run)
                    if run >= want:
                        i = j
                        break
                    i = j
                if best is not None and best[1] >= want:
                    break
            if best is None:
                return None
            start_b, run = best
            for k in range(start_b, start_b + run):
                self._state[k] = 1
            self._free -= run
            self._inflight += run
            self._cursor = (start_b + run) % n
            self._stamp += 1
            start = start_b * self.piece_size
            end = min(self.total, (start_b + run) * self.piece_size)
            return start, end

    # ---------------- 结果回收 ----------------
    def complete(self, start: int, end: int) -> int:
        """[start,end) 标记为已完成，返回新完成字节数。"""
        if end <= start:
            return 0
        b0 = start // self.piece_size
        b1 = min(self.n, (end + self.piece_size - 1) // self.piece_size)
        newly = 0
        with self._lock:
            for k in range(b0, b1):
                st = self._state[k]
                if st == 2:
                    continue
                if st == 1:
                    self._inflight -= 1
                elif st == 0:
                    self._free -= 1
                self._state[k] = 2
                self._done += 1
                newly += min(self.piece_size, self.total - k * self.piece_size)
            self._stamp += 1
        return newly

    def release(self, start: int, end: int) -> None:
        """[start,end) 中仍在下载中的分片退回空闲，供其他 worker 重领。"""
        if end <= start:
            return
        b0 = start // self.piece_size
        b1 = min(self.n, (end + self.piece_size - 1) // self.piece_size)
        with self._lock:
            for k in range(b0, b1):
                if self._state[k] == 1:
                    self._state[k] = 0
                    self._inflight -= 1
                    self._free += 1
            self._stamp += 1

    def abort_prefix(self, start: int, written_end: int, end: int) -> int:
        """中断时结算：已完整落盘的前缀置完成，其余退回空闲。

        written_end 必须是"已确认写入文件"的字节位置；按分片对齐截断。
        """
        aligned = start + ((max(start, written_end) - start) // self.piece_size) * self.piece_size
        newly = self.complete(start, aligned)
        self.release(aligned, end)
        return newly

    # ---------------- 查询 ----------------
    @property
    def done_bytes(self) -> int:
        with self._lock:
            return self._done * self.piece_size if self._done < self.n else self.total

    @property
    def free_bytes(self) -> int:
        with self._lock:
            return self._free * self.piece_size

    @property
    def inflight_bytes(self) -> int:
        with self._lock:
            return self._inflight * self.piece_size

    @property
    def stamp(self) -> int:
        return self._stamp

    def is_complete(self) -> bool:
        with self._lock:
            return self._free == 0 and self._inflight == 0

    def progress_bytes(self) -> int:
        """已完成 (含按分片对齐的部分进度由引擎在回调时补充)。"""
        with self._lock:
            done = self._done * self.piece_size
        return min(self.total, done)

    # ---------------- 持久化 ----------------
    def done_runs(self) -> List[List[int]]:
        """压缩成字节区间列表，用于控制文件。"""
        runs: List[List[int]] = []
        with self._lock:
            state = bytes(self._state)
        i = 0
        n = self.n
        while i < n:
            if state[i] != 2:
                i += 1
                continue
            j = i
            while j < n and state[j] == 2:
                j += 1
            runs.append([i * self.piece_size, min(self.total, j * self.piece_size)])
            i = j
        return runs

    def load_runs(self, runs: List[List[int]]) -> int:
        """从控制文件恢复已完成区间，返回恢复字节数。"""
        total = 0
        for item in runs:
            try:
                s, e = int(item[0]), int(item[1])
            except (TypeError, IndexError, ValueError):
                continue
            s = max(0, min(self.total, s))
            e = max(s, min(self.total, e))
            total += self.complete(s, e)
        return total
