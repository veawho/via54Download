"""零依赖 HLS (`.m3u8`) 视频流下载引擎。

特性：
1. 纯标准库实现（无第三方依赖）：基于项目内置 ``Fetcher`` 与 ``resolve_proxy``，
   完整继承浏览器会话 Cookie / Referer / Origin / User-Agent 与回环/内网代理绕过。
2. 自动解析 Master Playlist（择优选择最高码率清晰度）与 Media Playlist
   （支持相对 URI、`#EXT-X-MAP` fMP4 初始化分片、`#EXT-X-BYTERANGE`、
   `#EXT-X-KEY` AES-128-CBC 通过 Windows CNG ``bcrypt.dll`` 解密）。
3. 多线程分片并发拉取、断点续传（`.hls_parts/<idx>.seg`）、统一 ``RateLimiter``
   与 ``TaskSnapshot`` 契约，接入 GUI / REST / SSE / 扩展无感知差异。
"""
from __future__ import annotations
import logging as _dl_logging
_dl_logger = _dl_logging.getLogger(__name__)

import os
import queue
import random
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from . import config
from .engine import (CANCELED, COMPLETED, DOWNLOADING, ERROR, PAUSED, PENDING,
                     TaskSnapshot)
from .httpclient import DownloadError, Fetcher
from .netutil import ProxySpec, resolve_proxy
from .util import RateLimiter, SpeedMeter, remove_with_retry


class HlsError(DownloadError):
    """HLS 清单解析或分片下载失败。"""


_ATTR_RE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')


