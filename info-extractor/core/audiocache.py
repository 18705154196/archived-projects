# -*- coding: utf-8 -*-
"""core/audiocache.py —— 音乐 App 缓存还原（v2.11）。

手机里的音乐缓存不是普通音频文件，各家都套了一层壳：

* **网易云音乐** ``xxx.mp3.uc`` / ``xxx.mp3.uc!``：整文件**单字节 XOR 0xA3**。
  还原后是标准容器——实测大量是 ``ftyp`` 开头的 M4A/AAC，名字里的 ``.mp3`` 是幌子。
* **酷狗** ``.kgm`` / ``.kgma`` / ``.kge``：私有头 + 分段掩码，头里带密钥表。
* **QQ 音乐** ``.mflac`` / ``.mgg`` / ``.qmc0`` / ``.qmc3`` / ``.qmcflac``：QMC 分段混淆。

后两类本模块**只识别、不硬解**：解错比不解更糟（把垃圾写盘、还骗过后续校验）。
命中就返回 ``ok=False`` + 具体格式名，由上层原样收进「加密待解」，原件一个字节都不动。

设计原则同 :mod:`core.wechat`：解出来的字节**必须**重新嗅探到已知音频魔数才算成功。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional, Tuple

from . import common

__all__ = ["CacheResult", "is_cache", "restore", "CACHE_EXTS", "ENCRYPTED_EXTS"]

#: 单字节 XOR 还原的（网易云）
UC_EXTS: Tuple[str, ...] = (".uc", ".uc!", ".uc0")

#: 认得但解不开的（酷狗 / QQ 音乐）
ENCRYPTED_EXTS: Tuple[str, ...] = (
    ".kgm", ".kgma", ".kge", ".kgtemp",
    ".mflac", ".mgg", ".mflac0", ".mgg1",
    ".qmc0", ".qmc2", ".qmc3", ".qmcflac", ".qmcogg", ".qmcogg",
)

CACHE_EXTS: Tuple[str, ...] = UC_EXTS + ENCRYPTED_EXTS

#: 网易云缓存用的异或密钥（实测反推：A3 A3 A3 BF → 00 00 00 1C + "ftyp"）
UC_XOR = 0xA3

#: 魔数 → 扩展名（只认这几种，认不出就算失败）
_MAGIC: Tuple[Tuple[bytes, str], ...] = (
    (b"fLaC", ".flac"),
    (b"OggS", ".ogg"),
    (b"RIFF", ".wav"),
    (b"ID3", ".mp3"),
    (b"MAC ", ".ape"),
    (b"wvpk", ".wv"),
)


@dataclass
class CacheResult:
    ok: bool
    path: str = ""            # 还原后的文件（ok=True 时有效）
    ext: str = ""             # 还原后的扩展名
    fmt: str = ""             # 命中的格式名，用于日志/台账
    errcode: str = ""
    reason: str = ""


def _exts_of(name: str) -> str:
    """取「最后一个点之后」的扩展名，但把 ``.uc!`` 这种带感叹号的也算进去。"""
    low = name.lower()
    for e in CACHE_EXTS:
        if low.endswith(e):
            return e
    base = os.path.splitext(low)[1]
    return base


def is_cache(name: str) -> bool:
    """文件名是不是音乐缓存壳。"""
    return bool(name) and _exts_of(name) in CACHE_EXTS


def _sniff(data: bytes) -> str:
    head = data[:16]
    for magic, ext in _MAGIC:
        if head.startswith(magic):
            return ext
    # MP3 帧同步：FF Ex / FF Fx
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return ".mp3"
    # MP4 家族：第 4~8 字节是 ftyp
    if len(data) >= 12 and data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in (b"M4A ", b"M4B ", b"mp42", b"isom", b"iso2", b"dash"):
            return ".m4a"
        return ".mp4"
    return ""


def restore(src: str, temp_dir: str) -> CacheResult:
    """还原一个缓存壳文件。

    ``src`` 是原始文件，``temp_dir`` 用来放解出来的明文。
    只处理网易云的 XOR 壳；酷狗/QQ 音乐直接返回 ``ok=False`` + ``E_AUDIO_ENC``。
    """
    name = os.path.basename(src)
    ext = _exts_of(name)
    if ext not in CACHE_EXTS:
        return CacheResult(False, errcode=common.E_IO, reason="不是音乐缓存文件")
    if ext in ENCRYPTED_EXTS:
        return CacheResult(False, fmt=ext.lstrip("."), errcode="E_AUDIO_ENC",
                           reason=f"音乐缓存加密（{ext.lstrip('.')}）：需要专门解密，原件已原样保留")
    try:
        with open(common.lp(src), "rb") as f:
            raw = f.read()
    except OSError as exc:
        return CacheResult(False, errcode=common.E_IO, reason=f"读取失败：{exc}")
    if len(raw) < 1024:
        return CacheResult(False, errcode=common.E_DAT_UNKNOWN, reason="文件过小，不是完整缓存")
    plain = bytes(b ^ UC_XOR for b in raw)
    want = _sniff(plain)
    if not want:
        return CacheResult(False, fmt="uc", errcode="E_AUDIO_ENC",
                           reason="XOR 还原后不是已知音频容器，原件已原样保留")
    os.makedirs(common.lp(temp_dir), exist_ok=True)
    stem = os.path.splitext(os.path.splitext(name)[0])[0]  # 去掉 .uc / .mp3 两层
    out = os.path.join(common.lp(temp_dir), common.safe_name(stem or "audio") + want)
    try:
        with open(out, "wb") as f:
            f.write(plain)
    except OSError as exc:
        return CacheResult(False, errcode=common.E_IO, reason=f"写出失败：{exc}")
    return CacheResult(True, path=out, ext=want, fmt="netease-uc")


def probe_format(src: str) -> str:
    """不解密，只按文件头猜是哪个 App 的壳（给报告/台账用）。"""
    ext = _exts_of(os.path.basename(src))
    if ext in UC_EXTS:
        return "netease-uc"
    if ext in ENCRYPTED_EXTS:
        return ext.lstrip(".")
    return ""