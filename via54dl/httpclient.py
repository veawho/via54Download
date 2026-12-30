"""零依赖 HTTP/1.1 客户端。

为什么不用 http.client / requests：
1. 需要精确控制 socket 生命周期 —— 一个连接要连续发几十个 Range 请求（IDM 的"连接复用"）；
2. 需要与自建代理隧道（CONNECT / SOCKS5）无缝拼接；
3. 需要显式发送 `Accept-Encoding: identity`，防止服务端压缩破坏 Range 语义与总长度。

对外只暴露 Fetcher：负责重定向、探测、区间流式下载。
"""
from __future__ import annotations
import logging as _dl_logging
_dl_logger = _dl_logging.getLogger(__name__)

import socket
import ssl
import threading
from dataclasses import dataclass, field
from typing import Dict, Iterator, Optional, Tuple
from urllib.parse import urljoin

from . import config
from .netutil import Endpoint, ProxySpec, open_tcp, parse_endpoint, ssl_context


# ---------------- 异常族 ----------------
class DownloadError(Exception):
    """下载过程中的可归类错误。"""


class RangeNotSupported(DownloadError):
    """服务端忽略 Range，返回 200 全量。"""


class RetryableError(DownloadError):
    """瞬时错误，可退避重试。

    携带 status / retry_after 供自适应并发控制器做乘性退避，
    不解析异常文本。
    """

    def __init__(self, message: str, status: Optional[int] = None,
                 retry_after: float = 0.0):
        super().__init__(message)
        self.status = status
        self.retry_after = float(retry_after or 0.0)


class FatalHTTPError(DownloadError):
    """不可重试（4xx 等）。"""


@dataclass
class ProbeInfo:
    url: str                  # 重定向后的最终 URL
    total_size: Optional[int]
    range_supported: bool
    content_type: str = ""
    etag: str = ""
    last_modified: str = ""
    status: int = 0


# ---------------- 响应 ----------------
class Response:
    """一次 HTTP 响应。body 必须读完（或调用 close）才能复用连接。"""

    __slots__ = ("status", "reason", "headers", "_reader", "_session",
                 "_chunked", "_length", "_closed", "_keep_alive")

    def __init__(self, session: "HttpSession", status: int, reason: str,
                 headers: Dict[str, str], keep_alive: bool, chunked: bool,
                 length: Optional[int]):
        self._session = session
        self.status = status
        self.reason = reason
        self.headers = headers
        self._keep_alive = keep_alive
        self._chunked = chunked
        self._length = length
        self._closed = False

    # --- body 读取 ---
    def iter_body(self) -> Iterator[bytes]:
        reader = self._session._reader
        if reader is None:
            raise RetryableError("连接已失效")
        try:
            if self._chunked:
                yield from self._iter_chunked(reader)
            elif self._length is not None:
                remaining = self._length
                while remaining > 0:
                    chunk = reader.read(min(config.READ_BUF, remaining))
                    if not chunk:
                        raise RetryableError("传输中断：未收满 Content-Length")
                    remaining -= len(chunk)
                    yield chunk
            else:
                while True:
                    chunk = reader.read(config.READ_BUF)
                    if not chunk:
                        break
                    yield chunk
                self._keep_alive = False  # 无长度标记，只能读到 EOF
        finally:
            self._closed = True
            self._recycle()

    def _iter_chunked(self, reader) -> Iterator[bytes]:
        while True:
            line = reader.readline(65536)
            if not line:
                raise RetryableError("chunked 流意外结束")
            size_str = line.split(b";", 1)[0].strip()
            try:
                size = int(size_str, 16)
            except ValueError:
                raise RetryableError(f"chunk 长度非法: {size_str!r}")
            if size == 0:
                # 吃掉 trailer
                while True:
                    trailer = reader.readline(65536)
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                return
            remaining = size
            while remaining > 0:
                chunk = reader.read(min(config.READ_BUF, remaining))
                if not chunk:
                    raise RetryableError("chunk 数据不完整")
                remaining -= len(chunk)
                yield chunk
            reader.read(2)  # CRLF

    def _recycle(self) -> None:
        if self._keep_alive:
            self._session._idle_since = True
        else:
            self._session.close()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            # 未读完就关：连接不可复用
            self._session.close()

    def header(self, name: str, default: str = "") -> str:
        return self.headers.get(name.lower(), default)


