"""ed2k 链接解析与 eD2K 文件哈希。

eD2K 哈希规则（eMule/eDonkey 一致性要求，必须逐字节对齐）：
- 文件小于等于 9728000 字节（9500 KiB）时，文件哈希 = MD4(整个文件)；
- 大于 9728000 字节时，按 9728000 字节切块（最后一块可短），
  每块各自 MD4（16 字节），把所有块摘要按序拼接后再做一次 MD4，即为文件哈希。
这也是 ed2k 链接里那个 32 位十六进制哈希的来源，不能简化为一次性 MD4。

链接形态（本模块解析 file 与 server 两类）：
- ed2k://|file|<文件名>|<大小>|<哈希>|/
- ed2k://|file|<文件名>|<大小>|<哈希>|sources,1.2.3.4:4662|5.6.7.8:4662|/
- ed2k://|file|<文件名>|<大小>|<哈希>|/|sources,1.2.3.4:4662|/
- ed2k://|file|<文件名>|<大小>|<哈希>|h=<AICH 根>|p=<hashset>|/
- ed2k://|server|<IP>|<端口>|/
"""
from __future__ import annotations
import logging as _dl_logging
_dl_logger = _dl_logging.getLogger(__name__)

import os
from dataclasses import dataclass, field
from typing import List, Optional, Tuple
from urllib.parse import unquote

from .md4 import MD4


class Ed2kError(RuntimeError):
    pass


# eMule 约定的 ed2k 分块大小：9500 KiB
PART_SIZE = 9728000
# 单个 REQUESTPARTS 请求的块粒度（ed2k 客户端队列管理的最小单位）
BLOCK_SIZE = 180 * 1024


@dataclass
class Ed2kFile:
    filename: str
    size: int
    file_hash: str                       # 32 位小写十六进制
    sources: List[Tuple[str, int]] = field(default_factory=list)
    servers: List[Tuple[str, int]] = field(default_factory=list)
    aich_hash: str = ""
    hashset: str = ""

    @property
    def part_count(self) -> int:
        return part_count(self.size)

    def part_size(self, index: int) -> int:
        return part_size(self.size, index)

    def to_dict(self) -> dict:
        return {
            "filename": self.filename,
            "size": self.size,
            "hash": self.file_hash,
            "sources": [f"{h}:{p}" for h, p in self.sources],
            "servers": [f"{h}:{p}" for h, p in self.servers],
            "aich_hash": self.aich_hash,
            "part_count": self.part_count,
        }


# ---------------- 分块几何 ----------------
def part_count(size: int) -> int:
    if size <= 0:
        return 0
    if size <= PART_SIZE:
        return 1
    return (size + PART_SIZE - 1) // PART_SIZE


def part_size(size: int, index: int) -> int:
    total = part_count(size)
    if index < 0 or index >= total:
        raise Ed2kError(f"分块下标越界：{index}/{total}")
    if total == 1:
        return size
    if index < total - 1:
        return PART_SIZE
    return size - PART_SIZE * (total - 1)


def part_offset(index: int) -> int:
    return PART_SIZE * index


# ---------------- 哈希 ----------------
class Ed2kHasher:
    """增量 eD2K 哈希：单块文件直接 MD4，多块文件按块摘要拼接再 MD4。"""

    def __init__(self) -> None:
        self._whole = MD4()
        self._parts: List[bytes] = []
        self._cur = MD4()
        self._cur_len = 0
        self._length = 0

    def update(self, data: bytes) -> "Ed2kHasher":
        if not data:
            return self
        self._whole.update(data)
        self._length += len(data)
        view = memoryview(data)
        pos = 0
        while pos < len(view):
            take = min(len(view) - pos, PART_SIZE - self._cur_len)
            self._cur.update(view[pos:pos + take])
            self._cur_len += take
            pos += take
            if self._cur_len >= PART_SIZE:
                self._parts.append(self._cur.digest())
                self._cur = MD4()
                self._cur_len = 0
        return self

    def digest(self) -> bytes:
        if not self._parts and self._length <= PART_SIZE:
            return self._whole.digest()
        parts = list(self._parts)
        if self._cur_len > 0:
            parts.append(self._cur.digest())
        if len(parts) <= 1:
            return self._whole.digest()
        return MD4(b"".join(parts)).digest()

    def hexdigest(self) -> str:
        return self.digest().hex()

    @property
    def part_digests(self) -> List[str]:
        """已完整收盘分块的 MD4 摘要（十六进制）。"""
        return [d.hex() for d in self._parts]


def ed2k_hash_bytes(data: bytes) -> str:
    return Ed2kHasher().update(data).hexdigest()


def ed2k_hash_file(path: str, chunk: int = 4 * 1024 * 1024,
                   progress=None) -> str:
    hasher = Ed2kHasher()
    total = os.path.getsize(path)
    done = 0
    with open(path, "rb") as fh:
        while True:
            buf = fh.read(chunk)
            if not buf:
                break
            hasher.update(buf)
            done += len(buf)
            if progress is not None:
                try:
                    progress(done, total)
                except Exception:  # noqa: BLE001 进度回调异常不得中断校验
                    pass
    return hasher.hexdigest()


