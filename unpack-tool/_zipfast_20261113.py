# -*- coding: utf-8 -*-
"""ZIP(AES) 快速密码校验：用 PBKDF2 校验值代替频繁启动 7z。

原理：WinZip AES 加密的 ZIP，每个加密条目开头是 salt + 2 字节 password verification value。
      derived = PBKDF2-HMAC-SHA1(pw, salt, 1000, keyLen+macLen+2)，最后 2 字节即该校验值。
      命中率 1/65536 存在假阳性，所以任何命中都必须再用 `7z t` 真验证一次。

用法：
  python _zipfast_20261113.py <zip 或 目录> ... [--procs 8] [--variants] [--limit N]
"""
from __future__ import annotations

import argparse
import hashlib
import os
import struct
import subprocess
import sys
import time
import zipfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

SEVENZ = Path(r"D:\unpack-tool\发布包_20261113\批量解压器完整版_20261113\bin\7z\7z.exe")
RELROOT = Path(r"D:\unpack-tool\发布包_20261113\批量解压器完整版_20261113")

_STRENGTH = {1: (8, 16, 16), 2: (12, 24, 24), 3: (16, 32, 32)}


_CRC_TABLE = []
for _i in range(256):
    _c = _i
    for _ in range(8):
        _c = (_c >> 1) ^ 0xEDB88320 if _c & 1 else _c >> 1
    _CRC_TABLE.append(_c)


def _crc32(crc: int, b: int) -> int:
    return _CRC_TABLE[(crc ^ b) & 0xFF] ^ (crc >> 8)


