"""HTTP 控制面：让任何 agent / 脚本 / 语言都能通过 REST 驱动下载器。

零第三方依赖（http.server + json），默认只监听 127.0.0.1。

接口一览：
  GET  /health                     健康检查 + 引擎能力
  GET  /openapi.json               自描述接口清单（便于 agent 自动发现）
  GET  /v1/stats                   全局吞吐
  POST /v1/probe                   探测 URL（是否支持 Range、总大小）
  POST /v1/downloads               新建下载任务
  GET  /v1/downloads               任务列表
  GET  /v1/downloads/{id}          单任务详情
  POST /v1/downloads/{id}/pause    暂停
  POST /v1/downloads/{id}/resume   恢复
  POST /v1/downloads/{id}/cancel   取消
  DELETE /v1/downloads/{id}        移除任务记录
"""
from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from . import config
from .engine import Fetcher, human_size, human_speed
from .manager import TaskManager
from .netutil import resolve_proxy

API_VERSION = "2.0.0"

SPEC = {
    "name": "via54dl",
    "version": API_VERSION,
    "description": "自适应多连接下载引擎控制面。任何 agent 可通过 REST 驱动。",
    "endpoints": [
        {"method": "GET", "path": "/health", "desc": "健康检查"},
        {"method": "GET", "path": "/v1/stats", "desc": "全局吞吐统计"},
        {"method": "POST", "path": "/v1/probe", "body": {"url": "str"}, "desc": "探测 URL 是否支持分段"},
        {"method": "POST", "path": "/v1/downloads",
         "body": {"url": "str", "out_path": "str?", "connections": "int?",
                  "headers": "obj?", "proxy": "str?", "adaptive": "bool?",
                  "rate_limit": "number?", "wait": "bool?", "timeout": "number?"},
         "desc": "创建下载任务；wait=true 时阻塞至完成"},
        {"method": "GET", "path": "/v1/downloads", "desc": "任务列表"},
        {"method": "GET", "path": "/v1/downloads/{id}", "desc": "任务详情"},
        {"method": "POST", "path": "/v1/downloads/{id}/pause", "desc": "暂停"},
        {"method": "POST", "path": "/v1/downloads/{id}/resume", "desc": "恢复"},
        {"method": "POST", "path": "/v1/downloads/{id}/cancel", "body": {"delete_file": "bool?"}, "desc": "取消"},
        {"method": "DELETE", "path": "/v1/downloads/{id}", "desc": "移除记录"},
    ],
}


class DownloadHTTPServer:
    def __init__(self, manager: TaskManager, host: str = config.API_HOST,
                 port: int = config.API_PORT, token: Optional[str] = None):
        self.manager = manager
        self.host = host
        self.port = port
        self.token = token
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    # -------- 生命周期 --------
    def start(self, background: bool = True) -> Tuple[str, int]:
        handler = _make_handler(self.manager, self.token)
        self._httpd = ThreadingHTTPServer((self.host, self.port), handler)
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]
        if background:
            self._thread = threading.Thread(target=self._httpd.serve_forever,
                                            daemon=True, name="via54dl-http")
            self._thread.start()
        return self.host, self.port

    def serve_forever(self) -> None:
        if self._httpd is None:
            self.start(background=False)
        assert self._httpd is not None
        self._httpd.serve_forever()

    def stop(self) -> None:
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()

    def url(self) -> str:
        return f"http://{self.host}:{self.port}"


