"""命令行入口。

用法：
  python -m via54dl download <url> [-o 路径] [-x 32] [--wait] [--proxy ...]
  python -m via54dl probe <url>
  python -m via54dl serve [--host 127.0.0.1] [--port 8770] [--token xxx]
  python -m via54dl mcp [--dir D:\\Downloads]
  python -m via54dl bench <url> [--rounds 3]     # 对比单连接 vs 多连接的真实吞吐
"""
from __future__ import annotations
import logging as _dl_logging
_dl_logger = _dl_logging.getLogger(__name__)

import argparse
import os
import platform
import sys
import time

from . import __version__, config
from .engine import human_size, human_speed, suggest_filename
from .manager import TaskManager


def _progress_printer(interval: float = 0.35):
    state = {"last": 0.0}

    def cb(snap):
        now = time.time()
        if now - state["last"] < interval:
            return
        state["last"] = now
        total = human_size(snap.total_size) if snap.total_size else "未知"
        bar_w = 28
        filled = int(bar_w * snap.progress) if snap.total_size else 0
        bar = "#" * filled + "-" * (bar_w - filled)
        pct = f"{snap.progress * 100:5.1f}%" if snap.total_size else "  --- "
        sys.stdout.write(
            f"\r[{bar}] {pct} {human_size(snap.downloaded)}/{total} "
            f"{human_speed(snap.speed)} conn={snap.active_connections}   ")
        sys.stdout.flush()

    return cb


def _await_seeding(task, seed_time: float) -> None:
    """CLI 前台做种：等 seed_time 走完；Ctrl+C 可提前结束。"""
    deadline = time.time() + seed_time + 10.0
    while time.time() < deadline:
        try:
            snap = task.snapshot()
        except Exception:
            return
        info = snap.adaptive or {}
        if not info.get("seeding"):
            return
        remain = float(info.get("seed_remaining") or 0.0)
        uploaded = info.get("uploaded") or 0
        sys.stdout.write("\r做种中… 剩余 %5.1fs  已上传 %s        "
                         % (remain, human_size(uploaded)))
        sys.stdout.flush()
        if remain <= 0:
            break
        time.sleep(0.5)
    sys.stdout.write("\r" + " " * 100 + "\r")
    print("做种结束")


def cmd_download(args) -> int:
    from .btengine import is_torrent_source
    from .ed2klink import is_ed2k_source
    bt = is_torrent_source(args.url)
    ed2k = is_ed2k_source(args.url)
    out = args.out
    if bt or ed2k:
        # BT / ed2k 的来源是描述符，输出参数只表示目录
        base = args.out or args.dir or os.getcwd()
        if not os.path.isdir(base) and os.path.splitext(base)[1]:
            base = os.path.dirname(base) or os.getcwd()
        os.makedirs(base, exist_ok=True)
        out = base
    elif not out:
        base = args.dir or os.getcwd()
        os.makedirs(base, exist_ok=True)
        out = os.path.join(base, suggest_filename(args.url))
    mgr = TaskManager(default_dir=os.path.dirname(out) or os.getcwd())
    headers = {}
    for h in args.header or []:
        if ":" in h:
            k, v = h.split(":", 1)
            headers[k.strip()] = v.strip()
    snap = mgr.submit(args.url, out_path=out, connections=args.connections,
                      headers=headers, proxy=args.proxy,
                      adaptive=not args.no_adaptive, rate_limit=args.rate,
                      peer_hint=args.peer or None,
                      seed_time=args.seed_time,
                      use_dht=not args.no_dht,
                      upload_rate=args.upload_rate,
                      upload_enabled=not args.no_upload,
                      ed2k_servers=args.ed2k_server or None,
                      wait=False)
    task = mgr._tasks.get(snap.id)  # noqa: SLF001
    if task:
        task.set_progress_callback(_progress_printer())
    final = mgr.wait(snap.id, timeout=args.timeout or None)
    sys.stdout.write("\r" + " " * 100 + "\r")
    if final is None:
        print("任务丢失")
        return 1
    print(f"状态: {final.status}")
    print(f"文件: {final.out_path}")
    print(f"大小: {human_size(final.total_size)}  用时: {final.elapsed:.1f}s  "
          f"平均: {human_speed(final.downloaded / final.elapsed if final.elapsed else 0)}")
    if final.error:
        print(f"错误: {final.error}")
        return 1
    if bt and args.seed_time and final.status == "completed" and task is not None:
        _await_seeding(task, args.seed_time)
    return 0 if final.status == "completed" else 2


