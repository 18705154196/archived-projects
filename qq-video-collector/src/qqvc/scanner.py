"""视频文件扫描：把各缓存目录里的视频枚举出来，判断是否可搬运。"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from .config import VIDEO_EXTS

# QQ 缓存文件名：32 位十六进制（有些是纯数字/大小写混合）
_HEX_NAME_RE = re.compile(r"^[0-9A-Fa-f]{16,64}$")

# 明确排除的目录（头像、表情、临时、回收站等）
_EXCLUDE_PARTS = {
    "appwebcache", "cache", "temp", "tmp", "log", "logs",
    "thumbnails", "thumb", "avatar", "head", "face", "emoji",
    "expression", "stemp", "recycle", "trash", "$recycle.bin",
    "system volume information", "offlinepackage", "packages",
    "recommendface", "selcreategrouphead", "customface", "webkit",
}


@dataclass
class VideoFile:
    path: Path
    name: str          # 不含扩展名
    ext: str
    size: int
    mtime: float
    source_dir: Path
    account: str = ""

    @property
    def cover(self) -> Path | None:
        """同名 png 通常是视频首帧封面。"""
        p = self.path.with_suffix(".png")
        return p if p.exists() else None

    @property
    def is_qq_cache_name(self) -> bool:
        return bool(_HEX_NAME_RE.match(self.name))


def _excluded(path: Path, root: Path | None = None) -> bool:
    """检查排除目录。只检查 root 之下的部分，避免误杀无关祖先目录。"""
    parts = [p.lower() for p in path.parts]
    if root is not None:
        root_parts = len(root.parts)
        parts = parts[root_parts:]
    return any(p in _EXCLUDE_PARTS for p in parts)


def iter_videos(
    root: Path,
    exts: set[str] | None = None,
    recursive: bool = True,
    ignore_before: float = 0.0,
) -> list[VideoFile]:
    """遍历一个目录，返回其中的视频文件。"""
    exts = exts or VIDEO_EXTS
    out: list[VideoFile] = []
    root = Path(root)
    if not root.is_dir():
        return out

    if recursive:
        walker = os.walk(root)
    else:
        walker = [(str(root), [], [p.name for p in root.iterdir() if p.is_file()])] if root.is_dir() else []

    for dirpath, dirnames, filenames in walker:
        dp = Path(dirpath)
        # 剪枝：跳过排除目录
        dirnames[:] = [d for d in dirnames if d.lower() not in _EXCLUDE_PARTS]
        if _excluded(dp, root):
            continue
        for fn in filenames:
            p = dp / fn
            ext = p.suffix.lower()
            if ext not in exts:
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if ignore_before and st.st_mtime < ignore_before:
                continue
            out.append(
                VideoFile(
                    path=p,
                    name=p.stem,
                    ext=ext,
                    size=st.st_size,
                    mtime=st.st_mtime,
                    source_dir=root,
                )
            )
    return out


def is_stable(v: VideoFile, stable_seconds: int, min_size_kb: int) -> bool:
    """判断文件是否已写完（用于避免搬运半截文件）。"""
    if v.size < min_size_kb * 1024:
        return False
    age = time.time() - v.mtime
    return age >= stable_seconds


def guess_stem_from_cover(v: VideoFile) -> str:
    """缓存名不可读时，用封面文件的时间做兜底命名依据。"""
    return v.name