def _make_handler(manager: TaskManager, token: Optional[str]):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"via54dl/{API_VERSION}"
        protocol_version = "HTTP/1.1"

        # ---- 工具 ----
        def _send(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _ok(self, data: Any = None) -> None:
            self._send(200, {"ok": True, "data": data})

        def _err(self, code: int, msg: str) -> None:
            self._send(code, {"ok": False, "error": msg})

        def _body(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except (ValueError, UnicodeDecodeError):
                return {}

        def _authorized(self) -> bool:
            if not token:
                return True
            # 健康检查与接口自述豁免鉴权，便于 agent 先发现能力再携带凭据
            if urlparse(self.path).path.rstrip("/") in ("/health", "/openapi.json"):
                return True
            got = self.headers.get("X-API-Token") or ""
            if not got:
                qs = parse_qs(urlparse(self.path).query)
                got = (qs.get("token") or [""])[0]
            return got == token

        def log_message(self, fmt: str, *args) -> None:  # 静音
            return

        # ---- 路由 ----
        def do_GET(self) -> None:  # noqa: N802
            if not self._authorized():
                return self._err(401, "unauthorized")
            path = urlparse(self.path).path.rstrip("/") or "/"
            if path == "/health":
                return self._ok({
                    "engine": "via54dl",
                    "version": API_VERSION,
                    "capabilities": ["multi-connection", "range-segments",
                                     "resume", "adaptive-concurrency",
                                     "proxy", "rate-limit"],
                    "default_connections": manager.default_connections,
                    "max_connections": config.MAX_CONNECTIONS,
                    "max_concurrent_tasks": manager.max_concurrent,
                })
            if path == "/openapi.json":
                return self._ok(SPEC)
            if path == "/v1/stats":
                return self._ok(manager.stats())
            if path == "/v1/downloads":
                return self._ok(manager.list_dicts())
            m = re.fullmatch(r"/v1/downloads/([0-9a-zA-Z_-]+)", path)
            if m:
                snap = manager.get(m.group(1))
                return self._ok(snap.to_dict()) if snap else self._err(404, "task not found")
            return self._err(404, f"no route: {path}")

        def do_POST(self) -> None:  # noqa: N802
            if not self._authorized():
                return self._err(401, "unauthorized")
            path = urlparse(self.path).path.rstrip("/")
            body = self._body()
            if path == "/v1/probe":
                return self._handle_probe(body)
            if path == "/v1/downloads":
                return self._handle_create(body)
            m = re.fullmatch(r"/v1/downloads/([0-9a-zA-Z_-]+)/(pause|resume|cancel)", path)
            if m:
                tid, action = m.group(1), m.group(2)
                if manager.get(tid) is None:
                    return self._err(404, "task not found")
                if action == "pause":
                    ok = manager.pause(tid)
                    snap = manager.get(tid)
                    return self._ok({"paused": ok,
                                     "status": snap.status if snap else "unknown"})
                if action == "resume":
                    ok = manager.resume(tid)
                    snap = manager.get(tid)
                    return self._ok({"resumed": ok,
                                     "status": snap.status if snap else "unknown"})
                return self._ok({"canceled": manager.cancel(
                    tid, bool(body.get("delete_file")))})
            return self._err(404, f"no route: {path}")

        def do_DELETE(self) -> None:  # noqa: N802
            if not self._authorized():
                return self._err(401, "unauthorized")
            path = urlparse(self.path).path.rstrip("/")
            m = re.fullmatch(r"/v1/downloads/([0-9a-zA-Z_-]+)", path)
            if m:
                return self._ok({"removed": manager.remove(m.group(1))})
            return self._err(404, f"no route: {path}")

        # ---- 业务 ----
        def _handle_probe(self, body: Dict[str, Any]) -> None:
            url = (body.get("url") or "").strip()
            if not url:
                return self._err(400, "缺少 url")
            proxy = body.get("proxy")
            try:
                spec = resolve_proxy(url, proxy, bool(body.get("use_system_proxy", True)))
                fetcher = Fetcher(url, body.get("headers") or {}, spec)
                try:
                    info = fetcher.probe()
                finally:
                    fetcher.close()
            except Exception as exc:  # noqa: BLE001
                return self._err(502, f"探测失败：{type(exc).__name__}: {exc}")
            return self._ok({
                "url": info.url,
                "total_size": info.total_size,
                "total_size_human": human_size(info.total_size),
                "range_supported": info.range_supported,
                "content_type": info.content_type,
                "etag": info.etag,
                "last_modified": info.last_modified,
                "status": info.status,
                "suggested_connections": config.DEFAULT_CONNECTIONS if info.range_supported else 1,
            })

        def _handle_create(self, body: Dict[str, Any]) -> None:
            url = (body.get("url") or "").strip()
            if not url:
                return self._err(400, "缺少 url")
            try:
                conns = int(body.get("connections") or manager.default_connections)
            except (TypeError, ValueError):
                conns = manager.default_connections
            rate = body.get("rate_limit")
            try:
                rate = float(rate) if rate else None
            except (TypeError, ValueError):
                rate = None
            try:
                snap = manager.submit(
                    url=url,
                    out_path=body.get("out_path"),
                    connections=conns,
                    headers=body.get("headers") or {},
                    proxy=body.get("proxy"),
                    use_system_proxy=bool(body.get("use_system_proxy", True)),
                    adaptive=bool(body.get("adaptive", True)),
                    rate_limit=rate,
                    wait=bool(body.get("wait", False)),
                    timeout=body.get("timeout"),
                )
            except Exception as exc:  # noqa: BLE001
                return self._err(500, f"创建任务失败：{type(exc).__name__}: {exc}")
            payload = snap.to_dict()
            payload["speed_human"] = human_speed(snap.speed)
            return self._ok(payload)

    return Handler


def serve(manager: TaskManager, host: str = config.API_HOST,
          port: int = config.API_PORT, token: Optional[str] = None) -> None:
    srv = DownloadHTTPServer(manager, host, port, token)
    srv.start(background=False)
    print(f"[via54dl] HTTP 控制面已启动：{srv.url()}  (Ctrl+C 退出)")
