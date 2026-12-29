"""MCP 服务端（stdio，JSON-RPC 2.0，换行分隔）。

把下载器注册为一组工具，任何支持 MCP 的 agent（Claude Desktop / Cursor /
自研 orchestrator）都能直接把「下载」当成原生命令调用。

stdout 只走协议消息，日志一律写 stderr。
"""
from __future__ import annotations

import json
import os
import sys
import time
from typing import Any, Dict, List, Optional

from . import config
from . import __version__
from .engine import human_size, human_speed
from .manager import TaskManager

PROTOCOL_VERSION = "2024-11-05"

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "download",
        "title": "下载资源到本地",
        "description": (
            "Queue a multi-connection segmented download and return immediately with a task id and an initial "
            "status snapshot (state, progress, speed, connections, save path). "
            "Accepts HTTP/HTTPS URLs with range support, .torrent files, magnet links, eD2K sources and HLS "
            "manifests, and resumes from an existing piece bitmap when one is present. "
            "Non-blocking by default: only wait=true polls until the terminal state or timeout, and a timeout "
            "does not cancel the task. "
            "Prefer handoff_download when the resource needs browser cookies, and probe_url only when size or "
            "range support must be known before choosing a destination.\n"
            "中文：把多连接分段下载加入队列，立即返回任务 id 与初始状态快照（状态、进度、速度、连接数、保存路径）。"
            "支持带 Range 的 HTTP/HTTPS 地址、.torrent 文件、magnet 磁力链、eD2K 源与 HLS 清单，存在分片位图时可断点续传。"
            "默认非阻塞；仅 wait=true 时轮询至终态或超时，且超时不会取消任务。"
            "资源需要浏览器 Cookie 时请改用 handoff_download；仅在落盘前必须知道大小或 Range 支持时才先用 probe_url。"
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "url": {
                    "type": "string",
                    "description": (
                        "Source URL or local path: http/https, a .torrent or .metalink file, magnet:, ed2k:// or .m3u8. "
                        "中文：下载源，可为 http/https、.torrent/.metalink 文件、magnet:、ed2k:// 或 .m3u8。"
                    ),
                },
                "out_path": {
                    "type": "string",
                    "description": (
                        "Absolute save path; omitted means default directory with a name derived from the URL. "
                        "For torrents this is the target directory. "
                        "中文：保存的绝对路径，省略则存到默认目录并按 URL 取名；BT 时为保存目录。"
                    ),
                },
                "connections": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": config.MAX_CONNECTIONS,
                    "description": (
                        f"Parallel connections 1-{config.MAX_CONNECTIONS}, default {config.DEFAULT_CONNECTIONS}; "
                        "for torrents this is the maximum peer count. "
                        f"中文：并发连接数 1-{config.MAX_CONNECTIONS}，默认 {config.DEFAULT_CONNECTIONS}；BT 为最大 peer 数。"
                    ),
                },
                "headers": {
                    "type": "object",
                    "description": "Extra request headers such as Referer, Cookie or User-Agent. 中文：附加请求头，如 Referer/Cookie/UA。",
                },
                "proxy": {
                    "type": "string",
                    "description": (
                        "Proxy URL such as http://127.0.0.1:7890; omitted means auto-detect the system proxy. "
                        "中文：代理地址，如 http://127.0.0.1:7890；省略则自动探测系统代理。"
                    ),
                },
                "adaptive": {
                    "type": "boolean",
                    "default": True,
                    "description": "Auto scale the connection count. 中文：是否自适应扩缩容，默认 true。",
                },
                "rate_limit": {
                    "type": "number",
                    "minimum": 0,
                    "description": "Download speed cap in bytes per second; omitted means unlimited. 中文：限速（字节/秒），省略为不限速。",
                },
                "wait": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "true blocks and polls until the terminal state or timeout. Avoid for long downloads. "
                        "中文：true 则阻塞轮询至终态或超时，长任务慎用。默认 false。"
                    ),
                },
                "timeout": {
                    "type": "number",
                    "minimum": 0,
                    "description": (
                        "Maximum seconds to wait; only meaningful with wait=true and does not cancel the task when hit. "
                        "中文：最大等待秒数，仅在 wait=true 时有效，超时不会取消任务。"
                    ),
                },
                "peers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Manual torrent peer list as ip:port. 中文：BT 手工 peer 列表，形如 ip:port。",
                },
                "seed_time": {
                    "type": "number",
                    "minimum": 0,
                    "description": "Seconds to seed after completion; 0 disables seeding. 中文：完成后做种秒数，0 表示不做种。",
                },
                "upload_enabled": {
                    "type": "boolean",
                    "default": True,
                    "description": "Allow upload responses for torrents. 中文：BT 是否允许上传应答，默认 true。",
                },
                "upload_rate": {
                    "type": "number",
                    "minimum": 0,
                    "description": "Torrent upload cap in bytes per second; omitted means unlimited. 中文：BT 上传限速（字节/秒），省略为不限。",
                },
                "use_dht": {
                    "type": "boolean",
                    "default": True,
                    "description": "Fall back to DHT to find peers when no tracker exists. 中文：无 tracker 时用 DHT 兜底找 peer，默认 true。",
                },
                "servers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "eD2K source servers as ip:port or ed2k://|server|ip|port|/. "
                        "中文：eD2K 取源服务器列表，形如 ip:port 或 ed2k://|server|ip|port|/。"
                    ),
                },
            },
            "required": ["url"],
        },
    },
    {
        "name": "probe_url",
        "title": "探测 URL 是否可分段下载",
        "description": (
            "Inspect a remote resource without downloading it: total size, whether range requests are supported, "
            "Content-Type and a suggested connection count. "
            "Read-only: creates no task and writes nothing to disk. It sends a GET with Range: bytes=0-0, not a HEAD "
            "request, so a server that mishandles range may still answer. "
            "Only public HTTP/HTTPS endpoints are supported; no Cookie or custom headers, and no torrent, magnet or "
            "eD2K source. Use it when the size or range support decides where or whether to download.\n"
            "中文：只探测不下载，返回资源总大小、是否支持 Range 分段、Content-Type 与建议连接数。"
            "纯只读，不建任务、不写磁盘。实现为带 Range: bytes=0-0 的 GET 请求而非 HEAD，对 Range 处理异常的服务器仍可能返回结果。"
            "仅支持公开 HTTP/HTTPS 地址，不能带 Cookie 或自定义请求头，也不支持 torrent、magnet、eD2K 源。"
            "适用于需要先确认大小或是否可分段、再决定存到哪或下不下的场景。"
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Public HTTP/HTTPS URL to inspect. 中文：要探测的公开 HTTP/HTTPS 地址。",
                },
                "proxy": {
                    "type": "string",
                    "description": (
                        "Proxy URL such as http://127.0.0.1:7890; omitted means auto-detect the system proxy. "
                        "中文：代理地址，省略则自动探测系统代理。"
                    ),
                },
            },
            "required": ["url"],
        },
    },
    {
        "name": "list_downloads",
        "title": "列出全部下载任务",
        "description": (
            "Enumerate every task known to the current session with its progress, speed, connection count and state. "
            "Read-only. There is no pagination and no automatic cleanup: completed, failed and canceled tasks "
            "accumulate for the life of the session, so the response grows over time. "
            "Use it when the task id is unknown; once you have one, get_download returns richer detail, and "
            "download_stats gives aggregate throughput without per-task rows.\n"
            "中文：列出当前会话内全部下载任务及其进度、速度、连接数与状态。纯只读。"
            "没有分页也没有自动清理，完成、失败、已取消的任务会在会话生命周期内一直累积，因此返回内容会越来越长。"
            "不知道 task_id 时用它枚举；拿到 id 后用 get_download 可看更详细字段，只看总吞吐不看单任务明细时用 download_stats。"
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
    },
    {
        "name": "get_download",
        "title": "查询单个任务详情",
        "description": (
            "Fetch the full detail of one task by id: state, progress, speed, connection count, ETA, save path and "
            "the last error message. Richer than the one-line rows returned by list_downloads. "
            "Read-only. An unknown task id is reported as a tool error, not an empty result, so treat an error "
            "response as 'no such task' rather than a transport failure. "
            "Use list_downloads first when the id is unknown.\n"
            "中文：按 id 查询单个任务的完整详情：状态、进度、速度、连接数、预计剩余时间、保存路径与最后的错误信息。"
            "比 list_downloads 返回的单行摘要更详细。纯只读。"
            "task_id 不存在时以工具错误返回，而不是空结果，因此收到错误应理解为「任务不存在」而非传输故障。"
            "不确定 id 时先用 list_downloads 枚举。"
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Task id returned by download or handoff_download. 中文：download 或 handoff_download 返回的任务 id。",
                },
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "pause_download",
        "title": "暂停下载任务",
        "description": (
            "Pause a running download. The transfer stops, network sockets and file handles are closed, and the "
            "piece bitmap is flushed to disk so resume_download can continue from the same offset. The connection is "
            "torn down rather than kept idle. Only a task that is currently downloading changes state: on a "
            "completed, canceled, failed or already paused task the call reports failure and names the current "
            "state, leaving it untouched. Use get_download when you need the exact snapshot.\n"
            "中文：暂停正在下载的任务。传输停止，网络连接与文件句柄被关闭，分片位图落盘，resume_download 可从同一偏移续传。"
            "连接是被断开释放，不会保持空闲。只有当前正在下载的任务会改变状态；对已完成、已取消、已失败或已暂停的任务会明确返回失败并给出当前状态，状态保持不变。"
            "需要精确快照可用 get_download 复核。"
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Task id to pause. 中文：要暂停的任务 id。",
                },
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "resume_download",
        "title": "恢复下载任务",
        "description": (
            "Resume a task that is queued, paused or failed. Every engine supports restarting from the failed "
            "state: the previous error is cleared, the source is probed again, and the transfer continues from the "
            "control file when one exists, otherwise it starts from byte zero. Completed, canceled and still "
            "running tasks are rejected, as is a task whose previous worker thread is still winding down - retry "
            "after a moment. If the task fails again immediately, the returned snapshot carries the new error and "
            "retrying the same url is usually pointless. A canceled task cannot be revived; submit the url again.\n"
            "中文：恢复排队中、已暂停或已失败的任务。各引擎都支持从失败状态恢复：清掉上一轮报错，重新探测源，有控制文件就接着续传，没有则从零开始。"
            "已完成、已取消、仍在下载的任务会被拒绝；上一轮工作线程尚未收尾时也会拒绝，稍等重试即可。"
            "若恢复后立刻再次失败，返回的快照会带新的失败原因，此时对同一链接反复重试通常无意义。已取消的任务无法复活，需要重新提交 url。"
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Task id to resume; must be paused or, on supporting engines, failed. 中文：要恢复的任务 id，需为已暂停或受支持引擎下的失败任务。",
                },
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "cancel_download",
        "title": "取消下载任务",
        "description": (
            "Cancel a task. Cancellation is irreversible: a canceled task cannot be resumed and must be submitted "
            "again, although its record stays visible in list_downloads. "
            "delete_file defaults to false, which only stops the transfer and keeps whatever bytes already landed. "
            "Setting delete_file=true also removes the output file together with its control and partial artifacts "
            "(segment bitmaps, HLS parts, eD2K state, torrent output directory), and this applies even to a task that "
            "already completed, so it deletes a finished file. Treat delete_file=true as a destructive operation and "
            "confirm the path with get_download beforehand.\n"
            "中文：取消任务。取消不可逆：已取消的任务无法恢复，只能重新提交，但任务记录仍会保留在 list_downloads 中。"
            "delete_file 默认 false，仅停止传输，已落盘的字节保留。"
            "设为 true 时会连带删除输出文件及其控制与分片产物（分片位图、HLS 分片、eD2K 状态、BT 输出目录文件），"
            "对已完成的任务同样生效，等于删掉成品文件。delete_file=true 属于破坏性操作，调用前请先用 get_download 核对路径。"
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Task id to cancel. 中文：要取消的任务 id。",
                },
                "delete_file": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "true also deletes the output file and its partial artifacts, including for a completed task; "
                        "false only stops the transfer. "
                        "中文：true 同时删除输出文件与分片产物，对已完成任务同样生效；false 只取消不删文件。默认 false。"
                    ),
                },
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "handoff_download",
        "title": "接管浏览器登录态下载",
        "description": (
            "Download a resource that requires a live login by supplying the browser's session context (Cookie, "
            "Referer, User-Agent or arbitrary headers) to the multi-connection engine. "
            "It does not connect to the browser and does not read or refresh cookies itself: nothing happens unless "
            "the headers you pass are still valid, and no browser tab needs to stay open. "
            "Always asynchronous, there is no wait option: you get a task id back and must follow it with "
            "get_download. "
            "Cookies are not validated up front. A 401 or 403 surfaces later as a failed task. A 302 redirect that lands on "
            "HTML is failed rather than stored: when the call presents a binary resource, an HTML reply is reported "
            "as an error, so a login wall cannot silently become a completed file. HTML is accepted only when a web "
            "page was requested (html mime type, or a .html/.htm file name). Only http and https sources are "
            "accepted. Use this instead of download when a plain request would hit a login wall.\n"
            "中文：把浏览器会话上下文（Cookie、Referer、User-Agent 或任意请求头）交给多连接引擎，用于下载需要登录态的资源。"
            "它不会连接浏览器，也不会自行读取或刷新 Cookie：只有你传入的头仍然有效才有意义，且无需浏览器标签页保持打开。"
            "固定为异步提交，没有 wait 选项，返回 task_id 后必须用 get_download 跟踪。"
            "Cookie 不会预先校验：401/403 在后台表现为任务失败；302 落到 HTML 页同样判失败而不落盘——"
            "声明为二进制资源时收到 HTML 会直接报错，登录墙不会变成 completed 的假文件。"
            "只有请求本身要网页（mime 为 HTML 或文件名 .html/.htm）时才接受 HTML。仅接受 http 与 https 源。"
            "普通请求会撞登录墙时用它替代 download。"
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Real download URL reported by the browser. 中文：浏览器上报的真实下载地址。",
                },
                "filename": {
                    "type": "string",
                    "description": "Suggested file name; omitted means derive it from the URL or Content-Disposition. 中文：建议文件名，省略则按 URL 或 Content-Disposition 推导。",
                },
                "referer": {
                    "type": "string",
                    "description": "Page the request originates from. 中文：页面来源。",
                },
                "cookie": {
                    "type": "string",
                    "description": (
                        "Cookie header value for this URL, used as-is without validation or refresh. "
                        "中文：该 URL 的 Cookie 串，原样使用，不校验也不刷新。"
                    ),
                },
                "user_agent": {
                    "type": "string",
                    "description": "Browser user agent to mimic. 中文：浏览器 UA。",
                },
                "headers": {
                    "type": "object",
                    "description": "Any further request headers merged into the request. 中文：其它附加请求头，会合并进请求。",
                },
                "connections": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": config.MAX_CONNECTIONS,
                    "description": (
                        f"Parallel connections 1-{config.MAX_CONNECTIONS}, default {config.DEFAULT_CONNECTIONS}. "
                        f"中文：并发连接数 1-{config.MAX_CONNECTIONS}，默认 {config.DEFAULT_CONNECTIONS}。"
                    ),
                },
                "out_dir": {
                    "type": "string",
                    "description": "Save directory; omitted means the default download directory. 中文：保存目录，默认下载目录。",
                },
            },
            "required": ["url"],
        },
    },
    {
        "name": "download_stats",
        "title": "查看全局下载吞吐",
        "description": (
            "Return one aggregate line about overall throughput: total task count, number of tasks currently "
            "downloading, combined speed in bytes per second and total active connections. "
            "Read-only and cheap to call: it reports counts, not per-task rows, so the output stays short no matter "
            "how many tasks have accumulated. "
            "Only tasks in the downloading state count as active, so paused or failed tasks are excluded from speed "
            "and connections. Use list_downloads when per-task detail is needed.\n"
            "中文：返回一行全局吞吐汇总：任务总数、当前处于下载中的任务数、合计速度（字节/秒）与活动连接总数。"
            "纯只读且输出轻量：只给计数不给单任务明细，无论累积多少任务，返回内容都保持简短。"
            "仅「下载中」状态计入活动数，暂停或失败的任务不计入速度与连接数。需要单任务明细时用 list_downloads。"
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}},
    },
]


