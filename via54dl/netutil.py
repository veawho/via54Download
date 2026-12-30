"""网络环境辅助：系统代理探测、SSL 上下文、URL 解析。

Windows 上大量用户依赖 Clash / v2ray 等本地代理，若下载器不识别系统代理，
直连境外源会极慢甚至失败，直接导致"跑不满带宽"。这里做三级探测：
参数 > 环境变量 > 系统注册表。
"""
from __future__ import annotations
import logging as _dl_logging
_dl_logger = _dl_logging.getLogger(__name__)

import os
import socket
import ssl
import urllib.parse
from dataclasses import dataclass
from typing import Optional

DEFAULT_PORTS = {"http": 80, "https": 443, "ftp": 21}


@dataclass
class Endpoint:
    """一次请求的目标与连接参数。"""
    scheme: str
    host: str
    port: int
    path: str          # 含 query，作为请求行目标
    is_tls: bool


@dataclass
class ProxySpec:
    scheme: str        # http / socks5
    host: str
    port: int
    username: Optional[str] = None
    password: Optional[str] = None

    def key(self) -> str:
        return f"{self.scheme}://{self.host}:{self.port}"


def parse_endpoint(url: str) -> Endpoint:
    u = urllib.parse.urlsplit(url)
    scheme = (u.scheme or "http").lower()
    if scheme not in DEFAULT_PORTS:
        raise ValueError(f"不支持的协议: {scheme}")
    host = u.hostname
    if not host:
        raise ValueError(f"URL 缺少主机名: {url}")
    port = u.port or DEFAULT_PORTS[scheme]
    path = u.path or "/"
    if u.query:
        path += "?" + u.query
    return Endpoint(scheme=scheme, host=host, port=port, path=path,
                    is_tls=(scheme == "https"))


def _parse_proxy_string(raw: str) -> Optional[ProxySpec]:
    raw = raw.strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "http://" + raw
    u = urllib.parse.urlsplit(raw)
    scheme = (u.scheme or "http").lower()
    if scheme not in ("http", "https", "socks5", "socks5h"):
        return None
    if scheme.startswith("socks5"):
        scheme = "socks5"
    host = u.hostname
    if not host:
        return None
    port = u.port or (1080 if scheme == "socks5" else 8080)
    return ProxySpec(scheme=scheme, host=host, port=port,
                     username=u.username, password=u.password)


def _windows_system_proxy() -> Optional[str]:
    """读取 IE / 系统代理设置（Clash Verge 等会写这里）。"""
    try:
        import winreg  # 仅 Windows 可用
    except Exception:
        return None
    try:
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        )
        with key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if not enabled:
                return None
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
            if not server:
                return None
            server = str(server).strip()
            # 形如 "http=127.0.0.1:7897;https=127.0.0.1:7897" 或 "127.0.0.1:7897"
            if "=" in server:
                mapping = {}
                for part in server.split(";"):
                    if "=" in part:
                        k, v = part.split("=", 1)
                        mapping[k.strip().lower()] = v.strip()
                return mapping.get("https") or mapping.get("http")
            return server
    except OSError:
        return None


def _windows_proxy_override() -> str:
    """读取 Windows Internet Settings 中的 ProxyOverride。"""
    if os.name != "nt":
        return ""
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "ProxyOverride")
            return str(val or "").strip()
    except OSError:
        return ""


def _strip_host_port(entry: str) -> str:
    item = entry.strip().lower()
    if not item:
        return ""
    if item.startswith("["):
        end = item.find("]")
        if end != -1:
            return item[1:end]
    # Preserve bare IPv6 literals, strip host:port otherwise
    if item.count(":") == 1 and "/" not in item:
        item = item.split(":", 1)[0]
    return item


def _match_bypass_rule(host: str, rule: str) -> bool:
    import fnmatch
    import ipaddress

    item = rule.strip().lower()
    if not item:
        return False
    if item == "*":
        return True
    if item == "<local>":
        if "." not in host:
            return True
        try:
            ip = ipaddress.ip_address(host)
            return ip.is_loopback or ip.is_private or ip.is_link_local
        except ValueError:
            return host.endswith(".local")

    pattern = _strip_host_port(item)
    if not pattern:
        return False

    if "/" in pattern:
        try:
            net = ipaddress.ip_network(pattern, strict=False)
            ip = ipaddress.ip_address(host)
            return ip in net
        except ValueError:
            return False

    if "*" in pattern or "?" in pattern:
        return fnmatch.fnmatch(host, pattern)

    if pattern.startswith("."):
        return host == pattern[1:] or host.endswith(pattern)

    return host == pattern or host.endswith("." + pattern)


def _should_bypass_proxy(host: str, use_system: bool = True) -> bool:
    """回环地址、局域网私有地址以及 NO_PROXY / Windows ProxyOverride 匹配时绕过代理。"""
    import ipaddress

    h = (host or "").strip().strip("[]").lower()
    if not h:
        return True
    if h == "localhost" or h.endswith(".localhost") or h.endswith(".local"):
        return True

    try:
        ip = ipaddress.ip_address(h)
        if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified:
            return True
    except ValueError as exc:
        _dl_logger.debug("ignored: %s", exc)

    env_no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    if env_no_proxy:
        for rule in env_no_proxy.replace(";", ",").split(","):
            if _match_bypass_rule(h, rule):
                return True

    if use_system:
        override = _windows_proxy_override()
        if override:
            for rule in override.replace(",", ";").split(";"):
                if _match_bypass_rule(h, rule):
                    return True

    return False


