"""任务管理器：多任务排队、并发控制、统一查询入口。

agent 侧只需要面对这一个对象（或其 HTTP / MCP 封装）。
"""
from __future__ import annotations
import logging as _dl_logging
_dl_logger = _dl_logging.getLogger(__name__)

import os
import queue
import threading
import time
from typing import Any, Dict, List, Optional

from . import config
from .btengine import BittorrentTask, is_torrent_source
from .ed2kengine import Ed2kTask
from .ed2klink import is_ed2k_source
from .hlsengine import HlsTask, is_hls_source, normalize_hls_filename
from .metalink import MetalinkError, is_metalink_source, parse_metalink
from .engine import (CANCELED, COMPLETED, ERROR, PAUSED, PENDING,
                     STARTABLE_STATES, DownloadTask, TaskSnapshot, human_size,
                     human_speed, suggest_filename)


class _ConcurrencyGate:
    """可动态调整上限的并发闸门。

    ``threading.Semaphore`` 的上限在创建时就固定了，设置面板改动「同时下载任务数」
    时无法生效；这里用条件变量自己实现，支持运行期提升/降低上限，排队中的任务会
    在放行时立即按新上限执行。
    """

    def __init__(self, limit: int = 1):
        self._limit = max(1, int(limit))
        self._active = 0
        self._cond = threading.Condition()

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def active(self) -> int:
        with self._cond:
            return self._active

    def set_limit(self, limit: int) -> int:
        limit = max(1, int(limit))
        with self._cond:
            self._limit = limit
            if limit > self._active:
                self._cond.notify_all()
        return self._limit

    def acquire(self, blocking: bool = True, timeout: Optional[float] = None) -> bool:
        with self._cond:
            if blocking and timeout is None:
                while self._active >= self._limit:
                    self._cond.wait()
                self._active += 1
                return True
            deadline = None if timeout is None else time.time() + timeout
            while self._active >= self._limit:
                if not blocking:
                    return False
                remaining = None if deadline is None else deadline - time.time()
                if remaining is not None and remaining <= 0:
                    return False
                self._cond.wait(remaining)
            self._active += 1
            return True

    def release(self) -> None:
        with self._cond:
            if self._active > 0:
                self._active -= 1
            self._cond.notify_all()

    def __enter__(self) -> "_ConcurrencyGate":
        self.acquire()
        return self

    def __exit__(self, *_exc: Any) -> bool:
        self.release()
        return False


