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
            "Queue a multi-connection segmented download and return at once with a task id and the first status "
            "snapshot. Accepts HTTP/HTTPS with range support, .torrent files, magnet links, eD2K sources and HLS "
            "manifests, and continues from an existing piece bitmap when one is present.\n"
            "Return contract: plain text, not JSON - a header line with the task id, the status token and "
            "downloaded/total, then a speed and connection line with a range-support flag, then the absolute save "
            "path, plus an error line only when the task failed. Status is one of pending, downloading, paused, "
            "completed, error or canceled, speed is humanised as KB/s or MB/s, so parse the status token rather than "
            "the wording.\n"
            "Parameter interaction: connections is how many byte ranges are fetched in parallel, rate_limit caps the "
            "aggregate bytes per second, and adaptive lets the engine raise or lower the live connection count inside "
            "1..max - the connection figure in the snapshot is the effective count, not necessarily what you asked "
            "for. A cap far below what the requested connections could deliver only wastes sockets, so lower "
            "connections when you throttle, and keep adaptive on for servers of unknown quality.\n"
            "Async semantics: non-blocking unless wait=true, which polls until a terminal state or the timeout; "
            "timeout decides when to stop waiting and never cancels the task, so a timed-out call leaves the download "
            "running. Tasks above the concurrency limit sit in pending until a slot frees, so a pending snapshot is "
            "normal. Follow progress with get_download, or download_stats for aggregate speed.\n"
            "Failure modes: an unsupported scheme fails before any task exists; a 401/403 or an HTML login page "
            "produces a task that ends in error with the reason in its error field instead of a fake completed file; "
            "an unwritable destination directory surfaces as an error on the task as well.\n"
            "Routing: handoff_download for resources behind a login, probe_url only when size or range support "
            "decides the destination, pause_download to keep a resumable task, cancel_download to abandon it "
            "(delete_file reclaims disk).\n"
            "中文：入队多连接分段下载，立即返回任务 id 与状态快照。\n"
            "返回值是纯文本（状态、进度、速度、连接数、保存路径、错误），状态取 pending/downloading/paused/completed/error/canceled。connections "
            "为并行分段数，rate_limit 限制总速率，adaptive 会在 1..max 内自动增减有效连接；低速限速时不必给高并发。默认非阻塞，wait=true "
            "才轮询至终态或超时，超时不取消任务；超出并发上限的任务先排队为 pending。"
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
            "Inspect a remote resource without downloading it and return five labelled lines: the final URL after "
            "redirects, the total size humanised, whether range requests are supported, the Content-Type, and a "
            "suggested connection count - the server default when ranges work, 1 otherwise.\n"
            "Read-only: creates no task, writes nothing to disk and can be repeated freely. It sends a GET with "
            "Range: bytes=0-0 rather than a HEAD, so a server that mishandles range can still answer. Only public "
            "HTTP/HTTPS endpoints are supported; no Cookie or custom headers, and no torrent, magnet or eD2K source.\n"
            "proxy is optional and takes an absolute proxy URL such as http://127.0.0.1:7890 or "
            "socks5://127.0.0.1:1080. When omitted the system proxy is auto-detected; when given it overrides that "
            "auto-detection for this probe only and changes no global setting, so a probe can bypass a proxy the rest "
            "of the process would use.\n"
            "Failure modes: DNS failures, connection resets, TLS errors and non-2xx answers come back as tool errors "
            "instead of a partial answer, with no retry and no fallback to plain HTTP. A host that ignores Range "
            "still reports a size with range support false - that means no segmentation, not unreachable. The probe "
            "timeout is short and fixed, so a slow host can fail here while download would still succeed.\n"
            "Routing: a decision aid, never the download itself - it answers whether a resource is worth fetching and "
            "how many connections it can use; call download or handoff_download to fetch it.\n"
            "中文：只探测不下载，返回重定向后的地址、总大小、是否支持 Range、Content-Type 与建议连接数。\n"
            "纯只读，可反复调用。proxy 可选，形如 http://127.0.0.1:7890 或 "
            "socks5://127.0.0.1:1080，省略则自动探测系统代理，填写时仅本次探测优先于系统代理，不修改全局设置。DNS/连接/TLS/非 2xx 均直接报错且不重试；服务器忽略 Range "
            "时仍会返回大小但标记不支持分段；超时较短，慢站可能探测失败而实际能下载。"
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
                        "Optional absolute proxy URL such as http://127.0.0.1:7890 or socks5://127.0.0.1:1080. Omitted means the "
                        "system proxy is auto-detected; when given it overrides that auto-detection for this probe only and "
                        "changes no global setting. 中文：可选代理地址，如 "
                        "http://127.0.0.1:7890、socks5://127.0.0.1:1080；省略则自动探测系统代理，填写时仅本次探测优先，不改全局设置。"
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
            "Enumerate every task known to the current server process with its progress, speed, connection count and "
            "state. Read-only: no task is created or modified.\n"
            "Ordering and shape: submission order, oldest first, one compact line per task - task id, status token, "
            "progress and downloaded/total, then speed, connections and the range-support flag. There is no "
            "pagination, no state filter and no detail such as save path, ETA or error text. An empty registry "
            "answers with a single sentence saying there are no tasks, not an empty list and not an error.\n"
            "Scope: the registry is in-memory and per process, and nothing is cleaned up automatically, so completed, "
            "failed and canceled tasks accumulate for the life of the session while a restart clears the list and "
            "makes old ids unusable.\n"
            "Routing: use it to discover an unknown task id; once you have one, get_download gives the full field set "
            "including ETA and path, and download_stats gives aggregate throughput without per-task rows.\n"
            "中文：按提交顺序列出本进程内全部任务的一行摘要（状态、进度、速度、连接数、分段支持）。\n"
            "纯只读，无分页、无状态过滤、无自动清理；没有任务时返回一句话说明而不是空列表或错误。任务表只存在于内存，进程重启后旧 id 失效。不知道 id 时用它枚举，拿到 id 用 get_download "
            "看完整字段，只看总吞吐用 download_stats。"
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
            "the last error message. Richer than the compact rows of list_downloads and read-only.\n"
            "task_id format: dl_<epoch milliseconds>_<four digits>, for example dl_1767139200123_4821. It comes from "
            "download or handoff_download, or from list_downloads, and must name a task that still exists in this "
            "server process - ids are not persisted, so an id from an earlier session is simply unknown.\n"
            "Return contract: the same text block download returns - a header with id, status token and "
            "downloaded/total, a line with humanised speed, connections, range support and the remaining seconds when "
            "known, the absolute save path, and an error line only for a failed task. A finished task keeps reporting "
            "completed at 100 percent rather than disappearing.\n"
            "Failure modes: an unknown, expired or already removed id raises a tool error rather than returning an "
            "empty snapshot, so treat an isError answer as no-such-task instead of a transport failure.\n"
            "Routing: poll it after download or handoff_download to watch a single task; use list_downloads when the "
            "id is unknown and download_stats when only the aggregate matters.\n"
            "中文：按 id 查询单个任务完整详情（状态、进度、速度、连接数、预计剩余、保存路径、错误）。\n"
            "task_id 形如 dl_<毫秒时间戳>_<4 位数字>，由 download/handoff_download 返回或从 list_downloads 取得，必须指向本进程内仍存在的任务（id "
            "不持久化，重启后旧 id 即失效）。返回值与 download 同款文本块；id 不存在时以工具错误返回而不是空快照。"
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
                    "description": (
                        "Task id in the form dl_<epoch milliseconds>_<four digits>, for example dl_1767139200123_4821, as "
                        "returned by download or handoff_download or listed by list_downloads. It must name a task that still "
                        "exists in this server process: ids are in-memory and not persisted, so an id from an earlier session is "
                        "unknown and answers with a tool error. 中文：任务 id，形如 dl_<毫秒时间戳>_<4 位数字>，由 download/handoff_download 返回或从 "
                        "list_downloads 取得，须为本进程内仍存在的任务，重启后旧 id 失效。"
                    ),
                },
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "pause_download",
        "title": "暂停下载任务",
        "description": (
            "Pause a running download: the transfer stops, sockets and file handles are closed rather than kept idle, "
            "and the piece bitmap is flushed so resume_download continues from the same offset.\n"
            "Preconditions and return contract: only a task in the downloading state changes state. Success answers "
            "the exact text '已暂停。' with isError false; anything else answers a failure sentence naming the current "
            "status, also with isError false - so read the text, not the error flag. Pausing a paused task is "
            "therefore a no-op that reports failure instead of an error.\n"
            "task_id format: dl_<epoch milliseconds>_<four digits> from download, handoff_download or list_downloads, "
            "and it must still exist in this process; an unknown id answers '暂停失败：任务不存在。'.\n"
            "Routing: pause when the download should continue later at no re-download cost; cancel_download when it "
            "should be abandoned, irreversibly; when only the current numbers are needed, get_download changes "
            "nothing.\n"
            "中文：暂停正在下载的任务，断开连接、分片位图落盘，可续传。\n"
            "仅下载中状态可暂停；成功返回「已暂停。」，其余情况返回带当前状态的失败句且 isError 为 false，对已暂停任务调用等于无效操作。task_id 形如 dl_<毫秒>_<4 "
            "位>，须仍存在于本进程。想留后路用 pause，要放弃用 cancel，只查数用 get_download。"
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
                    "description": (
                        "Task id in the form dl_<epoch milliseconds>_<four digits> from download, handoff_download or "
                        "list_downloads; it must still exist in this process and the task must currently be downloading, "
                        "otherwise the call answers a failure sentence instead of pausing. 中文：任务 id，形如 dl_<毫秒>_<4 "
                        "位>，须仍存在于本进程且当前处于下载中，否则返回失败说明。"
                    ),
                },
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "resume_download",
        "title": "恢复下载任务",
        "description": (
            "Resume a task that is queued, paused or failed - every engine supports restarting from the failed state: "
            "the previous error is cleared, the source is probed again, and the transfer continues from the control "
            "file when one exists, otherwise from byte zero.\n"
            "Return contract: success prints '已恢复。' followed by the same snapshot block get_download returns, sampled "
            "after a short settle; that snapshot can still read pending while the worker spins up, so poll "
            "get_download once more for live numbers. Failures are plain text with isError false, either "
            "'恢复失败：任务不存在。' or a sentence naming the current status.\n"
            "task_id format: dl_<epoch milliseconds>_<four digits> from download, handoff_download or list_downloads, "
            "and it must still exist in this process, so a paused task from an earlier server run cannot be revived.\n"
            "Routing: the counterpart of pause_download, and the only way back from a failed task; completed, "
            "canceled and still-running tasks are rejected. A canceled task cannot be revived - submit the url with "
            "download again. If resuming fails again within the same second, stop retrying and read the error field.\n"
            "中文：恢复排队中、已暂停或已失败的任务，有控制文件则续传、否则从零开始。\n"
            "成功返回「已恢复。」加一份快照（可能仍是 pending，需要再查 get_download）；失败为纯文本且 isError 为 false。task_id 形如 dl_<毫秒>_<4 位> "
            "且须仍在本进程内存中。已取消任务无法复活，只能重新提交 url；重复立即失败时不要连试。"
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
                    "description": (
                        "Task id in the form dl_<epoch milliseconds>_<four digits> from download, handoff_download or "
                        "list_downloads; it must still exist and be queued, paused or failed - completed, canceled and running "
                        "tasks are rejected. 中文：任务 id，形如 dl_<毫秒>_<4 位>，须仍存在且为排队中/已暂停/已失败，已完成、已取消、下载中的任务会被拒绝。"
                    ),
                },
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "cancel_download",
        "title": "取消下载任务",
        "description": (
            "Cancel a task. Cancellation is irreversible - a canceled task cannot be resumed and only the url can be "
            "submitted again - although its record stays visible in list_downloads with status canceled.\n"
            "delete_file defaults to false, which only stops the transfer and keeps the bytes already written. "
            "Setting it to true also removes the output file together with its control and partial artifacts (segment "
            "bitmaps, HLS parts, eD2K state, torrent output directory), including for a task that already completed, "
            "so it deletes a finished file. Treat delete_file=true as destructive and confirm the path with "
            "get_download first.\n"
            "task_id format: dl_<epoch milliseconds>_<four digits> from download, handoff_download or list_downloads, "
            "and it must still exist in this process. The call answers either '已取消。' or '取消失败（任务不存在）。' as plain text, "
            "with isError false in both cases.\n"
            "Routing: pause_download when the download may continue later without re-downloading; cancel_download "
            "when the resource is no longer wanted; add delete_file=true only when the disk space has to be "
            "reclaimed.\n"
            "中文：取消任务，不可逆，记录保留在 list_downloads 中。\n"
            "delete_file 默认 false 仅停止传输、保留已落盘字节；true 会连带删除输出文件与分片产物，对已完成任务同样生效，属破坏性操作，调用前先用 get_download 核对路径。task_id "
            "形如 dl_<毫秒>_<4 位> 且须仍在本进程。返回「已取消。」或「取消失败（任务不存在）。」纯文本。想留后路用 pause，要回收磁盘才加 delete_file。"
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
                    "description": (
                        "Task id in the form dl_<epoch milliseconds>_<four digits> from download, handoff_download or "
                        "list_downloads; it must still exist in this process. Verify the save path with get_download before "
                        "combining it with delete_file=true. 中文：任务 id，形如 dl_<毫秒>_<4 位>，须仍存在于本进程；与 delete_file=true 同用时先用 "
                        "get_download 核对保存路径。"
                    ),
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
            "Download a resource that requires a live login by handing the browser session context (Cookie, Referer, "
            "User-Agent or arbitrary headers) to the multi-connection engine. It does not connect to the browser and "
            "does not read or refresh cookies: nothing happens unless the headers you pass are still valid, and no "
            "tab needs to stay open.\n"
            "Return contract: the same text snapshot download returns - task id, status, progress, speed, connections "
            "and save path - and there is no wait option at all, so progress is tracked with get_download or "
            "download_stats.\n"
            "filename and out_dir: filename only suggests a name and is ignored when omitted, in which case the URL "
            "or Content-Disposition decides; out_dir is a directory, and for torrents the payload lands inside it as "
            "a subdirectory, so the same resource into two directories is two tasks. connections is the parallel "
            "range count for HTTP sources and the peer ceiling for torrents.\n"
            "Failure modes: cookies are not validated up front, so an expired session surfaces later as a failed task "
            "- 401/403, or a 302 into an HTML login page, which is failed rather than stored, so a login wall cannot "
            "silently become a completed file. HTML is accepted only when a web page was requested (an HTML mime "
            "type, or a .html/.htm name). Only http and https sources are accepted.\n"
            "Routing: use it instead of download when a plain request would hit a login wall; use download for "
            "anonymous resources, since it needs no headers and can wait; use probe_url when size or range support is "
            "the open question.\n"
            "中文：把浏览器会话上下文交给多连接引擎，下载需要登录态的资源。\n"
            "返回值与 download 同款文本快照，固定异步、无 wait，只能用 get_download 或 download_stats 跟踪。filename 仅为建议名（省略时按 URL 或 Content- "
            "Disposition），out_dir 为目录、BT 时在其下建子目录；connections 对 HTTP 是并行分段数、对 BT 是 peer 上限。Cookie 不预校验，401/403 或 302 "
            "落到 HTML 登录页都会判为任务失败而不落盘。"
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
            "Return one aggregate line about overall throughput: total task count, how many tasks are downloading, "
            "their combined instantaneous speed and their total live connections.\n"
            "Return contract: four labelled numbers - task total, active count, total speed humanised as KB/s or "
            "MB/s, and active connections. Active counts tasks in the downloading state only, so paused, pending and "
            "failed tasks contribute to the task total but not to speed or connections. Every value is recomputed "
            "from the current snapshots on each call, which makes this an instant reading rather than an average "
            "since start or a cumulative session total.\n"
            "Cost: no disk I/O and no per-task rows, so the output stays one line however many tasks have accumulated "
            "and the call is safe to poll.\n"
            "Routing: aggregate view; use list_downloads for per-task rows and get_download for one task's ETA, path "
            "and error text.\n"
            "中文：返回一行全局吞吐：任务总数、下载中任务数、合计瞬时速度（KB/s 或 MB/s）与活动连接数。\n"
            "纯只读、输出恒为一行，可安全轮询。只有 downloading 状态计入活动数，暂停/排队/失败任务只计入任务总数；数值每次按当前快照重算，属瞬时读数而非累计。需要单任务明细用 "
            "list_downloads，需要 ETA 与路径用 get_download。"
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
