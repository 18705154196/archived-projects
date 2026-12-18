# -*- coding: utf-8 -*-
"""SQLCipher 3/4 纯 Python 解密器（只读，产物另存）。

用于 QQ 的 Msg3.0.db 这类库：文件头是随机 salt，页结构为
[16B IV][密文][20B HMAC]，密钥 = PBKDF2-HMAC-SHA1(pass, salt, iters, 32)。
"""
from __future__ import annotations

import hashlib
import os
import struct
import sys

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

HEADER = b"SQLite format 3\x00"


def _key(passphrase: str, salt: bytes, iters: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha1", passphrase.encode("utf-8"), salt, iters, 32)


def try_key(path: str, passphrase: str, *, iters=64000, page=4096, hmac_size=20,
            iv_size=16) -> bool:
    """只解第一页，看能不能解出 SQLite 头 —— 能就是密钥对了。"""
    with open(path, "rb") as fh:
        salt = fh.read(16)
        fh.seek(0)
        first = fh.read(page)
    if not salt or not first:
        return False
    k = _key(passphrase, salt, iters)
    iv = first[:iv_size]
    body = first[iv_size:page - hmac_size]
    try:
        dec = Cipher(algorithms.AES(k), modes.CBC(iv)).decryptor()
        plain = dec.update(body) + dec.finalize()
    except Exception:  # noqa: BLE001
        return False
    # SQLCipher 解密后第 1 页保留原库头（前 16 字节置为 SQLite 头）
    return plain[:16] == HEADER


def decrypt(path: str, out: str, passphrase: str, *, iters=64000, page=4096,
            hmac_size=20, iv_size=16, progress=None) -> tuple[bool, str]:
    """整库解密成合法 SQLite 文件（不校验 HMAC，只做解密重排）。"""
    size = os.path.getsize(path)
    if size < page:
        return False, "文件太小"
    npages = size // page
    with open(path, "rb") as src, open(out, "wb") as dst:
        salt = src.read(16)
        src.seek(0)
        k = _key(passphrase, salt, iters)
        for i in range(npages):
            src.seek(i * page)
            blk = src.read(page)
            if len(blk) < page:
                break
            iv = blk[:iv_size]
            body = blk[iv_size:page - hmac_size]
            dec = Cipher(algorithms.AES(k), modes.CBC(iv)).decryptor()
            plain = bytearray(dec.update(body) + dec.finalize())
            if i == 0:
                plain[:16] = HEADER          # 第 1 页写回标准库头
                plain[16:18] = struct.pack(">H", page)
            dst.write(bytes(plain))
            if progress and (i % 2000 == 0):
                progress(i, npages)
    return True, "ok"


if __name__ == "__main__":
    print("模块自检：", bool(HEADER))