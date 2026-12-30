"""via54Download 下载引擎。

相对 via54dl 原型（v1）的实质升级：
1. 固定连接数 → AIMD 自适应并发（小步起步、增益验证、饱和回退、429 乘性退避）；
2. 段区间池 → 64KB 分片位图（PieceMap），支持任意粒度续传与慢块回收；
3. 单源 → 多源镜像聚合（同长度校验 + 加权调度 + 失败冷却）；
4. 新增僵死块检测（15s 无进展即回收重派）、写盘后可选 SHA256 校验、
   per-host 并发上限学习（下次不再撞 429）；
5. 控制文件 v2：保存已完成区间 + 源列表 + 分片粒度，跨进程续传更可靠。

对外契约保持与 v1 一致（manager / api_server / mcp_server / cli 无需改动即可用）。
"""
from __future__ import annotations
import logging as _dl_logging
_dl_logger = _dl_logging.getLogger(__name__)

import hashlib
import json
import math
import os
import random
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse

from . import config
from .adaptive import ConcurrencyController, HostLimitStore, ScaleGate
from .httpclient import (DownloadError, FatalHTTPError, Fetcher, ProbeInfo,
                         RangeNotSupported, RetryableError)
from .netutil import ProxySpec, resolve_proxy
from .pieces import PieceMap
from .sources import Source, SourcePool
from .util import RateLimiter, SpeedMeter, human_size, human_speed, remove_with_retry

# ---------------- 任务状态 ----------------
PENDING = "pending"
DOWNLOADING = "downloading"
PAUSED = "paused"
COMPLETED = "completed"
ERROR = "error"
CANCELED = "canceled"

_ACTIVE = (DOWNLOADING, PAUSED)
# 允许 start() 从这些状态推进到 DOWNLOADING。ERROR 也在内：失败任务若已落盘
# 控制文件/分片数据，重启后 _load_control() 会接着续传，和「暂停再恢复」同一条路径。
STARTABLE_STATES = (PENDING, PAUSED, ERROR)
# 这些 Content-Type 说明拿到的是网页而不是资源本体
_HTML_CONTENT_TYPES = ("text/html", "application/xhtml+xml")


# ---------------- 快照 ----------------
@dataclass
class TaskSnapshot:
    id: str
    url: str
    out_path: str
    total_size: Optional[int]
    downloaded: int
    status: str
    speed: float
    connections: int
    active_connections: int
    eta: Optional[float]
    error: Optional[str]
    created_at: float
    updated_at: float
    elapsed: float
    range_supported: Optional[bool]
    proxy: Optional[str]
    # v2 扩展
    mode: str = "multi"
    sources: List[dict] = field(default_factory=list)
    adaptive: dict = field(default_factory=dict)
    pieces_done: int = 0
    sha256: Optional[str] = None
    sha256_match: Optional[bool] = None
    # v2.1 扩展：BT 通道
    protocol: str = "http"
    peers: int = 0
    info_hash: Optional[str] = None

    @property
    def progress(self) -> float:
        if not self.total_size:
            return 0.0
        return max(0.0, min(1.0, self.downloaded / self.total_size))

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "url": self.url,
            "out_path": self.out_path,
            "total_size": self.total_size,
            "downloaded": self.downloaded,
            "progress": round(self.progress, 4),
            "status": self.status,
            "speed": round(self.speed, 2),
            "speed_human": human_speed(self.speed),
            "size_human": human_size(self.downloaded) + " / " + human_size(self.total_size),
            "connections": self.connections,
            "active_connections": self.active_connections,
            "eta": self.eta,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "elapsed": round(self.elapsed, 2),
            "range_supported": self.range_supported,
            "proxy": self.proxy,
            "mode": self.mode,
            "sources": self.sources,
            "adaptive": self.adaptive,
            "pieces_done": self.pieces_done,
            "sha256": self.sha256,
            "sha256_match": self.sha256_match,
            "protocol": self.protocol,
            "peers": self.peers,
            "info_hash": self.info_hash,
        }


def suggest_filename(url: str, fallback: str = "download.bin") -> str:
    """从 URL 推导安全文件名。"""
    try:
        path = urlparse(url).path
    except ValueError:
        return fallback
    name = unquote(os.path.basename(path.rstrip("/")))
    bad = '<>:"/\\|?*'
    name = "".join(ch for ch in name if ch not in bad and ord(ch) >= 32).strip(". ")
    if not name:
        return fallback
    return name[:180]