class TaskManager:
    def __init__(self, default_dir: Optional[str] = None,
                 max_concurrent: int = config.MAX_CONCURRENT_TASKS,
                 default_connections: int = config.DEFAULT_CONNECTIONS):
        self.default_dir = os.path.abspath(default_dir or os.getcwd())
        try:
            os.makedirs(self.default_dir, exist_ok=True)
        except OSError as exc:
            _dl_logger.debug("ignored: %s", exc)
        self.max_concurrent = max(1, int(max_concurrent))
        self.default_connections = default_connections
        self._tasks: Dict[str, DownloadTask] = {}
        self._order: List[str] = []
        self._lock = threading.RLock()
        self._sem = _ConcurrencyGate(self.max_concurrent)
        self._subs: List["queue.Queue"] = []

    # ---------------- 进度事件总线 ----------------
    def subscribe(self) -> "queue.Queue":
        """订阅进度事件；调用方负责消费并在结束时 unsubscribe。"""
        q: "queue.Queue" = queue.Queue(maxsize=256)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: "queue.Queue") -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def _publish(self, snap: TaskSnapshot, event: str = "progress") -> None:
        payload = {"event": event, "task": snap.to_dict(), "stats": self.stats()}
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(payload)
            except queue.Full:
                # 订阅方消费过慢：丢弃最旧事件，保证总线不拖慢下载线程
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except (queue.Empty, queue.Full) as exc:
                    _dl_logger.debug("ignored: %s", exc)

    def _on_task_progress(self, snap: TaskSnapshot) -> None:
        self._publish(snap)

    # ---------------- 提交 ----------------
    def submit(self, url: str, out_path: Optional[str] = None,
               connections: Optional[int] = None,
               headers: Optional[Dict[str, str]] = None,
               proxy: Optional[str] = None,
               use_system_proxy: bool = True,
               adaptive: bool = True,
               rate_limit: Optional[float] = None,
               wait: bool = False,
               timeout: Optional[float] = None,
               peer_hint: Optional[List[str]] = None,
               verify_existing: bool = True,
               seed_time: Optional[float] = None,
               use_dht: Optional[bool] = None,
               upload_rate: Optional[float] = None,
               upload_enabled: Optional[bool] = None,
               ed2k_servers: Optional[List[str]] = None,
               mime: str = "",
               reject_html: bool = False) -> TaskSnapshot:
        extra_sources: Optional[List[str]] = None
        verify_sha256: Optional[str] = None
        # Metalink：解析镜像清单，交给 HTTP 多连接引擎做多源聚合
        if is_metalink_source(url):
            from .metalink import load_metalink
            ml = load_metalink(url)
            extra_sources = list(ml.urls[1:])
            verify_sha256 = ml.sha256
            if not out_path:
                out_path = os.path.join(self.default_dir, ml.filename or "metalink.bin")
            url = ml.urls[0]
        # ed2k：链接自带 sources，或由 eDonkey/eMule 服务器取源
        if is_ed2k_source(url):
            out_dir = out_path or self.default_dir
            if out_dir and not os.path.isdir(out_dir) and os.path.splitext(out_dir)[1]:
                out_dir = os.path.dirname(os.path.abspath(out_dir)) or self.default_dir
            try:
                os.makedirs(out_dir, exist_ok=True)
            except OSError as exc:
                _dl_logger.debug("ignored: %s", exc)
            task = Ed2kTask(
                source=url,
                out_dir=out_dir,
                servers=list(ed2k_servers or config.ED2K_SERVERS),
                peer_hint=peer_hint,
                max_peers=connections or config.ED2K_MAX_PEERS,
                connect_timeout=config.ED2K_PEER_TIMEOUT,
                sys_timeout=config.ED2K_SERVER_TIMEOUT,
                proxy=proxy,
                rate_limit=rate_limit,
                verify_existing=verify_existing,
                on_progress=self._on_task_progress,
            )
        # BT / 磁力走独立任务实现，其余走 HTTP 多连接引擎
        elif is_torrent_source(url):
            out_dir = out_path or self.default_dir
            # BT 的 out_path 语义是目录；若误传了带扩展名的文件名，退化到其父目录
            if out_dir and not os.path.isdir(out_dir) and os.path.splitext(out_dir)[1]:
                out_dir = os.path.dirname(os.path.abspath(out_dir)) or self.default_dir
            try:
                os.makedirs(out_dir, exist_ok=True)
            except OSError as exc:
                _dl_logger.debug("ignored: %s", exc)
            task = BittorrentTask(
                source=url,
                out_dir=out_dir,
                max_peers=connections or config.BT_MAX_PEERS,
                peer_hint=peer_hint,
                proxy=proxy,
                use_system_proxy=use_system_proxy,
                rate_limit=rate_limit,          # 单位统一为字节/秒
                verify_existing=verify_existing,
                seed_time=config.BT_SEED_TIME if seed_time is None else max(0.0, seed_time),
                use_dht=config.BT_DHT_ENABLED if use_dht is None else bool(use_dht),
                upload_rate=config.BT_UPLOAD_RATE if upload_rate is None else max(0.0, upload_rate),
                upload_enabled=(config.BT_UPLOAD_ENABLED if upload_enabled is None
                                else bool(upload_enabled)),
                on_progress=self._on_task_progress,
            )
        elif is_hls_source(url, mime):
            if not out_path:
                base_name = normalize_hls_filename(suggest_filename(url))
                out_path = os.path.join(self.default_dir, base_name)
            elif os.path.isdir(out_path) or str(out_path).endswith(("/", "\\")):
                base_name = normalize_hls_filename(suggest_filename(url))
                out_path = os.path.join(out_path, base_name)
            elif os.path.splitext(out_path)[1].lower() in (".m3u8", ".m3u"):
                out_path = os.path.join(
                    os.path.dirname(os.path.abspath(out_path)),
                    normalize_hls_filename(os.path.basename(out_path)),
                )
            try:
                os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
            except OSError as exc:
                _dl_logger.debug("ignored: %s", exc)
            task = HlsTask(
                url=url,
                out_path=out_path,
                connections=connections or self.default_connections,
                headers=headers,
                proxy=proxy,
                use_system_proxy=use_system_proxy,
                rate_limit=rate_limit,
                verify_existing=verify_existing,
                on_progress=self._on_task_progress,
            )
        else:
            if not out_path:
                out_path = os.path.join(self.default_dir, suggest_filename(url))
            if os.path.isdir(out_path) or str(out_path).endswith(("/", "\\")):
                # 传目录时按 URL 推断文件名
                out_path = os.path.join(out_path, suggest_filename(url))
            try:
                os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
            except OSError as exc:
                _dl_logger.debug("ignored: %s", exc)
            task = DownloadTask(
                url=url,
                out_path=out_path,
                connections=connections or self.default_connections,
                headers=headers,
                proxy=proxy,
                use_system_proxy=use_system_proxy,
                adaptive=adaptive,
                rate_limit=rate_limit,
                sources=extra_sources,
                verify_sha256=verify_sha256,
                on_progress=self._on_task_progress,
                reject_html=reject_html,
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

    def _launch(self, task: DownloadTask) -> threading.Event:
        """受并发信号量约束地启动任务。

        返回一个「start() 已被调用」的信号：调用方（如 resume）据此等一小会儿再
        取快照，避免刚点恢复就拍到旧的 paused/error 状态。
        """
        started = threading.Event()

        def runner() -> None:
            self._sem.acquire()
            try:
                task.start()
            finally:
                started.set()
                self._sem.release()

        threading.Thread(target=runner, name=f"run-{task.id}", daemon=True).start()
        return started

    def set_max_concurrent(self, value: int) -> int:
        """运行期调整「同时下载任务数」上限，排队中的任务立即按新上限放行。"""
        with self._lock:
            limit = max(1, min(64, int(value)))
            self.max_concurrent = limit
            self._sem.set_limit(limit)
        return limit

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
        if task is None:
            return False
        # 引擎的 pause() 返回的是「当前状态字符串」而不是布尔。对已完成/已失败/
        # 已取消的任务，它返回 "completed"/"error"/"canceled" 这类非空串，
        # 直接当布尔用会把「没暂停成功」报成成功，还广播一条假的 paused 事件。
        if task.pause() != PAUSED:
            return False
        self._publish(task.snapshot(), event="paused")
        return True

    def resume(self, task_id: str) -> bool:
        with self._lock:
            task = self._tasks.get(task_id)
        if task is None:
            return False
        # 只有引擎 start() 真的会接受的状态才放行，否则会出现「返回已恢复、
        # 任务其实一动不动」的假成功（旧实现在 ERROR 态就是这样）。
        if task.status not in STARTABLE_STATES:
            return False
        # 上一个下载线程可能还在收尾（刚暂停/刚失败的窗口期）。此时直接 start
        # 会另起一个线程，同一个任务两条线程写同一个文件，进度与分片位图都会乱。
        thread = getattr(task, "_thread", None)
        if thread is not None and thread.is_alive():
            thread.join(3.0)
            if thread.is_alive():
                return False
        started = self._launch(task)
        started.wait(2.0)          # 闸门排队时不会等到，快照如实反映排队态
        self._publish(task.snapshot(), event="resumed")
        return True

    def cancel(self, task_id: str, delete_file: bool = False) -> bool:
        with self._lock:
            task = self._tasks.get(task_id)
        ok = task.cancel(delete_file=delete_file) if task else False
        if ok:
            self._publish(task.snapshot(), event="canceled")
        return ok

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
        self._publish(task.snapshot(), event="removed")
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