def _parse_attrs(raw: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for k, v in _ATTR_RE.findall(raw or ""):
        v = v.strip()
        if len(v) >= 2 and v.startswith('"') and v.endswith('"'):
            v = v[1:-1]
        out[k.upper()] = v
    return out


def is_hls_source(url: str, mime: str = "") -> bool:
    """判断 URL 或 MIME 是否为 HLS (`.m3u8` / `mpegurl`) 媒体清单。"""
    low_mime = (mime or "").lower()
    if "mpegurl" in low_mime:
        return True
    if not url:
        return False
    try:
        path = (urlparse(url).path or "").lower()
    except ValueError:
        path = url.lower().split("?", 1)[0]
    return path.endswith(".m3u8") or path.endswith(".m3u")


def normalize_hls_filename(filename: str, has_init_map: bool = False) -> str:
    """将 `.m3u8`/`.m3u` 或无扩展名规整为可播放视频扩展名。"""
    base = os.path.basename((filename or "").strip()) or "video.ts"
    stem, ext = os.path.splitext(base)
    if not stem:
        stem = "video"
    low_ext = ext.lower()
    if low_ext in ("", ".m3u8", ".m3u"):
        if has_init_map or shutil.which("ffmpeg"):
            return stem + ".mp4"
        return stem + ".ts"
    return base


def _parse_byterange(raw: str, default_offset: int) -> Tuple[int, int]:
    """解析 `#EXT-X-BYTERANGE:<length>[@<offset>]` -> `(offset, length)`。"""
    if "@" in raw:
        len_s, off_s = raw.split("@", 1)
        return int(off_s.strip()), int(len_s.strip())
    return default_offset, int(raw.strip())


def _parse_iv(iv_str: Optional[str], seq_num: int) -> bytes:
    if iv_str:
        s = iv_str.strip().lower()
        if s.startswith("0x"):
            s = s[2:]
        s = s.zfill(32)[-32:]
        return bytes.fromhex(s)
    return int(seq_num).to_bytes(16, "big")


@dataclass
class HlsSegment:
    index: int
    seq: int
    url: str
    duration: float = 0.0
    key_method: str = "NONE"
    key_url: str = ""
    key_iv: bytes = b""
    byterange: Optional[Tuple[int, int]] = None  # (offset, length)


@dataclass
class HlsPlaylist:
    is_master: bool
    variants: List[Tuple[int, str]] = field(default_factory=list)  # (bandwidth, url)
    media_sequence: int = 0
    init_map_url: Optional[str] = None
    init_map_byterange: Optional[Tuple[int, int]] = None
    segments: List[HlsSegment] = field(default_factory=list)


def parse_m3u8(text: str, base_url: str) -> HlsPlaylist:
    """解析 M3U8 Master 或 Media 清单并补全相对 URL。"""
    lines = [ln.strip() for ln in (text or "").replace("\r\n", "\n").split("\n") if ln.strip()]
    if not lines or not any(ln.startswith("#EXTM3U") for ln in lines[:3]):
        raise HlsError("不是有效的 M3U8 清单")

    # 1. Master Playlist
    if any(ln.startswith("#EXT-X-STREAM-INF:") for ln in lines):
        variants: List[Tuple[int, str]] = []
        pending_bw: Optional[int] = None
        for ln in lines:
            if ln.startswith("#EXT-X-STREAM-INF:"):
                attrs = _parse_attrs(ln.split(":", 1)[1])
                try:
                    pending_bw = int(attrs.get("BANDWIDTH") or attrs.get("AVERAGE-BANDWIDTH") or 0)
                except ValueError:
                    pending_bw = 0
            elif ln.startswith("#"):
                continue
            elif pending_bw is not None:
                variants.append((pending_bw, urljoin(base_url, ln)))
                pending_bw = None
        if not variants:
            raise HlsError("Master M3U8 未包含可用码率流")
        variants.sort(key=lambda item: item[0], reverse=True)
        return HlsPlaylist(is_master=True, variants=variants)

    # 2. Media Playlist
    media_seq = 0
    cur_method = "NONE"
    cur_key_url = ""
    cur_iv_raw: Optional[str] = None
    init_map_url: Optional[str] = None
    init_map_range: Optional[Tuple[int, int]] = None
    cur_duration = 0.0
    cur_range: Optional[Tuple[int, int]] = None
    last_range_end_by_url: Dict[str, int] = {}
    segments: List[HlsSegment] = []

    for ln in lines:
        if ln.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                media_seq = int(ln.split(":", 1)[1].strip())
            except ValueError:
                media_seq = 0
        elif ln.startswith("#EXT-X-KEY:"):
            attrs = _parse_attrs(ln.split(":", 1)[1])
            cur_method = (attrs.get("METHOD") or "NONE").upper()
            uri = attrs.get("URI") or ""
            cur_key_url = urljoin(base_url, uri) if uri else ""
            cur_iv_raw = attrs.get("IV")
        elif ln.startswith("#EXT-X-MAP:"):
            attrs = _parse_attrs(ln.split(":", 1)[1])
            uri = attrs.get("URI") or ""
            if uri:
                init_map_url = urljoin(base_url, uri)
                if "BYTERANGE" in attrs:
                    init_map_range = _parse_byterange(attrs["BYTERANGE"], 0)
        elif ln.startswith("#EXTINF:"):
            raw_dur = ln.split(":", 1)[1].split(",", 1)[0].strip()
            try:
                cur_duration = float(raw_dur)
            except ValueError:
                cur_duration = 0.0
        elif ln.startswith("#EXT-X-BYTERANGE:"):
            raw_br = ln.split(":", 1)[1].strip()
            # 暂时记为待解析字符串；遇到下一行分片 URL 时才能确定默认连续偏移
            cur_range = (-1, 0) if "@" not in raw_br else _parse_byterange(raw_br, 0)
            if "@" not in raw_br:
                # 用负数编码长度以便与 URI 配对后展开
                cur_range = (-int(raw_br.strip()), -1)
        elif ln.startswith("#"):
            continue
        else:
            seg_url = urljoin(base_url, ln)
            idx = len(segments)
            seq = media_seq + idx
            br: Optional[Tuple[int, int]] = None
            if cur_range is not None:
                if cur_range[1] == -1 and cur_range[0] < 0:
                    length = -cur_range[0]
                    offset = last_range_end_by_url.get(seg_url, 0)
                    br = (offset, length)
                else:
                    br = cur_range
                last_range_end_by_url[seg_url] = br[0] + br[1]
                cur_range = None
            iv_bytes = _parse_iv(cur_iv_raw, seq) if cur_method == "AES-128" else b""
            segments.append(
                HlsSegment(
                    index=idx,
                    seq=seq,
                    url=seg_url,
                    duration=cur_duration,
                    key_method=cur_method,
                    key_url=cur_key_url,
                    key_iv=iv_bytes,
                    byterange=br,
                )
            )
            cur_duration = 0.0

    if not segments:
        raise HlsError("Media M3U8 不含任何分片")
    return HlsPlaylist(
        is_master=False,
        media_sequence=media_seq,
        init_map_url=init_map_url,
        init_map_byterange=init_map_range,
        segments=segments,
    )


def _aes128_cbc_decrypt(data: bytes, key: bytes, iv: bytes) -> bytes:
    """使用 Windows CNG (bcrypt.dll) 进行零依赖 AES-128-CBC (PKCS#7) 解密。"""
    if os.name != "nt":
        raise HlsError("当前系统不支持内置 CNG AES-128 解密")
    if len(key) != 16:
        raise HlsError(f"AES-128 密钥长度异常：{len(key)}")
    if len(iv) != 16:
        iv = (iv + b"\x00" * 16)[:16]
    if not data:
        return b""

    import ctypes
    from ctypes import wintypes

    bcrypt = ctypes.windll.bcrypt
    BCRYPT_ALG_HANDLE = ctypes.c_void_p
    BCRYPT_KEY_HANDLE = ctypes.c_void_p
    NTSTATUS = ctypes.c_long
    BCRYPT_BLOCK_PADDING = 0x00000001

    bcrypt.BCryptOpenAlgorithmProvider.argtypes = [
        ctypes.POINTER(BCRYPT_ALG_HANDLE), wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.ULONG
    ]
    bcrypt.BCryptOpenAlgorithmProvider.restype = NTSTATUS
    bcrypt.BCryptCloseAlgorithmProvider.argtypes = [BCRYPT_ALG_HANDLE, wintypes.ULONG]
    bcrypt.BCryptCloseAlgorithmProvider.restype = NTSTATUS
    bcrypt.BCryptSetProperty.argtypes = [
        ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_void_p, wintypes.ULONG, wintypes.ULONG
    ]
    bcrypt.BCryptSetProperty.restype = NTSTATUS
    bcrypt.BCryptGetProperty.argtypes = [
        ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_void_p, wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG), wintypes.ULONG
    ]
    bcrypt.BCryptGetProperty.restype = NTSTATUS
    bcrypt.BCryptGenerateSymmetricKey.argtypes = [
        BCRYPT_ALG_HANDLE, ctypes.POINTER(BCRYPT_KEY_HANDLE),
        ctypes.c_void_p, wintypes.ULONG,
        ctypes.c_void_p, wintypes.ULONG, wintypes.ULONG
    ]
    bcrypt.BCryptGenerateSymmetricKey.restype = NTSTATUS
    bcrypt.BCryptDestroyKey.argtypes = [BCRYPT_KEY_HANDLE]
    bcrypt.BCryptDestroyKey.restype = NTSTATUS
    bcrypt.BCryptDecrypt.argtypes = [
        BCRYPT_KEY_HANDLE, ctypes.c_void_p, wintypes.ULONG, ctypes.c_void_p,
        ctypes.c_void_p, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG), wintypes.ULONG
    ]
    bcrypt.BCryptDecrypt.restype = NTSTATUS

    alg = BCRYPT_ALG_HANDLE()
    hkey = BCRYPT_KEY_HANDLE()
    try:
        st = bcrypt.BCryptOpenAlgorithmProvider(ctypes.byref(alg), "AES", None, 0)
        if st < 0:
            raise HlsError(f"BCryptOpenAlgorithmProvider 失败: 0x{st & 0xffffffff:08x}")

        mode_buf = ctypes.create_unicode_buffer("ChainingModeCBC")
        st = bcrypt.BCryptSetProperty(
            alg, "ChainingMode", mode_buf, ctypes.sizeof(mode_buf), 0
        )
        if st < 0:
            raise HlsError(f"BCryptSetProperty(CBC) 失败: 0x{st & 0xffffffff:08x}")

        obj_len = wintypes.ULONG(0)
        cb_res = wintypes.ULONG(0)
        st = bcrypt.BCryptGetProperty(
            alg, "ObjectLength", ctypes.byref(obj_len), ctypes.sizeof(obj_len),
            ctypes.byref(cb_res), 0
        )
        if st < 0 or obj_len.value <= 0:
            raise HlsError(f"BCryptGetProperty(ObjectLength) 失败: 0x{st & 0xffffffff:08x}")

        key_obj = (ctypes.c_ubyte * obj_len.value)()
        key_buf = (ctypes.c_ubyte * len(key)).from_buffer_copy(key)
        st = bcrypt.BCryptGenerateSymmetricKey(
            alg, ctypes.byref(hkey), key_obj, obj_len.value, key_buf, len(key), 0
        )
        if st < 0:
            raise HlsError(f"BCryptGenerateSymmetricKey 失败: 0x{st & 0xffffffff:08x}")

        src_buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
        iv_q = (ctypes.c_ubyte * 16).from_buffer_copy(iv)
        out_len = wintypes.ULONG(0)
        st = bcrypt.BCryptDecrypt(
            hkey, src_buf, len(data), None, iv_q, 16,
            None, 0, ctypes.byref(out_len), BCRYPT_BLOCK_PADDING
        )
        if st < 0:
            raise HlsError(f"BCryptDecrypt(size) 失败: 0x{st & 0xffffffff:08x}")

        dst_buf = (ctypes.c_ubyte * max(1, out_len.value))()
        iv_d = (ctypes.c_ubyte * 16).from_buffer_copy(iv)
        written = wintypes.ULONG(0)
        st = bcrypt.BCryptDecrypt(
            hkey, src_buf, len(data), None, iv_d, 16,
            dst_buf, out_len.value, ctypes.byref(written), BCRYPT_BLOCK_PADDING
        )
        if st < 0:
            raise HlsError(f"BCryptDecrypt 失败: 0x{st & 0xffffffff:08x}")
        return bytes(dst_buf[:written.value])
    finally:
        if hkey:
            bcrypt.BCryptDestroyKey(hkey)
        if alg:
            bcrypt.BCryptCloseAlgorithmProvider(alg, 0)


