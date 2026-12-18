# -*- coding: utf-8 -*-
"""core/wechat.py —— 微信 ``.dat`` 解密（M4）。

支持三档，全部**只在副本上**进行（源文件一个字节都不改）：

============  =====================================================  ==================
档位          结构                                                    密钥
============  =====================================================  ==================
V0（老版）    整文件单字节 XOR                                       用已知魔数反推
V1            6 字节头 ``07 08 56 31 08 07`` + AES-128-ECB          固定 ``cfcd208495d565ef``
V2（4.x）     15 字节头 + AES 段 + 16 字节标记 + 尾部段             需用户手填 16 字节 key
============  =====================================================  ==================

红线（DESIGN Q1、PRD §7.6）：

* **不提取、不派生、不猜** key：只接受配置文件里的 hex 或 key 文件两入口。
* 日志中**绝不出现 key**（连前缀都不打）；``common.logx`` 还有一层 hex 兜底打码。
* 解不开就返回失败（``E_DECRYPT``），由上层“原样归档到 ``_failed/`` 并标加密待解”，
  **不改源、不重试猜 key**。
* 解出来的字节必须**重新嗅探**到已知媒体魔数才算成功——防止把垃圾当图片写盘。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from . import common, typer, win_crypto

__all__ = [
    "DecryptResult", "V1_HEADER", "V2_HEADER", "V1_KEY", "V2_SIG16",
    "load_key", "decrypt_bytes", "decrypt_file", "looks_like_dat",
]

V1_HEADER = b"\x07\x08V1\x08\x07"
V2_HEADER = b"\x07\x08V2\x08\x07"
V1_KEY = b"cfcd208495d565ef"          # 16 字节固定 key（老版微信 3.x）
V2_SIG16 = bytes.fromhex("56fbf486095aa2eed54a41405dffe35d")

#: 未知容器（微信 4.0+）可能的头长度。头长实测在 5~48 之间浮动，谁也没有稳定规范，
#: 所以 0~24 逐个试，再补几个常见对齐值。一次探测 70 次 AES 只有几百微秒，
#: 比「猜错字段把一批图判成坏文件」便宜得多。
_PROBE_OFFSETS = tuple(range(0, 25)) + (26, 28, 30, 32, 36, 40, 44, 48, 56, 64)
V2_HEADER_LEN = 15                    # 6 + 4(aes_len) + 4(xor_len) + 1

#: V0 反推用的魔数族（名称, 前缀字节, 额外校验函数）
_MAGIC_SETS: Tuple[Tuple[str, bytes], ...] = (
    ("jpeg", b"\xff\xd8\xff"),
    ("png", b"\x89PNG\r\n\x1a\n"),
    ("gif", b"GIF87a"),
    ("gif", b"GIF89a"),
    ("bmp", b"BM"),
    ("tiff", b"II*\x00"),
    ("webp", b"RIFF"),
)


@dataclass
class DecryptResult:
    """一次解密的完整结果（成功/失败都返回对象，不抛异常）。"""

    ok: bool
    data: bytes = b""
    kind: str = ""
    ext: str = ""
    method: str = "none"           # v0_xor | v1_ecb | v2_ecb | none
    errcode: str = common.E_DECRYPT
    reason: str = ""
    detail: str = ""
    xor_key: int = 0               # V0 反推出的 XOR 字节（0 表示不适用）
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def size(self) -> int:
        return len(self.data)


# ---------------------------------------------------------------- V0

def _xor_table(k: int) -> bytes:
    return bytes((i ^ k) & 0xFF for i in range(256))


def _xor_all(data: bytes, k: int) -> bytes:
    """整段单字节 XOR（用 ``bytes.translate`` 走 C 层，百万字节也很快）。"""
    return data.translate(_xor_table(k))


def _v0_verify(head: bytes, k: int) -> Optional[str]:
    """验一个候选 XOR 字节是否能让文件头变成已知魔数；返回 kind 或 None。"""
    if k == 0:
        return None
    # 逐族验证：先对前缀，再看后续 8 字节是否“有内容”（排除全零/纯色误判）
    for name, magic in _MAGIC_SETS:
        if len(head) < len(magic) + 8:
            continue
        ok = True
        for i, mb in enumerate(magic):
            if head[i] ^ k != mb:
                ok = False
                break
        if not ok:
            continue
        if name == "webp":
            if head[8] ^ k != 0x57 or head[9] ^ k != 0x45 or head[10] ^ k != 0x42 or head[11] ^ k != 0x50:
                continue
            return "webp"
        tail = bytes(b ^ k for b in head[len(magic):len(magic) + 8])
        if len(set(tail)) >= 2:
            return name
    # HEIC/HEIF/AVIF：ftyp 盒在 4..8，品牌在 8..12
    if len(head) >= 16:
        k2 = head[4] ^ 0x66  # 'f'
        if head[5] ^ k2 == 0x74 and head[6] ^ k2 == 0x79 and head[7] ^ k2 == 0x70:
            brand = bytes(b ^ k2 for b in head[8:12])
            if brand in (b"heic", b"heix", b"mif1", b"avif", b"msf1", b"hevc"):
                return "heic" if brand != b"avif" else "avif"
    return None


def detect_v0_xor(data: bytes) -> Optional[Tuple[int, str]]:
    """用已知魔数反推 V0 的单字节 XOR key，返回 ``(key, kind)``；识别不了返回 None。"""
    head = data[:64]
    if len(head) < 16:
        return None
    # 候选 key 由第一个魔数字节反推，只需试 4 个族首字节
    for _, magic in _MAGIC_SETS[:4]:
        k = head[0] ^ magic[0]
        kind = _v0_verify(head, k)
        if kind:
            return k, kind
    # 再按 ftyp 反推
    k = head[4] ^ 0x66
    kind = _v0_verify(head, k)
    if kind:
        return k, kind
    return None


# ---------------------------------------------------------------- key 载入

_HEX_RE = re.compile(r"[^0-9a-fA-F]")


def _hex_to_key(text: str) -> Optional[bytes]:
    clean = _HEX_RE.sub("", str(text or ""))
    if len(clean) >= 32:
        try:
            return bytes.fromhex(clean[:32])
        except ValueError:
            return None
    return None


def load_key(cfg: Optional[Dict[str, Any]] = None) -> Optional[bytes]:
    """按 Q1 口径取微信 4.x key：**只有** hex 配置与 key 文件两个来源。

    Returns:
        16 字节 key；未配置或格式不对返回 ``None``（上层据此标 ``E_DECRYPT``）。
    """
    cfg = cfg or common.load_config()
    wx = cfg.get("wechat") or {}
    key = _hex_to_key(str(wx.get("aes_key_hex", "") or ""))
    if key is not None:
        common.logx("INFO", "微信 key 已载入", key_len=len(key), key_src="config")
        return key
    kf = str(wx.get("aes_key_file", "") or "").strip()
    if not kf:
        return None
    path = kf if os.path.isabs(kf) else os.path.join(common.project_root(), kf)
    if not os.path.isfile(common.lp(path)):
        common.logx("WARN", "微信 key 文件不存在", path=common.redact_path(path))
        return None
    try:
        raw = open(common.lp(path), "rb").read(4096)
    except OSError:
        return None
    if len(raw) == 16 and b"\n" not in raw and b" " not in raw:
        common.logx("INFO", "微信 key 已载入", key_len=16, key_src="file")
        return raw
    key = _hex_to_key(raw.decode("utf-8", "ignore"))
    if key is not None:
        common.logx("INFO", "微信 key 已载入", key_len=len(key), key_src="file")
    return key


# ---------------------------------------------------------------- 解密主体

def _finish(plain: bytes, method: str, detail: str, **extra: Any) -> DecryptResult:
    """解密产物统一“重新嗅探定扩展名”，只有认出媒体类型才算成功。"""
    if not plain:
        return DecryptResult(False, method=method, reason="解密结果为空", detail=detail, extra=extra)
    res = typer.sniff_bytes(plain, name="x.dat")
    if res.family in ("image", "video", "audio") or res.kind in ("pdf", "zip", "rar", "7z"):
        return DecryptResult(True, data=plain, kind=res.kind,
                             ext=typer.KIND_EXT.get(res.kind, ""), method=method,
                             errcode=common.E_OK, reason="", detail=f"{detail}; sniff={res.kind}",
                             extra=extra)
    return DecryptResult(False, method=method, reason="解密后仍不是已知媒体格式（可能 key 不对）",
                         detail=f"{detail}; sniff={res.kind}", extra=extra)


def decrypt_bytes(data: bytes, key: Optional[bytes] = None, *,
                  xor_auto: bool = True) -> DecryptResult:
    """解密一段 ``.dat`` 内容（内存版，便于单测）。

    Args:
        data: 原始字节。
        key: 16 字节 AES key（V2 用）；None 时 V2 直接失败。
        xor_auto: 是否允许 V0 自动反推（配置 ``wechat.xor_auto``）。
    """
    if not data:
        return DecryptResult(False, reason="空文件")

    # ---- V1：固定 key
    if data.startswith(V1_HEADER):
        for off in (len(V1_HEADER), len(V1_HEADER) + 16):
            body = data[off:]
            if body and len(body) % 16 == 0:
                plain = win_crypto.aes_ecb_decrypt(V1_KEY, body)
                if plain:
                    res = _finish(plain, "v1_ecb", f"V1 header, offset={off}")
                    if res.ok:
                        return res
        return DecryptResult(False, method="v1_ecb", reason="V1 AES-ECB 解密失败",
                             detail="固定 key 解不开（文件可能已损坏）")

    # ---- V2：需要用户 key
    if data.startswith(V2_HEADER):
        if len(data) < V2_HEADER_LEN:
            return DecryptResult(False, method="v2_ecb", errcode=common.E_CORRUPT,
                                 reason="V2 头不完整")
        aes_len = int.from_bytes(data[6:10], "little")
        xor_len = int.from_bytes(data[10:14], "little")
        if aes_len <= 0 or aes_len % 16 != 0:
            return DecryptResult(False, method="v2_ecb", errcode=common.E_CORRUPT,
                                 reason="V2 aes_len 非法（非 16 倍数）", detail=f"aes_len={aes_len}")
        expect = V2_HEADER_LEN + aes_len + 16 + xor_len
        # ★ 长度等式只做 **soft check**：实测 3916 个真实 V2 里有 25 个不成立
        #   （如 xor_len 字段写成 0x10000000 的视频/写入中样本），
        #   硬拒会把整批变成失败。等式不成立只记录，仍按 aes_len/xor_len 去试，
        #   最终由「解出来的内容能不能嗅探成 JPEG/PNG/GIF/WEBP」说了算。
        len_mismatch = (expect != len(data))
        if aes_len + V2_HEADER_LEN > len(data):
            return DecryptResult(False, method="v2_ecb", errcode=common.E_CORRUPT,
                                 reason="V2 AES 段超出文件长度",
                                 detail=f"aes_len={aes_len} size={len(data)}")
        if key is None:
            return DecryptResult(False, method="v2_ecb", errcode=common.E_NO_KEY,
                                 reason="缺少微信 4.x key（请填 16 字节 hex 或 key 文件）",
                                 detail=f"aes_len={aes_len} xor_len={xor_len} "
                                        f"len_mismatch={len_mismatch}",
                                 extra={"len_mismatch": len_mismatch, "needs_key": True})
        aes_end = V2_HEADER_LEN + aes_len
        sig16 = data[aes_end: aes_end + 16]
        # 长度等式不成立时，按实际剩余字节取尾部，绝不越界
        tail = data[min(aes_end + 16, len(data)):]
        plain_aes = win_crypto.aes_ecb_decrypt(key, data[V2_HEADER_LEN: aes_end])
        if not plain_aes:
            # 主理人口径：V2「无 key / key 不对」都算 E_NO_KEY（等人给正确 key），
            # 不是“处理失败”，绝不能扔 _failed/。
            return DecryptResult(False, method="v2_ecb", errcode=common.E_NO_KEY,
                                 reason="V2 AES-ECB 解密失败（key 可能不对，请重新填写）",
                                 extra={"len_mismatch": len_mismatch, "needs_key": True})
        sig_note = "sig16=符合文档常量" if sig16 == V2_SIG16 else "sig16=与文档常量不同(已忽略)"
        tail_note = f"xor_len={xor_len}" + (" len_mismatch" if len_mismatch else "")
        # 尾部两种可能：原样拼接 / 用 key 循环 XOR；以“能重新嗅探出媒体类型”为准
        candidates: List[Tuple[str, bytes]] = [("plain+raw", plain_aes + tail)]
        if tail and key:
            cyc = bytes(b ^ key[i % len(key)] for i, b in enumerate(tail))
            candidates.append(("plain+xor", plain_aes + cyc))
        for tag, cand in candidates:
            res = _finish(cand, "v2_ecb",
                          f"V2 aes_len={aes_len} {tail_note} {sig_note} tail={tag}")
            if res.ok:
                res.extra.update({"sig16_match": sig16 == V2_SIG16,
                                  "len_mismatch": len_mismatch})
                return res
        return DecryptResult(False, method="v2_ecb", errcode=common.E_NO_KEY,
                             reason="V2 解出来不是已知媒体格式（key 可能不对，请重新填写）",
                             detail=f"aes_len={aes_len} {tail_note} {sig_note}",
                             extra={"sig16_match": sig16 == V2_SIG16,
                                    "len_mismatch": len_mismatch, "needs_key": True})

    # ---- V0：单字节 XOR 反推
    if xor_auto:
        got = detect_v0_xor(data)
        if got is not None:
            k, kind_hint = got
            plain = _xor_all(data, k)
            # 日志只记“反推成功”，不写 key 字节（哪怕两位 hex 也不写）
            res = _finish(plain, "v0_xor", "V0 单字节 XOR 反推成功")
            if res.ok:
                res.xor_key = k
                return res
            # 反推对了但内容仍不完整（截断文件）时，仍按失败处理，不硬写盘
            return DecryptResult(False, method="v0_xor", reason=f"XOR 反推为 {kind_hint} 但内容校验未过",
                                 detail=res.detail, xor_key=k)

    # ---- V4/未知容器：微信 4.0 起 .dat 的头结构变过几版，公开资料互相打架。
    #      与其猜字段含义（猜错会把整批图片判成坏文件），不如**直接试**：在若干合法偏移上
    #      用给定 key 做 AES-128-ECB / CBC，只要头几块解出来能被嗅探成媒体，就按这个偏移解全文。
    #      没有 key 时如实返回 E_DAT_UNKNOWN（“等人给 key / 等新解析”），绝不算处理失败。
    if key is not None:
        got = _probe_key_offsets(data, key)
        if got is not None:
            return got
        return DecryptResult(False, method="v4_probe", errcode=common.E_DAT_UNKNOWN,
                             reason="新版 .dat 容器：key 试过各偏移仍解不出媒体（key 可能不对）",
                             detail=f"size={len(data)} tried_offsets={len(_PROBE_OFFSETS)}",
                             extra={"needs_key": True, "v4_probe": True})
    return DecryptResult(False, method="v4_probe", errcode=common.E_DAT_UNKNOWN,
                         reason="新版 .dat 容器（微信 4.0+ 头部结构），需要 16 字节 key 才能解",
                         detail=f"size={len(data)}", extra={"needs_key": True, "v4_probe": True})


def _looks_media(head: bytes) -> bool:
    """只看前几十字节判断「这像不像一个媒体文件」。

    兜底探测的**闸门**。这里故意不用 :func:`typer.sniff_bytes`：它要文件完整才敢下结论，
    而我们手里只有解出来的前 128 字节（后面还没解），用它会把所有候选都判成 unknown。
    """
    if not head or len(head) < 12:
        return False
    b = bytes(head)
    if b[:3] == b"\xff\xd8\xff" or b[:8] == b"\x89PNG\r\n\x1a\n" or b[:6] in (b"GIF87a", b"GIF89a"):
        return True
    if b[:4] in (b"BM\x00\x00",) or b[:2] == b"BM":
        return True
    if b[:4] in (b"II*\x00", b"MM\x00*"):                       # TIFF
        return True
    if b[:4] == b"RIFF" and b[8:12] in (b"WEBP", b"WAVE", b"AVI "):
        return True
    if b[4:8] in (b"ftyp", b"moov", b"mdat"):                   # MP4/MOV/HEIC
        return True
    if b[:4] in (b"\x1a\x45\xdf\xa3",):                          # Matroska/WebM
        return True
    if b[:3] == b"ID3" or b[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return True
    if b[:4] == b"OggS" or b[:4] == b"fLaC" or b[:3] == b"AMR":
        return True
    if b[:4] == b"%PDF" or b[:2] == b"PK":
        return True
    return False


def _probe_key_offsets(data: bytes, key: bytes) -> Optional["DecryptResult"]:
    """**未知容器兜底**：在若干合法头长度上用 key 直接试解，能嗅探成媒体就算命中。

    为什么要「猜偏移」而不是「按规范解析」：微信 4.0 之后 ``.dat`` 的头长度、
    填充位、尾部 XOR 段变过不止一版，公开资料互相矛盾。猜字段一旦猜错，整批图会
    被判成「坏文件」；而**只试 20 个偏移、每次解 8 块（128 字节）**的成本可以忽略
    （单张 <1ms），命中后再解全文。命中与否由「解出来的字节是不是 JPEG/PNG/MP4…」裁决，
    不依赖任何魔数断言，所以新版容器换个头长度也照样能解。
    """
    if not data or not key or len(data) < 128:
        return None
    for off in _PROBE_OFFSETS:
        body = data[off:]
        n = (len(body) // 16) * 16
        if n < 128:
            continue
        gate = body[: min(n, 256)]
        head = win_crypto.aes_ecb_decrypt(key, gate, unpad=False)
        method, detail = "v4_probe_ecb", f"offset={off}"
        if not head or not _looks_media(head):
            # ECB 不通再试 CBC（IV 取零），有些打包工具会这么干
            head = win_crypto.aes_cbc_decrypt(key, gate, iv=b"\x00" * 16, unpad=False)
            method, detail = "v4_probe_cbc", f"offset={off} iv=0"
            if not head or not _looks_media(head):
                continue
        plain = win_crypto.aes_ecb_decrypt(key, body[:n], unpad=False) if method.endswith("ecb") \
            else win_crypto.aes_cbc_decrypt(key, body[:n], iv=b"\x00" * 16, unpad=False)
        if not plain:
            continue
        # 尾部不足一块的零头原样接上（截断文件也能救回前半张图）
        tail = body[n:]
        res = _finish(plain + tail, method, f"新版容器探测命中 {detail} size={len(data)}")
        if res.ok:
            res.extra.update({"v4_probe": True, "offset": off})
            return res
    return None


def looks_like_dat(data: bytes) -> bool:
    """快速判断是否值得走解密流程（V1/V2 头，或 V0 能反推）。"""
    if data.startswith(V1_HEADER) or data.startswith(V2_HEADER):
        return True
    return detect_v0_xor(data) is not None


def probe_dat(path: str) -> Optional[Tuple[str, str]]:
    """**只读文件头**判断 .dat 属于哪种加密（扫描期用，不读全文）。

    意义：V0（单字节 XOR）加密的老图片**不需要任何 key** 就能解，
    如果扫描期一律当成「加密待解」，几万张本来能直接看的图片会被误报成“缺钥匙”。

    Returns:
        ``(method, inner_kind)``，method ∈ ``{"v0_xor","v1","v2"}``；认不出返回 ``None``。
    """
    try:
        with open(common.lp(path), "rb") as fh:
            head = fh.read(64)
    except OSError:
        return None
    if head.startswith(V1_HEADER):
        return ("v1", "")
    if head.startswith(V2_HEADER):
        return ("v2", "")
    hit = detect_v0_xor(head)
    if hit:
        return ("v0_xor", str(hit[1]))
    return None


def decrypt_file(path: str, key: Optional[bytes] = None, *,
                 cfg: Optional[Dict[str, Any]] = None) -> DecryptResult:
    """读文件 → 解密 → 返回结果。**只读源文件**，不写任何东西。"""
    cfg = cfg or common.load_config()
    wx = cfg.get("wechat") or {}
    if key is None:
        key = load_key(cfg)
    try:
        with open(common.lp(path), "rb") as fh:
            data = fh.read()
    except PermissionError:
        return DecryptResult(False, errcode=common.E_PERM, reason="源文件无读取权限")
    except OSError as exc:
        return DecryptResult(False, errcode=common.E_IO, reason=f"读取失败:{exc.__class__.__name__}")
    res = decrypt_bytes(data, key, xor_auto=bool(wx.get("xor_auto", True)))
    res.extra["src_size"] = len(data)
    # 老图（V0 XOR）动辄几万张，逐条记 INFO 会把日志撑爆：成功且是 V0 的静默，失败必留痕。
    if (not res.ok) or str(res.method) != "v0_xor":
        common.logx("INFO" if res.ok else "WARN", "微信 dat 解密",
                    src=common.redact_path(path), method=res.method, ok=res.ok,
                    kind=res.kind or "-", reason=res.reason or "-")
    return res
