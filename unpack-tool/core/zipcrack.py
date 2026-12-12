"""ZIP 密码快速校验：直接算加密头校验值，不再为每条候选起一个 7z 进程。

为什么需要这个：
    原来的试密码循环对每条候选都 `subprocess.run(7z t -p<候选>)`。ZIP 的错误密码在
    第一个加密头就失败，7z 本身不慢，但**进程创建 + 启动**固定要 40~90ms。密码本开变体
    后单包有 5 万条候选，5 万次进程创建 = 单包十几个小时。

    其实 ZIP 的加密头里就有校验值，纯计算就能筛掉 99.6% 的候选：

    - AES（WinZip AE-1/AE-2，方法号 99）：
        头 = salt(8/12/16 字节) + 2 字节 password verification value
        pv = PBKDF2-HMAC-SHA1(密码, salt, 1000, keyLen+macLen+2) 的最后 2 字节
        强度在 extra 字段 0x9901 里（1=AES128, 2=AES192, 3=AES256）
        单条约 0.5~2.6ms，5 万条几十秒。

    - ZipCrypto（传统 PKZIP 加密）：
        12 字节加密头的最后一个字节 = crc>>24（flag bit3 置位时用 (dostime>>8)&0xff）
        纯表驱动，单条微秒级，5 万条几秒。

    两种校验都有假阳性（AES 1/65536、ZipCrypto 1/256），**命中必须再用 7z t 复核**。
    runner 的用法就是：先 check() 筛，通过了才调 engine.test_password()。
"""

from __future__ import annotations

import struct
import zipfile
import zlib
from pathlib import Path

AES_METHOD = 99

_CRC_TABLE: list[int] = []
for _i in range(256):
    _c = _i
    for _ in range(8):
        _c = (_c >> 1) ^ 0xEDB88320 if _c & 1 else _c >> 1
    _CRC_TABLE.append(_c)

# 强度 -> (salt 长度, 加密密钥长度, HMAC 密钥长度)
_AES_STRENGTH = {1: (8, 16, 16), 2: (12, 24, 24), 3: (16, 32, 32)}


class FastZip:
    """一个 ZIP 的快速校验器。只能用 check() 排除，命中仍需 7z 复核。"""

    __slots__ = ("mode", "salt", "pv", "total", "hdr", "check_byte", "path",
                 "data_off", "method", "csize", "alts")

    def __init__(self, path: Path, mode: str):
        self.path = path
        self.mode = mode
        self.alts: list["FastZip"] = []   # 其它加密条目各自的校验参数
        self.salt = b""
        self.pv = b""
        self.total = 0
        self.hdr = b""
        self.check_byte = 0
        self.data_off = 0        # 密文起始位置（ZipCrypto 二次校验用）
        self.method = 8          # 0=store 8=deflate
        self.csize = 0

    # ---------------- 构造 ----------------

    @classmethod
    def probe(cls, path: Path) -> "FastZip | None":
        """有快速校验值就返回校验器，否则 None（交给 7z 走原路径）。

        ★ 旧版只取 infolist() 里**第一个**加密条目：一个 ZIP 若有多个加密
          条目、各自参数（AES 强度 / salt / ZipCrypto 校验字节）不同，用第一
          条的校验值去筛，后面几条的正解会被静默排除，整包永远解不开。
          现在把所有加密条目都做成校验器，任一命中即放行给 7z 复核。
        """
        try:
            with zipfile.ZipFile(path) as z:
                infos = z.infolist()
        except (zipfile.BadZipFile, OSError, ValueError):
            return None

        found: list[FastZip] = []
        for zi in infos:
            if not (zi.flag_bits & 1):
                continue                     # 没加密，跳过
            one = (_probe_aes(path, zi) if zi.compress_type == AES_METHOD
                   else _probe_zipcrypto(path, zi))
            if one is not None:
                found.append(one)
            if len(found) >= 8:              # 够用即可，别为上万条目建上万对象
                break
        if not found:
            return None
        head = found[0]
        head.alts = found[1:]
        return head

    # ---------------- 校验 ----------------

    def check(self, pw: str) -> bool:
        """任一加密条目的校验值命中即放行（假阳性仍由 7z 复核）。"""
        if not self.alts:
            return self._check_one(pw)
        return any(c._check_one(pw) for c in [self] + self.alts)

    def _check_one(self, pw: str) -> bool:
        if self.mode == "aes":
            try:
                raw = pw.encode("utf-8")
            except Exception:
                return False
            import hashlib
            d = hashlib.pbkdf2_hmac("sha1", raw, self.salt, 1000, self.total)
            return d[-2:] == self.pv
        if not _zipcrypto_ok(pw, self.hdr, self.check_byte):
            return False
        # 头末字节只有 1 字节校验（1/256 假阳性），再解出首块明文试 inflate：
        # 错密钥几乎必然解出非法 deflate 流，把假阳性再压掉约三个数量级。
        return self._plaintext_ok(pw)

    def _plaintext_ok(self, pw: str) -> bool:
        """解密首块明文，能正常 inflate 才算真命中。无法判定时（store/样本太短）放行。"""
        if self.method != 8 or self.csize <= 64:
            return True
        try:
            blob = _read_at(self.path, self.data_off, min(256, self.csize))
        except OSError:
            return True
        plain = _zipcrypto_decrypt(pw, self.hdr, blob)
        if not plain:
            return True
        try:
            d = zlib.decompressobj(-15)
            d.decompress(plain)
            return True
        except zlib.error:
            return False

    def describe(self) -> str:
        n = 1 + len(self.alts)
        if self.mode == "aes":
            bits = (self.total - 2) // 2 * 8
            return f"AES-{bits} 快速校验（{n} 个加密条目）"
        return f"ZipCrypto 快速校验（头 + 首块明文，{n} 个加密条目）"


