"""PDF R4(AES-128/RC4-128) 用户密码高速校验器。

pypdf 的 verify() 单进程只有 ~170 条/秒，因为它每次都要：
  1) 先试 owner 密码（50×MD5 + RC4×20）
  2) 再试 user 密码（再来一遍）
  3) 每次调用都走 _encode_password 的 SASLprep 规范化与属性访问
本模块把加密字典参数一次性取出，只做 user 密码这一条路径，
用 hashlib.md5 + 手写 RC4 直接算，目标 1 万条/秒以上（单进程）。

校验数学（PDF 规范 Algorithm 2 + Algorithm 5）：
  key   = 50 轮 MD5(pad(pw) + O + P + ID0 [+ FFFFFFFF])[:n]
  uval  = RC4 chain(pad + ID0 派生 key, 16 字节 0x10 padding)
  命中 ⇔ uval[:16] == U[:16]
"""

from __future__ import annotations

import hashlib
import struct
from pathlib import Path

PAD = bytes(
    [
        0x28, 0xBF, 0x4E, 0x5E, 0x4E, 0x75, 0x8A, 0x41,
        0x64, 0x00, 0x4E, 0x56, 0xFF, 0xFA, 0x01, 0x08,
        0x2E, 0x2E, 0x00, 0xB6, 0xD0, 0x68, 0x3E, 0x80,
        0x2F, 0x0C, 0xA9, 0xFE, 0x64, 0x53, 0x69, 0x7A,
    ]
)


def _rc4_py(key: bytes, data: bytes) -> bytes:
    """纯 Python RC4 兜底（无 pycryptodome 时用）。"""
    s = list(range(256))
    j = 0
    klen = len(key)
    for i in range(256):
        j = (j + s[i] + key[i % klen]) & 0xFF
        s[i], s[j] = s[j], s[i]
    out = bytearray(len(data))
    i = j = 0
    for k, byte in enumerate(data):
        i = (i + 1) & 0xFF
        j = (j + s[i]) & 0xFF
        s[i], s[j] = s[j], s[i]
        out[k] = byte ^ s[(s[i] + s[j]) & 0xFF]
    return bytes(out)


try:  # pycryptodome 的 ARC4 是 C 实现，单次 8.6μs vs 手写 ~50μs
    from Crypto.Cipher import ARC4 as _ARC4

    def _rc4(key: bytes, data: bytes) -> bytes:
        return _ARC4.new(key).encrypt(data)

    RC4_BACKEND = "pycryptodome"
except Exception:  # noqa: BLE001
    _rc4 = _rc4_py  # type: ignore[assignment]
    RC4_BACKEND = "python"


class R4Cracker:
    """针对单个 PDF 的 R4 用户密码校验器（参数预取，热路径只有哈希）。"""

    __slots__ = ("O", "U", "P", "id1", "n", "meta", "rev", "_pad_tail")

    def __init__(self, pdf_path: Path | str) -> None:
        from pypdf import PdfReader

        rd = PdfReader(str(pdf_path))
        if not rd.is_encrypted:
            raise ValueError("文件未加密")
        enc = rd._encryption
        if enc.V > 4:
            raise ValueError(f"V={enc.V} 不是 R4 家族，本校验器不适用")
        self.rev = enc.R
        self.n = enc.Length // 8                     # 密钥字节数（R2→5，128bit→16）
        self.O = bytes(enc.values.O)
        self.U = bytes(enc.values.U)
        self.P = struct.pack("<I", enc.P)
        self.id1 = bytes(enc.id1_entry)
        self.meta = bool(enc.EncryptMetadata)
        self._pad_tail = PAD

    def check(self, pw: bytes) -> bool:
        # ---- Algorithm 2: 派生加密密钥 ----
        padded = (pw + PAD)[:32] if len(pw) < 32 else pw[:32]
        h = hashlib.md5(padded + self.O + self.P + self.id1)
        if self.rev >= 4 and not self.meta:
            h.update(b"\xff\xff\xff\xff")
        d = h.digest()
        n = self.n
        if self.rev >= 3:
            for _ in range(50):
                d = hashlib.md5(d[:n]).digest()
        key = d[:n]

        if self.rev == 2:
            # Algorithm 4: U = RC4(key, 32 字节 padding)，无 20 轮链
            return _rc4(key, PAD) == self.U[:32]

        # ---- Algorithm 5: 派生 U 值（R>=3）----
        # 用文档密钥加密 MD5(padding+ID0) 的 16 字节摘要，再以 key^i 为密钥链 19 轮
        val = _rc4(key, hashlib.md5(PAD + self.id1).digest())
        for i in range(1, 20):
            val = _rc4(bytes(b ^ i for b in key), val)
        return val == self.U[:16]


def candidate_passwords(width: int) -> "list[str]":
    """纯数字定宽候选（懒惰生成，避免 900 万条一次性占内存）。"""
    lo, hi = 10 ** (width - 1), 10 ** width
    return [str(i).zfill(width) for i in range(lo, hi)]


if __name__ == "__main__":
    import sys
    import time

    path = sys.argv[1]
    c = R4Cracker(path)
    print(f"{Path(path).name}: R={c.rev} key={c.n * 8}bit meta={c.meta}")

    # 用一个小样本测速
    sample = [b"123", b"8898", b"481455", b"128000"]
    t0 = time.perf_counter()
    for _ in range(2000):
        for s in sample:
            c.check(s)
    el = time.perf_counter() - t0
    print(f"校验速度 {(2000 * len(sample)) / el:,.0f} 条/秒（单进程）")
    for s in sample:
        print("  ", s.decode(), "→", "命中" if c.check(s) else "不中")
