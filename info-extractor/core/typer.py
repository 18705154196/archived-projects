# -*- coding: utf-8 -*-
"""core/typer.py —— 类型嗅探（M3）。

**判定以文件头魔数为准，扩展名只做兜底**；两者冲突时标 ``ext_mismatch``。

约定：
* 普通文件只读前 512 字节；需要结构校验的（zip 家族 / torrent / iso / apk）最多读 2MB。
* 本模块**不解密、不判类别、不读全文**。微信 ``.dat`` 只做“是不是 dat”的识别，
  真正的解密钥逻辑在 :mod:`core.wechat`。
* ``sqlite`` 必须在 ``zip`` 之前判，否则 ``SQLite format 3`` 会被误当二进制附件；
  反之 zip 也不会被误判成 sqlite（魔数完全不同）。这里按“先特例后通例”的顺序显式排列。
"""

from __future__ import annotations

import io
import os
import zipfile
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from . import common

__all__ = [
    "SniffResult", "sniff", "sniff_bytes", "family_of", "EXT_KIND", "KIND_FAMILY",
    "image_size",
]

HEAD_BYTES = 512
MAX_CHECK_BYTES = 2 * 1024 * 1024

# ---------------------------------------------------------------- kind 表

#: 扩展名 → kind（只用于**冲突比对**与兜底，不用于最终判定）
EXT_KIND: Dict[str, str] = {
    ".jpg": "jpeg", ".jpeg": "jpeg", ".jpe": "jpeg", ".jfif": "jpeg",
    ".png": "png", ".gif": "gif", ".bmp": "bmp", ".webp": "webp",
    ".tif": "tiff", ".tiff": "tiff", ".ico": "ico",
    ".heic": "heic", ".heif": "heif", ".avif": "avif",
    ".mp4": "mp4", ".m4v": "m4v", ".mov": "mov", ".avi": "avi", ".mkv": "mkv",
    ".3gp": "3gp", ".3g2": "3gp", ".webm": "webm", ".flv": "flv", ".ts": "ts",
    ".m2ts": "ts", ".wmv": "wmv",
    ".mp3": "mp3", ".m4a": "m4a", ".aac": "aac", ".wav": "wav", ".flac": "flac",
    ".ogg": "ogg", ".oga": "ogg", ".opus": "opus", ".amr": "amr",
    ".silk": "silk", ".slk": "silk", ".wma": "wma",
    ".zip": "zip", ".rar": "rar", ".7z": "7z", ".gz": "gzip", ".tgz": "gzip",
    ".tar": "tar", ".bz2": "bz2", ".tbz": "bz2", ".xz": "xz", ".txz": "xz",
    ".iso": "iso",
    ".apk": "apk", ".xapk": "apk", ".apks": "apk", ".apkm": "apk", ".aab": "apk",
    ".torrent": "torrent",
    ".pdf": "pdf", ".docx": "docx", ".xlsx": "xlsx", ".pptx": "pptx",
    ".sqlite": "sqlite", ".db": "sqlite", ".sqlite3": "sqlite",
    ".txt": "text", ".md": "text", ".csv": "text", ".json": "text", ".log": "text",
    ".dat": "wechat_dat",
}

#: kind → 大类（报告的“类别家族”，也是 ext_mismatch 的比较单位）
KIND_FAMILY: Dict[str, str] = {}
for _k in ("jpeg", "png", "gif", "webp", "bmp", "tiff", "ico", "heic", "heif", "avif"):
    KIND_FAMILY[_k] = "image"
for _k in ("mp4", "m4v", "mov", "avi", "mkv", "3gp", "webm", "flv", "ts", "wmv"):
    KIND_FAMILY[_k] = "video"
for _k in ("mp3", "m4a", "aac", "wav", "flac", "ogg", "opus", "amr", "silk", "wma"):
    KIND_FAMILY[_k] = "audio"
for _k in ("zip", "rar", "7z", "gzip", "tar", "bz2", "xz", "iso"):
    KIND_FAMILY[_k] = "archive"
