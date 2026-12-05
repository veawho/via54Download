"""任务管理器：多任务排队、并发控制、统一查询入口。

agent 侧只需要面对这一个对象（或其 HTTP / MCP 封装）。
"""
from __future__ import annotations

import os
import threading
import time
from typing import Dict, List, Optional

from . import config
from .engine import (CANCELED, COMPLETED, ERROR, PAUSED, PENDING, DownloadTask,
                     TaskSnapshot, human_size, human_speed, suggest_filename)


class TaskManager:
    def __init__(self, default_dir: Optional[str] = None,
                 max_concurrent: int = config.MAX_CONCURRENT_TASKS,
                 default_connections: int = config.DEFAULT_CONNECTIONS):
        self.default_dir = os.path.abspath(default_dir or os.getcwd())
        self.max_concurrent = max(1, int(max_concurrent))
        self.default_connections = default_connections
        self._tasks: Dict[str, DownloadTask] = {}
        self._order: List[str] = []
        self._lock = threading.RLock()
        self._sem = threading.Semaphore(self.max_concurrent)

    # ---------------- 提交 ----------------
    def submit(self, url: str, out_path: Optional[str] = None,
               connections: Optional[int] = None,
               headers: Optional[Dict[str, str]] = None,
               proxy: Optional[str] = None,
               use_system_proxy: bool = True,
               adaptive: bool = True,
               rate_limit: Optional[float] = None,
               wait: bool = False,
               timeout: Optional[float] = None) -> TaskSnapshot:
        if not out_path:
            out_path = os.path.join(self.default_dir, suggest_filename(url))
        task = DownloadTask(
            url=url,
            out_path=out_path,
            connections=connections or self.default_connections,
            headers=headers,
            proxy=proxy,
            use_system_proxy=use_system_proxy,
            adaptive=adaptive,
            rate_limit=rate_limit,
        )
        with self._lock:
            self._tasks[task.id] = task
            self._order.append(task.id)
        self._launch(task)
        if wait:
            # 用状态轮询等待终态：任务可能在信号量上排队，直接 join 线程语义不成立
            deadline = time.time() + (timeout if timeout is not None else 24 * 3600)
            while time.time() < deadline:
                if task.status in (COMPLETED, ERROR, CANCELED):
                    break
                th = getattr(task, "_thread", None)
                if task.status == PENDING and th is not None and not th.is_alive():
                    task.status = ERROR
                    task.error = "任务线程启动失败"
                    break
                time.sleep(0.1)
        return task.snapshot()

    def _launch(self, task: DownloadTask) -> None:
        """受并发信号量约束地启动任务。"""
        def runner() -> None:
            self._sem.acquire()
            try:
                task.start()
            finally:
                self._sem.release()

        threading.Thread(target=runner, name=f"run-{task.id}", daemon=True).start()

    # ---------------- 查询 ----------------
    def get(self, task_id: str) -> Optional[TaskSnapshot]:
        with self._lock:
            task = self._tasks.get(task_id)
        return task.snapshot() if task else None

    def list(self) -> List[TaskSnapshot]:
        with self._lock:
            tasks = [self._tasks[i] for i in self._order if i in self._tasks]
        return [t.snapshot() for t in tasks]

    def list_dicts(self) -> List[dict]:
        return [s.to_dict() for s in self.list()]

    def stats(self) -> dict:
        snaps = self.list()
        active = [s for s in snaps if s.status == "downloading"]
        total_speed = sum(s.speed for s in active)
        return {
            "tasks": len(snaps),
            "active": len(active),
            "total_speed": round(total_speed, 2),
            "total_speed_human": human_speed(total_speed),
            "active_connections": sum(s.active_connections for s in active),
            "max_concurrent": self.max_concurrent,
        }

    # ---------------- 控制 ----------------
    def pause(self, task_id: str) -> bool:
        with self._lock:
            task = self._tasks.get(task_id)
        return task.pause() if task else False

    def resume(self, task_id: str) -> bool:
        with self._lock:
            task = self._tasks.get(task_id)
        if not task:
            return False
        if task.status not in (PAUSED, ERROR):
            return False
        self._launch(task)
        return True

    def cancel(self, task_id: str, delete_file: bool = False) -> bool:
        with self._lock:
            task = self._tasks.get(task_id)
        return task.cancel(delete_file=delete_file) if task else False

    def remove(self, task_id: str) -> bool:
        """从列表移除（不删文件）。"""
        with self._lock:
            if task_id not in self._tasks:
                return False
            task = self._tasks.pop(task_id)
            if task_id in self._order:
                self._order.remove(task_id)
        if task.status in ("downloading", "pending"):
            task.cancel(delete_file=False)
        return True

    def wait(self, task_id: str, timeout: Optional[float] = None) -> Optional[TaskSnapshot]:
        with self._lock:
            task = self._tasks.get(task_id)
        if not task:
            return None
        task.wait(timeout)
        return task.snapshot()

    def wait_all(self, timeout: Optional[float] = None) -> List[TaskSnapshot]:
        deadline = time.time() + timeout if timeout else None
        while True:
            snaps = self.list()
            if all(s.status in (COMPLETED, ERROR, CANCELED) for s in snaps):
                return snaps
            if deadline and time.time() > deadline:
                return snaps
            time.sleep(0.3)

    def cleanup(self, remove_completed: bool = True) -> int:
        with self._lock:
            ids = [i for i, t in self._tasks.items()
                   if t.status in (COMPLETED, CANCELED) and remove_completed]
            for i in ids:
                self._tasks.pop(i, None)
                if i in self._order:
                    self._order.remove(i)
        return len(ids)


def format_progress(snap: TaskSnapshot) -> str:
    total = human_size(snap.total_size) if snap.total_size else "未知"
    pct = f"{snap.progress * 100:5.1f}%" if snap.total_size else "  --- "
    eta = f"{int(snap.eta // 60)}分{int(snap.eta % 60)}秒" if snap.eta else "--"
    return (f"[{pct}] {human_size(snap.downloaded)}/{total} "
            f"{human_speed(snap.speed)} conn={snap.active_connections} "
            f"eta={eta} status={snap.status}")
