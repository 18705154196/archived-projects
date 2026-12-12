# -*- coding: utf-8 -*-
"""通用工具：Windows 长路径、卷身份、路径规范化、格式化。

沿用自 dedupe-tool（已实测验证），补充目录级判定需要的能力。
卷身份用卷序列号而非盘符 —— 换盘符、插拔都认得出来。
"""
import ctypes
import ctypes.wintypes as wt
import os
import time

# ---------------------------------------------------------------- 路径


def long_path(p):
    """加 \\\\?\\ 前缀，绕开 Win32 260 字符限制（深目录必需）。"""
    if os.name != "nt":
        return p
    p = os.path.abspath(p)
    if p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


def strip_long(p):
    """去掉 \\\\?\\ 前缀，用于展示。"""
    if p.startswith("\\\\?\\UNC\\"):
        return "\\\\" + p[8:]
    if p.startswith("\\\\?\\"):
        return p[4:]
    return p


def norm_key(p):
    """比较/索引用的规范路径：统一分隔符 + 小写 + 去尾斜杠。"""
    s = os.path.abspath(p).replace("/", "\\").lower()
    # 盘根 "D:\" 也要归一成 "d:"，否则 is_under(x, "D:\") 会把
    # "D:\" 再拼一个 "\" 变成 "d:\\" 而永远判 False（父子目录/父子扫描根
    # 的防护会整体失效）。与 dirtree._norm 的口径对齐。
    if len(s) > 2 and s.endswith("\\"):
        s = s.rstrip("\\")
    return s if s else "\\"


def drive_of(p):
    p = os.path.abspath(p)
    if len(p) >= 2 and p[1] == ":":
        return p[:2].upper()
    return ""


def volume_root(path):
    """取路径所属卷根（"D:\\"）。GetVolumeInformationW 只认卷根。"""
    p = os.path.abspath(path)
    d = drive_of(p)
    if d:
        return d + "\\"
    if p.startswith("\\\\"):
        parts = p.split("\\")
        return "\\\\" + parts[2] + "\\" if len(parts) > 2 else p
    return os.path.abspath(os.sep) + "\\"


def is_drive_root(p):
    """是不是盘根（D:\\），盘根本身不参与重复组/不允许删除。"""
    s = os.path.abspath(p)
    return len(s) <= 3 and s[1:3] in (":\\", ":/")


# GetDriveTypeW 返回值（沿用 Win32 语义）
DRIVE_UNKNOWN = 0
DRIVE_NO_ROOT = 1
DRIVE_REMOVABLE = 2
DRIVE_FIXED = 3
DRIVE_REMOTE = 4
DRIVE_CDROM = 5
DRIVE_RAMDISK = 6


def drive_type(p):
    """返回介质类型（DRIVE_FIXED / DRIVE_REMOVABLE / DRIVE_REMOTE / ...）。

    视频探针据此决定并发度（机械盘 1~2，SSD 4~6，ARCH §4.8），
    失败一律返回 DRIVE_UNKNOWN（调用方按最保守处理）。
    """
    try:
        if os.name != "nt":
            s = (p or "").replace("\\", "/")
            return DRIVE_REMOTE if s.startswith("//") else DRIVE_FIXED
        p = strip_long(p or "")
        if p.startswith("\\\\"):
            return DRIVE_REMOTE
        root = volume_root(p)
        t = _kernel32.GetDriveTypeW(ctypes.c_wchar_p(root))
        return int(t)
    except Exception:
        return DRIVE_UNKNOWN


def is_remote_path(p):
    """UNC / 映射网络盘 → True（PRD P1-4：可分析、不可处置）。"""
    if not p:
        return False
    s = strip_long(p)
    if s.startswith("\\\\") or p.startswith("\\\\"):
        return True
    if s.startswith("//"):
        return True
    return drive_type(s) == DRIVE_REMOTE


def split_name_ext(name):
    """切成 (stem, ext)：只切最后一个点，stem 保留原大小写。

    与 scanner.ext_of 的区别：ext_of 返回小写且用于分类，这里只做机械切分，
    扩展名原样返回（含点），大小写由调用方决定。
    """
    s = name or ""
    i = s.rfind(".")
    if i > 0:
        return s[:i], s[i:]
    return s, ""


def is_under(path, root):
    """path 是否在 root 之下（不含 root 本身）。"""
    a = norm_key(path)
    b = norm_key(root)
    return a != b and a.startswith(b + "\\")