class _FileWriter:
    """按偏移写入的线程安全文件句柄。"""

    def __init__(self, path: str, total: Optional[int]):
        self.path = path
        self._lock = threading.Lock()
        self._closed = False
        self._fh = open(path, "r+b" if os.path.exists(path) else "w+b")
        if total:
            try:
                if self._fh.seek(0, os.SEEK_END) < total:
                    self._fh.truncate(total)
            except OSError as exc:
                _dl_logger.debug("ignored: %s", exc)

    def write_at(self, offset: int, data: bytes) -> bool:
        with self._lock:
            if self._closed:
                return False
            self._fh.seek(offset)
            self._fh.write(data)
            return True

    def sync(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._fh.flush()
            except (OSError, ValueError) as exc:
                _dl_logger.debug("ignored: %s", exc)

    def truncate(self, size: int) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._fh.truncate(size)
            except (OSError, ValueError) as exc:
                _dl_logger.debug("ignored: %s", exc)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._fh.flush()
                self._fh.close()
            except (OSError, ValueError) as exc:
                _dl_logger.debug("ignored: %s", exc)

    def __del__(self) -> None:  # pragma: no cover - 兜底释放
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass


# ---------------- 下载任务 ----------------
class DownloadTask:
    """一个下载任务：探测 → 建源池 → 自适应多连接下载 → 续传/校验。"""

    def __init__(self, url: str, out_path: str,
                 connections: int = config.DEFAULT_CONNECTIONS,
                 headers: Optional[Dict[str, str]] = None,
                 proxy: Optional[str] = None,
                 use_system_proxy: bool = True,
                 adaptive: bool = config.ADAPTIVE_ENABLED,
                 rate_limit: Optional[float] = None,
                 resume_control: Optional[str] = None,
                 task_id: Optional[str] = None,
                 sources: Optional[List[str]] = None,
                 verify_sha256: Optional[str] = None,
                 piece_size: int = config.PIECE_SIZE,
                 on_progress: Optional[Callable[["TaskSnapshot"], None]] = None,
                 reject_html: bool = False):
        self.id = task_id or f"dl_{int(time.time() * 1000)}_{random.randint(1000, 9999)}"
        self.url = url
        self.extra_sources = list(sources or [])
        self.out_path = os.path.abspath(out_path)
        self.requested_connections = max(config.MIN_CONNECTIONS,
                                         min(config.MAX_CONNECTIONS, int(connections)))
        self.headers = dict(headers or {})
        self.proxy = proxy
        self.use_system_proxy = use_system_proxy
        self.proxy_spec: Optional[ProxySpec] = resolve_proxy(url, proxy, use_system_proxy)
        self.adaptive_enabled = bool(adaptive)
        self.rate_limit = rate_limit
        self.verify_sha256 = (verify_sha256 or "").lower() or None
        self.piece_size = piece_size
        self.on_progress = on_progress
        # 浏览器接管（handoff）场景：调用方声称要的是二进制资源，若服务端实际
        # 返回 HTML，通常是登录页/权限页/防盗链提示，不能当成品落盘。
        self.reject_html = bool(reject_html)

        self.ctl_path = resume_control or (self.out_path + ".via54ctl")
        self.status = PENDING
        self.error: Optional[str] = None
        self.total_size: Optional[int] = None
        self.range_supported: Optional[bool] = None
        self.final_url = url
        self.downloaded = 0
        self.mode = "multi"
        self.sha256: Optional[str] = None
        self.sha256_match: Optional[bool] = None

        self.created_at = time.time()
        self.updated_at = self.created_at
        self._t0: Optional[float] = None
        self._t_end: Optional[float] = None

        self._pieces: Optional[PieceMap] = None
        self._pool: Optional[SourcePool] = None
        self._writer: Optional[_FileWriter] = None
        self._meter = SpeedMeter(config.SPEED_WINDOW)
        self._limiter = RateLimiter(rate_limit)
        self._gate: Optional[ScaleGate] = None
        self._ctl: Optional[ConcurrencyController] = None
        self._host = ""
        self._host_store = HostLimitStore()

        self._thread: Optional[threading.Thread] = None
        self._supervisor: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._pause_req = threading.Event()
        self._completed_chunks: Dict[int, Tuple[int, float, int, float]] = {}
        # cid -> (start, last_progress_ts, bytes_in_chunk, end)
        self._abort: Dict[int, bool] = {}
        self._cid_seq = 0
        self._lock = threading.RLock()
        self._bytes_total = 0
        self._active_workers = 0
        self._fetchers: Dict[Tuple[int, str], Fetcher] = {}
        self._fatal: Optional[str] = None
        self._need_single = False
        self._last_throttle_status: int = 0
        # 取消时要求清理产物；若取消瞬间线程尚未退出，由线程收尾时补删
        self._delete_on_cancel = False

    # ---------------- 生命周期 ----------------
    def set_progress_callback(
            self, cb: Optional[Callable[["TaskSnapshot"], None]]) -> None:
        """运行期替换进度回调（CLI 拿到任务后挂实时进度条用）。"""
        self.on_progress = cb

    def close(self) -> None:
        """释放底层文件句柄（幂等）。"""
        writer = self._writer
        if writer is None:
            return
        try:
            writer.sync()
        except (OSError, ValueError, AttributeError) as exc:
            _dl_logger.debug("ignored: %s", exc)
        writer.close()
        self._writer = None

    def start(self, wait: bool = False, timeout: Optional[float] = None) -> "DownloadTask":
        with self._lock:
            if self.status not in STARTABLE_STATES:
                return self
            self._stop.clear()
            self._pause_req.clear()
            # 从失败态重启：必须清掉上一轮的失败原因与退化标记，否则新一轮探测
            # 正常也会被旧的 _need_single 拖回单连接，快照里还挂着早已过期的报错。
            self._fatal = None
            self.error = None
            self._need_single = False
            self._abort.clear()
            self.status = DOWNLOADING
            self._t0 = self._t0 or time.time()
            self._t_end = None
            self._thread = threading.Thread(target=self._run_guarded, name=f"dl-{self.id}",
                                            daemon=True)
            self._thread.start()
        if wait:
            self.wait(timeout)
        return self

    def wait(self, timeout: Optional[float] = None) -> str:
        th = self._thread
        if th is not None:
            th.join(timeout)
        return self.status

    def pause(self) -> str:
        with self._lock:
            if self.status == DOWNLOADING:
                self._pause_req.set()
                self.status = PAUSED
        return self.status

    def resume(self) -> str:
        with self._lock:
            if self.status == PAUSED:
                self._pause_req.clear()
                self.status = DOWNLOADING
                self._stop.clear()
                if self._thread is None or not self._thread.is_alive():
                    self._thread = threading.Thread(target=self._run_guarded,
                                                    name=f"dl-{self.id}", daemon=True)
                    self._thread.start()
        return self.status

    def cancel(self, delete_file: bool = False) -> str:
        with self._lock:
            self._stop.set()
            if self._gate is not None:
                self._gate.stop()
            self.status = CANCELED
            self._t_end = time.time()
            self._delete_on_cancel = bool(delete_file and self.out_path)
        self._close_fetchers()
        # 等下载线程收尾释放文件句柄，避免 Windows 下删除被占用
        thread = self._thread
        still_running = False
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(3.0)
            still_running = thread.is_alive()
        # supervisor 也可能在同一时刻落盘控制文件，先等它退出再删，避免文件被重建
        sup = self._supervisor
        if sup is not None and sup.is_alive() and sup is not threading.current_thread():
            sup.join(2.0)
        if self.status == CANCELED:
            self.close()      # 兜底：线程未在窗口内收尾时由调用方释放句柄
        self._save_control()
        if self._delete_on_cancel:
            removed = remove_with_retry(self.out_path)
            if not removed and thread is not None and thread.is_alive():
                # 下载线程还没真正退出时文件句柄仍被占用：等它收尾后再删一次
                thread.join(5.0)
                removed = remove_with_retry(self.out_path)
                if not removed and thread.is_alive():
                    thread.join(5.0)
                    removed = remove_with_retry(self.out_path, attempts=20, delay=0.2)
            remove_with_retry(self.ctl_path)
            # 注意：这里不清除 _delete_on_cancel。线程可能刚好晚于本次删除才创建
            # 输出文件（写入路径的打开动作为延迟发生的），保留标记让 _run_guarded
            # 的 finally 再兜底删一次，避免「取消后文件又被重建」。
        return self.status

    def _open_writer(self, total_size: Optional[int]):
        """在锁内完成「取消判定 + 打开输出文件」。

        取消与创建输出文件必须互斥：否则 cancel(delete_file=True) 删完文件后，
        下载线程仍可能把文件重新创建出来（Windows/任意平台上都会表现为残留）。
        """
        with self._lock:
            if self._stop.is_set() or self.status == CANCELED:
                return None
            writer = _FileWriter(self.out_path, total_size)
            self._writer = writer
            return writer

    # ---------------- 主流程 ----------------
    def _run_guarded(self) -> None:
        try:
            self._run()
        except (DownloadError, OSError, ValueError) as exc:
            with self._lock:
                if self.status != CANCELED:
                    self.status = ERROR
                    # 兜底：个别 OSError/ValueError 的 str() 为空，
                    # 直接写空串会让用户只看到「失败」却没有任何原因。
                    self.error = str(exc) or type(exc).__name__
                    self._t_end = time.time()
        except Exception as exc:  # pragma: no cover - 兜底不吞栈
            with self._lock:
                self.status = ERROR
                self.error = f"{type(exc).__name__}: {exc}"
                self._t_end = time.time()
        finally:
            # 终态/暂停态下由任务自行释放句柄，防止长期持有文件
            if self._writer is not None and self.status != DOWNLOADING:
                self.close()
            # 取消时线程若晚于 cancel() 的等待窗口退出，由收尾阶段补删产物
            if self._stop.is_set() and self._delete_on_cancel:
                self.close()
                if self.out_path:
                    remove_with_retry(self.out_path)
                if self.ctl_path:
                    remove_with_retry(self.ctl_path)
                self._delete_on_cancel = False

    def _probe_with_retry(self, proxy) -> Optional[ProbeInfo]:
        """探测主源，遇到可重试错误或瞬时网络故障时退避重试。

        本地/远端服务在瞬时高负载下可能短暂拒绝连接，这并不代表链接失效；
        直接判 ERROR 会让用户看到无故失败。取消时返回 None。
        """
        attempts = 0
        while True:
            if self._stop.is_set():
                return None
            fetcher = Fetcher(self.url, self.headers, proxy)
            try:
                info = fetcher.probe()
            except (RetryableError, OSError) as exc:
                attempts += 1
                if attempts >= max(4, config.MAX_RETRIES):
                    raise
                delay = min(config.RETRY_BACKOFF_CAP,
                            config.RETRY_BACKOFF_BASE * (2 ** min(attempts, 6)))
                time.sleep(delay + random.uniform(0, 0.2))
                if self._stop.is_set():
                    return None
                self.error = f"探测重试中（{attempts}）：{exc}"
                continue
            finally:
                fetcher.close()
            return info

    def _run(self) -> None:
        if self._stop.is_set():
            return
        proxy = self.proxy_spec

        # 1) 探测主源（瞬时网络/服务端错误退避重试，不直接判任务失败）
        info = self._probe_with_retry(proxy)
        if info is None:      # 已取消
            return
        self._apply_probe(info)
        if self._stop.is_set():
            return

        # 1.5) 声明要二进制资源却拿到 HTML：登录页 / 权限页 / 防盗链提示
        self._reject_unexpected_html(info)

        # 2) 单连接退化路径
        if not info.range_supported or not self.total_size or self.total_size < config.MIN_SPLIT_SIZE:
            self.mode = "single"
            self._run_single(proxy)
            return

        # 3) 多源池
        self._pool = SourcePool([self.url] + self.extra_sources, self.headers, proxy)
        primary = self._pool.probe(primary_info=info)
        self._host = primary.host
        if self._pool.healthy_count() < 1:
            self.mode = "single"
            self._run_single(proxy)
            return

        # 4) 分片位图 + 续传
        self._pieces = PieceMap(self.total_size, self.piece_size)
        resumed = self._load_control()
        self.downloaded = self._pieces.progress_bytes()
        self._bytes_total = self.downloaded
        if self._pieces.is_complete():
            self._finalize(resumed=resumed)
            return

        # 5) 目标文件（续传/重跑时先释放旧句柄）
        if self._stop.is_set():
            return
        if self._writer is not None:
            self._writer.close()
            self._writer = None
        if self._open_writer(self.total_size) is None:
            return

        # 6) 并发控制器
        ceiling = self.requested_connections
        if config.HOST_LIMIT_ENABLED and self._host:
            ceiling = self._host_store.ceiling(self._host, ceiling)
        self._ctl = ConcurrencyController(max_limit=ceiling, enabled=self.adaptive_enabled)
        self._gate = ScaleGate(self._ctl.limit)

        # 7) worker + supervisor
        worker_count = min(config.MAX_CONNECTIONS, max(ceiling, self._ctl.limit))
        workers = [threading.Thread(target=self._worker_loop, args=(i, proxy),
                                    name=f"w{i}-{self.id}", daemon=True)
                   for i in range(worker_count)]
        for w in workers:
            w.start()
        self._supervisor = threading.Thread(target=self._supervise, name=f"sup-{self.id}",
                                            daemon=True)
        self._supervisor.start()

        for w in workers:
            w.join()
        self._stop.set()
        if self._gate is not None:
            self._gate.stop()
        if self._supervisor is not None:
            self._supervisor.join(2.0)

        # 8) 收尾
        if self.status == CANCELED:
            self._save_control()
            if self._writer is not None:
                self._writer.close()
                self._writer = None
            return
        if self._pause_req.is_set():
            self._save_control()
            self._close_fetchers()
            if self._writer is not None:
                self._writer.sync()
                self._writer.close()
                self._writer = None
            return
        if self._fatal:
            self._save_control()
            raise DownloadError(self._fatal)

        # 服务端实际不支持 Range：回退单连接（清掉分片控制文件，避免脏续传）
        if self._need_single:
            if self._writer is not None:
                self._writer.close()
                self._writer = None
            try:
                if os.path.exists(self.ctl_path):
                    os.remove(self.ctl_path)
            except OSError as exc:
                _dl_logger.debug("ignored: %s", exc)
            self.mode = "single"
            self.range_supported = False
            self._run_single(proxy)
            return

        self._save_control()
        self._finalize(resumed=resumed)

    def _apply_probe(self, info: ProbeInfo) -> None:
        self.total_size = info.total_size or None
        self.range_supported = bool(info.range_supported)
        self.final_url = info.url or self.url
        try:
            self._host = urlparse(self.final_url).hostname or ""
        except ValueError:
            self._host = ""

    def _reject_unexpected_html(self, info: ProbeInfo) -> None:
        """浏览器接管场景的兜底：把「登录页当成品」挡在写盘之前。

        服务端把请求 302 到登录页/验证页时，最终响应依旧是 200 + text/html，
        引擎会照着下载，最后把几 KB 的登录页写进 .mp4 并标记 completed —— 调用方
        拿到「已完成」却是个假文件。调用方声明要的是二进制资源时，这里判成失败。
        Content-Type 缺失时不判定：宁可后续在内容上出问题，也不误杀正常资源。
        """
        if not self.reject_html:
            return
        ctype = (info.content_type or "").split(";", 1)[0].strip().lower()
        if ctype not in _HTML_CONTENT_TYPES:
            return
        raise DownloadError(
            f"服务端返回的是网页而不是资源（Content-Type: {ctype}）：通常是登录态失效、"
            f"需要人机验证或防盗链拦截。已中止，避免把网页正文存成下载文件。"
            f"最终 URL: {info.url}"
        )

    # ---------------- 单连接 ----------------
    def _run_single(self, proxy: Optional[ProxySpec]) -> None:
        if self._stop.is_set():
            return
        writer = self._open_writer(None)
        if writer is None:
            return
        fetcher = Fetcher(self.url, self.headers, proxy)
        offset = 0
        self._t_last = time.monotonic()
        try:
            for chunk in fetcher.iter_full():
                if self._stop.is_set() or self._pause_req.is_set():
                    break
                if not chunk:
                    continue
                writer.write_at(offset, chunk)
                offset += len(chunk)
                self._bytes_total = offset
                self.downloaded = offset
                self.updated_at = time.time()
                self._limiter.consume(len(chunk))
        finally:
            fetcher.close()
            writer.sync()
            self.total_size = self.total_size or offset
        if self._stop.is_set():
            return
        if self._pause_req.is_set():
            return
        self._finalize(resumed=False, size_hint=offset)

    # ---------------- worker ----------------
    def _worker_loop(self, index: int, proxy: Optional[ProxySpec]) -> None:
        assert self._pieces is not None and self._gate is not None and self._pool is not None
        attempts = 0
        while not self._stop.is_set():
            if self._pause_req.is_set():
                break
            if not self._gate.acquire():
                if self._stop.is_set():
                    return
                continue
            try:
                if self._pause_req.is_set() or self._stop.is_set():
                    return
                span = self._pieces.reserve(self._chunk_size())
                if span is None:
                    if self._pieces.is_complete():
                        return
                    time.sleep(0.05)
                    continue
                start, end = span
                ok, err, retryable, retry_after = self._fetch_span(start, end, proxy, index)
                if ok:
                    attempts = 0
                    continue
                self._pieces.release(start, end)
                attempts += 1
                if not retryable:
                    with self._lock:
                        self._fatal = err or "致命错误"
                    self._stop.set()
                    self._gate.stop()
                    return
                if self._ctl is not None and retry_after >= 0:
                    self._ctl.on_throttle(status=self._last_throttle_status or None,
                                          retry_after=retry_after, host=self._host)
                if attempts >= config.MAX_RETRIES:
                    with self._lock:
                        self._fatal = err or "重试耗尽"
                    self._stop.set()
                    self._gate.stop()
                    return
                delay = min(config.RETRY_BACKOFF_CAP,
                            config.RETRY_BACKOFF_BASE * (2 ** min(attempts, 6)))
                time.sleep(delay + random.uniform(0, 0.2))
            finally:
                self._gate.release()

    def _chunk_size(self) -> int:
        assert self._pieces is not None
        limit = self._gate.limit if self._gate is not None else self.requested_connections
        target = max(1, self._pieces.total // (max(1, limit) * config.CHUNKS_PER_CONNECTION))
        return int(max(config.MIN_CHUNK, min(config.MAX_CHUNK, target)))

    def _fetch_span(self, start: int, end: int, proxy: Optional[ProxySpec],
                    worker: int = 0) -> Tuple[bool, str, bool, float]:
        """下载一个分片；成功返回 (True,...)，失败返回错误与是否可重试。"""
        assert self._pool is not None and self._pieces is not None
        src: Optional[Source] = self._pool.pick()
        if src is None:
            return False, "无可用源", True, 0.0
        cid = self._next_cid()
        with self._lock:
            self._completed_chunks[cid] = (start, time.monotonic(), 0, end)
            self._abort[cid] = False
        deadline_start = time.monotonic()
        written = 0
        writer = self._writer
        if writer is None:
            self._settle_abort(cid, start, written, end)
            return False, "写入句柄已关闭", True, 0.0
        try:
            fetcher = self._fetcher_for(src, proxy, worker)
            for data in fetcher.iter_range(start, end):
                if not data:
                    continue
                if self._stop.is_set():
                    self._settle_abort(cid, start, written, end)
                    return False, "已终止", True, 0.0
                if self._pause_req.is_set() or self._abort.get(cid):
                    self._settle_abort(cid, start, written, end)
                    return False, "暂停或回收", True, 0.0
                if not writer.write_at(start + written, data):
                    self._settle_abort(cid, start, written, end)
                    return False, "写入句柄已关闭", True, 0.0
                written += len(data)
                self._bytes_total += len(data)
                self.downloaded = self._pieces.progress_bytes() + self._inflight_bytes()
                self.updated_at = time.time()
                self._limiter.consume(len(data))
                if self._ctl is not None:
                    self._ctl.on_bytes(len(data))
                with self._lock:
                    rec = self._completed_chunks.get(cid)
                    if rec is not None:
                        self._completed_chunks[cid] = (rec[0], time.monotonic(), written, rec[3])
            # 完整落地
            newly = self._pieces.complete(start, end)
            self.downloaded = self._pieces.progress_bytes()
            elapsed = max(1e-6, time.monotonic() - deadline_start)
            self._pool.done(src, written, elapsed)
            if self._ctl is not None and self.adaptive_enabled:
                self._ctl.on_bytes(0)
            return True, "", True, 0.0
        except RangeNotSupported as exc:
            self._settle_abort(cid, start, written, end)
            self._need_single = True
            if self._gate is not None:
                self._gate.stop()
            self._stop.set()
            return False, str(exc), True, 0.0
        except RetryableError as exc:
            self._settle_abort(cid, start, written, end)
            self._pool.report_error(src, retryable=True)
            self._last_throttle_status = int(getattr(exc, "status", 0) or 0)
            return False, str(exc), True, float(getattr(exc, "retry_after", 0.0) or 0.0)
        except (FatalHTTPError, ValueError) as exc:
            self._settle_abort(cid, start, written, end)
            self._pool.report_error(src, retryable=False)
            return False, str(exc), False, 0.0
        except OSError as exc:
            # 连接重置 / 超时 / 服务器拒绝等属于瞬时网络故障：只让源短暂冷却，
            # 不能直接判死（判死会让单源任务立刻变成 error，网络一抖就失败）。
            self._settle_abort(cid, start, written, end)
            self._pool.report_error(src, retryable=True)
            return False, str(exc), True, 0.0
        finally:
            with self._lock:
                self._completed_chunks.pop(cid, None)
                self._abort.pop(cid, None)

    def _settle_abort(self, cid: int, start: int, written: int, end: int) -> None:
        """中途退出：已落盘前缀记完成，其余退回空闲。"""
        assert self._pieces is not None
        try:
            self._writer.sync()  # type: ignore[union-attr]
        except (AttributeError, OSError, ValueError) as exc:
            _dl_logger.debug("ignored: %s", exc)
        self._pieces.abort_prefix(start, start + written, end)
        self.downloaded = self._pieces.progress_bytes()

    def _next_cid(self) -> int:
        with self._lock:
            self._cid_seq += 1
            return self._cid_seq

    def _inflight_bytes(self) -> int:
        with self._lock:
            return sum(max(0, rec[2]) for rec in self._completed_chunks.values())

    def _fetcher_for(self, src: Source, proxy: Optional[ProxySpec], worker: int = 0) -> Fetcher:
        """每个 worker 独立持有一条连接（keep-alive 复用），不共享同一 HTTP 会话。"""
        key = (worker, src.key)
        with self._lock:
            fetcher = self._fetchers.get(key)
            if fetcher is None:
                fetcher = Fetcher(src.final_url or src.url, self.headers, proxy)
                self._fetchers[key] = fetcher
            return fetcher

    def _close_fetchers(self) -> None:
        with self._lock:
            fetchers = list(self._fetchers.values())
            self._fetchers.clear()
        for f in fetchers:
            try:
                f.close()
            except OSError as exc:
                _dl_logger.debug("ignored: %s", exc)

    # ---------------- supervisor ----------------
    def _supervise(self) -> None:
        assert self._ctl is not None and self._gate is not None and self._pieces is not None
        last_stamp = self._pieces.stamp
        last_bytes = self._pieces.progress_bytes()
        idle_rounds = 0
        while not self._stop.is_set():
            time.sleep(min(config.ADAPT_EVERY, 1.0))
            if self._stop.is_set():
                break
            # 推进部分进度显示
            self.downloaded = min(self.total_size or 0,
                                  self._pieces.progress_bytes() + self._inflight_bytes())
            if self._pause_req.is_set():
                continue
            self._reclaim_stalled()
            event = self._ctl.evaluate()
            self._gate.set_limit(self._ctl.limit)
            if event is not None and event.action == "accept" and self._host:
                self._host_store.record_healthy(self._host, event.new)
            if event is not None and event.action == "throttle" and self._host:
                self._host_store.record_throttle(self._host, event.new)
            self._save_control()
            stamp = self._pieces.stamp
            done = self._pieces.progress_bytes()
            if stamp == last_stamp and done == last_bytes:
                idle_rounds += 1
                if idle_rounds >= 4 and self._pieces.is_complete():
                    break
            else:
                idle_rounds = 0
            last_stamp, last_bytes = stamp, done

    def _reclaim_stalled(self) -> None:
        """aria2 式慢块回收：15s 无字节进展的分片让给其他连接。"""
        now = time.monotonic()
        with self._lock:
            for cid, rec in list(self._completed_chunks.items()):
                start, ts, written, end = rec
                if now - ts > config.STALL_TIMEOUT and start + written < end:
                    self._abort[cid] = True

    # ---------------- 续传控制文件 ----------------
    def _control_payload(self) -> dict:
        assert self._pieces is not None
        return {
            "v": config.CTL_VERSION,
            "id": self.id,
            "url": self.url,
            "sources": [s.url for s in (self._pool.sources if self._pool else [])],
            "total": self.total_size,
            "piece_size": self.piece_size,
            "done_runs": self._pieces.done_runs(),
            "sha256": self.verify_sha256,
            "updated_at": time.time(),
        }

    def _save_control(self) -> None:
        # 任务一旦置位停机标志（取消/关闭）就不再落盘控制文件，
        # 否则收尾阶段的写入会与 cancel(delete_file=True) 的清理互相抢占，
        # 表现为「取消并删除后 .via54ctl 又出现」。暂停不走该分支，断点文件照常保留。
        if self._stop.is_set():
            return
        if self._pieces is None or self.total_size is None:
            return
        try:
            payload = self._control_payload()
            tmp = self.ctl_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
            os.replace(tmp, self.ctl_path)
        except (OSError, ValueError) as exc:
            _dl_logger.debug("ignored: %s", exc)

    def _load_control(self) -> bool:
        """返回是否成功复用控制文件。"""
        assert self._pieces is not None
        if not os.path.exists(self.ctl_path):
            return False
        try:
            with open(self.ctl_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return False
        if not isinstance(data, dict):
            return False
        if int(data.get("total") or 0) != int(self.total_size or 0):
            return False
        if int(data.get("piece_size") or 0) != self.piece_size:
            return False
        runs = data.get("done_runs")
        if not isinstance(runs, list):
            return False
        restored = self._pieces.load_runs(runs)
        return restored > 0

    # ---------------- 收尾 ----------------
    def _finalize(self, resumed: bool = False, size_hint: Optional[int] = None) -> None:
        if self._writer is not None:
            try:
                self._writer.sync()
                self._writer.truncate(self.total_size or size_hint or 0)
            except (OSError, AttributeError) as exc:
                _dl_logger.debug("ignored: %s", exc)
            self._writer.close()
            self._writer = None
        self._close_fetchers()
        self._t_end = time.time()
        self.updated_at = self._t_end
        if self.total_size:
            self.downloaded = self.total_size
        if self.verify_sha256:
            self.sha256 = _sha256_file(self.out_path)
            self.sha256_match = (self.sha256 == self.verify_sha256)
        try:
            if os.path.exists(self.ctl_path):
                os.remove(self.ctl_path)
        except OSError as exc:
            _dl_logger.debug("ignored: %s", exc)
        with self._lock:
            self.status = COMPLETED
        if self.on_progress is not None:
            try:
                self.on_progress(self.snapshot())
            except Exception:  # pragma: no cover - 回调不应影响任务
                pass

    # ---------------- 快照 ----------------
    def snapshot(self) -> TaskSnapshot:
        now = self._t_end or time.time()
        elapsed = max(0.0, now - (self._t0 or now))
        speed = 0.0
        if self.status == DOWNLOADING:
            speed = self._meter.tick(self._bytes_total)
        active = 0
        with self._lock:
            active = len(self._completed_chunks)
        eta = None
        if speed > 1024 and self.total_size:
            eta = max(0.0, (self.total_size - self.downloaded) / speed)
        pieces_done = len(self._pieces.done_runs()) if self._pieces is not None else 0
        return TaskSnapshot(
            id=self.id,
            url=self.url,
            out_path=self.out_path,
            total_size=self.total_size,
            downloaded=int(self.downloaded),
            status=self.status,
            speed=speed,
            connections=self._ctl.limit if self._ctl is not None else self.requested_connections,
            active_connections=active,
            eta=eta,
            error=self.error,
            created_at=self.created_at,
            updated_at=self.updated_at,
            elapsed=elapsed,
            range_supported=self.range_supported,
            proxy=(self.proxy_spec.key() if self.proxy_spec else None),
            mode=self.mode,
            sources=self._pool.summary() if self._pool is not None else [],
            adaptive=self._ctl.snapshot() if self._ctl is not None else {},
            pieces_done=pieces_done,
            sha256=self.sha256,
            sha256_match=self.sha256_match,
        )


def _sha256_file(path: str, buf: int = 1024 * 1024) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            while True:
                block = fh.read(buf)
                if not block:
                    break
                h.update(block)
        return h.hexdigest()
    except OSError:
        return None


__all__ = [
    "PENDING", "DOWNLOADING", "PAUSED", "COMPLETED", "ERROR", "CANCELED",
    "TaskSnapshot", "DownloadTask", "Fetcher", "human_size", "human_speed",
    "suggest_filename",
]
