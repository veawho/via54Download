"""测试用本地 HTTP 服务器：支持 Range、按连接限速、SHA256 校验、并发统计。

用途：在没有真实限速源的情况下，稳定复现"服务器限制单连接带宽"这一 IDM 类加速的前提条件。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


try:  # 复用控制面的静音服务器，避免测试输出被断连 traceback 污染
    from via54dl.api_server import _QuietThreadingHTTPServer as _Srv
    ServerClass = _Srv
except Exception:  # pragma: no cover
    ServerClass = ThreadingHTTPServer

STATE = {
    "data": b"",
    "sha256": "",
    "limit": 0,
    "stats": {"requests": 0, "bytes": 0, "conns": 0, "max_conns": 0, "ranges": 0},
    "lock": threading.Lock(),
}


def build_data(size: int, seed: int = 20261205) -> None:
    rnd = random.Random(seed)
    unit = bytes(rnd.getrandbits(8) for _ in range(1 << 20))
    reps = size // len(unit) + 1
    data = (unit * reps)[:size]
    STATE["data"] = data
    STATE["sha256"] = hashlib.sha256(data).hexdigest()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # noqa: D401
        return

    def do_GET(self):  # noqa: N802
        path = self.path
        with STATE["lock"]:
            STATE["stats"]["requests"] += 1
            STATE["stats"]["conns"] += 1
            STATE["stats"]["max_conns"] = max(STATE["stats"]["max_conns"], STATE["stats"]["conns"])

        try:
            if path.startswith("/sha256"):
                body = json.dumps({
                    "sha256": STATE["sha256"],
                    "size": len(STATE["data"]),
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path.startswith("/stats"):
                with STATE["lock"]:
                    snapshot = dict(STATE["stats"])
                    STATE["stats"].update({"requests": 0, "bytes": 0, "ranges": 0})
                body = json.dumps(snapshot).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path.startswith("/norange"):
                data = STATE["data"]
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Accept-Ranges", "none")
                self.end_headers()
                self._stream(0, len(data), data)
                return

            data = STATE["data"]
            total = len(data)
            rng = self.headers.get("Range")
            start, end = 0, total
            if rng and rng.startswith("bytes="):
                spec = rng.split("=", 1)[1].split(",")[0]
                a, _, b = spec.partition("-")
                if a.strip() == "":
                    length = int(b)
                    start, end = max(0, total - length), total
                else:
                    start = int(a)
                    end = min(total, int(b) + 1) if b.strip() else total
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end - 1}/{total}")
                with STATE["lock"]:
                    STATE["stats"]["ranges"] += 1
            else:
                self.send_response(200)
            body = end - start
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(body))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", f'"{STATE["sha256"][:16]}"')
            self.end_headers()
            self._stream(start, end, data)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with STATE["lock"]:
                STATE["stats"]["conns"] -= 1

    def _stream(self, start: int, end: int, data: bytes) -> None:
        limit = STATE["limit"]
        chunk = 64 * 1024
        pos = start
        t0 = time.monotonic()
        with STATE["lock"]:
            pass
        while pos < end:
            take = min(chunk, end - pos)
            if limit:
                due = t0 + (pos - start + take) / limit
                delay = due - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
            self.wfile.write(data[pos:pos + take])
            with STATE["lock"]:
                STATE["stats"]["bytes"] += take
            pos += take


def main() -> None:
    ap = argparse.ArgumentParser(description="Range + 限速测试服务器")
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--size", type=int, default=64 * 1024 * 1024)
    ap.add_argument("--limit", type=int, default=0, help="每连接字节/秒，0 表示不限")
    args = ap.parse_args()

    build_data(args.size)
    STATE["limit"] = args.limit
    srv = ServerClass(("127.0.0.1", args.port), Handler)
    srv.daemon_threads = True
    print(f"test server 127.0.0.1:{args.port} size={args.size} "
          f"limit={args.limit}B/s sha256={STATE['sha256'][:16]}...")
    srv.serve_forever()


if __name__ == "__main__":
    main()
