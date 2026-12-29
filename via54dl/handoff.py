"""浏览器下载接管（browser handoff）。

思路：浏览器里点下载的瞬间，扩展把「真实请求上下文」（URL、Referer、Cookie、
User-Agent、文件名、体积）整体交给 via54dl，由多连接引擎接管。这样既拿到了
浏览器会话态的下载权限，又能享受分片加速 / 断点续传 / 统一队列。

本模块只做协议层的校验与规整，不依赖任何第三方库，也不绑定具体浏览器：
Chrome / Edge（MV3 扩展）只是最初级的接入方。
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse

ALLOWED_SCHEMES = ("http", "https")
HANDOFF_TOKEN_HEADER = "X-API-Token"
MAX_URL_LEN = 8192
DEDUPE_TTL = 5.0
# 浏览器里这些协议不走下载引擎
SKIP_SCHEMES = ("blob:", "data:", "filesystem:", "chrome:", "edge:", "about:")

MIME_EXT_MAP: Dict[str, str] = {
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/x-matroska": ".mkv",
    "video/quicktime": ".mov",
    "video/x-flv": ".flv",
    "video/x-msvideo": ".avi",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/flac": ".flac",
    "audio/ogg": ".ogg",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/aac": ".aac",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/avif": ".avif",
    "image/svg+xml": ".svg",
    "application/pdf": ".pdf",
    "application/zip": ".zip",
    "application/x-rar-compressed": ".rar",
    "application/x-7z-compressed": ".7z",
    "application/epub+zip": ".epub",
    "application/gzip": ".gz",
    "text/html": ".html",
    "text/plain": ".txt",
}

def _ext_for_mime(mime: str) -> str:
    low = (mime or "").split(";", 1)[0].strip().lower()
    return MIME_EXT_MAP.get(low, "")

_BAD_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


class HandoffError(Exception):
    """接手指令不合法。"""


def sanitize_filename(name: str, fallback: str = "download.bin") -> str:
    name = (name or "").strip()
    if not name:
        return fallback
    name = os_basename(unquote(name))
    name = _BAD_NAME.sub("_", name).strip(" .")
    if not name or name in (".", ".."):
        return fallback
    return name[:180]


def os_basename(path: str) -> str:
    path = (path or "").replace("\\", "/")
    return path.rsplit("/", 1)[-1]


def filename_from_url(url: str) -> str:
    path = urlparse(url).path or ""
    return os_basename(path)


@dataclass
class HandoffRequest:
    url: str
    filename: str = ""
    referer: str = ""
    cookie: str = ""
    user_agent: str = ""
    origin: str = ""
    mime: str = ""
    size: Optional[int] = None
    connections: Optional[int] = None
    proxy: Optional[str] = None
    use_system_proxy: bool = True
    source_app: str = "browser"
    extra_headers: Dict[str, str] = field(default_factory=dict)

    def headers(self) -> Dict[str, str]:
        out: Dict[str, str] = {}
        if self.user_agent:
            out["User-Agent"] = self.user_agent
        if self.referer:
            out["Referer"] = self.referer
        if self.cookie:
            out["Cookie"] = self.cookie
        if self.origin:
            out["Origin"] = self.origin
        out["Accept"] = "*/*"
        for key, value in (self.extra_headers or {}).items():
            if not key or not isinstance(value, str):
                continue
            low = key.strip().lower()
            # 逐个连接重新计算的部分交给引擎自己处理
            if low in ("range", "connection", "content-length", "host",
                       "accept-encoding", "transfer-encoding"):
                continue
            out[key.strip()] = value
        return out

    def describe(self) -> dict:
        return {
            "url": self.url,
            "filename": self.filename,
            "has_cookie": bool(self.cookie),
            "referer": self.referer,
            "source": self.source_app,
        }


def _clean_header_map(raw) -> Dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key, value in raw.items():
        if isinstance(key, str) and isinstance(value, str):
            out[key[:64]] = value[:8192]
    return out


def parse_handoff(body: dict, default_connections: Optional[int] = None) -> HandoffRequest:
    """校验并规整扩展上报的接管请求。"""
    if not isinstance(body, dict):
        raise HandoffError("请求体必须是 JSON 对象")
    url = str(body.get("url") or "").strip()
    if not url:
        raise HandoffError("缺少 url")
    if len(url) > MAX_URL_LEN:
        raise HandoffError("url 过长")
    low = url.lower()
    if low.startswith(SKIP_SCHEMES):
        raise HandoffError("该协议不支持接管")
    scheme = urlparse(url).scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise HandoffError(f"不支持的协议：{scheme or '空'}")

    raw_name = str(body.get("filename") or "").strip()
    url_name = filename_from_url(url)
    mime = str(body.get("mime") or body.get("contentType") or "")[:256]
    mime_ext = _ext_for_mime(mime)
    fallback_name = url_name or ("download" + mime_ext if mime_ext else "download.bin")
    filename = sanitize_filename(raw_name, fallback_name)
    if mime_ext:
        stem, dot, ext = filename.rpartition(".")
        if not dot or (not raw_name and not url_name and filename == "download.bin"):
            base_stem = filename if not dot else (stem or "download")
            filename = sanitize_filename(base_stem + mime_ext, "download" + mime_ext)
    size = body.get("size") or body.get("totalBytes") or body.get("fileSize")
    try:
        size = int(size) if size is not None else None
    except (TypeError, ValueError):
        size = None
    if size is not None and size <= 0:
        size = None

    connections = body.get("connections")
    try:
        connections = int(connections) if connections is not None else default_connections
    except (TypeError, ValueError):
        connections = default_connections

    return HandoffRequest(
        url=url,
        filename=filename,
        referer=str(body.get("referer") or body.get("referrer") or "")[:4096],
        cookie=str(body.get("cookie") or "")[:65536],
        user_agent=str(body.get("userAgent") or body.get("user_agent") or "")[:1024],
        origin=str(body.get("origin") or "")[:2048],
        mime=mime,
        size=size,
        connections=connections,
        proxy=body.get("proxy") or None,
        use_system_proxy=bool(body.get("use_system_proxy", True)),
        source_app=str(body.get("source") or "browser")[:32],
        extra_headers=_clean_header_map(body.get("headers")),
    )


class HandoffRegistry:
    """短窗口去重：浏览器同一文件常触发多次下载事件。"""

    def __init__(self, ttl: float = DEDUPE_TTL, max_entries: int = 512):
        self._ttl = ttl
        self._max = max_entries
        self._lock = threading.Lock()
        self._seen: Dict[Tuple[str, str], Tuple[str, float]] = {}

    def check(self, key: Tuple[str, str]) -> Optional[str]:
        now = time.time()
        with self._lock:
            for k, (task_id, ts) in list(self._seen.items()):
                if now - ts > self._ttl:
                    self._seen.pop(k, None)
            hit = self._seen.get(key)
            if hit and now - hit[1] <= self._ttl:
                return hit[0]
            return None

    def remember(self, key: Tuple[str, str], task_id: str) -> None:
        now = time.time()
        with self._lock:
            if len(self._seen) >= self._max:
                oldest = min(self._seen.items(), key=lambda kv: kv[1][1])[0]
                self._seen.pop(oldest, None)
            self._seen[key] = (task_id, now)

    def size(self) -> int:
        with self._lock:
            return len(self._seen)


def extension_manifest_hint(api_base: str, token: Optional[str]) -> dict:
    """给扩展安装页 / 自检用的一小段配置提示。"""
    return {
        "api_base": api_base,
        "endpoint": f"{api_base}/v1/handoff",
        "events": f"{api_base}/v1/events",
        "token_required": bool(token),
        "token_header": HANDOFF_TOKEN_HEADER,
        "takeover_protocol": "browser-handoff/1",
    }


def bulk_summary(reqs: List[HandoffRequest]) -> dict:
    return {"count": len(reqs), "urls": [r.url for r in reqs][:20]}


_HTML_EXTS = (".html", ".htm", ".xhtml", ".mht", ".mhtml")
_HTML_MIMES = ("text/html", "application/xhtml+xml")


def should_reject_html(req: HandoffRequest) -> bool:
    """接管请求是否应当拒绝 HTML 响应。

    浏览器把请求 302 到登录页时最终响应是 200 + text/html，引擎会照下载并按
    「已完成」交出几 KB 的登录页。扩展上报的 mime 与文件名都表明用户要的是
    二进制资源时，就该把 HTML 响应判为失败；反过来，用户真的在下载网页
    （mime 是 text/html、或文件名是 .html/.mht）时不能拦。
    """
    mime = (req.mime or "").split(";", 1)[0].strip().lower()
    if mime in _HTML_MIMES:
        return False
    if (req.filename or "").lower().endswith(_HTML_EXTS):
        return False
    return True
