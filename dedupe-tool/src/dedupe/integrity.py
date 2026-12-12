# -*- coding: utf-8 -*-
"""轻量结构完整性校验（离线、纯标准库，不依赖 ffmpeg）。

只做“容器/格式结构”层面的检查，不等同于逐帧解码播放：
- 视频：MP4/MOV/M4V 检查 ftyp 容器头与 moov 索引原子；
        AVI/MKV/WebM 检查对应文件头。
- 图片：检查文件头魔数是否与扩展名匹配。
- 极小（<64 字节）/ 读不出的文件：判为损坏。

重要前提：同一重复组内的文件是逐字节完全相同的，因此“损坏”要么整组都坏、
要么整组都好——这个标记的意义是提醒“这一整组可能都是废片，别白费劲保留”。
"""
import os

from .util import long_path

_IMG_MAGIC = {
    "jpg": b"\xff\xd8\xff",
    "jpeg": b"\xff\xd8\xff",
    "png": b"\x89PNG\r\n\x1a\n",
    "gif": b"GIF8",
    "bmp": b"BM",
    "tif": (b"II*\x00", b"MM\x00*"),
    "tiff": (b"II*\x00", b"MM\x00*"),
    "webp": b"RIFF",  # 还需 8..12 == b'WEBP'
}

# moov 原子常在文件末尾（非 faststart 的视频），需读尾部才能发现
_TAIL_EXT = {"mp4", "m4v", "mov"}


def _read_head(path, n=65536):
    try:
        with open(long_path(path), "rb") as fh:
            return fh.read(n)
    except OSError:
        return None


def _has_moov_tail(path):
    try:
        with open(long_path(path), "rb") as fh:
            fh.seek(0, 2)
            total = fh.tell()
            if total == 0:
                return False
            seek = max(0, total - 262144)
            fh.seek(seek)
            tail = fh.read()
        return b"moov" in tail
    except OSError:
        return False


def check_file(path):
    """返回 (status, detail)。status ∈ ok / warn / bad / missing。"""
    lp = long_path(path)
    if not os.path.isfile(lp):
        return ("missing", "文件不存在（可能未插盘）")
    try:
        size = os.path.getsize(lp)
    except OSError as e:
        return ("bad", "无法访问：%s" % e)
    if size < 64:
        return ("bad", "文件过小（%d 字节），几乎肯定损坏" % size)
    ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    head = _read_head(path)
    if head is None:
        return ("bad", "读取失败")
    if ext in _IMG_MAGIC:
        mg = _IMG_MAGIC[ext]
        if isinstance(mg, tuple):
            ok = head[:len(mg[0])] == mg[0] or head[:len(mg[1])] == mg[1]
        else:
            ok = head[:len(mg)] == mg
        if ext == "webp" and ok and head[8:12] != b"WEBP":
            ok = False
        if not ok:
            return ("warn", "文件头与 %s 格式不符，可能扩展名错或已损坏"
                    % ext.upper())
        return ("ok", "")
    if ext in ("mp4", "m4v", "mov"):
        if b"ftyp" not in head[:1024]:
            return ("bad", "不是有效的 MP4/MOV 容器（缺少 ftyp）")
        if b"moov" in head or _has_moov_tail(path):
            return ("ok", "")
        return ("warn", "疑似不完整：未找到 moov 索引（常见于下载中断的视频），"
                "可能无法播放")
    if ext == "avi":
        if head[:4] != b"RIFF" or head[8:12] != b"AVI ":
            return ("warn", "AVI 文件头异常")
        return ("ok", "")
    if ext in ("mkv", "webm"):
        if head[:4] != b"\x1a\x45\xdf\xa3":
            return ("warn", "Matroska/WebM 文件头异常")
        return ("ok", "")
    # 其它类型：仅做可读 + 大小合理性检查
    return ("ok", "")
