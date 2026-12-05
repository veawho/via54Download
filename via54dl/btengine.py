"""BitTorrent 下载任务（.torrent 与 magnet）。

设计取舍：
- 不实现 DHT / PEX，peer 来源为 tracker announce + 显式 --peer 种子；
- 不做磁盘稀疏文件协商（BEP 6），统一预分配后随机写，便于断点校验；
- 每 peer 一个线程，piece 级独占申领，块级流水线（默认 16 个 16KB 块在飞）；
- 校验以 piece 为单位 SHA1，失败即作废该 piece 交回队列，避免坏块入库。
"""
from __future__ import annotations

import hashlib
import os
import random
import threading
import time
from collections import deque
from typing import Dict, List, Optional, Tuple

from . import config
from .btpeer import (BITFIELD, BLOCK_SIZE, CHOKE, EXTENDED, HAVE, INTERESTED, PIECE,
                     REQUEST, UNCHOKE, PeerConnection, PeerError)
from .engine import (CANCELED, COMPLETED, DOWNLOADING, ERROR, PAUSED, PENDING,
                     TaskSnapshot, human_size, human_speed)
from .metainfo import (Magnet, Metainfo, MetainfoError, metainfo_from_info_bytes,
                       parse_magnet, parse_torrent)
from .tracker import TrackerClient, make_peer_id, parse_peer_arg


class BtError(RuntimeError):
    pass


class _Storage:
    """多文件种子存储：绝对偏移 → 文件句柄映射。"""

    def __init__(self, root: str, meta: Metainfo):
        self.root = root
        self.meta = meta
        self.files: List[dict] = []
        self._lock = threading.Lock()
        self._open_all()

    def _open_all(self) -> None:
        for f in self.meta.files:
            path = os.path.join(self.root, f.rel_path) if not self.meta.is_single_file \
                else os.path.join(self.root, os.path.basename(f.rel_path))
            os.makedirs(os.path.dirname(path) or self.root, exist_ok=True)
            fh = open(path, "r+b") if os.path.exists(path) else open(path, "wb+")
            if os.path.getsize(path) != f.length:
                fh.truncate(f.length)
            self.files.append({
                "path": path,
                "fh": fh,
                "start": f.offset,
                "end": f.offset + f.length,
                "length": f.length,
            })

    def write_at(self, offset: int, data: bytes) -> None:
        pos = offset
        remaining = len(data)
        view = memoryview(data)
        with self._lock:
            for entry in self.files:
                if remaining <= 0:
                    break
                if pos >= entry["end"] or pos < entry["start"]:
                    continue
                local = pos - entry["start"]
                take = min(remaining, entry["length"] - local)
                if take <= 0:
                    continue
                entry["fh"].seek(local)
                entry["fh"].write(view[:take])
                pos += take
                remaining -= take
                view = view[take:]

    def read_at(self, offset: int, length: int) -> bytes:
        out = bytearray()
        pos = offset
        with self._lock:
            for entry in self.files:
                if len(out) >= length:
                    break
                if pos >= entry["end"] or pos < entry["start"]:
                    continue
                local = pos - entry["start"]
                take = min(length - len(out), entry["length"] - local)
                entry["fh"].seek(local)
                out += entry["fh"].read(take)
                pos += take
        if len(out) != length:
            raise BtError("读取本地数据越界")
        return bytes(out)

    def flush(self) -> None:
        with self._lock:
            for entry in self.files:
                try:
                    entry["fh"].flush()
                except OSError:
                    pass

    def close(self) -> None:
        with self._lock:
            for entry in self.files:
                try:
                    entry["fh"].close()
                except OSError:
                    pass


class _RateLimiter:
    def __init__(self, bytes_per_sec: Optional[float]):
        self.rate = bytes_per_sec
        self._lock = threading.Lock()
        self._t = time.time()
        self._budget = 0.0

    def consume(self, n: int) -> None:
        if not self.rate:
            return
        while True:
            with self._lock:
                now = time.time()
                self._budget += (now - self._t) * self.rate
                self._t = now
                if self._budget > self.rate:
                    self._budget = self.rate
                if self._budget >= n:
                    self._budget -= n
                    return
                deficit = (n - self._budget) / self.rate
            time.sleep(min(deficit, 0.2))