def normalize_roots(roots):
    """去掉重复/互为父子的扫描根，只保留最上层。

    踩过的坑：同时勾了 D:\\ 和 D:\\照片 时，同一个文件会被遍历两次，
    在重复组里"自己和自己成组"，执行阶段可能把保留份也删掉。
    v2.3 起在这里统一收敛，保持输入顺序。
    """
    out = []
    for r in roots:
        if not r:
            continue
        n = norm_key(r)
        if any(n == norm_key(x) or is_under(n, x) for x in out):
            continue
        # 新根是已有根的父目录：移除旧的子根
        out = [x for x in out if not is_under(x, n)]
        out.append(r)
    return out


def path_depth(p):
    return norm_key(p).count("\\")


# ---------------------------------------------------------------- 卷身份

_kernel32 = ctypes.windll.kernel32 if os.name == "nt" else None


def volume_id(root):
    """返回 (卷序列号 hex, 卷标, 文件系统)；失败返回 (None, None, None)。"""
    if os.name != "nt":
        return ("inode", None, None)
    root = volume_root(root)
    if not root.endswith("\\"):
        root += "\\"
    buf = ctypes.create_unicode_buffer(1024)
    fsbuf = ctypes.create_unicode_buffer(1024)
    serial = ctypes.c_uint()
    maxcomp = ctypes.c_uint()
    flags = ctypes.c_uint()
    ok = _kernel32.GetVolumeInformationW(
        ctypes.c_wchar_p(root), buf, ctypes.c_uint(1024),
        ctypes.byref(serial), ctypes.byref(maxcomp), ctypes.byref(flags),
        fsbuf, ctypes.c_uint(1024))
    if not ok:
        return (None, None, None)
    return ("%08x" % serial.value, buf.value, fsbuf.value)


_DRIVE_TYPES = {0: "未知", 1: "无效", 2: "软盘", 3: "硬盘", 4: "网络",
                5: "光驱", 6: "可移动", 7: "只读"}


def list_drives():
    """列出本机可用盘符，带类型/卷标/空间。"""
    out = []
    if os.name != "nt":
        return out
    mask = _kernel32.GetLogicalDrives()
    for i in range(26):
        if not (mask >> i) & 1:
            continue
        root = "%s:\\" % chr(65 + i)
        try:
            dtype = _DRIVE_TYPES.get(
                _kernel32.GetDriveTypeW(ctypes.c_wchar_p(root)), "未知")
        except Exception:
            dtype = "未知"
        serial, label, fstype = volume_id(root)
        free = total = 0
        try:
            a = ctypes.c_ulonglong()
            b = ctypes.c_ulonglong()
            c = ctypes.c_ulonglong()
            if _kernel32.GetDiskFreeSpaceExW(
                    ctypes.c_wchar_p(root), ctypes.byref(a),
                    ctypes.byref(b), ctypes.byref(c)):
                free, total = a.value, b.value
        except Exception:
            pass
        out.append({"root": root, "type": dtype, "label": label or "",
                    "free": free, "total": total, "serial": serial,
                    "fstype": fstype or ""})
    return out


def free_space(root):
    if os.name != "nt":
        return 0
    try:
        a = ctypes.c_ulonglong()
        b = ctypes.c_ulonglong()
        c = ctypes.c_ulonglong()
        if _kernel32.GetDiskFreeSpaceExW(
                ctypes.c_wchar_p(root), ctypes.byref(a),
                ctypes.byref(b), ctypes.byref(c)):
            return a.value
    except Exception:
        pass
    return 0


# ---------------------------------------------------------------- 格式化

def human_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return "%d B" % n if unit == "B" else "%.1f %s" % (n, unit)
        n /= 1024.0
    return "%.1f TB" % n


def human_time(ts):
    """格式化时间戳；非法/越界值（如 -28800）返回 '-'，绝不抛异常。

    这是「视频图片去重工具」v2.0.16 踩过的坑：一个坏 mtime 让
    time.localtime 抛 OSError，整个结果接口 500、界面空白。
    """
    if not ts:
        return "-"
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
    except (OSError, ValueError, OverflowError, TypeError):
        return "-"


def safe_filename(name, maxlen=120):
    bad = '<>:"/\\|?*\0'
    out = ["_" if (ch in bad or ord(ch) < 32) else ch for ch in name]
    s = "".join(out).strip(" .")
    if not s:
        s = "_"
    return s[:maxlen]
