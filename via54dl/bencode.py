"""bencode 编解码（BEP 3）。

实现要求：
- 严格按长度读取字节串，不做字符串解码（info_hash 必须对原始字节做 SHA1）；
- 解码用游标式解析，避免大种子深递归开销；
- 编码保证字典键按字节序排序（info_hash 计算的前提）。
"""
from __future__ import annotations

from typing import Any, Tuple


class BencodeError(ValueError):
    pass


def decode(data: bytes, pos: int = 0) -> Tuple[Any, int]:
    """解码 data[pos:]，返回 (值, 结束位置)。"""
    try:
        return _decode(data, pos)
    except IndexError as exc:  # 截断的输入
        raise BencodeError("unexpected end of bencode data") from exc
    except ValueError as exc:  # 截断或格式错误统一收敛
        if isinstance(exc, BencodeError):
            raise
        raise BencodeError(str(exc)) from exc


def _decode(data: bytes, pos: int) -> Tuple[Any, int]:
    if pos >= len(data):
        raise BencodeError("unexpected end of bencode data")
    c = data[pos:pos + 1]
    if c == b"i":
        end = data.index(b"e", pos)
        return int(data[pos + 1:end]), end + 1
    if c == b"l":
        pos += 1
        out = []
        while data[pos:pos + 1] != b"e":
            v, pos = _decode(data, pos)
            out.append(v)
        return out, pos + 1
    if c == b"d":
        pos += 1
        out = {}
        while data[pos:pos + 1] != b"e":
            k, pos = _decode(data, pos)
            if not isinstance(k, bytes):
                raise BencodeError("dictionary key must be byte string")
            v, pos = _decode(data, pos)
            out[k] = v
        return out, pos + 1
    if c.isdigit():
        sep = data.index(b":", pos)
        length = int(data[pos:sep])
        start = sep + 1
        end = start + length
        if end > len(data):
            raise BencodeError("byte string exceeds buffer")
        return data[start:end], end
    raise BencodeError(f"invalid bencode token at {pos}: {c!r}")


def encode(obj: Any) -> bytes:
    out = bytearray()
    _encode(obj, out)
    return bytes(out)


def _encode(obj: Any, out: bytearray) -> None:
    if isinstance(obj, bool):
        raise BencodeError("bool is not a bencode type")
    if isinstance(obj, int):
        out += b"i%de" % obj
    elif isinstance(obj, bytes):
        out += b"%d:" % len(obj) + obj
    elif isinstance(obj, str):
        raw = obj.encode("utf-8")
        out += b"%d:" % len(raw) + raw
    elif isinstance(obj, (list, tuple)):
        out += b"l"
        for item in obj:
            _encode(item, out)
        out += b"e"
    elif isinstance(obj, dict):
        out += b"d"
        items = []
        for k, v in obj.items():
            kb = k.encode("utf-8") if isinstance(k, str) else k
            if not isinstance(kb, bytes):
                raise BencodeError("dictionary key must be bytes or str")
            items.append((kb, v))
        for kb, v in sorted(items, key=lambda kv: kv[0]):
            out += b"%d:" % len(kb) + kb
            _encode(v, out)
        out += b"e"
    elif obj is None:
        raise BencodeError("None is not a bencode type")
    else:
        raise BencodeError(f"unsupported type: {type(obj).__name__}")


def bdecode(data: bytes) -> Any:
    value, pos = decode(data, 0)
    return value