class _PieceState:
    __slots__ = ("done", "claimed", "have")

    def __init__(self, count: int):
        self.done = bytearray(count)      # 1 = 已校验完成
        self.claimed: Dict[int, int] = {}  # piece -> generation
        self.have = 0                      # 完成计数


class BittorrentTask:
    """与 DownloadTask 接口对齐（start/wait/pause/resume/cancel/snapshot）。"""

    def __init__(self, source: str, out_dir: str,
                 max_peers: int = config.BT_MAX_PEERS,
                 connect_timeout: float = config.BT_PEER_TIMEOUT,
                 peer_hint: Optional[List[str]] = None,
                 proxy: Optional[str] = None,
                 use_system_proxy: bool = True,
                 rate_limit: Optional[float] = None,
                 verify_existing: bool = True,
                 listen_port: int = config.BT_LISTEN_PORT,
                 on_progress=None,
                 task_id: Optional[str] = None):
        self.id = task_id or f"bt_{int(time.time() * 1000)}_{random.randint(1000, 9999)}"
        self.source = source
        self.out_dir = os.path.abspath(out_dir)
        self.max_peers = max(1, int(max_peers))
        self.connect_timeout = connect_timeout
        self.peer_hint = list(peer_hint or [])
        self.proxy = proxy
        self.use_system_proxy = use_system_proxy
        self.rate_limit = rate_limit
        self.verify_existing = verify_existing
        self.listen_port = listen_port
        self.on_progress = on_progress

        self.peer_id = make_peer_id()
        self.info_hash = ""
        self.meta: Optional[Metainfo] = None
        self.out_path = ""
        self.status = PENDING
        self.error: Optional[str] = None
        self.total_size = 0
        self.downloaded = 0
        self.uploaded = 0
        self.pieces_done = 0
        self.peer_count = 0
        self.metadata_peers = 0
        self.trackers: List[str] = []
        self.tracker_errors: Dict[str, str] = {}
        self.created_at = time.time()
        self.updated_at = self.created_at
        self._t0: Optional[float] = None
        self._t_end: Optional[float] = None

        self._storage: Optional[_Storage] = None
        self._pieces = _PieceState(0)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._pause = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._workers: Dict[str, threading.Thread] = {}
        self._speed = 0.0
        self._speed_samples: deque = deque(maxlen=24)
        self._received = 0
        self._last_progress = time.time()
        self._limiter = _RateLimiter(rate_limit)
        self._writer_lock = threading.Lock()
        self._gen_seq = 0
        self._active_peers: Dict[str, str] = {}
        self._finished = threading.Event()
        self._last_emit = 0.0

    # ---------------- 生命周期 ----------------
    def start(self, wait: bool = False, timeout: Optional[float] = None):
        with self._lock:
            if self.status not in (PENDING, PAUSED):
                return self
            self._stop.clear()
            self._pause.clear()
            self.status = DOWNLOADING
            self._t0 = self._t0 or time.time()
            self._thread = threading.Thread(target=self._run_guarded,
                                            name=f"bt-{self.id}", daemon=True)
            self._thread.start()
        if wait:
            self.wait(timeout)
        return self

    def wait(self, timeout: Optional[float] = None):
        th = self._thread
        if th is not None:
            th.join(timeout)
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
                                                name=f"bt-{self.id}", daemon=True)
                self._thread.start()
        return self.status

    def cancel(self, delete_file: bool = False):
        with self._lock:
            self._stop.set()
            self.status = CANCELED
            self._t_end = time.time()
        self._finished.set()
        if delete_file and self.out_path:
            self._remove_output()
        return self.status

    def _remove_output(self) -> None:
        try:
            if os.path.isdir(self.out_path):
                for name in os.listdir(self.out_path):
                    path = os.path.join(self.out_path, name)
                    if os.path.isfile(path):
                        os.remove(path)
                os.rmdir(self.out_path)
            elif os.path.isfile(self.out_path):
                os.remove(self.out_path)
        except OSError:
            pass

    # ---------------- 主流程 ----------------
    def _run_guarded(self) -> None:
        try:
            self._run()
        except (BtError, MetainfoError, PeerError) as exc:
            self._fail(f"{type(exc).__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001 守护线程里必须兜住
            self._fail(f"{type(exc).__name__}: {exc}")
        finally:
            if self._storage is not None:
                self._storage.flush()
            self._emit_progress(force=True)
            self._t_end = self._t_end or time.time()

    def _fail(self, message: str) -> None:
        with self._lock:
            if self.status in (COMPLETED, CANCELED):
                return
            self.error = message
            self.status = ERROR
            self._t_end = time.time()
        self._finished.set()

    def _run(self) -> None:
        self._workers.clear()
        self._load_source()
        self._init_storage()
        if self.verify_existing:
            self._verify_existing()
        if self._pieces.have >= self._pieces.done.__len__():
            self._complete(resumed=True)
            return
        peers = self._gather_peers()
        if not peers:
            raise BtError("没有可用 peer（tracker 无返回且未提供 --peer），无法开始下载")
        self._spawn_workers(peers)
        self._supervise()
        if self._pieces.have >= len(self._pieces.done):
            self._complete()
        elif self._pause.is_set():
            with self._lock:
                self.status = PAUSED
        elif not self._stop.is_set():
            raise BtError(self.error or "peer 全部断开且未完成")

    def _load_source(self) -> None:
        src = self.source
        if src.lower().startswith("magnet:?"):
            magnet = parse_magnet(src)
            self.info_hash = magnet.info_hash
            self.trackers = list(dict.fromkeys(magnet.trackers))
            for raw in magnet.peers:
                parsed = parse_peer_arg(raw)
                if parsed:
                    self.peer_hint.append(f"{parsed[0]}:{parsed[1]}")
            if not self.trackers and not self.peer_hint:
                raise BtError("磁力链接既无 tracker 也无 peer，无法获取元数据")
            self.meta = self._fetch_metadata_by_magnet(magnet)
        elif os.path.isfile(src):
            with open(src, "rb") as fh:
                data = fh.read()
            self.meta = parse_torrent(data)
            self.info_hash = self.meta.info_hash
            self.trackers = list(self.meta.announce)
        else:
            raise BtError(f"既不是磁力链接也不是存在的种子文件：{src}")

    def _init_storage(self) -> None:
        meta = self.meta
        assert meta is not None
        self.total_size = meta.total_size
        name = os.path.basename(meta.name.strip()) or meta.info_hash[:16]
        self.out_path = os.path.join(self.out_dir, name) if not meta.is_single_file \
            else os.path.join(self.out_dir, os.path.basename(meta.files[0].rel_path))
        os.makedirs(self.out_dir, exist_ok=True)
        self._storage = _Storage(self.out_dir, meta)
        self._pieces = _PieceState(meta.piece_count)
        self.downloaded = 0
        self.pieces_done = 0
        self._emit_progress()

    def _verify_existing(self) -> None:
        """断点续传：对本地已有数据逐 piece 校验，命中的直接标记完成。"""
        meta = self.meta
        assert meta is not None and self._storage is not None
        for idx in range(meta.piece_count):
            offset = idx * meta.piece_length
            size = meta.piece_size(idx)
            try:
                data = self._storage.read_at(offset, size)
            except (BtError, OSError):
                break
            if data and hashlib.sha1(data).digest() == meta.piece_hashes[idx]:
                self._pieces.done[idx] = 1
                self._pieces.have += 1
                self.downloaded += size
            if self._stop.is_set():
                return
        self._emit_progress()

    def _gather_peers(self) -> List[Tuple[str, int]]:
        peers: List[Tuple[str, int]] = []
        seen = set()
        for hint in self.peer_hint:
            parsed = parse_peer_arg(hint)
            if parsed and parsed not in seen:
                seen.add(parsed)
                peers.append(parsed)
        if self.trackers:
            client = TrackerClient(self.peer_id, self.listen_port, self.proxy,
                                   self.use_system_proxy)
            left = max(0, self.total_size - self.downloaded)
            extra = client.announce(self.trackers, bytes.fromhex(self.info_hash), left,
                                    "started", self.downloaded)
            self.tracker_errors = dict(client.errors)
            for p in extra:
                if p not in seen:
                    seen.add(p)
                    peers.append(p)
        self.peer_count = len(peers)
        return peers

    # ---------------- 元数据（磁力）----------------
    def _fetch_metadata_by_magnet(self, magnet: Magnet) -> Metainfo:
        peers: List[Tuple[str, int]] = []
        seen = set()
        for hint in self.peer_hint:
            parsed = parse_peer_arg(hint)
            if parsed and parsed not in seen:
                seen.add(parsed)
                peers.append(parsed)
        if self.trackers:
            client = TrackerClient(self.peer_id, self.listen_port, self.proxy,
                                   self.use_system_proxy)
            for p in client.announce(self.trackers, bytes.fromhex(magnet.info_hash),
                                     0, "started", 0, budget=15.0):
                if p not in seen:
                    seen.add(p)
                    peers.append(p)
        if not peers:
            raise BtError("磁力链接未获取到任何 peer，无法拉取种子元数据")
        deadline = time.time() + config.BT_METADATA_TIMEOUT
        for ip, port in peers[:60]:
            if self._stop.is_set() or time.time() > deadline:
                break
            conn = PeerConnection(ip, port, bytes.fromhex(magnet.info_hash),
                                  self.peer_id, self.connect_timeout)
            try:
                conn.connect()
                ext = self._receive_extended_handshake(conn, deadline)
                if not ext:
                    continue
                size = conn.remote_metadata_size
                if size <= 0 or size > 8 * 1024 * 1024:
                    continue
                count = (size + 16383) // 16384
                buf = bytearray(size)
                got = 0
                conn.send_message(INTERESTED)
                for idx in range(count):
                    if self._stop.is_set() or time.time() > deadline:
                        break
                    conn.request_metadata_piece(idx)
                    while True:
                        msg = conn.read_message(timeout=config.BT_PEER_TIMEOUT)
                        if msg is None:
                            continue
                        msg_id, payload = msg
                        if msg_id != EXTENDED:
                            continue
                        parsed = conn.handle_extended(payload)
                        if not parsed or "__ext_id__" not in parsed:
                            continue
                        try:
                            msg_type, piece, data = conn.parse_metadata_message(
                                parsed["__body__"])
                        except PeerError:
                            break
                        if msg_type != 1 or piece != idx:
                            break
                        start = idx * 16384
                        take = min(len(data), size - start)
                        if take > 0:
                            buf[start:start + take] = data[:take]
                            got += take
                        break
                    if got >= size:
                        break
                if got < size:
                    continue
                if hashlib.sha1(bytes(buf)).hexdigest() != magnet.info_hash:
                    continue
                self.metadata_peers += 1
                meta = metainfo_from_info_bytes(bytes(buf))
                if magnet.display_name and not meta.name:
                    meta.name = magnet.display_name
                return meta
            except (PeerError, OSError, BtError):
                continue
            finally:
                conn.close()
        raise BtError("所有 peer 均未能提供种子元数据（ut_metadata）")

    def _receive_extended_handshake(self, conn: PeerConnection,
                                    deadline: float) -> Optional[dict]:
        while time.time() < deadline:
            try:
                msg = conn.read_message(timeout=5.0)
            except PeerError:
                return None
            if msg is None:
                continue
            msg_id, payload = msg
            if msg_id == EXTENDED:
                parsed = conn.handle_extended(payload)
                if parsed and "handshake" in parsed:
                    return parsed["handshake"]
        return None

    # ---------------- peer 调度 ----------------
    def _spawn_workers(self, peers: List[Tuple[str, int]]) -> None:
        queue = deque(peers)
        limit = min(self.max_peers, max(1, len(peers)))
        for _ in range(limit):
            if not queue:
                break
            ip, port = queue.popleft()
            key = f"{ip}:{port}"
            if key in self._workers:
                continue
            th = threading.Thread(target=self._peer_worker, args=(ip, port),
                                  name=f"bt-peer-{key}", daemon=True)
            self._workers[key] = th
            th.start()

    def _claim_piece(self, available: Optional[set]) -> Optional[int]:
        with self._lock:
            count = len(self._pieces.done)
            for idx in range(count):
                if self._pieces.done[idx] or idx in self._pieces.claimed:
                    continue
                if available is not None and idx not in available:
                    continue
                self._gen_seq += 1
                self._pieces.claimed[idx] = self._gen_seq
                return idx
        return None

    def _release_piece(self, idx: int, ok: bool) -> None:
        with self._lock:
            self._pieces.claimed.pop(idx, None)
            if ok and not self._pieces.done[idx]:
                self._pieces.done[idx] = 1
                self._pieces.have += 1
                self.pieces_done = self._pieces.have
                size = self.meta.piece_size(idx) if self.meta else 0
                self.downloaded += size
                self._last_progress = time.time()
        if ok:
            self._emit_progress()

    def _peer_worker(self, ip: str, port: int) -> None:
        key = f"{ip}:{port}"
        retries = 0
        while not self._stop.is_set() and not self._pause.is_set() \
                and self._pieces.have < len(self._pieces.done):
            conn = PeerConnection(ip, port, bytes.fromhex(self.info_hash), self.peer_id,
                                  self.connect_timeout)
            try:
                conn.connect()
                self._active_peers[key] = "connected"
                conn.stats.status = "active"
                self._drive_peer(conn, available=None)
                retries = 0
            except (PeerError, OSError, BtError) as exc:
                conn.stats.error = f"{type(exc).__name__}: {exc}"
                retries += 1
            finally:
                self._active_peers.pop(key, None)
                conn.close()
            if retries >= config.BT_MAX_PEER_RETRIES:
                break
            if self._stop.is_set() or self._pause.is_set():
                break
            if self._pieces.have >= len(self._pieces.done):
                break
            time.sleep(min(2.0 * retries, 10.0))

    def _drive_peer(self, conn: PeerConnection, available: Optional[set]) -> None:
        """单 peer 下载循环：申领 piece → 块流水线请求 → 校验落盘。"""
        conn.send_message(INTERESTED)
        choked = True
        current: Optional[int] = None
        blocks: Optional[bytearray] = None
        pending: List[int] = []                 # 当前 piece 尚未收到的块起始偏移
        inflight: Dict[Tuple[int, int], int] = {}
        last_rx = time.time()
        want = config.BT_REQUEST_BLOCKS

        def pipeline() -> None:
            nonlocal pending
            if current is None or blocks is None:
                return
            size = self.meta.piece_size(current)
            for off in list(pending):
                if len(inflight) >= want:
                    return
                if (current, off) in inflight:
                    continue
                length = min(BLOCK_SIZE, size - off)
                conn.send_message(REQUEST, PeerConnection.msg_request(current, off, length))
                inflight[(current, off)] = length

        def drop_piece() -> None:
            nonlocal current, blocks, pending, inflight
            if current is not None:
                self._release_piece(current, ok=False)
            current, blocks, pending = None, None, []
            inflight.clear()

        while not self._stop.is_set() and not self._pause.is_set():
            if self._pieces.have >= len(self._pieces.done):
                return
            if current is None:
                current = self._claim_piece(available)
                if current is not None:
                    size = self.meta.piece_size(current)
                    blocks = bytearray(size)
                    pending = list(range(0, size, BLOCK_SIZE))
                    inflight.clear()
            if current is None:
                time.sleep(0.2)
                if time.time() - last_rx > config.BT_STALL_TIMEOUT:
                    return
                continue
            if not choked:
                pipeline()
            try:
                msg = conn.read_message(timeout=1.0)
            except (PeerError, OSError):
                drop_piece()
                raise
            if msg is None:
                if time.time() - last_rx > config.BT_STALL_TIMEOUT:
                    drop_piece()
                    return
                continue
            msg_id, payload = msg
            last_rx = time.time()
            if msg_id == CHOKE:
                choked = True
            elif msg_id == UNCHOKE:
                choked = False
            elif msg_id == HAVE:
                idx = PeerConnection.parse_have(payload)
                if available is None:
                    available = set()
                available.add(idx)
            elif msg_id == BITFIELD:
                available = set(PeerConnection.parse_bitfield(payload,
                                                              len(self._pieces.done)))
            elif msg_id == PIECE:
                idx, begin, data = PeerConnection.parse_piece(payload)
                inflight.pop((idx, begin), None)
                if idx == current and blocks is not None:
                    blocks[begin:begin + len(data)] = data
                    if begin in pending:
                        pending.remove(begin)
                    self._received += len(data)
                    self._limiter.consume(len(data))
                    self._note_speed(len(data))
                    if not pending:
                        ok = self._verify_piece(idx, blocks)
                        if ok and self._storage is not None:
                            self._storage.write_at(idx * self.meta.piece_length, bytes(blocks))
                        with self._writer_lock:
                            self._release_piece(idx, ok=ok)
                        current, blocks, pending = None, None, []
                        inflight.clear()
            elif msg_id == EXTENDED:
                conn.handle_extended(payload)
            elif msg_id == REQUEST:
                continue                       # 只下载不上传，忽略对端请求
            if choked and not inflight:
                time.sleep(0.1)

    def _verify_piece(self, idx: int, buf: bytearray) -> bool:
        size = self.meta.piece_size(idx)
        return hashlib.sha1(bytes(buf[:size])).digest() == self.meta.piece_hashes[idx]

    def _note_speed(self, n: int) -> None:
        now = time.time()
        self._speed_samples.append((now, n))
        cutoff = now - 5.0
        while self._speed_samples and self._speed_samples[0][0] < cutoff:
            self._speed_samples.popleft()
        total = sum(x[1] for x in self._speed_samples)
        span = max(0.5, now - (self._speed_samples[0][0] if self._speed_samples else now))
        self._speed = total / min(span, 5.0)
        self._last_progress = now
        self._emit_progress()

    def _supervise(self) -> None:
        total = len(self._pieces.done)
        while not self._stop.is_set() and not self._pause.is_set():
            if self._pieces.have >= total:
                return
            alive = [t for t in self._workers.values() if t.is_alive()]
            if not alive:
                if self._pieces.have >= total:
                    return
                self.error = "所有 peer 线程已退出，下载未完成"
                return
            if time.time() - self._last_progress > config.BT_STALL_TIMEOUT * 4:
                self.error = "长时间无有效数据，判定停滞"
                return
            time.sleep(0.3)

    def _complete(self, resumed: bool = False) -> None:
        if self._storage is not None:
            self._storage.flush()
        with self._lock:
            self.status = COMPLETED
            self.error = None
            self.downloaded = self.total_size
            self.pieces_done = len(self._pieces.done)
            self._t_end = time.time()
        self._finished.set()
        if self.trackers and self.info_hash:
            try:
                client = TrackerClient(self.peer_id, self.listen_port, self.proxy,
                                       self.use_system_proxy)
                client.announce(self.trackers, bytes.fromhex(self.info_hash), 0,
                                "completed", self.total_size, budget=5.0)
            except Exception:  # noqa: BLE001 tracker 收尾失败不影响结果
                pass
        self._emit_progress(force=True)
        _ = resumed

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
        downloaded = min(self.downloaded, total) if total else self.downloaded
        speed = self._speed if self.status == DOWNLOADING else 0.0
        eta = None
        if speed > 1 and total:
            eta = max(0.0, (total - downloaded) / speed)
        elapsed = (self._t_end or now) - (self._t0 or self.created_at)
        sources = [{"url": url, "role": "tracker",
                    "error": self.tracker_errors.get(url), "ok": not self.tracker_errors.get(url)}
                   for url in self.trackers]
        adaptive = {
            "protocol": "bittorrent",
            "info_hash": self.info_hash,
            "peers_known": self.peer_count,
            "peers_active": len(self._active_peers),
            "pieces_total": len(self._pieces.done),
            "pieces_done": self._pieces.have,
            "piece_length": self.meta.piece_length if self.meta else 0,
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
            active_connections=len(self._active_peers),
            eta=eta,
            error=self.error,
            created_at=self.created_at,
            updated_at=now,
            elapsed=round(elapsed, 3),
            range_supported=None,
            proxy=self.proxy,
            mode="bt",
            sources=sources,
            adaptive=adaptive,
            pieces_done=self._pieces.have,
            protocol="torrent",
            peers=len(self._active_peers),
            info_hash=self.info_hash or None,
        )


def is_torrent_source(source: str) -> bool:
    """判断来源是否走 BT 通道。"""
    if source.lower().startswith("magnet:?"):
        return True
    return source.lower().endswith(".torrent") and os.path.isfile(source)


def describe_size(n: int) -> str:
    return human_size(n) if n else "未知"