def resolve_proxy(url: str, explicit: Optional[str] = None,
                  use_system: bool = True) -> Optional[ProxySpec]:
    """解析应使用的代理：显式参数 > 环境变量 > Windows 系统代理。"""
    if explicit:
        if explicit.lower() in ("none", "direct", "off"):
            return None
        return _parse_proxy_string(explicit)

    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if _should_bypass_proxy(host, use_system=use_system):
        return None

    scheme = (parts.scheme or "http").lower()
    env_keys = (["HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"]
                if scheme == "https" else
                ["HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"])
    for k in env_keys:
        v = os.environ.get(k)
        if v:
            spec = _parse_proxy_string(v)
            if spec:
                return spec

    if use_system:
        raw = _windows_system_proxy()
        if raw:
            return _parse_proxy_string(raw)
    return None


_SSL_CTX: Optional[ssl.SSLContext] = None


def ssl_context() -> ssl.SSLContext:
    """全局复用 SSLContext，避免每次握手重建。"""
    global _SSL_CTX
    if _SSL_CTX is None:
        ctx = ssl.create_default_context()
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        try:  # TLS 1.3 会话复用，降低握手开销
            ctx.options |= ssl.OP_NO_COMPRESSION
        except Exception as exc:
            _dl_logger.debug("ignored: %s", exc)
        _SSL_CTX = ctx
    return _SSL_CTX


def tune_socket(sock: socket.socket) -> None:
    """按大带宽链路调优 socket。"""
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError as exc:
        _dl_logger.debug("ignored: %s", exc)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
    except OSError as exc:
        _dl_logger.debug("ignored: %s", exc)


def open_tcp(host: str, port: int, timeout: float,
             proxy: Optional[ProxySpec] = None) -> socket.socket:
    """建立到目标的 TCP 连接；若配置了代理则打隧道。"""
    if proxy is None:
        sock = socket.create_connection((host, port), timeout=timeout)
        tune_socket(sock)
        return sock

    if proxy.scheme == "socks5":
        return _socks5_connect(proxy, host, port, timeout)

    # HTTP 代理：CONNECT 隧道（HTTP 与 HTTPS 统一处理，避免两套逻辑）
    sock = socket.create_connection((proxy.host, proxy.port), timeout=timeout)
    tune_socket(sock)
    target = f"{host}:{port}"
    req = [f"CONNECT {target} HTTP/1.1", f"Host: {target}"]
    if proxy.username:
        import base64
        token = base64.b64encode(
            f"{proxy.username}:{proxy.password or ''}".encode()
        ).decode()
        req.append(f"Proxy-Authorization: Basic {token}")
    req.append("")
    req.append("")
    sock.sendall("\r\n".join(req).encode())
    # 读取响应头
    buf = b""
    sock.settimeout(timeout)
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
        if len(buf) > 65536:
            break
    head = buf.split(b"\r\n\r\n", 1)[0].decode("latin-1", "replace")
    first = head.splitlines()[0] if head else ""
    if " 200 " not in first:
        sock.close()
        raise OSError(f"代理 CONNECT 失败: {first or '无响应'}")
    leftover = buf.split(b"\r\n\r\n", 1)[1]
    if leftover:
        # 极端情况下代理已附带数据，塞回 socket 的读缓冲
        sock = _PrefixedSocket(sock, leftover)
    return sock


def _socks5_connect(proxy: ProxySpec, host: str, port: int,
                    timeout: float) -> socket.socket:
    sock = socket.create_connection((proxy.host, proxy.port), timeout=timeout)
    tune_socket(sock)
    sock.settimeout(timeout)
    if proxy.username:
        sock.sendall(b"\x05\x02\x00\x02")
    else:
        sock.sendall(b"\x05\x01\x00")
    resp = _recv_exact(sock, 2)
    if resp[0] != 0x05:
        sock.close()
        raise OSError("SOCKS5 握手失败")
    method = resp[1]
    if method == 0x02:
        u = (proxy.username or "").encode()
        p = (proxy.password or "").encode()
        sock.sendall(b"\x01" + bytes([len(u)]) + u + bytes([len(p)]) + p)
        ar = _recv_exact(sock, 2)
        if ar[1] != 0:
            sock.close()
            raise OSError("SOCKS5 认证失败")
    elif method != 0x00:
        sock.close()
        raise OSError("SOCKS5 无可用认证方式")

    host_b = host.encode()
    req = b"\x05\x01\x00\x03" + bytes([len(host_b)]) + host_b + port.to_bytes(2, "big")
    sock.sendall(req)
    head = _recv_exact(sock, 4)
    if head[1] != 0x00:
        sock.close()
        raise OSError(f"SOCKS5 连接失败，错误码 {head[1]}")
    atyp = head[3]
    if atyp == 0x01:
        _recv_exact(sock, 4)
    elif atyp == 0x03:
        ln = _recv_exact(sock, 1)[0]
        _recv_exact(sock, ln)
    elif atyp == 0x04:
        _recv_exact(sock, 16)
    _recv_exact(sock, 2)
    return sock


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise OSError("连接被对端关闭")
        buf += chunk
    return buf


class _PrefixedSocket:
    """把代理遗留的字节前置到读取流里。"""

    def __init__(self, sock: socket.socket, prefix: bytes):
        self._sock = sock
        self._prefix = prefix

    def __getattr__(self, item):
        return getattr(self._sock, item)

    def recv(self, n: int) -> bytes:
        if self._prefix:
            data = self._prefix[:n]
            self._prefix = self._prefix[n:]
            return data
        return self._sock.recv(n)
