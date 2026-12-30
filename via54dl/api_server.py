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
  GET  /v1/events                  SSE 全量进度流（EventSource 可直接消费）
  GET  /v1/downloads/{id}/events   SSE 单任务进度流
  POST /v1/handoff                浏览器下载接管（扩展上报真实请求上下文）

带 CORS 头，浏览器扩展 / 本地网页可直接调用。
"""
from __future__ import annotations
import logging as _dl_logging
_dl_logger = _dl_logging.getLogger(__name__)

import json
import os
import queue
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from . import config
from .engine import Fetcher, human_size, human_speed
from .handoff import (HANDOFF_TOKEN_HEADER, HandoffError, HandoffRegistry,
                      extension_manifest_hint, parse_handoff)
from .hlsengine import is_hls_source, normalize_hls_filename
from .manager import TaskManager
from .netutil import resolve_proxy

API_VERSION = "2.4.6"

CAPABILITIES = [
    "multi-connection", "range-segments", "resume", "adaptive-concurrency",
    "proxy", "rate-limit", "sse-progress",
    "bittorrent", "magnet", "metalink",
    "browser-handoff", "bt-upload", "bt-seeding", "bt-pex", "bt-dht",
    "bt-sparse-files",
    "ed2k", "edonkey2000", "ed2k-resume", "ed2k-multi-source",
    "hls", "media-sniff",
    "ui-control",
]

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
        {"method": "GET", "path": "/v1/events", "desc": "SSE 进度流（全量任务）"},
        {"method": "GET", "path": "/v1/downloads/{id}/events", "desc": "SSE 进度流（单任务）"},
        {"method": "POST", "path": "/v1/handoff", "body": {
            "url": "string", "filename": "string?", "referer": "string?",
            "cookie": "string?", "userAgent": "string?", "headers": "object?",
            "connections": "int?", "size": "int?"}, "desc": "浏览器下载接管"},
        {"method": "GET", "path": "/v1/handoff", "desc": "扩展接入自检信息"},
        {"method": "POST", "path": "/v1/ui/show", "body": {"action": "string?"},
         "desc": "唤起桌面主窗口"},
    ],
}

_TYPE_MAP = {"str": "string", "string": "string", "int": "integer",
             "number": "number", "bool": "boolean", "boolean": "boolean",
             "obj": "object", "object": "object"}


def _json_schema(fields: Dict[str, str]) -> Dict[str, Any]:
    """把 body 描述表转成 JSON Schema（可选字段以 ? 结尾）。"""
    props: Dict[str, Any] = {}
    required = []
    for name, decl in fields.items():
        optional = str(decl).endswith("?")
        kind = _TYPE_MAP.get(str(decl).rstrip("?"), "string")
        props[name] = {"type": kind}
        if not optional:
            required.append(name)
    schema: Dict[str, Any] = {"type": "object", "properties": props}
    if required:
        schema["required"] = required
    return schema


def _build_paths(endpoints: list) -> Dict[str, Any]:
    """由 endpoints 描述派生标准 OpenAPI paths。"""
    paths: Dict[str, Any] = {}
    for ep in endpoints:
        method = ep["method"].lower()
        op: Dict[str, Any] = {
            "summary": ep.get("desc", ""),
            "responses": {
                "200": {"description": "成功，返回 {\"ok\": true, \"data\": ...}"},
                "401": {"description": "缺少或错误的访问令牌"},
                "404": {"description": "任务或路由不存在"},
            },
        }
        if ep.get("body"):
            op["requestBody"] = {
                "required": True,
                "content": {"application/json": {
                    "schema": _json_schema(ep["body"])}},
            }
        paths.setdefault(ep["path"], {})[method] = op
    return paths


# 标准 OpenAPI 3.0.3 结构（外部 agent / 代码生成器可直接消费），
# 同时保留 endpoints 字段供旧版调用方使用。
SPEC["openapi"] = "3.0.3"
SPEC["info"] = {
    "title": "via54dl",
    "version": API_VERSION,
    "description": SPEC["description"],
    "license": {"name": "MIT"},
}
SPEC["paths"] = _build_paths(SPEC["endpoints"])


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    """SSE / 扩展频繁断连属正常现象，仅静音连接类异常，其余照常打印。"""

    daemon_threads = True

    def handle_error(self, request, client_address):  # noqa: D401
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class DownloadHTTPServer:
    def __init__(
        self,
        manager: TaskManager,
        host: str = config.API_HOST,
        port: int = config.API_PORT,
        token: Optional[str] = None,
        settings_provider: Optional[Callable[[], Dict[str, Any]]] = None,
        on_handoff: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_show_ui: Optional[Callable[[str], None]] = None,
    ):
        self.manager = manager
        self.host = host
        self.port = port
        self.token = token
        self.settings_provider = settings_provider
        self.on_handoff = on_handoff
        self.on_show_ui = on_show_ui
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    # -------- 生命周期 --------
    def start(self, background: bool = True) -> Tuple[str, int]:
        handler = _make_handler(
            self.manager,
            self.token,
            settings_provider=self.settings_provider,
            on_handoff=self.on_handoff,
            on_show_ui=self.on_show_ui,
        )
        self._httpd = _QuietThreadingHTTPServer((self.host, self.port), handler)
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


CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, X-API-Token",
    "Access-Control-Max-Age": "86400",
}


_HANDOFFS = HandoffRegistry()


def _unique_out_path(directory: str, filename: str,
                     manager: Optional[TaskManager] = None) -> str:
    """生成不覆盖已有文件或进行中任务的保存路径（同名自动追加 (1), (2)...）。"""
    safe_name = os.path.basename(filename or "") or "download.bin"
    active_paths = set()
    if manager is not None:
        try:
            for t in manager.list_dicts():
                p = t.get("out_path")
                if p:
                    active_paths.add(os.path.normcase(os.path.abspath(str(p))))
        except Exception as exc:
            _dl_logger.debug("ignored: %s", exc)
    stem, ext = os.path.splitext(safe_name)
    for idx in range(0, 10000):
        name = safe_name if idx == 0 else f"{stem} ({idx}){ext}"
        cand = os.path.abspath(os.path.join(directory, name))
        norm = os.path.normcase(cand)
        if not os.path.exists(cand) and norm not in active_paths:
            return cand
    return os.path.abspath(os.path.join(directory, f"{stem} ({int(time.time())}){ext}"))


def _make_handler(
    manager: TaskManager,
    token: Optional[str],
    settings_provider: Optional[Callable[[], Dict[str, Any]]] = None,
    on_handoff: Optional[Callable[[Dict[str, Any]], None]] = None,
    on_show_ui: Optional[Callable[[str], None]] = None,
):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"via54dl/{API_VERSION}"
        protocol_version = "HTTP/1.1"

        @property
        def api_base(self) -> str:
            """按实际绑定的地址回填，避免 super().__init__ 内即处理请求时属性缺失。"""
            host, port = self.server.server_address[:2]
            return f"http://{host}:{port}"

        # ---- 工具 ----
        def _send(self, code: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for key, value in CORS_HEADERS.items():
                self.send_header(key, value)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError) as exc:
                _dl_logger.debug("ignored: %s", exc)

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

        def handle(self) -> None:
            # SSE 客户端断开属正常现象，不打印 traceback
            try:
                super().handle()
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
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
                    "capabilities": CAPABILITIES,
                    "default_connections": manager.default_connections,
                    "max_connections": config.MAX_CONNECTIONS,
                    "max_concurrent_tasks": manager.max_concurrent,
                    "ui_control": bool(on_show_ui),
                })
            if path == "/openapi.json":
                return self._ok(SPEC)
            if path == "/v1/stats":
                return self._ok(manager.stats())
            if path == "/v1/downloads":
                return self._ok(manager.list_dicts())
            if path == "/v1/events":
                return self._stream_events(None)
            if path == "/v1/handoff":
                return self._ok(extension_manifest_hint(self.api_base, token))
            m = re.fullmatch(r"/v1/downloads/([0-9a-zA-Z_-]+)/events", path)
            if m:
                if manager.get(m.group(1)) is None:
                    return self._err(404, "task not found")
                return self._stream_events(m.group(1))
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
            if path == "/v1/handoff":
                return self._handle_handoff(body)
            if path == "/v1/ui/show":
                return self._handle_ui_show(body)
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

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(204)
            for key, value in CORS_HEADERS.items():
                self.send_header(key, value)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_DELETE(self) -> None:  # noqa: N802
            if not self._authorized():
                return self._err(401, "unauthorized")
            path = urlparse(self.path).path.rstrip("/")
            m = re.fullmatch(r"/v1/downloads/([0-9a-zA-Z_-]+)", path)
            if m:
                return self._ok({"removed": manager.remove(m.group(1))})
            return self._err(404, f"no route: {path}")

        # ---- 浏览器接管 ----
        def _handle_ui_show(self, body=None) -> None:
            action = str((body or {}).get("action") or "show")
            if callable(on_show_ui):
                try:
                    on_show_ui(action)
                except Exception as exc:  # noqa: BLE001
                    return self._err(500, f"{type(exc).__name__}: {exc}")
            return self._ok({"shown": True, "action": action,
                             "ui_attached": callable(on_show_ui)})

        def _handle_handoff(self, body=None) -> None:
            if body is None:
                body = self._body() or {}
            cfg: Dict[str, Any] = {}
            if callable(settings_provider):
                try:
                    cfg = dict(settings_provider() or {})
                except Exception:
                    cfg = {}
            default_conns = int(cfg.get("connections") or manager.default_connections or config.DEFAULT_CONNECTIONS)
            try:
                req = parse_handoff(body, default_conns)
            except HandoffError as exc:
                return self._err(400, str(exc))
            key = (req.url, req.filename)
            existing = _HANDOFFS.check(key)
            if existing:
                snap = manager.get(existing)
                if snap is not None:
                    data = snap.to_dict()
                    data["deduped"] = True
                    return self._ok(data)
            filename = req.filename
            if is_hls_source(req.url, req.mime):
                filename = normalize_hls_filename(filename)
            out_path = _unique_out_path(manager.default_dir, filename, manager)
            proxy = req.proxy if "proxy" in body else (str(cfg.get("proxy") or "").strip() or None)
            use_sys = req.use_system_proxy if "use_system_proxy" in body else bool(cfg.get("use_system_proxy", True))
            rate_limit = body.get("rate_limit")
            try:
                rate = float(rate_limit) if rate_limit else None
            except (TypeError, ValueError):
                rate = None
            if rate is None:
                try:
                    kb = float(cfg.get("rate_limit_kb") or 0)
                    if kb > 0:
                        rate = kb * 1024.0
                except (TypeError, ValueError) as exc:
                    _dl_logger.debug("ignored: %s", exc)
            try:
                snap = manager.submit(
                    req.url,
                    out_path=out_path,
                    connections=req.connections,
                    headers=req.headers(),
                    proxy=proxy,
                    use_system_proxy=use_sys,
                    rate_limit=rate,
                    mime=req.mime,
                )
            except Exception as exc:  # noqa: BLE001
                return self._err(500, f"{type(exc).__name__}: {exc}")
            _HANDOFFS.remember(key, snap.id)
            data = snap.to_dict()
            data["deduped"] = False
            data["handoff"] = req.describe()
            if callable(on_handoff):
                try:
                    on_handoff(data)
                except Exception as exc:
                    _dl_logger.debug("ignored: %s", exc)
            return self._ok(data)

        # ---- SSE 进度流 ----
        def _stream_events(self, task_id: Optional[str]) -> None:
            """EventSource 兼容的进度推送：先补一次全量快照，再增量推送。"""
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-transform")
                self.send_header("Connection", "close")
                self.send_header("X-Accel-Buffering", "no")
                for key, value in CORS_HEADERS.items():
                    self.send_header(key, value)
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            self.close_connection = True

            def emit(event: str, payload: dict) -> bool:
                frame = f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                try:
                    self.wfile.write(frame.encode("utf-8"))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return False
                return True

            sub = manager.subscribe()
            try:
                if not emit("hello", {
                    "type": "hello",
                    "version": API_VERSION,
                    "task_id": task_id,
                    "tasks": ([manager.get(task_id).to_dict()]
                              if task_id and manager.get(task_id) else manager.list_dicts()),
                    "stats": manager.stats(),
                }):
                    return
                last_ping = time.time()
                while True:
                    try:
                        ev = sub.get(timeout=1.0)
                    except queue.Empty:
                        if time.time() - last_ping >= 15:
                            last_ping = time.time()
                            try:
                                self.wfile.write(b": ping\n\n")
                                self.wfile.flush()
                            except (BrokenPipeError, ConnectionResetError, OSError):
                                return
                        continue
                    if task_id and (ev.get("task") or {}).get("id") != task_id:
                        continue
                    if not emit(ev.get("event") or "progress", ev):
                        return
                    last_ping = time.time()
            finally:
                manager.unsubscribe(sub)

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
                    peer_hint=body.get("peers") or None,
                    verify_existing=bool(body.get("verify_existing", True)),
                    seed_time=body.get("seed_time"),
                    use_dht=body.get("use_dht"),
                    upload_rate=body.get("upload_rate"),
                    upload_enabled=body.get("upload_enabled"),
                    ed2k_servers=body.get("servers") or body.get("ed2k_servers") or None,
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
