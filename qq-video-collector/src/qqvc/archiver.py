"""归档：决定落盘路径、安全复制、命名。"""
from __future__ import annotations

import os
import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .config import Config
from .scanner import VideoFile

_INVALID = '<>:"/\\|?*'


def safe_name(s: str, maxlen: int = 80) -> str:
    """把任意字符串变成合法的 Windows 文件名片段。"""
    s = "".join("_" if c in _INVALID else c for c in s)
    s = s.strip().strip(".")
    if not s:
        s = "unnamed"
    return s[:maxlen]


def human_size(n: float) -> str:
    """把字节数格式化成易读字符串。"""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}PB"


@dataclass
class Target:
    video: Path
    cover: Path | None
    folder: Path


class Archiver:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.out = cfg.output_dir
        self.out.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    def folder_for(self, v: VideoFile, group: str | None) -> Path:
        mode = self.cfg.organize
        if mode == "flat":
            base = self.out
        elif mode == "by_date":
            base = self.out / datetime.fromtimestamp(v.mtime).strftime("%Y-%m-%d")
        else:  # by_group
            gname = safe_name(group or "_未分组")
            base = self.out / gname
        if self.cfg.date_folders and mode != "by_date":
            base = base / datetime.fromtimestamp(v.mtime).strftime("%Y-%m-%d")
        return base

    def build_target(self, v: VideoFile, group: str | None, taken: set[str]) -> Target:
        folder = self.folder_for(v, group)
        folder.mkdir(parents=True, exist_ok=True)

        ts = datetime.fromtimestamp(v.mtime).strftime("%Y%m%d_%H%M%S")
        group_prefix = ""
        if group and self.cfg.organize != "by_group":
            group_prefix = safe_name(group, 20) + "_"

        base = f"{ts}_{group_prefix}{v.ext.lstrip('.').upper()}_{v.name[-8:]}"
        stem = base
        i = 2
        while (folder / f"{stem}{v.ext}").exists() or stem in taken:
            stem = f"{base}_{i}"
            i += 1
        taken.add(stem)
        return Target(
            video=folder / f"{stem}{v.ext}",
            cover=folder / f"{stem}.png" if v.cover else None,
            folder=folder,
        )

    # ------------------------------------------------------------------
    def proto_target(self, group: str, date: str, taken: set[str], ext: str,
                     orig_name: str | None = None) -> Path:
        """协议端下载文件专用落盘路径：output/协议端/<群>/<日期>/<原始名>.ext

        orig_name 通常是 QQ 的视频 fid（如 8b9fbc72....mp4），去掉扩展名后作为主名，
        便于与 QQ 缓存目录里的文件对应；同名时追加 _2/_3 序号。
        """
        folder = self.out / "协议端" / safe_name(group) / date
        folder.mkdir(parents=True, exist_ok=True)
        ext = ext or ".mp4"
        base = "vid"
        if orig_name:
            stem = safe_name(orig_name)
            stem = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", stem).strip() or base
            # 截到合理长度，避免 Windows 路径过长
            if len(stem) > 60:
                stem = stem[:60]
        else:
            stem = base
        orig = stem
        i = 2
        while (folder / f"{stem}{ext}").exists() or stem in taken:
            stem = f"{orig}_{i}"
            i += 1
        taken.add(stem)
        return folder / f"{stem}{ext}"

    # ------------------------------------------------------------------
    def copy(self, v: VideoFile, t: Target) -> bool:
        """复制（或移动）文件，带重试和大小校验。"""
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                self._copy_one(v.path, t.video)
                if v.cover and t.cover:
                    try:
                        self._copy_one(v.cover, t.cover)
                    except OSError:
                        pass  # 封面失败不影响主文件
                if not self.cfg.move_instead_of_copy:
                    return True
                # 移动模式：确认目标完整后再删源
                if t.video.stat().st_size == v.size:
                    try:
                        v.path.unlink()
                        if v.cover:
                            v.cover.unlink(missing_ok=True)
                    except OSError:
                        pass
                return True
            except OSError as e:
                last_err = e
                time.sleep(0.6 * (attempt + 1))
        raise OSError(f"复制失败: {v.path} -> {t.video}: {last_err}")

    @staticmethod
    def _copy_one(src: Path, dst: Path) -> None:
        # 先写临时名再改名：即使被中断也不会留下“看起来完整”的半截文件
        tmp = dst.with_name(dst.name + ".qqvc-tmp")
        with src.open("rb") as fi, tmp.open("wb") as fo:
            shutil.copyfileobj(fi, fo, length=1 << 20)
        src_size = src.stat().st_size
        if tmp.stat().st_size != src_size:
            tmp.unlink(missing_ok=True)
            raise OSError(f"大小校验失败 {src.name}: {tmp.stat().st_size} != {src_size}")
        os.replace(tmp, dst)


def free_space_gb(path: Path) -> float:
    try:
        return shutil.disk_usage(str(path)).free / (1024 ** 3)
    except OSError:
        return -1.0
