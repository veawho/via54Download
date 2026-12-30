"""ed2k 下载任务：服务器取源 → 多 peer 分块下载 → eD2K 哈希校验 → 断点续传。

与 DownloadTask / BittorrentTask 接口严格对齐（start / wait / pause / resume /
cancel / snapshot / set_progress_callback），因此 TaskManager、REST、MCP、CLI
无需区分协议即可统一调度。

关键取舍：
- 分块粒度用 180 KiB（eD2k 客户端队列管理的最小单位，与 eMule 一致），
  请求、写入、断点标记都在这个粒度上，避免整块 9.5 MB 请求导致的超时与重传浪费；
- 断点状态写 `<文件>.ed2k.state`，只记录「已完成块」的位图，重启后可直接续传；
- 校验策略：单块文件（≤ 9728000 字节）在收尾时做一次整文件 eD2K 哈希比对；
  多块文件同样在收尾做整文件比对（eD2K 哈希按块摘要拼接再 MD4 计算），
  不做 AICH 递归校验（本实现不实现 AICH 树）；
- 不做上传/排队应答，纯下载侧；不实现 UDP 源交换与 Kad。
"""
from __future__ import annotations
import logging as _dl_logging
_dl_logger = _dl_logging.getLogger(__name__)

import json
import os
import random
import threading
import time
from collections import deque
from typing import Dict, List, Optional, Tuple

from . import config
from .ed2klink import (BLOCK_SIZE, Ed2kError, Ed2kFile, ed2k_hash_file,
                       is_ed2k_source, parse_ed2k_link, part_count, part_offset,
                       part_size)
from .ed2kproto import Ed2kProtoError, PeerConnection, ServerClient, make_user_hash
from .util import remove_with_retry
from .engine import (CANCELED, COMPLETED, DOWNLOADING, ERROR, PAUSED, PENDING,
                     TaskSnapshot, _FileWriter)


class Ed2kStateError(Ed2kError):
    pass