for _k in ("docx", "xlsx", "pptx", "ooxml"):
    KIND_FAMILY[_k] = "ooxml"
for _k in ("apk",):
    KIND_FAMILY[_k] = "apk"
KIND_FAMILY.update({
    "torrent": "torrent", "pdf": "pdf", "sqlite": "sqlite",
    "text": "text", "wechat_dat": "wechat", "unknown": "unknown",
})

#: 允许的“跨家族”等价关系（zip 容器既是压缩包也可能是 apk/ooxml）
_COMPATIBLE = {
    frozenset(("apk", "archive")),
    frozenset(("ooxml", "archive")),
    frozenset(("wechat", "wechat")),
}


def family_of(kind: str) -> str:
    """返回 kind 所属大类。"""
    return KIND_FAMILY.get(str(kind or "").lower(), "unknown")


@dataclass(frozen=True)
class SniffResult:
    """嗅探结果。``magic`` 是头部十六进制（≤16 字节），用于清单与排障。"""

    kind: str
    magic: str
    ext: str
    ext_mismatch: bool
    size: int
    detail: str = ""
    family: str = ""

    def __post_init__(self) -> None:
        if not self.family:
            object.__setattr__(self, "family", family_of(self.kind))


# ---------------------------------------------------------------- 基础魔数

_FTYP_BRANDS = {
    b"heic": "heic", b"heix": "heic", b"hevc": "heic", b"hevx": "heic",
    b"mif1": "heif", b"msf1": "heif",
    b"avif": "avif", b"avis": "avif",
    b"qt  ": "mov",
    b"M4A ": "m4a", b"M4B ": "m4a", b"M4V ": "m4v",
    b"3gp4": "3gp", b"3gp5": "3gp", b"3gp6": "3gp", b"3g2a": "3gp",
}
_MP4_BRANDS = {b"isom", b"iso2", b"mp41", b"mp42", b"avc1", b"dash", b"iso5", b"iso6", b"mmp4", b"MSNV"}


def _ooxml_by_ext(name: str) -> str:
    """扩展名本身就是 Office 文档时直接认同（兜 zip 结构读不全的情况）。"""
    ext = os.path.splitext(str(name or ""))[1].lower()
    return {".docx": "docx", ".docm": "docx", ".xlsx": "xlsx", ".xlsm": "xlsx",
            ".pptx": "pptx", ".pptm": "pptx"}.get(ext, "")


#: 这些后缀的 UTF-16/UTF-8 BOM 一律按文本算，不参与 MPEG 帧同步判定
_TEXT_BOM_EXTS = frozenset((
    ".txt", ".md", ".csv", ".json", ".log", ".xml", ".ini", ".reg", ".srt", ".ass",
    ".vtt", ".nfo", ".url", ".lnk", ".yaml", ".yml", ".bat", ".cmd", ".ps1", ".html",
    ".htm", ".css", ".js", ".tsv", ".sql", ".conf", ".cfg", ".properties", "",
))


