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
        "description": ("多连接分段下载一个 URL 到本地，自动探测量程支持、自动断点续传、"
                        "自适应并发以榨干带宽。返回任务 id 与实时状态。"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "下载地址（http/https、.torrent 文件路径或 magnet: 磁力链接）"},
                "out_path": {"type": "string", "description": "保存的绝对路径；省略则存到默认目录并按 URL 取名（BT 时为保存目录）"},
                "connections": {"type": "integer", "description": f"并发连接数，1-{config.MAX_CONNECTIONS}，默认 {config.DEFAULT_CONNECTIONS}（BT 为最大 peer 数）"},
                "headers": {"type": "object", "description": "附加请求头，如 Referer / Cookie / User-Agent"},
                "proxy": {"type": "string", "description": "代理，如 http://127.0.0.1:7890；省略则自动探测系统代理"},
                "adaptive": {"type": "boolean", "description": "是否自适应扩缩容，默认 true"},
                "rate_limit": {"type": "number", "description": "限速（字节/秒），省略表示不限速"},
                "wait": {"type": "boolean", "description": "true 则阻塞到下载结束再返回（长任务慎用）"},
                "timeout": {"type": "number", "description": "配合 wait 使用的最大等待秒数"},
                "peers": {"type": "array", "items": {"type": "string"}, "description": "BT 手工 peer 列表，形如 ip:port"},
                "seed_time": {"type": "number", "description": "BT 下载完成后的做种秒数，0 表示不做种"},
                "upload_enabled": {"type": "boolean", "description": "BT 是否允许上传应答，默认 true"},
                "upload_rate": {"type": "number", "description": "BT 上传限速（字节/秒），省略表示不限"},
                "use_dht": {"type": "boolean", "description": "BT 无 tracker 时是否用 DHT 兜底找 peer，默认 true"},
                "servers": {"type": "array", "items": {"type": "string"}, "description": "ed2k 取源服务器列表，形如 ip:port 或 ed2k://|server|ip|port|/"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "probe_url",
        "description": "探测 URL：总大小、是否支持 Range 分段、Content-Type、建议连接数。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "proxy": {"type": "string"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "list_downloads",
        "description": "列出全部下载任务及进度、速度、连接数、状态。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_download",
        "description": "查询单个任务的详细状态。",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "pause_download",
        "description": "暂停任务（保留断点，可恢复）。",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "resume_download",
        "description": "恢复暂停或失败的任务，从断点继续。",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "cancel_download",
        "description": "取消任务；delete_file=true 时同时删除已下载的部分文件。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "delete_file": {"type": "boolean", "description": "默认 false，只取消不删文件"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "handoff_download",
        "description": ("接管浏览器里的下载：带上 Cookie / Referer / User-Agent 等会话上下文，"
                        "交由多连接引擎下载，可突破需要登录态的资源。"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "浏览器上报的真实下载地址"},
                "filename": {"type": "string", "description": "建议文件名"},
                "referer": {"type": "string", "description": "页面来源"},
                "cookie": {"type": "string", "description": "该 URL 的 Cookie 串"},
                "user_agent": {"type": "string", "description": "浏览器 UA"},
                "headers": {"type": "object", "description": "其它附加请求头"},
                "connections": {"type": "integer"},
                "out_dir": {"type": "string", "description": "保存目录，默认下载目录"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "download_stats",
        "description": "全局吞吐：活动任务数、总速度、总连接数。",
        "inputSchema": {"type": "object", "properties": {}},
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
            from .handoff import parse_handoff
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
            ok = self.manager.pause(args["task_id"])
            return "已暂停。" if ok else "暂停失败（任务不存在或已结束）。"

        if name == "resume_download":
            ok = self.manager.resume(args["task_id"])
            if not ok:
                return "恢复失败（任务不存在或状态不允许）。"
            time.sleep(0.3)
            snap = self.manager.get(args["task_id"])
            return "已恢复。\n" + (_render(snap) if snap else "")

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