def _read_at(path: Path, offset: int, size: int) -> bytes:
    with open(path, "rb") as f:
        f.seek(offset)
        return f.read(size)


def _local_header(path: Path, zi: zipfile.ZipInfo):
    hdr = _read_at(path, zi.header_offset, 30)
    if len(hdr) < 30:
        return None
    sig, ver, flag, meth, mt, md, crc, cs, us, nl, el = struct.unpack("<IHHHHHIIIHH", hdr)
    if sig != 0x04034B50:
        return None
    extra = _read_at(path, zi.header_offset + 30 + nl, el) if el else b""
    data_off = zi.header_offset + 30 + nl + el
    # meth=压缩方法 mt=修改时间 md=修改日期 cs=压缩后大小（密文长度）
    return flag, meth, mt, md, crc, cs, data_off, extra


def _aes_strength(extra: bytes) -> int | None:
    """从 extra 字段读 0x9901 的 AES 强度（1/2/3）。"""
    i = 0
    while i + 4 <= len(extra):
        hid, hsz = struct.unpack("<HH", extra[i:i + 4])
        if hid == 0x9901 and hsz >= 7 and i + 9 <= len(extra):
            return struct.unpack("<B", extra[i + 8:i + 9])[0]
        i += 4 + hsz
    return None


def _probe_aes(path: Path, zi: zipfile.ZipInfo) -> "FastZip | None":
    got = _local_header(path, zi)
    if not got:
        return None
    flag, meth, mt, md, crc, cs, data_off, local_extra = got

    # ★ 强度必须优先读「本地文件头」的 extra：中央目录的 0x9901 可能与实际
    #   加密数据用的强度不一致，读错会让 pv 长度算错 → 正解被筛掉。
    strength = (_aes_strength(local_extra)
                or _aes_strength(zi.extra or b"")
                or 3)
    saltlen, keylen, maclen = _AES_STRENGTH.get(strength, (16, 32, 32))
    blob = _read_at(path, data_off, saltlen + 2)
    if len(blob) < saltlen + 2:
        return None

    fz = FastZip(path, "aes")
    fz.salt = blob[:saltlen]
    fz.pv = blob[saltlen:saltlen + 2]
    fz.total = keylen + maclen + 2
    return fz


def _probe_zipcrypto(path: Path, zi: zipfile.ZipInfo) -> "FastZip | None":
    got = _local_header(path, zi)
    if not got:
        return None
    flag, meth, mt, md, crc, cs, data_off, _local_extra = got
    # ZIP64 的本地头里 cs 是 0xFFFFFFFF，真实长度写在 ZIP64 extra / 中央目录。
    # 旧版拿 0xFFFFFFFF-12 去读首块明文，等于放弃二级校验或读越界。
    if cs in (0xFFFFFFFF, 0) and zi.compress_size:
        cs = zi.compress_size
    hdr = _read_at(path, data_off, 12)
    if len(hdr) < 12:
        return None

    fz = FastZip(path, "zipcrypto")
    fz.hdr = hdr
    # flag bit3 = 有 data descriptor，此时 CRC 写在数据后面，只能用 DOS 时间的高字节
    # （APPNOTE：bit3 置位时加密头末字节 = 文件时间的高字节）做校验。
    fz.check_byte = ((mt >> 8) & 0xFF) if (flag & 8) else ((crc >> 24) & 0xFF)
    fz.method = meth
    fz.csize = max(0, cs - 12)      # 去掉 12 字节加密头
    fz.data_off = data_off + 12
    return fz


def _crc32(crc: int, b: int) -> int:
    return _CRC_TABLE[(crc ^ b) & 0xFF] ^ (crc >> 8)


def _zc_keys(raw: bytes):
    k0, k1, k2 = 0x12345678, 0x23456789, 0x34567890
    for b in raw:
        k0 = _crc32(k0, b)
        k1 = ((k1 + (k0 & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
        k2 = _crc32(k2, (k1 >> 24) & 0xFF)
    return k0, k1, k2


def _zc_step(k0: int, k1: int, k2: int, c: int):
    t = (k2 | 2) & 0xFFFF
    p = c ^ (((t * (t ^ 1)) >> 8) & 0xFF)
    k0 = _crc32(k0, p)
    k1 = ((k1 + (k0 & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
    k2 = _crc32(k2, (k1 >> 24) & 0xFF)
    return p, k0, k1, k2


def _zipcrypto_decrypt(pw: str, hdr: bytes, blob: bytes) -> bytes:
    """用候选密码解密：先吃掉 12 字节加密头（只推进密钥），再解 blob。"""
    try:
        raw = pw.encode("utf-8")
    except Exception:
        return b""
    k0, k1, k2 = _zc_keys(raw)
    for c in hdr:
        _, k0, k1, k2 = _zc_step(k0, k1, k2, c)
    out = bytearray()
    for c in blob:
        p, k0, k1, k2 = _zc_step(k0, k1, k2, c)
        out.append(p)
    return bytes(out)


def _zipcrypto_ok(pw: str, hdr: bytes, check_byte: int) -> bool:
    try:
        raw = pw.encode("utf-8")
    except Exception:
        return False
    k0, k1, k2 = _zc_keys(raw)
    last = 0
    for c in hdr:
        last, k0, k1, k2 = _zc_step(k0, k1, k2, c)
    return last == check_byte