def _log(msg: str) -> None:
    sys.stderr.write(f"[via54dl-mcp] {msg}\n")
    sys.stderr.flush()


class McpServer:
    def __init__(self, manager: TaskManager):
        self.manager = manager

    # ---- 协议层 ----
    def handle(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            return self._result(msg_id, {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "via54dl", "version": __version__},
            })
        if method in ("notifications/initialized", "initialized"):
            return None
        if method == "tools/list":
            return self._result(msg_id, {"tools": TOOLS})
        if method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            try:
                text = self._call_tool(name, args)
                return self._result(msg_id, {
                    "content": [{"type": "text", "text": text}],
                    "isError": False,
                })
            except Exception as exc:  # noqa: BLE001
                return self._result(msg_id, {
                    "content": [{"type": "text",
                                 "text": f"错误：{type(exc).__name__}: {exc}"}],
                    "isError": True,
                })
        if method == "ping":
            return self._result(msg_id, {})
        if msg_id is not None:
            return {"jsonrpc": "2.0", "id": msg_id,
                    "error": {"code": -32601, "message": f"未知方法：{method}"}}
        return None

    @staticmethod
    def _result(msg_id: Any, result: Any) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    # ---- 业务层 ----
    def _call_tool(self, name: str, args: Dict[str, Any]) -> str:
        if name == "download":
            snap = self.manager.submit(
                url=args["url"],
                out_path=args.get("out_path"),
                connections=args.get("connections") or self.manager.default_connections,
                headers=args.get("headers") or {},
                proxy=args.get("proxy"),
                adaptive=bool(args.get("adaptive", True)),
                rate_limit=args.get("rate_limit"),
                wait=bool(args.get("wait", False)),
                timeout=args.get("timeout"),
                peer_hint=args.get("peers") or None,
                seed_time=args.get("seed_time"),
                use_dht=args.get("use_dht"),
                upload_rate=args.get("upload_rate"),
                upload_enabled=args.get("upload_enabled"),
                ed2k_servers=args.get("servers") or args.get("ed2k_servers") or None,
            )
            return _render(snap)

        if name == "handoff_download":
            from .handoff import parse_handoff, should_reject_html
            body = dict(args)
            if args.get("user_agent"):
                body["userAgent"] = args["user_agent"]
            req = parse_handoff(body, self.manager.default_connections)
            out_dir = args.get("out_dir") or self.manager.default_dir
            from .btengine import is_torrent_source
            target = (out_dir if is_torrent_source(req.url)
                      else os.path.join(out_dir, req.filename))
            snap = self.manager.submit(
                req.url,
                out_path=target,
                connections=req.connections,
                headers=req.headers(),
                proxy=req.proxy,
                use_system_proxy=req.use_system_proxy,
                # 声明要二进制资源时，把「302 到登录页」这类 HTML 响应判为失败，
                # 否则会把几 KB 的登录页当成成品交出去
                reject_html=should_reject_html(req),
            )
            return _render(snap)

        if name == "probe_url":
            from .engine import Fetcher
            from .netutil import resolve_proxy
            spec = resolve_proxy(args["url"], args.get("proxy"), True)
            fetcher = Fetcher(args["url"], {}, spec)
            try:
                info = fetcher.probe()
            finally:
                fetcher.close()
            return (f"URL: {info.url}\n"
                    f"总大小: {human_size(info.total_size)}\n"
                    f"支持分段(Range): {'是' if info.range_supported else '否'}\n"
                    f"Content-Type: {info.content_type or '未知'}\n"
                    f"建议连接数: "
                    f"{config.DEFAULT_CONNECTIONS if info.range_supported else 1}")

        if name == "list_downloads":
            snaps = self.manager.list()
            if not snaps:
                return "当前没有下载任务。"
            return "\n".join(_render(s, compact=True) for s in snaps)

        if name == "get_download":
            snap = self.manager.get(args["task_id"])
            if not snap:
                raise KeyError("任务不存在")
            return _render(snap)

        if name == "pause_download":
            tid = args["task_id"]
            snap = self.manager.get(tid)
            if not snap:
                return "暂停失败：任务不存在。"
            if not self.manager.pause(tid):
                return (f"暂停失败：任务当前状态为 {snap.status}，"
                        f"只有正在下载的任务能暂停。")
            return "已暂停。"

        if name == "resume_download":
            tid = args["task_id"]
            snap = self.manager.get(tid)
            if not snap:
                return "恢复失败：任务不存在。"
            if not self.manager.resume(tid):
                return (f"恢复失败：任务当前状态为 {snap.status}。"
                        f"只有排队中、已暂停或失败的任务能恢复；"
                        f"正在收尾的任务请稍后重试。")
            time.sleep(0.3)
            snap = self.manager.get(tid)
            out = "已恢复。\n" + (_render(snap) if snap else "")
            if snap is not None and snap.status == "error":
                out += ("\n注意：重启后立即再次失败，失败原因见上方 error 字段；"
                        "同一链接连续重试通常无意义。")
            return out

        if name == "cancel_download":
            ok = self.manager.cancel(args["task_id"], bool(args.get("delete_file", False)))
            return "已取消。" if ok else "取消失败（任务不存在）。"

        if name == "download_stats":
            st = self.manager.stats()
            return (f"任务数: {st['tasks']}  活动: {st['active']}  "
                    f"总速度: {st['total_speed_human']}  "
                    f"活动连接: {st['active_connections']}")

        raise KeyError(f"未知工具：{name}")

    # ---- 主循环 ----
    def serve(self) -> None:
        _log("MCP stdio 服务已就绪")
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            resp = self.handle(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()


def _render(snap, compact: bool = False) -> str:
    total = human_size(snap.total_size) if snap.total_size else "未知"
    pct = f"{snap.progress * 100:.1f}%" if snap.total_size else "--"
    head = f"任务 {snap.id}  [{snap.status}]"
    line1 = f"{head}  {pct}  {human_size(snap.downloaded)}/{total}"
    line2 = (f"速度 {human_speed(snap.speed)}  连接 {snap.active_connections}"
             f"  分段支持 {'是' if snap.range_supported else '否'}")
    if compact:
        return f"{line1}  {line2}"
    eta = f"  剩余约 {int(snap.eta)} 秒" if snap.eta else ""
    lines = [line1, line2 + eta, f"保存到: {snap.out_path}"]
    if snap.error:
        lines.append(f"错误: {snap.error}")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    argv = argv or sys.argv[1:]
    default_dir = os.getcwd()
    max_concurrent = config.MAX_CONCURRENT_TASKS
    for i, a in enumerate(argv):
        if a == "--dir" and i + 1 < len(argv):
            default_dir = argv[i + 1]
        if a == "--max-tasks" and i + 1 < len(argv):
            max_concurrent = int(argv[i + 1])
    os.makedirs(default_dir, exist_ok=True)
    mgr = TaskManager(default_dir=default_dir, max_concurrent=max_concurrent)
    McpServer(mgr).serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