def _zc_worker(args):
    """ZipCrypto：12 字节加密头最后一个字节 = (crc>>24) 或 (dostime>>8)。"""
    pws, hdr, check = args
    out = []
    for pw in pws:
        try:
            raw = pw.encode("utf-8")
        except Exception:
            continue
        k0, k1, k2 = 0x12345678, 0x23456789, 0x34567890
        for b in raw:
            k0 = _crc32(k0, b)
            k1 = ((k1 + (k0 & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
            k2 = _crc32(k2, (k1 >> 24) & 0xFF)
        ok = True
        for c in hdr:
            t = (k2 | 2) & 0xFFFF
            p = ((t * (t ^ 1)) >> 8) & 0xFF
            b = c ^ p
            k0 = _crc32(k0, b)
            k1 = ((k1 + (k0 & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
            k2 = _crc32(k2, (k1 >> 24) & 0xFF)
            last = b
        if last == check:
            out.append(pw)
    return out


def zipcrypto_params(path: Path):
    """返回 (12 字节加密头, 校验字节)；非 ZipCrypto 返回 None。"""
    with zipfile.ZipFile(path) as z:
        for zi in z.infolist():
            if not (zi.flag_bits & 1) or zi.compress_type == 99:
                continue
            with open(path, "rb") as f:
                f.seek(zi.header_offset)
                hdr = f.read(30)
                if len(hdr) < 30:
                    return None
                sig, ver, flag, meth, mt, md, crc, cs, us, nl, el = struct.unpack("<IHHHHHIIIHH", hdr)
                if sig != 0x04034B50:
                    return None
                f.seek(zi.header_offset + 30 + nl + el)
                enc = f.read(12)
                if len(enc) < 12:
                    return None
                check = ((md >> 8) & 0xFF) if (flag & 8) else ((crc >> 24) & 0xFF)
                return enc, check
    return None


def aes_params(path: Path):
    """返回 (salt, pv, keyLen, macLen) —— 取第一个 AES 加密条目。"""
    with zipfile.ZipFile(path) as z:
        for zi in z.infolist():
            if not (zi.flag_bits & 1) or zi.compress_type != 99:
                continue
            with open(path, "rb") as f:
                f.seek(zi.header_offset)
                hdr = f.read(30)
                if len(hdr) < 30:
                    return None
                sig, ver, flag, meth, mt, md, crc, cs, us, nl, el = struct.unpack("<IHHHHHIIIHH", hdr)
                if sig != 0x04034B50:
                    return None
                f.seek(zi.header_offset + 30 + nl)
                extra = f.read(el)
                strength = 3
                i = 0
                while i + 4 <= len(extra):
                    hid, hsz = struct.unpack("<HH", extra[i:i + 4])
                    if hid == 0x9901 and hsz >= 7:
                        _, vendor_ver, strength = struct.unpack("<HHB", extra[i + 4:i + 9])
                        break
                    i += 4 + hsz
                saltlen, keylen, maclen = _STRENGTH.get(strength, (16, 32, 32))
                f.seek(zi.header_offset + 30 + nl + el)
                blob = f.read(saltlen + 2)
                if len(blob) < saltlen + 2:
                    return None
                return blob[:saltlen], blob[saltlen:saltlen + 2], keylen, maclen
    return None


def _worker(args):
    pws, salt, pv, keylen, maclen = args
    n = keylen + maclen + 2
    out = []
    for pw in pws:
        try:
            d = hashlib.pbkdf2_hmac("sha1", pw.encode("utf-8"), salt, 1000, n)
        except Exception:
            continue
        if d[-2:] == pv:
            out.append(pw)
    return out


def build_candidates(variants: bool) -> list[str]:
    sys.path.insert(0, str(RELROOT))
    from core.passwords import Vault
    v = Vault(RELROOT / "cache")
    v.load_path(RELROOT / "passwords")
    return list(v.candidates(variants=variants))


def verify(path: Path, pw: str) -> bool:
    r = subprocess.run([str(SEVENZ), "t", "-y", "-bd", "-sccUTF-8", f"-p{pw}", str(path)],
                       capture_output=True, timeout=300)
    return r.returncode == 0


def crack(path: Path, cands: list[str], procs: int, chunk: int = 300):
    p = aes_params(path)
    if p:
        salt, pv, keylen, maclen = p
        chunks = [(cands[i:i + chunk], salt, pv, keylen, maclen) for i in range(0, len(cands), chunk)]
        fn = _worker
        mode = "AES"
    else:
        z = zipcrypto_params(path)
        if not z:
            return None, "既非 AES 也非 ZipCrypto（可能只是目录条目加密或未加密）"
        hdr, check = z
        chunk = 2000
        chunks = [(cands[i:i + chunk], hdr, check) for i in range(0, len(cands), chunk)]
        fn = _zc_worker
        mode = "ZipCrypto"

    t0 = time.time()
    done = 0
    fp = 0
    with ProcessPoolExecutor(max_workers=procs) as ex:
        for hit in ex.map(fn, chunks, chunksize=1):
            done += chunk
            if hit:
                for pw in hit:
                    if verify(path, pw):
                        return pw, f"[{mode}] 校验通过（{time.time()-t0:.0f}s / 试到第 {done} 条）"
                    fp += 1
    tail = f"，假阳性 {fp} 个已排除" if fp else ""
    return None, f"[{mode}] 未命中（{time.time()-t0:.0f}s / {len(cands)} 条{tail}）"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("targets", nargs="+")
    ap.add_argument("--procs", type=int, default=8)
    ap.add_argument("--variants", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()

    files: list[Path] = []
    for t in a.targets:
        p = Path(t)
        if p.is_dir():
            files += sorted(x for x in p.iterdir() if x.suffix.lower() == ".zip")
        else:
            files.append(p)

    cands = build_candidates(a.variants)
    if a.limit:
        cands = cands[:a.limit]
    print(f"候选 {len(cands)} 条（variants={a.variants}），目标 {len(files)} 个，并发 {a.procs}", flush=True)

    hits = {}
    for f in files:
        print(f"\n[{f.name}]", flush=True)
        pw, note = crack(f, cands, a.procs)
        print("   ->", ("密码 = " + pw) if pw else note, flush=True)
        if pw:
            hits[f.name] = pw
    print("\n=== 汇总 ===")
    for k, v in hits.items():
        print(f"  {k}  =>  {v}")
    if not hits:
        print("  无命中")
    return 0


if __name__ == "__main__":
    sys.exit(main())
