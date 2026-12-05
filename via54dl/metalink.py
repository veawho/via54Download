"""Metalink（.meta4 / .metalink）解析：把一个文件的多个镜像地址收敛成多源下载。

Metalink 是 IETF 的下载描述格式（RFC 5854），核心价值就是「一个文件、多面镜像、
可选校验和」。via54Download 拿到它之后不再盲目重试单源，而是把全部镜像交给
多连接引擎做并发聚合 + 失败转移。

支持范围：
  * Metalink v4 / v3 的 XML（.meta4、.metalink、.metalink4）
  * 多个 <file> 时取第一个（下载器一次只处理一个产物）
  * 校验和优先 sha-256，其次 sha-1 / md5（转成 sha256 之外的字段暂不校验）
  * 镜像去重 + 按 priority/preference 排序，https 优先

零第三方依赖（xml.etree + 标准库）。
"""
from __future__ import annotations

import hashlib
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import List, Optional

from . import config
from .httpclient import Fetcher
from .netutil import resolve_proxy

METALINK_EXTS = (".meta4", ".metalink", ".metalink4", ".meta")
MAX_METALINK_BYTES = 4 * 1024 * 1024


class MetalinkError(Exception):
    """Metalink 解析或获取失败。"""


@dataclass
class MetalinkFile:
    filename: str = ""
    size: Optional[int] = None
    sha256: Optional[str] = None
    md5: Optional[str] = None
    urls: List[str] = field(default_factory=list)
    publisher: str = ""

    def describe(self) -> dict:
        return {
            "filename": self.filename,
            "size": self.size,
            "sha256": self.sha256,
            "urls": len(self.urls),
            "publisher": self.publisher,
        }


def _local(tag: str) -> str:
    """去掉 XML 命名空间，便于同时兼容 v3 / v4。"""
    return tag.rsplit("}", 1)[-1].lower()


def _children(node: ET.Element, name: str) -> List[ET.Element]:
    return [c for c in list(node) if _local(c.tag) == name]


def _text(node: Optional[ET.Element]) -> str:
    return (node.text or "").strip() if node is not None else ""


def _priority(url_node: ET.Element) -> int:
    raw = url_node.get("priority") or url_node.get("preference") or "999999"
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return 999999


def parse_metalink_text(text: str) -> MetalinkFile:
    """解析 Metalink XML 文本，返回第一个 <file> 的镜像清单。"""
    if not text or "<" not in text:
        raise MetalinkError("不是有效的 XML 内容")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise MetalinkError(f"Metalink XML 解析失败：{exc}") from exc
    if _local(root.tag) != "metalink":
        raise MetalinkError("根节点不是 <metalink>")

    file_node = None
    for node in root.iter():
        if _local(node.tag) == "file":
            file_node = node
            break
    if file_node is None:
        raise MetalinkError("Metalink 中没有 <file> 条目")

    info = MetalinkFile(filename=(file_node.get("name") or "").strip())
    for child in list(file_node):
        tag = _local(child.tag)
        if tag == "size":
            raw = _text(child)
            if raw.isdigit():
                info.size = int(raw)
        elif tag == "publisher":
            info.publisher = _text(child) if not child.get("name") else (child.get("name") or "")
        elif tag == "hash":
            algo = (child.get("type") or "").lower().replace("-", "")
            value = _text(child).lower()
            if not re.fullmatch(r"[0-9a-f]+", value or ""):
                continue
            if algo in ("sha256", "sha2"):
                info.sha256 = value
            elif algo in ("md5",):
                info.md5 = value

    # 收集镜像：v4 是 <url>，v3 是 <resources><url>
    candidates = []
    for node in list(file_node) + [n for c in list(file_node) for n in list(c)]:
        tag = _local(node.tag)
        if tag == "url":
            href = _text(node)
            if href.lower().startswith(("http://", "https://", "ftp://")):
                candidates.append(node)
        elif tag == "metaurl":
            # 元数据（种子 / 校验清单）不作为正文镜像
            continue
    seen = set()
    ordered = sorted(candidates, key=_priority)
    for node in ordered:
        href = _text(node)
        if href in seen:
            continue
        seen.add(href)
        info.urls.append(href)
    ordered_urls = [u for u in info.urls if u.lower().startswith("https://")]
    ordered_urls += [u for u in info.urls if not u.lower().startswith("https://")]
    info.urls = ordered_urls
    if not info.urls:
        raise MetalinkError("Metalink 中没有可用的 HTTP(S) 镜像")
    return info


