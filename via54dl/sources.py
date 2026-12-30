"""多源（镜像）聚合。

单一 URL 的天花板是"服务器对单 IP 的总带宽"；多源聚合能突破它：
aria2 官方实测中，1 个源 12.2s 的 50MB 文件改为 2 个源后降到 6.2s。
本模块负责：
1. 探测主源（拿总长度 / Range 支持 / ETag）；
2. 并发探测附加源，只保留"长度一致且支持 Range"的兼容源；
3. 按成功率与实测速度加权调度，失败源进入冷却，自动回落主源。
"""
from __future__ import annotations
import logging as _dl_logging
_dl_logger = _dl_logging.getLogger(__name__)

import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .httpclient import Fetcher, FatalHTTPError, ProbeInfo, RetryableError
from .netutil import ProxySpec, parse_endpoint


@dataclass
class Source:
    url: str
    final_url: str = ""
    size: Optional[int] = None
    range_supported: bool = False
    etag: str = ""
    ok: bool = False
    role: str = "mirror"          # primary | mirror
    fails: int = 0
    inflight: int = 0
    speed: float = 0.0            # EWMA 观测速度（B/s）
    cooldown_until: float = 0.0
    error: str = ""

    @property
    def key(self) -> str:
        return self.final_url or self.url

    @property
    def host(self) -> str:
        try:
            return parse_endpoint(self.final_url or self.url).host
        except ValueError:
            return ""

    def weight(self) -> float:
        base = 1.0 + (self.speed / (2 * 1024 * 1024)) if self.speed > 0 else 1.0
        return max(0.25, base / (1 + self.fails))

    def to_dict(self) -> dict:
        return {
            "url": self.url,
            "role": self.role,
            "size": self.size,
            "range_supported": self.range_supported,
            "ok": self.ok,
            "fails": self.fails,
            "speed": round(self.speed, 2),
            "error": self.error,
        }


class SourcePool:
    """一组同长度镜像源的调度器。"""

    def __init__(self, urls: List[str], headers: Optional[Dict[str, str]] = None,
                 proxy: Optional[ProxySpec] = None,
                 probe_timeout: float = 8.0):
        uniq: List[str] = []
        for u in urls:
            u = (u or "").strip()
            if u and u not in uniq:
                uniq.append(u)
        if not uniq:
            raise ValueError("至少需要一个下载地址")
        self._headers = dict(headers or {})
        self._proxy = proxy
        self._probe_timeout = probe_timeout
        self._lock = threading.Lock()
        self.sources: List[Source] = [Source(url=u, role="primary" if i == 0 else "mirror")
                                      for i, u in enumerate(uniq)]

    # ---------------- 探测 ----------------
    def probe(self, primary_info: Optional[ProbeInfo] = None) -> Source:
        """先探主源，再并发探附加源；不兼容的源标记失效但保留在列表里。"""
        primary = self.sources[0]
        info = primary_info
        if info is None:
            fetcher = Fetcher(primary.url, self._headers, self._proxy)
            try:
                info = fetcher.probe()
            finally:
                fetcher.close()
        primary.size = info.total_size
        primary.range_supported = info.range_supported
        primary.etag = info.etag or ""
        primary.final_url = info.url
        primary.ok = True

        rest = self.sources[1:]
        if not rest:
            return primary

        threads = []
        for src in rest:
            t = threading.Thread(target=self._probe_one, args=(src, primary), daemon=True)
            t.start()
            threads.append(t)
        for t in threads:
            t.join(self._probe_timeout + 2)
        return primary

    def _probe_one(self, src: Source, primary: Source) -> None:
        fetcher = None
        try:
            fetcher = Fetcher(src.url, self._headers, self._proxy, timeout=self._probe_timeout)
            info = fetcher.probe()
            src.size = info.total_size
            src.range_supported = info.range_supported
            src.final_url = info.url
            src.etag = info.etag or ""
            if not info.range_supported:
                src.error = "不支持 Range"
            elif primary.size is not None and info.total_size and info.total_size != primary.size:
                src.error = f"长度不一致 {info.total_size} != {primary.size}"
            else:
                src.ok = True
        except (FatalHTTPError, RetryableError, OSError, ValueError) as exc:
            src.error = str(exc)[:160]
        finally:
            if fetcher is not None:
                try:
                    fetcher.close()
                except OSError as exc:
                    _dl_logger.debug("ignored: %s", exc)

    # ---------------- 调度 ----------------
    def usable(self) -> List[Source]:
        return [s for s in self.sources if s.ok and s.range_supported]

    def pick(self, exclude: Optional[set] = None) -> Optional[Source]:
        """按 权重/在途 打分挑选，优先无失败且在冷却期外的源。"""
        exclude = exclude or set()
        now = time.monotonic()
        with self._lock:
            avail = [s for s in self.sources
                     if s.ok and s.range_supported and s.key not in exclude
                     and s.cooldown_until <= now]
            if not avail:
                avail = [s for s in self.sources
                         if s.ok and s.range_supported and s.key not in exclude]
            if not avail:
                return None
            best = max(avail, key=lambda s: s.weight() / (1 + s.inflight))
            best.inflight += 1
            return best

    def done(self, src: Source, nbytes: int = 0, elapsed: float = 0.0) -> None:
        with self._lock:
            src.inflight = max(0, src.inflight - 1)
            if nbytes > 0 and elapsed > 0:
                inst = nbytes / elapsed
                src.speed = inst if src.speed <= 0 else 0.7 * src.speed + 0.3 * inst

    def report_error(self, src: Source, retryable: bool = True, cool: float = 8.0) -> None:
        with self._lock:
            src.inflight = max(0, src.inflight - 1)
            src.fails += 1
            if retryable:
                src.cooldown_until = time.monotonic() + cool * min(4, max(1, src.fails))
            else:
                src.ok = False

    def healthy_count(self) -> int:
        return len([s for s in self.sources if s.ok and s.range_supported])

    def summary(self) -> List[dict]:
        return [s.to_dict() for s in self.sources]