def _is_zip(head: bytes) -> bool:
    return head[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")


def _zip_kind_from_names(names: List[str]) -> str:
    """按 zip 内部条目判定：apk / docx / xlsx / pptx / ooxml / zip。"""
    low = [n.replace("/", "\\") for n in names]
    if any(n.lower().endswith("androidmanifest.xml") for n in low):
        return "apk"
    has_ct = any(n == "[Content_Types].xml" for n in low)
    if has_ct:
        if any(n.startswith("word\\") for n in low):
            return "docx"
        if any(n.startswith("xl\\") for n in low):
            return "xlsx"
        if any(n.startswith("ppt\\") for n in low):
            return "pptx"
        return "ooxml"
    return "zip"


def _bencode_top_keys(data: bytes) -> List[bytes]:
    """极简 bencode 顶层 key 扫描（只用于判断 torrent，不构造完整对象）。"""
    keys: List[bytes] = []
    if not data or data[:1] != b"d":
        return keys
    i = 1
    n = len(data)
    depth = 0
    while i < n and depth == 0:
        if data[i:i + 1] == b"e":
            break
        j = data.find(b":", i, min(i + 12, n))
        if j <= i:
            break
        try:
            ln = int(data[i:j])
        except ValueError:
            break
        k = data[j + 1: j + 1 + ln]
        keys.append(k)
        i = j + 1 + ln
        # 跳过该 key 对应的 value（按 bencode 类型粗略推进）
        if i >= n:
            break
        ch = data[i: i + 1]
        if ch == b"i":
            i = data.find(b"e", i)
        elif ch in (b"l", b"d"):
            # 嵌套结构：用括号计数跳过（避免把内层 key 当成顶层）
            opener = ch
            closer = b"e"
            level = 0
            i += 1
            while i < n:
                c = data[i: i + 1]
                if c == opener:
                    level += 1
                elif c == closer:
                    level -= 1
                    if level <= 0:
                        i += 1
                        break
                else:
                    # 字符串型：跳过 "<len>:<bytes>"
                    cj = data.find(b":", i, min(i + 12, n))
                    if cj > i:
                        try:
                            sl = int(data[i:cj])
                            i = cj + 1 + sl
                            continue
                        except ValueError:
                            pass
                i += 1
        elif ch.isdigit():
            j = data.find(b":", i, min(i + 12, n))
            if j <= i:
                break
            try:
                sl = int(data[i:j])
            except ValueError:
                break
            i = j + 1 + sl
        else:
            break
        if len(keys) > 8:
            break
    return keys


_XOR_MAGICS = (b"\xff\xd8\xff", b"\x89PNG", b"GIF8", b"BM", b"II*\x00")


def _looks_like_xor_dat(head: bytes) -> bool:
    """微信 V0 老版 .dat：整文件单字节 XOR，用已知魔数反推并做后续字节验证。"""
    if len(head) < 16:
        return False
    for magic in _XOR_MAGICS:
        k = head[0] ^ magic[0]
        if k == 0:
            continue
        ok = True
        for i in range(1, len(magic)):
            if head[i] ^ k != magic[i]:
                ok = False
                break
        if not ok:
            continue
        # 后续 8 字节不应全是同一个字节（排除纯色/全零文件）
        tail = bytes(b ^ k for b in head[len(magic):len(magic) + 8])
        if len(set(tail)) >= 2:
            return True
    # RIFF/WEBP 需要看第 8..12 字节
    if len(head) >= 16:
        k = head[0] ^ 0x52  # 'R'
        if head[1] ^ k == 0x49 and head[2] ^ k == 0x46 and head[3] ^ k == 0x46:
            if head[8] ^ k == 0x57 and head[9] ^ k == 0x45 and head[10] ^ k == 0x42 and head[11] ^ k == 0x50:
                return True
    return False


def _is_plain_text(head: bytes) -> bool:
    """粗判纯文本：无可打印字节之外的控制符（允许 \\t\\r\\n）。"""
    if not head:
        return False
    if head[:3] == b"\xef\xbb\xbf":
        return True
    allowed = bytearray([7, 8, 9, 10, 11, 12, 13, 27])
    bad = 0
    for b in head:
        if b in allowed:
            continue
        if 32 <= b < 127:
            continue
        if b >= 0x80:      # 中文等 UTF-8 多字节
            continue
        bad += 1
    return bad * 100 <= len(head) * 3


# ---------------------------------------------------------------- 主判定

def _identify(fh: Optional[object], head: bytes, size: int, name: str) -> Tuple[str, str]:
    """核心判定：返回 ``(kind, detail)``。``fh`` 可为 None（仅凭 bytes 判定）。"""
    h = head
    ext = os.path.splitext(name)[1].lower()

    def seek_read(off: int, n: int) -> bytes:
        if fh is None:
            return b""
        try:
            fh.seek(off)
            return fh.read(n)
        except (OSError, ValueError):
            return b""

    # ---- 1) SQLite 先判（否则带 "SQLite format 3" 的文件可能被后续规则误伤）
    if h.startswith(b"SQLite format 3\x00"):
        return "sqlite", "SQLite 数据库"

    # ---- 2) 微信 .dat 头
    if h.startswith(b"\x07\x08V1\x08\x07"):
        return "wechat_dat", "微信 V1 头"
    if h.startswith(b"\x07\x08V2\x08\x07"):
        return "wechat_dat", "微信 V2 头"

    # ---- 3) 图片
    if h.startswith(b"\xff\xd8\xff"):
        return "jpeg", "FFD8FF"
    if h.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", "PNG"
    if h[:6] in (b"GIF87a", b"GIF89a"):
        return "gif", "GIF"
    if h[:4] == b"RIFF" and h[8:12] == b"WEBP":
        return "webp", "RIFF/WEBP"
    if h[:2] == b"BM" and len(h) >= 14:
        return "bmp", "BM"
    if h[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff", "TIFF"
    if h[:4] == b"\x00\x00\x01\x00":
        return "ico", "ICO"

    # ---- 4) ISO BMFF（mp4/mov/m4v/3gp/heic/heif/avif 共用一个盒子）
    if len(h) >= 12 and h[4:8] == b"ftyp":
        brand = h[8:12]
        kind = _FTYP_BRANDS.get(brand)
        if kind is None:
            kind = "mp4" if brand in _MP4_BRANDS else "mp4"
        return kind, f"ftyp:{brand.decode('latin-1').strip()}"

    # ---- 5) 压缩包家族
    if _is_zip(h):
        names: List[str] = []
        try:
            if fh is not None:
                fh.seek(0)
                with zipfile.ZipFile(fh) as zf:
                    names = zf.namelist()[:400]
            else:
                with zipfile.ZipFile(io.BytesIO(h)) as zf:
                    names = zf.namelist()[:400]
        except (zipfile.BadZipFile, OSError, ValueError):
            alt = _ooxml_by_ext(name)
            if alt:
                return alt, f"{alt}（zip 结构损坏，按扩展名认定）"
            return "zip", "zip 头损坏或条目不可读"
        kind = _zip_kind_from_names(names)
        if kind == "zip":
            # 条目名读不全/被 7z 改名时（中文名条目、[Content_Types].xml 缺失）会退成 zip，
            # 但一个 .docx 无论内部如何都是文档，按扩展名兜回来，别丢进压缩包卷。
            alt = _ooxml_by_ext(name)
            if alt:
                return alt, f"{alt}（条目名未含标准结构，按扩展名认定）"
        return kind, f"zip 结构 entries={len(names)}"
    if h[:7] == b"Rar!\x1a\x07\x00" or h[:8] == b"Rar!\x1a\x07\x01\x00":
        return "rar", "RAR"
    if h[:6] == b"7z\xbc\xaf\x27\x1c":
        return "7z", "7z"
    if h[:2] == b"\x1f\x8b":
        return "gzip", "GZIP"
    if h[:3] == b"BZh":
        return "bz2", "BZIP2"
    if h[:6] == b"\xfd7zXZ\x00":
        return "xz", "XZ"
    if h[257:262] == b"ustar":
        return "tar", "ustar@257"
    if len(h) >= 512 and h[257:262]:
        more = seek_read(257, 5) if fh is not None else b""
        if more == b"ustar":
            return "tar", "ustar@257"

    # ---- 6) 音频/视频容器
    if h[:4] == b"RIFF" and h[8:12] == b"AVI ":
        return "avi", "RIFF/AVI"
    if h[:4] == b"RIFF" and h[8:12] == b"WAVE":
        return "wav", "RIFF/WAVE"
    if h[:16] == b"\x30\x26\xb2\x75\x8e\x66\xcf\x11\xa6\xd9\x00\xaa\x00\x62\xce\x6c":
        return ("wma" if ext == ".wma" else "wmv"), "ASF"
    if h[:4] == b"\x1a\x45\xdf\xa3":
        head2 = h[:256].lower()
        if b"webm" in head2:
            return "webm", "EBML/webm"
        return "mkv", "EBML/matroska"
    if h[:4] == b"FLV\x01":
        return "flv", "FLV"
    if len(h) >= 189 and h[0] == 0x47 and h[188] == 0x47:
        return "ts", "MPEG-TS 0x47"
    # UTF-16 / UTF-8 BOM 与 MPEG 帧头撞车：0xFF 0xFE 既是 UTF-16LE BOM，也满足 MPEG
    # 帧同步位（0xFE & 0xE0 == 0xE0）。中文 txt 大量存成 UTF-16LE，不先拦就整批判成 mp3。
    if h[:2] in (b"\xff\xfe", b"\xfe\xff") or h[:3] == b"\xef\xbb\xbf":
        if os.path.splitext(str(name))[1].lower() in _TEXT_BOM_EXTS:
            return "text", "文本 BOM"
    if h[:3] == b"ID3" or (len(h) >= 2 and h[0] == 0xFF and (h[1] & 0xE0) == 0xE0):
        if len(h) >= 2 and (h[1] & 0x06) == 0 and (h[1] & 0x08) == 0:
            return "aac", "ADTS"
        return "mp3", "MPEG 音频帧/ID3"
    if h[:4] == b"fLaC":
        return "flac", "FLAC"
    if h[:4] == b"OggS":
        return ("opus" if b"OpusHead" in h[:512] else "ogg"), "OGG"
    if h[:6] == b"#!AMR\n" or h[:7] == b"#!AMR-WB":
        return "amr", "AMR"
    if b"#!SILK" in h[:16]:
        return "silk", "SILK（微信/QQ 语音）"

    # ---- 7) 文档
    if h[:5] == b"%PDF-":
        return "pdf", "%PDF"

    # ---- 8) ISO 光盘镜像（CD001 在第 32769 字节）
    if fh is not None and size > 32774:
        if seek_read(32769, 5) == b"CD001":
            return "iso", "ISO9660 CD001"
    elif len(h) > 32774 and h[32769:32774] == b"CD001":
        return "iso", "ISO9660 CD001"

    # ---- 9) torrent（bencode 顶层必须含 announce 或 info）
    blob = h
    if fh is not None and size > len(h):
        blob = seek_read(0, min(size, MAX_CHECK_BYTES)) or h
    if blob[:1] == b"d":
        keys = _bencode_top_keys(blob)
        if any(k in (b"announce", b"info", b"announce-list") for k in keys):
            return "torrent", "bencode announce/info"

    # ---- 10) 微信 V0 .dat（扩展名 .dat 且单字节 XOR 可还原出已知魔数）
    if ext == ".dat" and _looks_like_xor_dat(h):
        return "wechat_dat", "疑似 V0 单字节 XOR"

    # ---- 11) 文本
    if _is_plain_text(h):
        return "text", "纯文本"

    return "unknown", "魔数未识别"


def _ext_mismatch(kind: str, ext: str) -> bool:
    """扩展名与内容是否冲突（同家族不算冲突；zip↔apk/ooxml 视为兼容）。"""
    ek = EXT_KIND.get(ext)
    if not ek:
        return False
    fam_content = family_of(kind)
    fam_ext = family_of(ek)
    if fam_content == fam_ext:
        return False
    if fam_content == "unknown" or fam_ext == "unknown":
        return False
    if frozenset((fam_content, fam_ext)) in _COMPATIBLE:
        return False
    # 容器互认：内容 apk/ooxml 而扩展是 zip（或反之）已在上面覆盖
    return True


#: 快速模式**仍然要读内容**的扩展名。
#: ``.dat`` 要判是不是微信密文（还要看 V0/V1 头）、``.ts`` 大量是伪装图或加密分片、
#: ``.txt`` 要扫磁力链、``.db`` 要确认是不是 sqlite —— 这几个不能只看后缀。
FAST_SLOW_EXTS = {".dat", ".ts", ".m2ts", ".txt", "", ".tmp", ".bin", ".part"}


def sniff(path: str, *, max_check: int = MAX_CHECK_BYTES,
          fast: bool = False, size: Optional[int] = None) -> SniffResult:
    """嗅探一个真实文件。失败时返回 ``kind='unknown'`` 而不是抛异常。

    Args:
        fast: 为 True 时，扩展名已在 :data:`EXT_KIND` 里且不在 :data:`FAST_SLOW_EXTS`
            中的文件**直接按扩展名定 kind、不打开文件**。扫描几十万张相册缩略图时，
            每个文件 open+读头在 U 盘机械盘上要 10~20 ms，384k 个文件光开文件就是
            一两个小时；按后缀定类型把这段开销整段省掉。
            ``size`` 由调用方给（扫描时 scandir 已带 stat），省一次 getsize。
        size: 已知道的大小；传了就不再 stat。
    """
    p = common.lp(path)
    ext = os.path.splitext(str(path))[1].lower()
    if fast and ext in EXT_KIND and ext not in FAST_SLOW_EXTS:
        if size is None:
            try:
                size = os.path.getsize(p)
            except OSError:
                size = -1
        return SniffResult(kind=EXT_KIND[ext], magic="", ext=ext, ext_mismatch=False,
                           size=int(size), detail="按扩展名（快速模式，未读文件头）")
    try:
        size = os.path.getsize(p) if size is None else int(size)
    except OSError:
        return SniffResult("unknown", "", ext, False, -1, "无法读取文件大小")
    try:
        with open(p, "rb") as fh:
            head = fh.read(HEAD_BYTES)
            if len(head) < 64 and size > len(head):
                head += fh.read(HEAD_BYTES)
            kind, detail = _identify(fh, head, size, os.path.basename(str(path)))
    except OSError as exc:
        return SniffResult("unknown", "", ext, False, size, f"打开失败: {exc.__class__.__name__}")
    magic = head[:16].hex()
    return SniffResult(kind=kind, magic=magic, ext=ext,
                       ext_mismatch=_ext_mismatch(kind, ext), size=size, detail=detail)


def sniff_bytes(data: bytes, name: str = "") -> SniffResult:
    """嗅探一段内存数据（微信解密后的内容、压缩包内层条目）。"""
    head = data[:HEAD_BYTES]
    ext = os.path.splitext(str(name))[1].lower()
    kind, detail = _identify(None, head, len(data), str(name))
    return SniffResult(kind=kind, magic=head[:16].hex(), ext=ext,
                       ext_mismatch=_ext_mismatch(kind, ext), size=len(data), detail=detail)


#: kind → 建议的落盘扩展名（微信解密后用）
KIND_EXT: Dict[str, str] = {
    "jpeg": ".jpg", "png": ".png", "gif": ".gif", "webp": ".webp", "bmp": ".bmp",
    "tiff": ".tif", "heic": ".heic", "heif": ".heif", "avif": ".avif",
    "mp4": ".mp4", "mov": ".mov", "m4v": ".m4v", "3gp": ".3gp", "mkv": ".mkv",
    "webm": ".webm", "avi": ".avi", "flv": ".flv", "ts": ".ts", "wmv": ".wmv",
    "mp3": ".mp3", "m4a": ".m4a", "aac": ".aac", "wav": ".wav", "flac": ".flac",
    "ogg": ".ogg", "opus": ".opus", "amr": ".amr", "silk": ".silk", "wma": ".wma",
    "pdf": ".pdf", "zip": ".zip", "rar": ".rar", "7z": ".7z",
    "sqlite": ".sqlite", "text": ".txt",
}


def image_size(path: str) -> Optional[Tuple[int, int]]:
    """用 Pillow 取图片宽高（证件长宽比启发式用）。失败返回 ``None``，不抛异常。"""
    try:
        from PIL import Image  # 局部 import：没有 Pillow 时降级为“不判长宽比”

        with Image.open(common.lp(path)) as im:
            return int(im.width), int(im.height)
    except Exception:  # noqa: BLE001 - 图片损坏/格式不支持都只是“判不了”
        return None