def cmd_handoff(args) -> int:
    """模拟浏览器扩展上报：带上会话上下文接管下载。"""
    from .handoff import parse_handoff
    body = {
        "url": args.url,
        "filename": args.filename or "",
        "referer": args.referer or "",
        "cookie": args.cookie or "",
        "userAgent": args.user_agent or "",
        "headers": {},
        "source": "cli",
    }
    for h in args.header or []:
        if ":" in h:
            k, v = h.split(":", 1)
            body["headers"][k.strip()] = v.strip()
    req = parse_handoff(body, args.connections)
    base = args.dir or os.getcwd()
    os.makedirs(base, exist_ok=True)
    out = os.path.join(base, req.filename)
    mgr = TaskManager(default_dir=base)
    snap = mgr.submit(req.url, out_path=out, connections=req.connections,
                      headers=req.headers(), proxy=req.proxy, wait=False)
    task = mgr._tasks.get(snap.id)  # noqa: SLF001
    if task:
        task.set_progress_callback(_progress_printer())
    final = mgr.wait(snap.id, timeout=args.timeout or None)
    sys.stdout.write("\r" + " " * 100 + "\r")
    if final is None:
        print("任务丢失")
        return 1
    print(f"状态: {final.status}")
    print(f"文件: {final.out_path}")
    print(f"大小: {human_size(final.total_size)}  用时: {final.elapsed:.1f}s")
    if final.error:
        print(f"错误: {final.error}")
        return 1
    return 0 if final.status == "completed" else 2