# ---------------- 会话 ----------------
class HttpSession:
    """一条可复用的 HTTP/1.1 连接（可能经由代理隧道）。"""

    def __init__(self, endpoint: Endpoint, proxy: Optional[ProxySpec],
                 timeout: float = config.READ_TIMEOUT):
        self._endpoint = endpoint
        self._proxy = proxy
        self._timeout = timeout
        self._sock: Optional[socket.socket] = None
        self._reader = None
        self._idle_since = False

    # --- 连接管理 ---
    def _connect(self) -> None:
        raw = open_tcp(self._endpoint.host, self._endpoint.port,
                       config.CONNECT_TIMEOUT, self._proxy)
        if self._endpoint.is_tls:
            ctx = ssl_context()
            try:
                raw = ctx.wrap_socket(raw, server_hostname=self._endpoint.host)
            except ssl.SSLError:
                try:
                    raw.close()
                finally:
                    raise
        raw.settimeout(self._timeout)
        self._sock = raw
        self._reader = raw.makefile("rb", buffering=64 * 1024)

    @property
    def alive(self) -> bool:
        return self._sock is not None

    def close(self) -> None:
        reader, self._reader = self._reader, None
        sock, self._sock = self._sock, None
        try:
            if reader is not None:
                reader.close()
        except Exception as exc:
            _dl_logger.debug("ignored: %s", exc)
        try:
            if sock is not None:
                sock.close()
        except Exception as exc:
            _dl_logger.debug("ignored: %s", exc)

    # --- 请求 ---
    def request(self, method: str, path: str,
                headers: Optional[Dict[str, str]] = None) -> Response:
        if self._sock is None:
            self._connect()
            assert self._sock is not None
        base = {
            "Host": self._host_header(),
            "User-Agent": config.USER_AGENT,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Connection": "keep-alive",
        }
        if headers:
            for k, v in headers.items():
                if v is None:
                    base.pop(k, None)
                else:
                    base[k] = v
        lines = [f"{method} {path} HTTP/1.1"]
        lines.extend(f"{k}: {v}" for k, v in base.items())
        lines.append("")
        lines.append("")
        payload = "\r\n".join(lines).encode("latin-1", "replace")
        try:
            self._sock.sendall(payload)
        except OSError as exc:
            self.close()
            raise RetryableError(f"发送请求失败: {exc}") from exc
        return self._read_response()

    def _host_header(self) -> str:
        ep = self._endpoint
        default = 443 if ep.is_tls else 80
        return ep.host if ep.port == default else f"{ep.host}:{ep.port}"

    def _read_response(self) -> Response:
        assert self._reader is not None
        reader = self._reader
        while True:
            status_line = reader.readline(8192)
            if not status_line:
                self.close()
                raise RetryableError("连接被对端关闭（无响应）")
            try:
                text = status_line.decode("latin-1").strip()
                version, rest = text.split(" ", 1)
                code_str, _, reason = rest.partition(" ")
                status = int(code_str)
            except Exception:
                self.close()
                raise RetryableError(f"状态行非法: {status_line[:100]!r}")
            headers = self._read_headers(reader)
            # 跳过 1xx 中间响应（100-continue 等）
            if 100 <= status < 200:
                continue
            break

        conn_hdr = headers.get("connection", "").lower()
        if "close" in conn_hdr:
            keep_alive = False
        elif "keep-alive" in conn_hdr:
            keep_alive = True
        else:
            keep_alive = version.upper() != "HTTP/1.0"

        chunked = "chunked" in headers.get("transfer-encoding", "").lower()
        length: Optional[int] = None
        raw_len = headers.get("content-length")
        if raw_len is not None and not chunked:
            try:
                length = int(raw_len)
            except ValueError:
                length = None
        if not chunked and length is None:
            keep_alive = False
        return Response(self, status, reason, headers, keep_alive, chunked, length)

    @staticmethod
    def _read_headers(reader) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        total = 0
        while True:
            line = reader.readline(65536)
            if not line:
                raise RetryableError("响应头不完整")
            total += len(line)
            if total > 128 * 1024:
                raise RetryableError("响应头过大")
            if line in (b"\r\n", b"\n"):
                return headers
            try:
                text = line.decode("latin-1").strip()
            except Exception:
                continue
            if ":" not in text:
                continue
            k, v = text.split(":", 1)
            k = k.strip().lower()
            v = v.strip()
            if k in headers:  # 同名头合并
                headers[k] = headers[k] + ", " + v
            else:
                headers[k] = v