class HlsTask:
    """HLS (`.m3u8`) 多线程分片下载任务。"""

    def __init__(
        self,
        url: str,
        out_path: str,
        connections: int = config.DEFAULT_CONNECTIONS,
        headers: Optional[Dict[str, str]] = None,
        proxy: Optional[str] = None,
        use_system_proxy: bool = True,
        rate_limit: Optional[float] = None,
        verify_existing: bool = True,
        on_progress: Optional[Callable[[TaskSnapshot], None]] = None,
        task_id: Optional[str] = None,
    ) -> None:
        self.id = task_id or f"hls_{int(time.time() * 1000)}_{random.randint(1000, 9999)}"
        self.url = url
        self.out_path = os.path.abspath(out_path)
        self.requested_connections = max(1, min(16, int(connections or config.DEFAULT_CONNECTIONS)))
        self.headers = dict(headers or {})
        self.proxy = proxy
        self.use_system_proxy = use_system_proxy
        self.proxy_spec: Optional[ProxySpec] = resolve_proxy(url, proxy, use_system_proxy)
        self.rate_limit = rate_limit
        self.verify_existing = verify_existing
        self.on_progress = on_progress

        self.parts_dir = self.out_path + ".hls_parts"
        self.status = PENDING
        self.error: Optional[str] = None
        self.total_size: Optional[int] = None
        self.downloaded = 0
        self.pieces_done = 0
        self._total_segments = 0

        self.created_at = time.time()
        self.updated_at = self.created_at
        self._t0: Optional[float] = None
        self._t_end: Optional[float] = None

        self._meter = SpeedMeter(config.SPEED_WINDOW)
        self._limiter = RateLimiter(rate_limit)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._pause_req = threading.Event()
        self._finished = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._active_workers = 0
        self._fetchers: List[Fetcher] = []
        self._key_cache: Dict[str, bytes] = {}
        self._delete_on_cancel = False

    def set_progress_callback(
        self, cb: Optional[Callable[[TaskSnapshot], None]]
    ) -> None:
        self.on_progress = cb

    def start(self, wait: bool = False, timeout: Optional[float] = None) -> "HlsTask":
        with self._lock:
            if self.status not in (PENDING, PAUSED, ERROR):
                return self
            self._stop.clear()
            self._pause_req.clear()
            self._finished.clear()
            self.error = None
            self.status = DOWNLOADING
            self._t0 = self._t0 or time.time()
            self._t_end = None
            self._thread = threading.Thread(
                target=self._run_guarded, name=f"hls-{self.id}", daemon=True
            )
            self._thread.start()
        if wait:
            self.wait(timeout)
        return self

    def wait(self, timeout: Optional[float] = None) -> str:
        self._finished.wait(timeout)
        th = self._thread
        if th is not None and th.is_alive():
            th.join(timeout)
        return self.status

    def pause(self) -> str:
        with self._lock:
            if self.status == DOWNLOADING:
                self._pause_req.set()
                self.status = PAUSED
        self._close_fetchers()
        return self.status

    def resume(self) -> str:
        if self.status in (PAUSED, ERROR):
            self.start()
        return self.status

    def cancel(self, delete_file: bool = False) -> str:
        with self._lock:
            self._stop.set()
            self.status = CANCELED
            self._t_end = time.time()
            self._delete_on_cancel = bool(delete_file and self.out_path)
        self._close_fetchers()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(3.0)
        if self._delete_on_cancel:
            remove_with_retry(self.out_path)
            shutil.rmtree(self.parts_dir, ignore_errors=True)
        self._finished.set()
        return self.status

    def snapshot(self) -> TaskSnapshot:
        with self._lock:
            now = time.time()
            end = self._t_end if self._t_end else now
            elapsed = (end - self._t0) if self._t0 else 0.0
            speed = self._meter.tick(self.downloaded) if self.status == DOWNLOADING else 0.0
            eta: Optional[float] = None
            if self.status == DOWNLOADING and speed > 0 and self.total_size:
                rem = max(0, self.total_size - self.downloaded)
                eta = rem / speed
            return TaskSnapshot(
                id=self.id,
                url=self.url,
                out_path=self.out_path,
                total_size=self.total_size,
                downloaded=self.downloaded,
                status=self.status,
                speed=speed,
                connections=self.requested_connections,
                active_connections=self._active_workers,
                eta=eta,
                error=self.error,
                created_at=self.created_at,
                updated_at=now,
                elapsed=elapsed,
                range_supported=True,
                proxy=str(self.proxy_spec) if self.proxy_spec else None,
                mode="hls",
                pieces_done=self.pieces_done,
                protocol="hls",
            )

    def _emit_progress(self) -> None:
        cb = self.on_progress
        if cb is not None:
            try:
                cb(self.snapshot())
            except Exception as exc:
                _dl_logger.debug("ignored: %s", exc)

    def _close_fetchers(self) -> None:
        with self._lock:
            fs = list(self._fetchers)
            self._fetchers.clear()
        for f in fs:
            try:
                f.close()
            except Exception as exc:
                _dl_logger.debug("ignored: %s", exc)

    def _fetch_bytes(
        self, url: str, byterange: Optional[Tuple[int, int]] = None
    ) -> bytes:
        if self._stop.is_set() or self._pause_req.is_set():
            raise HlsError("已停止")
        spec = resolve_proxy(url, self.proxy, self.use_system_proxy)
        fetcher = Fetcher(url, self.headers, spec)
        with self._lock:
            self._fetchers.append(fetcher)
        chunks: List[bytes] = []
        try:
            it = (
                fetcher.iter_range(byterange[0], byterange[0] + byterange[1])
                if byterange is not None
                else fetcher.iter_full()
            )
            for chunk in it:
                if self._stop.is_set() or self._pause_req.is_set():
                    raise HlsError("已停止")
                self._limiter.consume(len(chunk))
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            with self._lock:
                if fetcher in self._fetchers:
                    self._fetchers.remove(fetcher)
            try:
                fetcher.close()
            except Exception as exc:
                _dl_logger.debug("ignored: %s", exc)

    def _resolve_media_playlist(self) -> HlsPlaylist:
        cur_url = self.url
        for _ in range(4):
            raw = self._fetch_bytes(cur_url)
            text = raw.decode("utf-8", errors="replace")
            pl = parse_m3u8(text, cur_url)
            if not pl.is_master:
                return pl
            cur_url = pl.variants[0][1]
        raise HlsError("M3U8 嵌套层级过深")

    def _get_key(self, key_url: str) -> bytes:
        with self._lock:
            cached = self._key_cache.get(key_url)
        if cached is not None:
            return cached
        raw = self._fetch_bytes(key_url)
        if len(raw) != 16:
            raise HlsError(f"密钥返回长度异常：{len(raw)}")
        with self._lock:
            self._key_cache[key_url] = raw
        return raw

    def _seg_paths(self, idx: int) -> Tuple[str, str]:
        seg = os.path.join(self.parts_dir, f"{idx:06d}.seg")
        done = seg + ".done"
        return seg, done

    def _run_guarded(self) -> None:
        try:
            self._run()
        except Exception as exc:  # noqa: BLE001
            if self._stop.is_set():
                self.status = CANCELED
            elif self._pause_req.is_set():
                self.status = PAUSED
            else:
                self.status = ERROR
                self.error = f"{type(exc).__name__}: {exc}"
        finally:
            self._close_fetchers()
            if self._stop.is_set():
                self.status = CANCELED
                if self._delete_on_cancel:
                    remove_with_retry(self.out_path)
                    shutil.rmtree(self.parts_dir, ignore_errors=True)
            elif self._pause_req.is_set():
                self.status = PAUSED
            self._t_end = self._t_end or time.time()
            self._emit_progress()
            self._finished.set()

    def _run(self) -> None:
        os.makedirs(self.parts_dir, exist_ok=True)
        os.makedirs(os.path.dirname(self.out_path), exist_ok=True)

        pl = self._resolve_media_playlist()
        total_segs = len(pl.segments)
        self._total_segments = total_segs

        # 若有 init map (#EXT-X-MAP)，先拉取保存
        init_path = os.path.join(self.parts_dir, "init.seg")
        init_done = init_path + ".done"
        if pl.init_map_url and not os.path.exists(init_done):
            init_data = self._fetch_bytes(pl.init_map_url, pl.init_map_byterange)
            with open(init_path + ".tmp", "wb") as fh:
                fh.write(init_data)
            os.replace(init_path + ".tmp", init_path)
            with open(init_done, "w", encoding="utf-8") as fh:
                fh.write("1")

        # 若目标尚未决定为 mp4 且存在 init map（fMP4），保持兼容用户路径；
        # 若调用方来自默认建议以 .ts 结尾可不强制改名以免破坏预期 out_path。

        # 统计已缓存的分片以支持断点续传
        pending_q: "queue.Queue[HlsSegment]" = queue.Queue()
        done_bytes = 0
        done_count = 0
        for seg in pl.segments:
            seg_file, done_flag = self._seg_paths(seg.index)
            if self.verify_existing and os.path.exists(done_flag) and os.path.exists(seg_file):
                done_bytes += os.path.getsize(seg_file)
                done_count += 1
            else:
                pending_q.put(seg)

        with self._lock:
            self.pieces_done = done_count
            self.downloaded = done_bytes
            if done_count > 0:
                avg = max(1, done_bytes // done_count)
                self.total_size = max(done_bytes, avg * total_segs)
        self._emit_progress()

        errors: List[BaseException] = []
        last_emit = [time.monotonic()]
        workers_n = min(self.requested_connections, max(1, pending_q.qsize()))

        def worker() -> None:
            with self._lock:
                self._active_workers += 1
            try:
                while not self._stop.is_set() and not self._pause_req.is_set():
                    try:
                        seg = pending_q.get_nowait()
                    except queue.Empty:
                        return
                    try:
                        data = self._download_segment(seg)
                        seg_file, done_flag = self._seg_paths(seg.index)
                        tmp_file = seg_file + ".tmp"
                        with open(tmp_file, "wb") as fh:
                            fh.write(data)
                        os.replace(tmp_file, seg_file)
                        with open(done_flag, "w", encoding="utf-8") as fh:
                            fh.write("1")
                        with self._lock:
                            self.pieces_done += 1
                            self.downloaded += len(data)
                            if self.pieces_done > 0:
                                avg = max(1, self.downloaded // self.pieces_done)
                                self.total_size = max(self.downloaded, avg * total_segs)
                        now = time.monotonic()
                        if now - last_emit[0] >= 0.25:
                            last_emit[0] = now
                            self._emit_progress()
                    except Exception as exc:  # noqa: BLE001
                        with self._lock:
                            errors.append(exc)
                        return
                    finally:
                        pending_q.task_done()
            finally:
                with self._lock:
                    self._active_workers = max(0, self._active_workers - 1)

        if workers_n > 0 and not pending_q.empty():
            threads = [
                threading.Thread(target=worker, name=f"hls-w{i}-{self.id}", daemon=True)
                for i in range(workers_n)
            ]
            for th in threads:
                th.start()
            for th in threads:
                th.join()

        if self._stop.is_set():
            self.status = CANCELED
            return
        if self._pause_req.is_set():
            self.status = PAUSED
            return
        if errors:
            raise errors[0]

        self._merge_segments(pl, total_segs, init_path if pl.init_map_url else None)
        with self._lock:
            final_size = os.path.getsize(self.out_path)
            self.downloaded = final_size
            self.total_size = final_size
            self.status = COMPLETED
            self._t_end = time.time()
        shutil.rmtree(self.parts_dir, ignore_errors=True)

    def _download_segment(self, seg: HlsSegment) -> bytes:
        last_exc: Optional[BaseException] = None
        for attempt in range(3):
            if self._stop.is_set() or self._pause_req.is_set():
                raise HlsError("已停止")
            try:
                raw = self._fetch_bytes(seg.url, seg.byterange)
                if seg.key_method == "AES-128" and seg.key_url:
                    key = self._get_key(seg.key_url)
                    return _aes128_cbc_decrypt(raw, key, seg.key_iv)
                if seg.key_method not in ("NONE", ""):
                    raise HlsError(f"暂不支持的 HLS 加密方式：{seg.key_method}")
                return raw
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if self._stop.is_set() or self._pause_req.is_set():
                    raise
                if attempt < 2:
                    time.sleep(0.3 * (attempt + 1))
        assert last_exc is not None
        raise last_exc

    def _merge_segments(
        self, pl: HlsPlaylist, total_segs: int, init_path: Optional[str]
    ) -> None:
        concat_tmp = self.out_path + ".concat.tmp"
        with open(concat_tmp, "wb") as out_fh:
            if init_path and os.path.exists(init_path):
                with open(init_path, "rb") as in_fh:
                    shutil.copyfileobj(in_fh, out_fh)
            for idx in range(total_segs):
                seg_file, _ = self._seg_paths(idx)
                with open(seg_file, "rb") as in_fh:
                    shutil.copyfileobj(in_fh, out_fh)

        if (
            self.out_path.lower().endswith(".mp4")
            and not pl.init_map_url
            and shutil.which("ffmpeg")
        ):
            remux_tmp = self.out_path + ".remux.mp4"
            try:
                res = subprocess.run(
                    [
                        "ffmpeg",
                        "-y",
                        "-loglevel",
                        "error",
                        "-i",
                        concat_tmp,
                        "-c",
                        "copy",
                        "-bsf:a",
                        "aac_adtstoasc",
                        remux_tmp,
                    ],
                    capture_output=True,
                    timeout=180,
                )
                if res.returncode == 0 and os.path.exists(remux_tmp):
                    os.replace(remux_tmp, self.out_path)
                    remove_with_retry(concat_tmp, attempts=5, delay=0.05)
                    return
            except Exception as exc:
                _dl_logger.debug("ignored: %s", exc)
            remove_with_retry(remux_tmp, attempts=5, delay=0.05)

        os.replace(concat_tmp, self.out_path)