def cmd_probe(args) -> int:
    from .engine import Fetcher
    from .netutil import resolve_proxy
    spec = resolve_proxy(args.url, args.proxy, True)
    f = Fetcher(args.url, {}, spec)
    try:
        info = f.probe()
    finally:
        f.close()
    print(f"URL          : {info.url}")
    print(f"状态码        : {info.status}")
    print(f"总大小        : {human_size(info.total_size)} ({info.total_size} 字节)")
    print(f"支持 Range    : {'是' if info.range_supported else '否（只能单连接）'}")
    print(f"Content-Type  : {info.content_type or '未知'}")
    print(f"ETag          : {info.etag or '-'}")
    print(f"Last-Modified : {info.last_modified or '-'}")
    print(f"建议连接数    : {config.DEFAULT_CONNECTIONS if info.range_supported else 1}")
    if info.range_supported and info.total_size:
        usable = max(1, min(config.MAX_CONNECTIONS,
                            info.total_size // config.MIN_CHUNK))
        print(f"理论上限连接  : {usable}（受块大小下限约束）")
    return 0


def cmd_serve(args) -> int:
    from .api_server import DownloadHTTPServer
    mgr = TaskManager(default_dir=args.dir or os.getcwd(),
                      max_concurrent=args.max_tasks)
    srv = DownloadHTTPServer(mgr, args.host, args.port, args.token)
    host, port = srv.start(background=True)
    print(f"via54dl HTTP 控制面: http://{host}:{port}")
    print(f"接口自述:            http://{host}:{port}/openapi.json")
    print("Ctrl+C 退出")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        srv.stop()
        print("\n已退出")
    return 0


def cmd_mcp(args) -> int:
    from .mcp_server import main as mcp_main
    argv = ["--dir", args.dir or os.getcwd()]
    if args.max_tasks:
        argv += ["--max-tasks", str(args.max_tasks)]
    return mcp_main(argv)


def cmd_bench(args) -> int:
    """同一 URL 分别用 1 / N 连接下载到临时文件，比较吞吐。"""
    mgr = TaskManager(default_dir=args.dir or os.getcwd())
    results = []
    for conns in [1, args.connections]:
        tmp_out = os.path.join(mgr.default_dir, f".bench_{conns}.bin")
        t0 = time.time()
        snap = mgr.submit(args.url, out_path=tmp_out, connections=conns,
                          adaptive=False, wait=True, timeout=args.timeout)
        dt = max(1e-6, time.time() - t0)
        avg = (snap.downloaded or 0) / dt
        results.append((conns, snap, dt, avg))
        print(f"连接 {conns:>2}: {snap.status}  {human_size(snap.downloaded)}  "
              f"{dt:.1f}s  平均 {human_speed(avg)}")
        try:
            if os.path.exists(tmp_out):
                os.remove(tmp_out)
        except OSError as exc:
            _dl_logger.debug("ignored: %s", exc)
    if len(results) == 2 and results[0][3] > 0:
        ratio = results[1][3] / results[0][3]
        print(f"\n多连接加速比: {ratio:.2f}x  "
              f"({human_speed(results[0][3])} -> {human_speed(results[1][3])})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="via54dl", description="via54dl 多连接下载引擎")
    p.add_argument("-V", "--version", action="version",
                   version="via54Download %s (Python %s, %s)"
                           % (__version__, platform.python_version(), platform.platform()))
    sub = p.add_subparsers(dest="cmd", required=False)

    d = sub.add_parser("download", help="下载一个 URL")
    d.add_argument("url")
    d.add_argument("-o", "--out", help="保存路径")
    d.add_argument("-d", "--dir", help="保存目录（未指定 -o 时使用）")
    d.add_argument("-x", "--connections", type=int, default=config.DEFAULT_CONNECTIONS)
    d.add_argument("-H", "--header", action="append", help="附加请求头，可多次")
    d.add_argument("--proxy", help="代理，如 http://127.0.0.1:7890")
    d.add_argument("--rate", type=float, help="限速 字节/秒")
    d.add_argument("--no-adaptive", action="store_true", help="关闭自适应并发")
    d.add_argument("--seed-time", type=float, default=None,
                   help="BT 下载完成后的做种秒数（0 表示不做种）")
    d.add_argument("--upload-rate", type=float, default=None,
                   help="BT 上传限速 字节/秒，0 表示不限")
    d.add_argument("--no-upload", action="store_true", help="BT 只下载不上传")
    d.add_argument("--no-dht", action="store_true", help="BT 关闭 DHT 兜底找 peer")
    d.add_argument("--peer", action="append", help="BT 手工 peer / ed2k 手工源，形如 ip:port，可多次")
    d.add_argument("--ed2k-server", action="append",
                   help="ed2k 取源服务器，形如 ip:port 或 ed2k://|server|ip|port|/，可多次")
    d.add_argument("--timeout", type=float, help="最大等待秒数")
    d.set_defaults(func=cmd_download)

    h = sub.add_parser("handoff", help="接管浏览器上报的下载（携带 Cookie/Referer/UA）")
    h.add_argument("url")
    h.add_argument("--filename", help="建议文件名")
    h.add_argument("--referer")
    h.add_argument("--cookie")
    h.add_argument("-A", "--user-agent")
    h.add_argument("-H", "--header", action="append", help="附加请求头，可多次")
    h.add_argument("-d", "--dir", help="保存目录")
    h.add_argument("-x", "--connections", type=int, default=config.DEFAULT_CONNECTIONS)
    h.add_argument("--timeout", type=float, help="最大等待秒数")
    h.set_defaults(func=cmd_handoff)

    pr = sub.add_parser("probe", help="探测 URL 是否可分段")
    pr.add_argument("url")
    pr.add_argument("--proxy")
    pr.set_defaults(func=cmd_probe)

    s = sub.add_parser("serve", help="启动 HTTP 控制面")
    s.add_argument("--host", default=config.API_HOST)
    s.add_argument("--port", type=int, default=config.API_PORT)
    s.add_argument("--token", help="可选 API token")
    s.add_argument("-d", "--dir", help="默认下载目录")
    s.add_argument("--max-tasks", type=int, default=config.MAX_CONCURRENT_TASKS)
    s.set_defaults(func=cmd_serve)

    m = sub.add_parser("mcp", help="以 MCP stdio 服务运行")
    m.add_argument("-d", "--dir", help="默认下载目录")
    m.add_argument("--max-tasks", type=int, default=config.MAX_CONCURRENT_TASKS)
    m.set_defaults(func=cmd_mcp)

    b = sub.add_parser("bench", help="对比单连接与多连接吞吐")
    b.add_argument("url")
    b.add_argument("-x", "--connections", type=int, default=config.DEFAULT_CONNECTIONS)
    b.add_argument("-d", "--dir")
    b.add_argument("--timeout", type=float, default=600)
    b.set_defaults(func=cmd_bench)

    g = sub.add_parser("gui", help="启动桌面图形界面")
    g.add_argument("-d", "--dir", help="本次启动使用的默认保存目录")
    g.add_argument("links", nargs="*", help="可选：预填到新建下载框的链接或种子文件")
    g.set_defaults(func=cmd_gui)

    return p


def _configure_stdio() -> None:
    """统一 stdout/stderr 为 UTF-8，避免 Windows 控制台或重定向时中文乱码/报错。"""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception as exc:
            _dl_logger.debug("ignored: %s", exc)


def cmd_gui(args) -> int:
    """启动桌面图形界面。"""
    try:
        from .gui import main as gui_main
    except Exception as exc:  # tkinter 缺失（部分 Linux 发行版需要单独装 python3-tk）
        print("无法加载图形界面：%s" % exc, file=sys.stderr)
        print("可以改用命令行：via54dl download <URL>", file=sys.stderr)
        return 2
    return gui_main(list(getattr(args, "links", None) or []),
                    default_dir=getattr(args, "dir", None))


def main(argv=None) -> int:
    _configure_stdio()
    args = build_parser().parse_args(argv)
    if not getattr(args, "cmd", None):
        # 不带子命令直接运行时打开桌面窗口（双击可执行文件 / 直接 `via54dl` 的预期行为）
        return cmd_gui(argparse.Namespace(dir=None, links=[]))
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