class Ed2kTask:
    """一个 ed2k 下载任务。"""

    def __init__(self, source: str, out_dir: str,
                 servers: Optional[List[str]] = None,
                 peer_hint: Optional[List[str]] = None,
                 max_peers: int = config.ED2K_MAX_PEERS,
                 connect_timeout: float = config.ED2K_PEER_TIMEOUT,
                 sys_timeout: float = config.ED2K_SERVER_TIMEOUT,
                 proxy: Optional[str] = None,
                 rate_limit: Optional[float] = None,
                 verify_existing: bool = True,
                 on_progress=None,
                 task_id: Optional[str] = None,
                 listen_port: int = config.ED2K_LISTEN_PORT):
        self.id = task_id or f"ed2k_{int(time.time() * 1000)}_{random.randint(1000, 9999)}"
        self.source = source
        self.out_dir = os.path.abspath(out_dir)
        self.max_peers = max(1, int(max_peers))
        self.connect_timeout = float(connect_timeout)
        self.sys_timeout = float(sys_timeout)
        self.proxy = proxy
        self.rate_limit = rate_limit
        self.verify_existing = verify_existing
        self.listen_port = listen_port
        self.on_progress = on_progress

        self.file: Optional[Ed2kFile] = None
        self.file_hash = ""
        self.out_path = ""
        self.total_size = 0
        self.downloaded = 0
        self.status = PENDING
        self.error: Optional[str] = None
        self.created_at = time.time()
        self.updated_at = self.created_at
        self._t0: Optional[float] = None
        self._t_end: Optional[float] = None

        self.servers: List[str] = [s for s in (servers or []) if s]
        self.peer_hint = [p for p in (peer_hint or []) if p]
        self._peer_pool: List[Tuple[str, int]] = []
        self._peer_errors: Dict[str, str] = {}
        self._sources_from_server = 0
        self._server_errors: Dict[str, str] = {}

        self._blocks: List[Tuple[int, int, int]] = []      # (part, start_in_part, end_in_part)
        self._block_done = bytearray()
        self._block_claimed: Dict[int, int] = {}
        self._claim_gen = 0
        self._done_bytes = 0

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._pause = threading.Event()
        self._finished = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._workers: Dict[str, threading.Thread] = {}
        self._active_peers: Dict[str, str] = {}
        self._writer: Optional[_FileWriter] = None
        self._speed = 0.0
        self._samples: deque = deque(maxlen=24)
        self._received = 0
        self._rl_bytes = 0
        self._rl_t0 = time.time()
        self._last_progress = time.time()
        self._last_emit = 0.0
        self._last_state_save = 0.0
        self._rounds_left = config.ED2K_SOURCE_ROUNDS
        self.user_hash = make_user_hash()
        self._hash_progress = 0.0

    # ---------------- 生命周期 ----------------
    def set_progress_callback(self, cb) -> None:
        self.on_progress = cb

    def start(self, wait: bool = False, timeout: Optional[float] = None):
        with self._lock:
            if self.status not in (PENDING, PAUSED, ERROR):
                return self
            self._stop.clear()
            self._pause.clear()
            # 失败态重启：清掉上一轮的收尾信号与报错，否则 wait() 会立刻返回旧终态
            self._finished.clear()
            self.status = DOWNLOADING
            self.error = None
            self._t0 = self._t0 or time.time()
            self._thread = threading.Thread(target=self._run_guarded,
                                            name=f"ed2k-{self.id}", daemon=True)
            self._thread.start()
        if wait:
            self.wait(timeout)
        return self

    def wait(self, timeout: Optional[float] = None):
        if self._thread is None:
            return self.status
        self._finished.wait(timeout)
        return self.status

    def pause(self):
        with self._lock:
            if self.status == DOWNLOADING:
                self._pause.set()
                self.status = PAUSED
        return self.status

    def resume(self):
        with self._lock:
            if self.status != PAUSED:
                return self.status
            self._pause.clear()
            self._stop.clear()
            self.status = DOWNLOADING
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run_guarded,
                                                name=f"ed2k-{self.id}", daemon=True)
                self._thread.start()
        return self.status

    def cancel(self, delete_file: bool = False):
        with self._lock:
            self._stop.set()
            self.status = CANCELED
            self._t_end = time.time()
        self._finished.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(3.0)
        self.close()
        if delete_file and self.out_path:
            self._remove_output()
        return self.status

    def _remove_output(self) -> None:
        for path in (self.out_path, self._state_path()):
            if path:
                remove_with_retry(path)

    def close(self) -> None:
        writer, self._writer = self._writer, None
        if writer is not None:
            try:
                writer.sync()
            except (OSError, ValueError) as exc:
                _dl_logger.debug("ignored: %s", exc)
            writer.close()

    # ---------------- 主流程 ----------------
    def _run_guarded(self) -> None:
        try:
            self._run()
        except (Ed2kError, Ed2kProtoError, OSError, ValueError) as exc:
            self._fail(f"{type(exc).__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001 守护线程必须兜住
            self._fail(f"{type(exc).__name__}: {exc}")
        finally:
            self.close()
            self._save_state(force=True)
            self._emit_progress(force=True)
            self._t_end = self._t_end or time.time()

    def _run(self) -> None:
        self._workers.clear()
        self._stop.clear()
        self._load_source()
        self._prepare()
        if self._all_done():
            self._verify_and_complete()
            return
        self._collect_peers()
        if not self._peer_pool:
            raise Ed2kError("没有可用源：链接内无 sources 且未配置可从其中取源的 ed2k 服务器")
        self._spawn_workers()
        self._supervise()
        if self._all_done():
            self._verify_and_complete()
        elif self._pause.is_set() and self.status != CANCELED:
            with self._lock:
                self.status = PAUSED
        elif not self._stop.is_set():
            raise Ed2kError(self.error or "全部源断开且下载未完成")

    def _load_source(self) -> None:
        if not is_ed2k_source(self.source):
            raise Ed2kError(f"不是 ed2k 文件链接：{self.source[:80]}")
        link_servers = [(h, p) for h, p in _parse_server_args(self.servers)]
        self.file = parse_ed2k_link(self.source, default_servers=link_servers)
        self.file_hash = self.file.file_hash
        self.total_size = self.file.size
        for host, port in self.file.sources:
            hint = f"{host}:{port}"
            if hint not in self.peer_hint:
                self.peer_hint.append(hint)
        if not self.servers and self.file.servers:
            self.servers = [f"{h}:{p}" for h, p in self.file.servers]

    def _prepare(self) -> None:
        assert self.file is not None
        os.makedirs(self.out_dir, exist_ok=True)
        self.out_path = os.path.join(self.out_dir, self.file.filename)
        self._build_blocks()
        self._writer = _FileWriter(self.out_path, self.total_size)
        self._load_state()
        self._emit_progress(force=True)

    def _build_blocks(self) -> None:
        blocks: List[Tuple[int, int, int]] = []
        for pi in range(part_count(self.total_size)):
            psize = part_size(self.total_size, pi)
            start = 0
            while start < psize:
                end = min(psize, start + BLOCK_SIZE)
                blocks.append((pi, start, end))
                start = end
        self._blocks = blocks
        self._block_done = bytearray(len(blocks))
        self._block_claimed.clear()
        self._done_bytes = 0

    # ---------------- 断点状态 ----------------
    def _state_path(self) -> str:
        return f"{self.out_path}.ed2k.state" if self.out_path else ""

    def _load_state(self) -> None:
        path = self._state_path()
        if not self.verify_existing or not path or not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if data.get("hash") != self.file_hash or data.get("size") != self.total_size:
            return
        done = set(int(i) for i in data.get("done") or [])
        for idx in done:
            if 0 <= idx < len(self._blocks):
                self._block_done[idx] = 1
        self._done_bytes = sum(self._blocks[i][2] - self._blocks[i][1]
                               for i in range(len(self._blocks)) if self._block_done[i])

    def _save_state(self, force: bool = False) -> None:
        path = self._state_path()
        if not path:
            return
        now = time.time()
        if not force and now - self._last_state_save < config.ED2K_STATE_INTERVAL:
            return
        self._last_state_save = now
        done = [i for i, flag in enumerate(self._block_done) if flag]
        payload = {"hash": self.file_hash, "size": self.total_size,
                   "blocks": len(self._blocks), "done": done, "updated_at": now}
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            os.replace(tmp, path)
        except OSError as exc:
            _dl_logger.debug("ignored: %s", exc)

    # ---------------- 取源 ----------------
    def _collect_peers(self) -> None:
        pool: List[Tuple[str, int]] = []
        for hint in self.peer_hint:
            parsed = _parse_endpoint(hint)
            if parsed and parsed not in pool:
                pool.append(parsed)
        with self._lock:
            self._sources_from_server = 0
        for server in list(self.servers):
            endpoint = _parse_endpoint(server)
            if endpoint is None:
                self._server_errors[server] = "地址非法"
                continue
            client = ServerClient(endpoint[0], endpoint[1], timeout=self.sys_timeout,
                                  user_hash=self.user_hash, listen_port=self.listen_port)
            try:
                client.connect()
                found = client.get_sources(bytes.fromhex(self.file_hash), self.total_size,
                                           wait=self.sys_timeout)
            except (Ed2kProtoError, OSError, ValueError) as exc:
                self._server_errors[server] = f"{type(exc).__name__}: {exc}"[:160]
                continue
            finally:
                client.close()
            self._server_errors.pop(server, None)
            for host, port in found:
                if (host, port) not in pool:
                    pool.append((host, port))
            self._sources_from_server += len(found)
        with self._lock:
            self._peer_pool = pool[:config.ED2K_MAX_SOURCES]
        self._emit_progress()

    # ---------------- 工作线程 ----------------
    def _spawn_workers(self) -> None:
        candidates = list(self._peer_pool)[:self.max_peers * 2]
        for host, port in candidates:
            if self._stop.is_set() or self._pause.is_set():
                break
            if self._all_done():
                break
            key = f"{host}:{port}"
            if key in self._workers and self._workers[key].is_alive():
                continue
            thread = threading.Thread(target=self._worker_guarded, args=(host, port),
                                      name=f"ed2k-peer-{key}", daemon=True)
            self._workers[key] = thread
            thread.start()

    def _worker_guarded(self, host: str, port: int) -> None:
        key = f"{host}:{port}"
        conn: Optional[PeerConnection] = None
        try:
            conn = PeerConnection(host, port, bytes.fromhex(self.file_hash), self.total_size,
                                  timeout=self.connect_timeout, user_hash=self.user_hash,
                                  listen_port=self.listen_port)
            conn.connect()
            with self._lock:
                self._active_peers[key] = conn.remote_name
                self._peer_errors.pop(key, None)
            self._emit_progress()
            self._peer_loop(key, conn)
        except (Ed2kProtoError, OSError, ValueError) as exc:
            with self._lock:
                self._peer_errors[key] = f"{type(exc).__name__}: {exc}"[:160]
        except Exception as exc:  # noqa: BLE001 单 peer 失败不影响整体
            with self._lock:
                self._peer_errors[key] = f"{type(exc).__name__}: {exc}"[:160]
        finally:
            if conn is not None:
                for extra in conn.pending_sources:
                    self._add_peer(extra)
                conn.close()
            with self._lock:
                self._active_peers.pop(key, None)
            self._emit_progress(force=True)

    def _peer_loop(self, key: str, conn: PeerConnection) -> None:
        while not self._stop.is_set() and not self._pause.is_set():
            if self._all_done():
                return
            idx = self._claim_block()
            if idx is None:
                return
            try:
                ok = self._download_block(conn, idx)
            finally:
                self._release_block(idx)
            if not ok:
                return

    def _add_peer(self, endpoint: Tuple[str, int]) -> None:
        with self._lock:
            if endpoint not in self._peer_pool and len(self._peer_pool) < config.ED2K_MAX_SOURCES:
                self._peer_pool.append(endpoint)
                self._spawn_one(endpoint)

    def _spawn_one(self, endpoint: Tuple[str, int]) -> None:
        host, port = endpoint
        key = f"{host}:{port}"
        if key in self._workers and self._workers[key].is_alive():
            return
        thread = threading.Thread(target=self._worker_guarded, args=(host, port),
                                  name=f"ed2k-peer-{key}", daemon=True)
        self._workers[key] = thread
        thread.start()

    # ---------------- 分块调度 ----------------
    def _claim_block(self) -> Optional[int]:
        with self._lock:
            self._claim_gen += 1
            gen = self._claim_gen
            for idx, done in enumerate(self._block_done):
                if done or idx in self._block_claimed:
                    continue
                self._block_claimed[idx] = gen
                return idx
            return None

    def _release_block(self, idx: int) -> None:
        with self._lock:
            self._block_claimed.pop(idx, None)

    def _mark_block_done(self, idx: int) -> None:
        with self._lock:
            if not self._block_done[idx]:
                self._block_done[idx] = 1
                _, start, end = self._blocks[idx]
                self._done_bytes += end - start
                self.downloaded = self._done_bytes
                self._last_progress = time.time()
        self._emit_progress()

    def _all_done(self) -> bool:
        with self._lock:
            return bool(self._blocks) and all(self._block_done)

    def _download_block(self, conn: PeerConnection, idx: int) -> bool:
        part_index, block_start, block_end = self._blocks[idx]
        base = part_offset(part_index)
        pos = block_start
        attempts = 0
        while pos < block_end:
            if self._stop.is_set() or self._pause.is_set():
                return False
            try:
                conn.request_range(part_index, pos, block_end)
            except (Ed2kProtoError, OSError):
                return False
            progressed = False
            while pos < block_end:
                try:
                    chunk = conn.recv_part()
                except (Ed2kProtoError, OSError):
                    return False
                if chunk is None:
                    continue
                rpart, rstart, rend, data = chunk
                if rpart != part_index or rend <= pos:
                    continue
                take_start = max(rstart, pos)
                take_end = min(rend, block_end)
                if take_end <= take_start:
                    continue
                payload = data[take_start - rstart: take_end - rstart]
                if not payload:
                    continue
                if not self._writer.write_at(base + take_start, payload):
                    return False
                self._count_bytes(len(payload))
                self._throttle(len(payload))
                pos = take_end
                progressed = True
                if take_end >= block_end:
                    break
            if not progressed:
                attempts += 1
                if attempts > 3:
                    return False
        if self._writer is not None:
            self._writer.sync()
        self._mark_block_done(idx)
        return True

    def _throttle(self, nbytes: int) -> None:
        """ed2k 限速：按累计字节对齐「准予用时」，超出部分睡眠。"""
        rate = self.rate_limit
        if not rate or rate <= 0:
            return
        now = time.time()
        with self._lock:
            self._rl_bytes += nbytes
            expected = self._rl_bytes / rate
            actual = now - self._rl_t0
        wait = expected - actual
        if wait > 0:
            time.sleep(min(wait, 0.5))

    def _count_bytes(self, n: int) -> None:
        now = time.time()
        with self._lock:
            self._received += n
            self._samples.append((now, n))
            cutoff = now - 3.0
            while self._samples and self._samples[0][0] < cutoff:
                self._samples.popleft()
            span = 0.0
            total = 0
            for ts, size in self._samples:
                span = max(span, now - ts)
                total += size
            self._speed = total / span if span > 0.05 else float(total)
            self._last_progress = now

    # ---------------- 监督 ----------------
    def _supervise(self) -> None:
        while not self._stop.is_set() and not self._pause.is_set():
            if self._all_done():
                return
            alive = [t for t in self._workers.values() if t.is_alive()]
            if not alive:
                if self._rounds_left <= 0:
                    self.error = "所有源均不可用，下载未完成"
                    return
                self._rounds_left -= 1
                time.sleep(0.5)
                self._collect_peers()
                self._spawn_workers()
                if not any(t.is_alive() for t in self._workers.values()):
                    self.error = "全部源断开且未取到新源"
                    return
            if time.time() - self._last_progress > config.ED2K_STALL_TIMEOUT:
                self.error = "长时间无数据进展，判定停滞"
                self._stop.set()
                return
            self._save_state()
            self._emit_progress()
            time.sleep(0.25)

    # ---------------- 完成与校验 ----------------
    def _verify_and_complete(self) -> None:
        if self._writer is not None:
            self._writer.sync()
        expected = self.file_hash
        actual = ed2k_hash_file(self.out_path, progress=self._on_hash_progress)
        if actual != expected:
            # 数据不完整或损坏：清空断点，方便重建
            self._block_done = bytearray(len(self._blocks))
            self._done_bytes = 0
            self.downloaded = 0
            self._save_state(force=True)
            raise Ed2kError(f"eD2K 哈希校验失败：期望 {expected}，实际 {actual}")
        with self._lock:
            self.status = COMPLETED
            self.error = None
            self.downloaded = self.total_size
            self._t_end = time.time()
        self._save_state(force=True)
        self._finished.set()
        self._emit_progress(force=True)

    def _on_hash_progress(self, done: int, total: int) -> None:
        self._hash_progress = (done / total) if total else 0.0
        self._emit_progress()

    def _fail(self, message: str) -> None:
        with self._lock:
            if self.status in (COMPLETED, CANCELED):
                return
            self.error = message
            self.status = ERROR
            self._t_end = time.time()
        self._finished.set()
        self._emit_progress(force=True)

    # ---------------- 快照 ----------------
    def _emit_progress(self, force: bool = False) -> None:
        cb = self.on_progress
        now = time.time()
        if cb is not None and not force and now - self._last_emit < 0.2:
            return
        if cb is not None:
            self._last_emit = now
            try:
                cb(self.snapshot())
            except Exception:  # noqa: BLE001 回调异常不得影响下载
                pass

    def snapshot(self) -> TaskSnapshot:
        now = time.time()
        total = self.total_size or 0
        with self._lock:
            downloaded = min(self._done_bytes, total) if total else self._done_bytes
            speed = self._speed if self.status == DOWNLOADING else 0.0
            active = len(self._active_peers)
            done_blocks = sum(1 for flag in self._block_done if flag)
        eta = max(0.0, (total - downloaded) / speed) if speed > 1 and total else None
        elapsed = (self._t_end or now) - (self._t0 or self.created_at)
        sources = [{"url": f"ed2k-server://{s}", "role": "server",
                    "ok": s not in self._server_errors,
                    "error": self._server_errors.get(s)}
                   for s in self.servers]
        for key, msg in sorted(self._peer_errors.items()):
            sources.append({"url": f"ed2k-peer://{key}", "role": "peer",
                            "ok": False, "error": msg})
        adaptive = {
            "protocol": "ed2k",
            "file_hash": self.file_hash,
            "filename": self.file.filename if self.file else "",
            "blocks_total": len(self._blocks),
            "blocks_done": done_blocks,
            "block_size": BLOCK_SIZE,
            "parts_total": part_count(total) if total else 0,
            "peers_known": len(self._peer_pool),
            "peers_active": active,
            "sources_from_server": self._sources_from_server,
            "servers_configured": len(self.servers),
            "hash_progress": round(self._hash_progress, 4),
            "verifying": self._hash_progress > 0 and self.status == DOWNLOADING,
            "state_file": self._state_path(),
            "upload_enabled": False,
        }
        return TaskSnapshot(
            id=self.id,
            url=self.source,
            out_path=self.out_path or self.out_dir,
            total_size=total or None,
            downloaded=downloaded,
            status=self.status,
            speed=round(speed, 2),
            connections=self.max_peers,
            active_connections=active,
            eta=eta,
            error=self.error,
            created_at=self.created_at,
            updated_at=now,
            elapsed=round(elapsed, 3),
            range_supported=None,
            proxy=self.proxy,
            mode="ed2k",
            sources=sources,
            adaptive=adaptive,
            pieces_done=done_blocks,
            protocol="ed2k",
            peers=active,
            info_hash=self.file_hash or None,
        )


# ---------------- 工具函数 ----------------
def _parse_endpoint(token: str) -> Optional[Tuple[str, int]]:
    if not token or ":" not in token:
        return None
    host, _, port = token.rpartition(":")
    host = host.strip()
    try:
        port_num = int(port)
    except ValueError:
        return None
    if not host or not 0 < port_num < 65536:
        return None
    return host, port_num


def _parse_server_args(servers: Optional[List[str]]) -> List[Tuple[str, int]]:
    out: List[Tuple[str, int]] = []
    for item in servers or []:
        endpoint = _parse_endpoint(item)
        if endpoint is None and item.lower().startswith("ed2k://"):
            parts = item.strip()[len("ed2k://"):].split("|")
            if len(parts) >= 4 and parts[0].lower() == "server":
                endpoint = _parse_endpoint(f"{parts[1]}:{parts[2]}")
        if endpoint is not None:
            out.append(endpoint)
    return out


def is_ed2k_link(source: str) -> bool:
    return is_ed2k_source(source)
