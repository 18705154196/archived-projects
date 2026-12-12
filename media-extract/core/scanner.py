# -*- coding: utf-8 -*-
"""目录扫描：遍历指定根，产出候选媒体文件。

安全约束（本机特有，勿删）：
  - 跳过 EDR 诱饵文件（根目录 `!!!` 开头，aES 勒索防护探针，任何读写都会被判定为加密行为）
  - 跳过系统目录与回收站
  - 跳过本程序自身的输出目录，避免递归自噬
"""
import os
import string

IMG_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff",
           ".heic", ".heif", ".avif", ".ico", ".jfif", ".jpe", ".tga", ".jxl"}
VID_EXT = {".mp4", ".avi", ".mkv", ".wmv", ".mov", ".flv", ".rmvb", ".rm",
           ".m4v", ".mpg", ".mpeg", ".ts", ".webm", ".3gp", ".vob", ".asf", ".f4v"}
# 压缩包：里面的内容本程序看不到，需要先用解压工具摊开再扫
ARCHIVE_EXT = {".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".iso",
               ".cab", ".arj", ".lzh", ".z01", ".001"}

SKIP_DIR_NAMES = {
    "$recycle.bin", "system volume information", "$windows.~bt", "$windows.~ws",
    "recovery", "windows", "program files", "program files (x86)", "programdata",
    "appdata", "node_modules", ".git", "__pycache__", "winsxs", "installer",
    "$sysreset", "config.msi", "perflogs", "msocache",
}


def list_drives():
    """枚举可用盘符及容量。"""
    out = []
    for letter in string.ascii_uppercase:
        root = f"{letter}:\\"
        if not os.path.exists(root):
            continue
        try:
            import ctypes
            free = ctypes.c_ulonglong(0)
            total = ctypes.c_ulonglong(0)
            ctypes.windll.kernel32.GetDiskFreeSpaceExW(
                ctypes.c_wchar_p(root), None,
                ctypes.byref(total), ctypes.byref(free))
            out.append({"drive": letter, "root": root,
                        "total_gb": round(total.value / 2**30, 1),
                        "free_gb": round(free.value / 2**30, 1)})
        except Exception:
            out.append({"drive": letter, "root": root,
                        "total_gb": 0, "free_gb": 0})
    return out


def walk_archives(roots, skip_paths=()):
    """单独统计压缩包：这些内容本程序看不进去，必须先用解压工具摊开。"""
    skip_norm = {os.path.normcase(os.path.abspath(p).rstrip("\\")) for p in skip_paths}
    seen_dirs = set()
    for root in roots:
        root = os.path.abspath(root)
        stack = [root]
        while stack:
            cur = stack.pop()
            key = os.path.normcase(cur)
            if key in seen_dirs:
                continue
            seen_dirs.add(key)
            try:
                with os.scandir(cur) as it:
                    for e in it:
                        try:
                            low = e.name.lower()
                            if low.startswith("!!!"):
                                continue
                            if e.is_dir(follow_symlinks=False):
                                if low in SKIP_DIR_NAMES:
                                    continue
                                full = os.path.normcase(e.path)
                                if any(full == s or full.startswith(s + os.sep)
                                       for s in skip_norm):
                                    continue
                                stack.append(e.path)
                            elif os.path.splitext(low)[1] in ARCHIVE_EXT:
                                st = e.stat(follow_symlinks=False)
                                yield e.path, st.st_size
                        except (PermissionError, OSError):
                            continue
            except (PermissionError, OSError):
                continue


def walk(roots, skip_paths=(), on_progress=None):
    """遍历多个根目录，产出 (path, kind, size, mtime)。

    skip_paths: 需要整棵跳过的绝对路径（输出目录、程序目录）
    """
    skip_norm = {os.path.normcase(os.path.abspath(p).rstrip("\\")) for p in skip_paths}
    seen_dirs = set()
    n_dir = 0
    for root in roots:
        root = os.path.abspath(root)
        stack = [root]
        while stack:
            cur = stack.pop()
            key = os.path.normcase(cur)
            if key in seen_dirs:
                continue
            seen_dirs.add(key)
            try:
                with os.scandir(cur) as it:
                    for e in it:
                        try:
                            name = e.name
                            low = name.lower()
                            # EDR 诱饵文件，绝对不碰
                            if low.startswith("!!!"):
                                continue
                            if e.is_dir(follow_symlinks=False):
                                if low in SKIP_DIR_NAMES:
                                    continue
                                full = os.path.normcase(e.path)
                                if any(full == s or full.startswith(s + os.sep)
                                       for s in skip_norm):
                                    continue
                                stack.append(e.path)
                                n_dir += 1
                                if on_progress and n_dir % 500 == 0:
                                    on_progress(n_dir, 0)
                            else:
                                ext = os.path.splitext(low)[1]
                                if ext in IMG_EXT:
                                    st = e.stat(follow_symlinks=False)
                                    yield e.path, "image", st.st_size, st.st_mtime
                                elif ext in VID_EXT:
                                    st = e.stat(follow_symlinks=False)
                                    yield e.path, "video", st.st_size, st.st_mtime
                        except (PermissionError, OSError):
                            continue
            except (PermissionError, OSError):
                continue