# ---------------- 高层 Fetcher ----------------
class Fetcher:
    """一个 worker 独占的下载句柄：处理重定向、探测与区间下载。"""

    def __init__(self, url: str, headers: Optional[Dict[str, str]] = None,
                 proxy: Optional[ProxySpec] = None,
                 timeout: float = config.READ_TIMEOUT):
        self.origin_url = url
        self.final_url = url
        self.headers = dict(headers or {})
        self.proxy = proxy
        self.timeout = timeout
        self._endpoint = parse_endpoint(url)
        self._session = HttpSession(self._endpoint, proxy, timeout)

    # --- 内部 ---
    def _reset_session(self) -> None:
        self._session.close()
        self._session = HttpSession(self._endpoint, self.proxy, self.timeout)

    def _apply_redirect(self, location: str, current_url: str) -> None:
        target = urljoin(current_url, location)
        self.final_url = target
        self._endpoint = parse_endpoint(target)
        self._reset_session()

    def close(self) -> None:
        self._session.close()

    # --- 探测 ---
    def probe(self) -> ProbeInfo:
        """用 `Range: bytes=0-0` 探测：既能拿到总长度，又能验证 206 支持。"""
        url = self.origin_url
        for _ in range(config.MAX_REDIRECTS):
            resp = self._session.request("GET", self._endpoint.path, {
                **self.headers,
                "Range": "bytes=0-0",
            })
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.header("location")
                resp.close()
                if not loc:
                    raise FatalHTTPError(f"重定向缺少 Location: {resp.status}")
                self._apply_redirect(loc, url)
                url = self.final_url
                continue
            if resp.status == 416:
                # 空文件或无法满足区间
                total = _parse_total_from_content_range(resp.header("content-range"))
                resp.close()
                return ProbeInfo(url=url, total_size=total or 0,
                                 range_supported=False, status=416)
            if resp.status not in (200, 206):
                resp.close()
                raise FatalHTTPError(f"HTTP {resp.status} {resp.reason}")

            content_type = resp.header("content-type")
            etag = resp.header("etag")
            last_mod = resp.header("last-modified")
            if resp.status == 206:
                total = _parse_total_from_content_range(resp.header("content-range"))
                resp.close()
                return ProbeInfo(url=url, total_size=total, range_supported=True,
                                 content_type=content_type, etag=etag,
                                 last_modified=last_mod, status=206)

            # 200：服务端忽略了 Range
            length = _to_int(resp.header("content-length"))
            resp.close()
            return ProbeInfo(url=url, total_size=length, range_supported=False,
                             content_type=content_type, etag=etag,
                             last_modified=last_mod, status=200)
        raise FatalHTTPError("重定向次数超限")

    # --- 区间下载 ---
    def iter_range(self, start: int, end: Optional[int]) -> Iterator[bytes]:
        """下载 [start, end) 区间；end=None 表示到文件末尾。"""
        url = self.final_url
        redirects = 0
        while True:
            range_val = f"bytes={start}-{'' if end is None else end - 1}"
            resp = self._session.request("GET", self._endpoint.path, {
                **self.headers,
                "Range": range_val,
            })
            if resp.status == 206:
                yield from resp.iter_body()
                return
            if resp.status == 200:
                resp.close()
                raise RangeNotSupported("服务端忽略 Range，需退化为单连接")
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.header("location")
                resp.close()
                redirects += 1
                if not loc or redirects > config.MAX_REDIRECTS:
                    raise FatalHTTPError("重定向异常")
                self._apply_redirect(loc, url)
                url = self.final_url
                continue
            if resp.status in (408, 429, 500, 502, 503, 504):
                retry_after = _to_int(resp.header("retry-after")) or 0
                status = resp.status
                resp.close()
                raise RetryableError(f"HTTP {status}，建议退避 {retry_after}s",
                                     status=status, retry_after=float(retry_after))
            resp.close()
            raise FatalHTTPError(f"HTTP {resp.status} {resp.reason}")

    def iter_full(self) -> Iterator[bytes]:
        """单连接整文件下载（用于服务端不支持 Range 的退化路径）。"""
        url = self.final_url
        redirects = 0
        while True:
            resp = self._session.request("GET", self._endpoint.path, dict(self.headers))
            if resp.status == 200:
                yield from resp.iter_body()
                return
            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.header("location")
                resp.close()
                redirects += 1
                if not loc or redirects > config.MAX_REDIRECTS:
                    raise FatalHTTPError("重定向异常")
                self._apply_redirect(loc, url)
                url = self.final_url
                continue
            if resp.status in (408, 429, 500, 502, 503, 504):
                status = resp.status
                resp.close()
                raise RetryableError(f"HTTP {status}", status=status)
            resp.close()
            raise FatalHTTPError(f"HTTP {resp.status} {resp.reason}")


def _to_int(value: Optional[str]) -> Optional[int]:
    if not value:
        return None
    try:
        return int(value.strip())
    except (ValueError, AttributeError):
        return None


def _parse_total_from_content_range(value: str) -> Optional[int]:
    """解析 `bytes 0-0/12345` 中的总长度。"""
    if not value or "/" not in value:
        return None
    tail = value.rsplit("/", 1)[1].strip()
    if tail == "*":
        return None
    return _to_int(tail)