def file_part_digest(path: str, index: int, size: int) -> str:
    """按 ed2k 分块口径计算指定分块的 MD4。"""
    length = part_size(size, index)
    hasher = MD4()
    with open(path, "rb") as fh:
        fh.seek(part_offset(index))
        remaining = length
        while remaining > 0:
            buf = fh.read(min(remaining, 1024 * 1024))
            if not buf:
                break
            hasher.update(buf)
            remaining -= len(buf)
    if remaining != 0:
        raise Ed2kError(f"读取第 {index} 块时遇到文件尾，数据不完整")
    return hasher.hexdigest()


# ---------------- 链接解析 ----------------
def _parse_endpoint(token: str) -> Optional[Tuple[str, int]]:
    token = token.strip()
    if not token or ":" not in token:
        return None
    host, _, port = token.rpartition(":")
    host = host.strip()
    if not host:
        return None
    try:
        port_num = int(port)
    except ValueError:
        return None
    if not 0 < port_num < 65536:
        return None
    return host, port_num


def _sanitize_name(name: str) -> str:
    try:
        name = unquote(name, errors="replace")
    except (TypeError, ValueError) as exc:
        _dl_logger.debug("ignored: %s", exc)
    bad = '<>:"/\\|?*'
    out = "".join(ch for ch in name if ch not in bad and ord(ch) >= 32).strip(". ")
    return (out or "ed2k_download.bin")[:180]


def parse_ed2k_server_link(link: str) -> Tuple[str, int]:
    parts = _split(link)
    if len(parts) < 4 or parts[0].lower() != "server":
        raise Ed2kError("不是 ed2k 服务器链接")
    endpoint = _parse_endpoint(f"{parts[1]}:{parts[2]}")
    if endpoint is None:
        raise Ed2kError(f"服务器地址非法：{parts[1]}:{parts[2]}")
    return endpoint


def _split(link: str) -> List[str]:
    text = (link or "").strip()
    if not text.lower().startswith("ed2k://"):
        raise Ed2kError("不是 ed2k 链接")
    return text[len("ed2k://"):].strip().lstrip("|").split("|")


def parse_ed2k_link(link: str, default_servers: Optional[List[Tuple[str, int]]] = None) -> Ed2kFile:
    parts = _split(link)
    if len(parts) < 5:
        raise Ed2kError("ed2k 文件链接字段不足（至少需要 文件/名称/大小/哈希）")
    if parts[0].lower() != "file":
        raise Ed2kError(f"暂不支持该 ed2k 链接类型：{parts[0]}")
    filename = parts[1]
    try:
        size = int(parts[2])
    except ValueError as exc:
        raise Ed2kError(f"文件大小非法：{parts[2]}") from exc
    if size < 0:
        raise Ed2kError(f"文件大小非法：{parts[2]}")
    digest = parts[3].strip().lower()
    if len(digest) != 32 or any(ch not in "0123456789abcdef" for ch in digest):
        raise Ed2kError(f"文件哈希非法：{parts[3]}")

    sources: List[Tuple[str, int]] = []
    servers: List[Tuple[str, int]] = list(default_servers or [])
    aich = ""
    hashset = ""
    in_sources = False
    tokens = [t.strip() for t in parts[4:]]
    i = 0
    while i < len(tokens):
        token = tokens[i]
        low = token.lower()
        i += 1
        if not low or low == "/":
            in_sources = False
            continue
        if low == "server":
            # ed2k://|file|...|/|server|host|port|/ 形式的内嵌服务器
            if i + 1 < len(tokens):
                endpoint = _parse_endpoint(f"{tokens[i]}:{tokens[i + 1]}")
                i += 2
                if endpoint and endpoint not in servers:
                    servers.append(endpoint)
            continue
        if low == "sources":
            in_sources = True
            continue
        if low.startswith("sources,"):
            in_sources = True
            for piece in token.split(",")[1:]:
                endpoint = _parse_endpoint(piece)
                if endpoint and endpoint not in sources:
                    sources.append(endpoint)
            continue
        if low.startswith("h="):
            aich = token[2:].strip()
            continue
        if low.startswith("p="):
            hashset = token[2:].strip()
            continue
        endpoint = _parse_endpoint(token)
        if endpoint is not None:
            if in_sources or token[0].isdigit():
                if endpoint not in sources:
                    sources.append(endpoint)
            elif endpoint not in servers:
                servers.append(endpoint)
    return Ed2kFile(filename=_sanitize_name(filename), size=size, file_hash=digest,
                     sources=sources, servers=servers, aich_hash=aich, hashset=hashset)


def build_ed2k_link(ef: Ed2kFile, with_sources: bool = True) -> str:
    base = f"ed2k://|file|{ef.filename}|{ef.size}|{ef.file_hash}|"
    if with_sources and ef.sources:
        joined = "|".join(f"{h}:{p}" for h, p in ef.sources)
        return f"{base}sources,{joined}|/"
    return f"{base}/"


def _kind_of(source: str) -> str:
    text = (source or "").strip().lower()
    if not text.startswith("ed2k://"):
        return ""
    rest = text[len("ed2k://"):].strip().lstrip("|")
    return rest.split("|", 1)[0].strip()


def is_ed2k_source(source: str) -> bool:
    return _kind_of(source) == "file"


def is_ed2k_server_source(source: str) -> bool:
    return _kind_of(source) == "server"
