"""纯 Python MD4（RFC 1320）。

ed2k 的文件哈希与分片哈希全部基于 MD4，而 Python 3.9+ 的 hashlib 依赖的
OpenSSL 3 默认把 MD4 移入 legacy provider，`hashlib.new("md4")` 在多数
Windows 发行版上直接抛 ValueError。为保证「零第三方依赖 + 全平台一致」，
这里按 RFC 1320 实现纯 Python 版本，接口对齐 hashlib（update/digest/hexdigest/copy）。

性能说明：纯 Python 实现约 3~6 MB/s，ed2k 只在「分片校验 + 收尾整文件校验」
两处用哈希，不是热路径；下载吞吐不受影响。
"""
from __future__ import annotations

import struct
from typing import Tuple

_MASK = 0xFFFFFFFF
_INIT: Tuple[int, int, int, int] = (0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476)

_R2_ORDER = (0, 4, 8, 12, 1, 5, 9, 13, 2, 6, 10, 14, 3, 7, 11, 15)
_R2_SHIFT = (3, 5, 9, 13)
_R3_ORDER = (0, 8, 4, 12, 2, 10, 6, 14, 1, 9, 5, 13, 3, 11, 7, 15)
_R3_SHIFT = (3, 9, 11, 15)


def _lrot(value: int, bits: int) -> int:
    value &= _MASK
    return ((value << bits) | (value >> (32 - bits))) & _MASK


def _compress(state: Tuple[int, int, int, int], block: bytes) -> Tuple[int, int, int, int]:
    x = struct.unpack("<16I", block)
    a, b, c, d = state

    # Round 1: F(x,y,z) = (x & y) | (~x & z)
    for i in range(16):
        f = (b & c) | ((~b & _MASK) & d)
        a = _lrot(a + f + x[i], (3, 7, 11, 19)[i % 4])
        a, b, c, d = d, a, b, c

    # Round 2: G(x,y,z) = (x & y) | (x & z) | (y & z)
    for i in range(16):
        g = (b & c) | (b & d) | (c & d)
        a = _lrot(a + g + x[_R2_ORDER[i]] + 0x5A827999, _R2_SHIFT[i % 4])
        a, b, c, d = d, a, b, c

    # Round 3: H(x,y,z) = x ^ y ^ z
    for i in range(16):
        h = b ^ c ^ d
        a = _lrot(a + h + x[_R3_ORDER[i]] + 0x6ED9EBA1, _R3_SHIFT[i % 4])
        a, b, c, d = d, a, b, c

    return ((state[0] + a) & _MASK,
            (state[1] + b) & _MASK,
            (state[2] + c) & _MASK,
            (state[3] + d) & _MASK)


class MD4:
    """增量 MD4，接口与 hashlib 对象对齐。"""

    __slots__ = ("_state", "_buf", "_len")

    digest_size = 16
    block_size = 64
    name = "md4"

    def __init__(self, data: bytes = b""):
        self._state = _INIT
        self._buf = b""
        self._len = 0
        if data:
            self.update(data)

    # ---------------- 增量更新 ----------------
    def update(self, data: bytes) -> "MD4":
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("MD4.update 只接受 bytes-like")
        chunk = bytes(data)
        self._len += len(chunk)
        buf = self._buf + chunk
        usable = len(buf) - (len(buf) % 64)
        state = self._state
        for off in range(0, usable, 64):
            state = _compress(state, buf[off:off + 64])
        self._state = state
        self._buf = buf[usable:]
        return self

    # ---------------- 输出 ----------------
    def copy(self) -> "MD4":
        clone = MD4()
        clone._state = self._state
        clone._buf = self._buf
        clone._len = self._len
        return clone

    def digest(self) -> bytes:
        clone = self.copy()
        bits = (clone._len * 8) & 0xFFFFFFFFFFFFFFFF
        pad = b"\x80" + b"\x00" * ((55 - clone._len) % 64)
        clone.update(pad + struct.pack("<Q", bits))
        return struct.pack("<4I", *clone._state)

    def hexdigest(self) -> str:
        return self.digest().hex()


def md4(data: bytes = b"") -> MD4:
    """与 hashlib 对齐：返回可继续 update 的哈希对象。"""
    return MD4(data)


def md4_digest(data: bytes) -> bytes:
    return MD4(data).digest()


def md4_hex(data: bytes) -> str:
    return MD4(data).hexdigest()
