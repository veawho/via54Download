"""种子与磁力链接解析（BEP 3 / BEP 9 / BEP 12）。

- .torrent：bencode 字典 → 文件清单、piece 长度、piece SHA1 表、tracker 列表；
- magnet：`magnet:?xt=urn:btih:<hex|base32>&tr=...&dn=...`；
- info_hash 一律对 bencode(info) 原始字节做 SHA1，绝不重新编码（否则哈希失真）。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional
from urllib.parse import parse_qs, unquote, urlparse

from .bencode import BencodeError, decode


class MetainfoError(ValueError):
    pass


@dataclass
class TorrentFile:
    """种子内的单个文件（path 为相对路径片段列表）。"""
    path: List[str]
    length: int
    offset: int

    @property
    def rel_path(self) -> str:
        return os.path.join(*self.path) if self.path else ""


@dataclass
class Metainfo:
    name: str
    info_hash: str                      # 40 位十六进制
    piece_length: int
    piece_hashes: List[bytes]
    files: List[TorrentFile]
    total_size: int
    announce: List[str] = field(default_factory=list)
    private: bool = False
    comment: str = ""
    created_by: str = ""
    raw_info: bytes = b""

    @property
    def piece_count(self) -> int:
        return len(self.piece_hashes)

    @property
    def is_single_file(self) -> bool:
        return len(self.files) == 1 and self.files[0].path == [self.name]

    def piece_size(self, index: int) -> int:
        if index != self.piece_count - 1:
            return self.piece_length
        return self.total_size - self.piece_length * (self.piece_count - 1)


def _as_str(v) -> str:
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    return "" if v is None else str(v)


def _announce_list(root: dict) -> List[str]:
    urls: List[str] = []
    single = root.get(b"announce")
    if isinstance(single, bytes):
        urls.append(single.decode("utf-8", "replace"))
    tiered = root.get(b"announce-list")
    if isinstance(tiered, list):
        for tier in tiered:
            if isinstance(tier, list):
                for item in tier:
                    if isinstance(item, bytes):
                        u = item.decode("utf-8", "replace").strip()
                        if u and u not in urls:
                            urls.append(u)
    return [u for u in urls if u.startswith(("http://", "https://", "udp://"))]


def parse_torrent(data: bytes) -> Metainfo:
    try:
        root, _ = decode(data, 0)
    except BencodeError as exc:
        raise MetainfoError(f"种子不是合法 bencode：{exc}") from exc
    if not isinstance(root, dict):
        raise MetainfoError("种子根节点必须是字典")
    info_raw = _extract_info_bytes(data)
    if info_raw is None:
        raise MetainfoError("种子缺少 info 字典")
    try:
        info, _ = decode(info_raw, 0)
    except BencodeError as exc:
        raise MetainfoError(f"info 字典解析失败：{exc}") from exc
    if not isinstance(info, dict):
        raise MetainfoError("info 必须是字典")

    info_hash = hashlib.sha1(info_raw).hexdigest()
    name = _as_str(info.get(b"name")) or info_hash[:16]
    piece_length = int(info.get(b"piece length") or 0)
    pieces_blob = info.get(b"pieces") or b""
    if not isinstance(pieces_blob, bytes) or len(pieces_blob) % 20 != 0:
        raise MetainfoError("pieces 字段长度非法")
    piece_hashes = [pieces_blob[i:i + 20] for i in range(0, len(pieces_blob), 20)]
    if piece_length <= 0:
        raise MetainfoError("piece length 非法")

    files: List[TorrentFile] = []
    offset = 0
    if b"files" in info:               # 多文件模式
        for entry in info[b"files"] or []:
            if not isinstance(entry, dict):
                continue
            segs = [s.decode("utf-8", "replace") for s in entry.get(b"path") or []
                    if isinstance(s, bytes)]
            if not segs:
                continue
            segs = [_safe_segment(s) for s in segs]
            length = int(entry.get(b"length") or 0)
            files.append(TorrentFile(path=segs, length=length, offset=offset))
            offset += length
    else:                              # 单文件模式
        length = int(info.get(b"length") or 0)
        files.append(TorrentFile(path=[_safe_segment(name)], length=length, offset=0))
        offset = length

    total = sum(f.length for f in files)
    expected_pieces = (total + piece_length - 1) // piece_length if piece_length else 0
    if expected_pieces and len(piece_hashes) != expected_pieces:
        # 部分种子 pieces 表不完整，按可用数量截断，不直接判死
        piece_hashes = piece_hashes[:max(0, min(len(piece_hashes), expected_pieces))]

    return Metainfo(
        name=name,
        info_hash=info_hash,
        piece_length=piece_length,
        piece_hashes=piece_hashes,
        files=files,
        total_size=total,
        announce=_announce_list(root),
        private=bool(info.get(b"private")),
        comment=_as_str(root.get(b"comment")),
        created_by=_as_str(root.get(b"created by")),
        raw_info=info_raw,
    )


def _safe_segment(seg: str) -> str:
    """清理路径片段，阻断 ../ 与绝对路径（种子来自不可信来源）。"""
    seg = seg.replace("\\", "_").replace("/", "_").strip()
    if seg in ("", ".", ".."):
        return "_"
    return seg


def _extract_info_bytes(data: bytes) -> Optional[bytes]:
    """定位 info 字典的原始字节区间（info_hash 必须基于原始字节）。"""
    marker = b"4:info"
    idx = data.find(marker)
    if idx < 0:
        return None
    start = idx + len(marker)
    try:
        value, end = decode(data, start)
    except BencodeError:
        return None
    if not isinstance(value, dict):
        return None
    return data[start:end]


@dataclass
class Magnet:
    info_hash: str
    display_name: str = ""
    trackers: List[str] = field(default_factory=list)
    peers: List[str] = field(default_factory=list)


def parse_magnet(uri: str) -> Magnet:
    if not uri.lower().startswith("magnet:?"):
        raise MetainfoError("不是磁力链接")
    query = parse_qs(uri[8:], keep_blank_values=True)
    xts = query.get("xt", [])
    info_hash = ""
    for xt in xts:
        low = xt.lower()
        if low.startswith("urn:btih:"):
            value = xt[len("urn:btih:"):]
            if len(value) == 40:
                try:
                    bytes.fromhex(value)
                except ValueError as exc:
                    raise MetainfoError("btih 十六进制非法") from exc
                info_hash = value.lower()
            elif len(value) == 32:
                try:
                    info_hash = base64.b32decode(value.upper()).hex()
                except (binascii.Error, ValueError) as exc:
                    raise MetainfoError("btih base32 非法") from exc
            break
    if not info_hash:
        raise MetainfoError("磁力链接缺少 urn:btih")
    trackers = [t for t in query.get("tr", []) if t.startswith(("http://", "https://", "udp://"))]
    peers = []
    for p in query.get("x.pe", []):
        p = p.strip()
        if ":" in p:
            peers.append(p)
    return Magnet(info_hash=info_hash,
                  display_name=unquote(query.get("dn", [""])[0]),
                  trackers=trackers, peers=peers)


def info_hash_from_torrent(data: bytes) -> str:
    raw = _extract_info_bytes(data)
    if raw is None:
        raise MetainfoError("种子缺少 info 字典")
    return hashlib.sha1(raw).hexdigest()


def metainfo_from_info_bytes(info_bytes: bytes) -> Metainfo:
    """由 ut_metadata 拿到的 info 字节重建 Metainfo（磁力链路）。"""
    info_hash = hashlib.sha1(info_bytes).hexdigest()
    fake = b"d4:info" + info_bytes + b"e"
    meta = parse_torrent(fake)
    if meta.info_hash != info_hash:
        raise MetainfoError("info 字节重建后哈希不一致")
    return meta