def is_metalink_source(source: str) -> bool:
    """判断来源是否是 Metalink 描述文件。"""
    if not source:
        return False
    low = source.strip().lower()
    if low.startswith("metalink:"):
        return True
    if low.startswith(("http://", "https://", "ftp://", "file://")):
        path = low.split("?", 1)[0]
        return path.endswith(METALINK_EXTS)
    return low.endswith(METALINK_EXTS)


def _read_local(source: str) -> bytes:
    path = source[7:] if source.lower().startswith("file://") else source
    try:
        with open(path, "rb") as fh:
            data = fh.read(MAX_METALINK_BYTES + 1)
    except OSError as exc:
        raise MetalinkError(f"无法读取 Metalink 文件：{exc}") from exc
    if len(data) > MAX_METALINK_BYTES:
        raise MetalinkError("Metalink 文件过大")
    return data


def _read_remote(source: str, proxy: Optional[str] = None,
                 use_system_proxy: bool = True) -> bytes:
    spec = resolve_proxy(source, proxy, use_system_proxy)
    fetcher = Fetcher(source, {"Accept-Encoding": "identity"},
                      spec, timeout=config.READ_TIMEOUT)
    buf = bytearray()
    try:
        for chunk in fetcher.iter_full():
            buf.extend(chunk)
            if len(buf) > MAX_METALINK_BYTES:
                raise MetalinkError("Metalink 文件过大")
    except MetalinkError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise MetalinkError(f"下载 Metalink 失败：{type(exc).__name__}: {exc}") from exc
    finally:
        try:
            fetcher.close()
        except Exception:  # noqa: BLE001
            pass
    return bytes(buf)


def parse_metalink(data: bytes) -> MetalinkFile:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("utf-8", "replace")
    return parse_metalink_text(text)


def load_metalink(source: str, proxy: Optional[str] = None,
                  use_system_proxy: bool = True) -> MetalinkFile:
    """从本地路径 / file:// / http(s) 加载并解析 Metalink。"""
    source = (source or "").strip()
    if source.lower().startswith("metalink:"):
        raise MetalinkError("metalink: 前缀不是有效的 Metalink 描述文件")
    if source.lower().startswith(("http://", "https://", "ftp://")):
        data = _read_remote(source, proxy, use_system_proxy)
    else:
        data = _read_local(source)
    info = parse_metalink(data)
    # 兜底：Metalink 未给文件名时用首镜像推断
    if not info.filename:
        tail = os.path.basename(info.urls[0].split("?", 1)[0])
        info.filename = tail or "metalink.bin"
    info.filename = os.path.basename(info.filename) or "metalink.bin"
    return info


def build_metalink(filename: str, urls: List[str], size: Optional[int] = None,
                   sha256: Optional[str] = None) -> str:
    """构造一份最小可用的 Metalink v4 XML（测试 / 导出用）。"""
    parts = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<metalink xmlns="urn:ietf:params:xml:ns:metalink">',
             f'<file name="{filename}">']
    if size is not None:
        parts.append(f"<size>{int(size)}</size>")
    if sha256:
        parts.append(f'<hash type="sha-256">{sha256}</hash>')
    for i, url in enumerate(urls):
        parts.append(f'<url priority="{i + 1}">{url}</url>')
    parts.append("</file></metalink>")
    return "\n".join(parts)


def sha256_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
