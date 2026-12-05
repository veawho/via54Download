"""进程级全链路冒烟：REST + SSE + handoff + HTTP/BT 实盘 + MCP stdio。

与 unittest 套件互补：这里全部走真实子进程（`python -m via54dl serve` /
`python -m via54dl mcp`），校验控制面在独立进程下的行为，而 test_integration
只覆盖进程内调用。所有文件写入系统临时目录，结束自动清理。

用法：
    python -X utf8 tests/e2e_smoke.py      # 退出码 0 = 全绿
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from tests import range_server as rs          # noqa: E402
from tests.bt_seeder import Seeder, build_torrent  # noqa: E402

RESULT = {}


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def http(method: str, url: str, data=None, timeout: float = 20):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode() or "{}")


def wait_task(base: str, task_id: str, timeout: float = 120) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        _, payload = http("GET", f"{base}/v1/downloads/{task_id}")
        snap = (payload or {}).get("data") or {}
        if snap.get("status") in ("completed", "error", "canceled"):
            return snap
        time.sleep(0.3)
    return {"status": "timeout"}


def _sha256(path: str) -> str:
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="via54smoke_")
    api_port = free_port()
    base = f"http://127.0.0.1:{api_port}"
    api_proc = seeder = api_log = srv = None
    try:
        # 1) 本地 Range 源与 BT 种子
        rs.build_data(4 * 1024 * 1024 + 123)
        srv = rs.ServerClass(("127.0.0.1", 0), rs.Handler)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        src_url = "http://127.0.0.1:%d/file.bin" % srv.server_address[1]

        bt_payload = os.urandom(2 * 1024 * 1024 + 321)
        info_bytes, torrent_bytes = build_torrent(bt_payload, 128 * 1024, "seed.bin")
        torrent_path = os.path.join(tmp, "seed.torrent")
        with open(torrent_path, "wb") as fh:
            fh.write(torrent_bytes)
        seeder = Seeder(info_bytes, bt_payload, 128 * 1024).start()

        # 2) 真实 serve 子进程
        out_dir = os.path.join(tmp, "out")
        api_log = open(os.path.join(tmp, "api.log"), "w", encoding="utf-8")
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONPATH=ROOT)
        api_proc = subprocess.Popen(
            [sys.executable, "-m", "via54dl", "serve", "--host", "127.0.0.1",
             "--port", str(api_port), "-d", out_dir, "--max-tasks", "4"],
            cwd=ROOT, stdout=api_log, stderr=subprocess.STDOUT, env=env)
        deadline = time.time() + 40
        up = False
        while time.time() < deadline:
            try:
                if http("GET", f"{base}/health", timeout=2)[0] == 200:
                    up = True
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.3)
        RESULT["api_up"] = up
        if not up:
            return 1

        # 3) health / openapi
        _, health = http("GET", f"{base}/health")
        hd = health.get("data") or {}
        RESULT["health"] = (hd.get("version"), len(hd.get("capabilities") or []))
        _, spec = http("GET", f"{base}/openapi.json")
        sd = spec.get("data") or {}
        RESULT["openapi"] = (sd.get("openapi"), len(sd.get("paths") or {}))

        # 4) SSE：全局首帧 + 单任务首帧
        with urllib.request.urlopen(f"{base}/v1/events", timeout=10) as resp:
            RESULT["sse"] = (resp.readline().decode().strip(),
                             resp.readline().decode().strip())

        # 5) HTTP 下载全流程
        _, created = http("POST", f"{base}/v1/downloads",
                          {"url": src_url, "connections": 6})
        http_id = (created.get("data") or {}).get("id") or ""
        try:
            with urllib.request.urlopen(f"{base}/v1/downloads/{http_id}/events",
                                        timeout=10) as resp:
                RESULT["task_sse"] = resp.readline().decode().strip()
        except Exception as exc:  # noqa: BLE001
            RESULT["task_sse"] = "ERR %s" % exc
        snap = wait_task(base, http_id)
        got = os.path.join(out_dir, snap.get("filename") or "file.bin")
        ok_http = (snap.get("status") == "completed" and os.path.exists(got)
                   and _sha256(got) == rs.STATE["sha256"])
        RESULT["http_download"] = (snap.get("status"), ok_http,
                                   snap.get("protocol"), snap.get("connections"))

        # 6) BT 下载全流程
        _, created = http("POST", f"{base}/v1/downloads",
                          {"url": torrent_path, "peers": [seeder.addr],
                           "seed_time": 0, "use_dht": False})
        bt_id = (created.get("data") or {}).get("id") or ""
        snap = wait_task(base, bt_id, timeout=90)
        bt_file = os.path.join(out_dir, "seed.bin")
        ok_bt = (snap.get("status") == "completed" and os.path.exists(bt_file)
                 and _sha256(bt_file) == hashlib.sha256(bt_payload).hexdigest())
        RESULT["bt_download"] = (snap.get("status"), ok_bt,
                                 snap.get("protocol"), bool(snap.get("info_hash")))

        # 6b) eD2K 下载全流程（假服务器给源 + 假 peer 供块）
        from tests.test_ed2k import FakeEd2kPeer, FakeEd2kServer, _make_link
        from via54dl.ed2klink import ed2k_hash_bytes

        ed2k_payload = os.urandom(1024 * 1024 + 77)
        ed2k_peer = FakeEd2kPeer(ed2k_payload, ed2k_hash_bytes(ed2k_payload))
        ed2k_peer.start()
        ed2k_server = FakeEd2kServer([("127.0.0.1", ed2k_peer.port)])
        ed2k_server.start()
        try:
            ed2k_link = _make_link(ed2k_payload, name="ed2k-smoke.bin")
            _, created = http("POST", f"{base}/v1/downloads",
                              {"url": ed2k_link,
                               "servers": ["%s:%d" % (ed2k_server.host, ed2k_server.port)]})
            ed2k_id = (created.get("data") or {}).get("id") or ""
            snap = wait_task(base, ed2k_id, timeout=120)
            ed2k_file = os.path.join(out_dir, "ed2k-smoke.bin")
            ok_ed2k = (snap.get("status") == "completed" and os.path.exists(ed2k_file)
                       and _sha256(ed2k_file) == hashlib.sha256(ed2k_payload).hexdigest())
            RESULT["ed2k_download"] = (snap.get("status"), ok_ed2k,
                                       snap.get("protocol"), bool(snap.get("info_hash")))
        finally:
            ed2k_peer.close()
            ed2k_server.close()

        # 7) handoff 自检与接管下载
        _, ho = http("GET", f"{base}/v1/handoff")
        RESULT["handoff_probe"] = (ho.get("data") or {}).get("takeover_protocol")
        _, ho = http("POST", f"{base}/v1/handoff",
                     {"url": src_url, "filename": "ho.bin", "cookies": "a=b",
                      "referer": "https://example.com/x", "user_agent": "SmokeUA/1.0"})
        ho_id = (ho.get("data") or {}).get("id") or ""
        snap = wait_task(base, ho_id)
        RESULT["handoff_download"] = (snap.get("status"),
                                      os.path.exists(os.path.join(out_dir, "ho.bin")))

        # 8) 取消并删文件（覆盖 HTTP 任务 delete_file 语义）
        _, created = http("POST", f"{base}/v1/downloads",
                          {"url": src_url, "connections": 4})
        cid = (created.get("data") or {}).get("id") or ""
        deadline = time.time() + 20
        while time.time() < deadline:
            _, cur = http("GET", f"{base}/v1/downloads/{cid}")
            if ((cur.get("data") or {}).get("downloaded") or 0) > 0:
                break
            time.sleep(0.05)
        _, canceled = http("POST", f"{base}/v1/downloads/{cid}/cancel",
                           {"delete_file": True})
        RESULT["cancel_delete"] = (bool((canceled.get("data") or {}).get("canceled")),
                                   not os.path.exists(os.path.join(out_dir, "file.bin")))

        # 9) 统计
        _, stats = http("GET", f"{base}/v1/stats")
        RESULT["stats"] = (stats.get("data") or {}).get("tasks")

        # 10) MCP stdio 真实调用
        mcpout = os.path.join(tmp, "mcpout")
        proc = subprocess.Popen([sys.executable, "-m", "via54dl", "mcp", "-d", mcpout],
                                cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                                env=env)

        def rpc(msg):
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())

        init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                               "clientInfo": {"name": "smoke", "version": "1"}}})
        tools = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "download",
                        "arguments": {"url": src_url, "connections": 4}}})
        time.sleep(1.5)
        mcp_files = os.listdir(mcpout) if os.path.isdir(mcpout) else []
        proc.stdin.close()
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
        RESULT["mcp"] = (init.get("result", {}).get("serverInfo", {}).get("version"),
                         len(tools.get("result", {}).get("tools") or []), mcp_files[:2])

        from via54dl import __version__
        checks = {
            "health": RESULT["health"][0] == __version__ and RESULT["health"][1] >= 11,
            "openapi": RESULT["openapi"][0] == "3.0.3" and RESULT["openapi"][1] >= 10,
            "sse_hello": RESULT["sse"][0].startswith("event: hello"),
            "task_sse": RESULT["task_sse"].startswith("event: hello"),
            "http_ok": RESULT["http_download"][1] and RESULT["http_download"][2] == "http",
            "bt_ok": RESULT["bt_download"][1] and RESULT["bt_download"][2] == "torrent",
            "ed2k_ok": RESULT["ed2k_download"][1] and RESULT["ed2k_download"][2] == "ed2k",
            "handoff_probe": RESULT["handoff_probe"] == "browser-handoff/1",
            "handoff_ok": RESULT["handoff_download"][0] == "completed",
            "cancel_delete": RESULT["cancel_delete"] == (True, True),
            "mcp_ok": RESULT["mcp"][0] == __version__ and bool(RESULT["mcp"][2]),
        }
        for key, value in RESULT.items():
            print("%s: %s" % (key, value))
        print("checks: %s" % checks)
        print("ALL PASS" if all(checks.values()) else "HAS FAIL")
        return 0 if all(checks.values()) else 2
    finally:
        if api_proc is not None and api_proc.poll() is None:
            api_proc.terminate()
            try:
                api_proc.wait(5)
            except subprocess.TimeoutExpired:
                api_proc.kill()
        if seeder is not None:
            seeder.stop()
        if srv is not None:
            srv.shutdown()
        if api_log is not None:
            api_log.close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
