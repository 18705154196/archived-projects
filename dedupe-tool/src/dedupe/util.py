# -*- coding: utf-8 -*-
"""通用工具：Windows 长路径、卷身份识别、路径规范化、格式化。

卷身份用卷序列号（GetVolumeInformationW）而不是盘符——用户换盘符、插拔新盘时
身份不变，这是"插上新盘也能做增量检测"的基础。
"""
import os
import ctypes
import ctypes.wintypes as wt

# ---------------------------------------------------------------- 路径


def long_path(p):
    """加 \\\\?\\ 前缀，绕开 Win32 260 字符路径限制（扫描深层目录必需）。"""
    if os.name != "nt":
        return p
    p = os.path.abspath(p)
    if p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


def norm_key(p):
    """用于比较/索引的规范化路径：统一分隔符 + 小写。"""
    return os.path.abspath(p).replace("/", "\\").lower()


def drive_of(p):
    p = os.path.abspath(p)
    if len(p) >= 2 and p[1] == ":":
        return p[:2].upper()
    return ""


def volume_root(path):
    """取路径所属的卷根（"D:\\"）。

    GetVolumeInformationW 只接受卷根路径，传子目录会直接失败返回 0，
    所以必须先归约到盘符根。
    """
    p = os.path.abspath(path)
    d = drive_of(p)
    if d:
        return d + "\\"
    if p.startswith("\\\\"):
        parts = p.split("\\")
        return "\\\\" + parts[2] + "\\" if len(parts) > 2 else p
    return os.path.abspath(os.sep) + "\\"


# ---------------------------------------------------------------- 卷身份

_kernel32 = ctypes.windll.kernel32 if os.name == "nt" else None


def volume_id(root):
    """返回 (卷序列号hex, 卷标, 文件系统) 。失败返回 (None, None, None)。

    卷序列号是物理磁盘的身份证：同一块盘插到不同盘符，序列号不变。
    """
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
    """列出本机所有可用盘符，带类型/卷标/剩余空间。"""
    out = []
    if os.name != "nt":
        for d in sorted(os.listdir("/")):
            if len(d) == 1 and d.isalpha():
                out.append({"root": d + ":\\", "type": "硬盘", "label": "",
                            "free": 0, "total": 0, "serial": None})
        return out
    mask = _kernel32.GetLogicalDrives()
    for i in range(26):
        if not (mask >> i) & 1:
            continue
        root = "%s:\\" % chr(65 + i)
        try:
            dtype = _DRIVE_TYPES.get(_kernel32.GetDriveTypeW(ctypes.c_wchar_p(root)), "未知")
        except Exception:
            dtype = "未知"
        serial, label, fstype = volume_id(root)
        free = total = 0
        try:
            fs = ctypes.windll.kernel32.GetDiskFreeSpaceExW(
                ctypes.c_wchar_p(root), ctypes.byref(ctypes.c_ulonglong()),
                ctypes.byref(ctypes.c_ulonglong()),
                ctypes.byref(ctypes.c_ulonglong()))
            if fs:
                a = ctypes.c_ulonglong()
                b = ctypes.c_ulonglong()
                c = ctypes.c_ulonglong()
                _kernel32.GetDiskFreeSpaceExW(ctypes.c_wchar_p(root),
                                             ctypes.byref(a), ctypes.byref(b), ctypes.byref(c))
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
        if _kernel32.GetDiskFreeSpaceExW(ctypes.c_wchar_p(root),
                                         ctypes.byref(a), ctypes.byref(b),
                                         ctypes.byref(c)):
            return a.value
    except Exception:
        pass
    return 0


# ---------------------------------------------------------------- 格式化

def human_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return "%.1f %s" % (n, unit) if unit != "B" else "%d B" % n
        n /= 1024.0
    return "%.1f TB" % n


def human_time(ts):
    if not ts:
        return "-"
    import time
    lt = time.localtime(ts)
    return time.strftime("%Y-%m-%d %H:%M:%S", lt)


def safe_filename(name, maxlen=120):
    """把任意文件名转成可安全用于目录名的字符串。"""
    bad = '<>:"/\\|?*\0'
    out = []
    for ch in name:
        out.append("_" if ch in bad or ord(ch) < 32 else ch)
    s = "".join(out).strip(" .")
    if not s:
        s = "_"
    if len(s) > maxlen:
        s = s[:maxlen]
    return s


# ------------------------------------------------------------ 硬件探测

_IOCTL_STORAGE_QUERY_PROPERTY = 0x2D1400
_StorageDeviceSeekPenaltyProperty = 7


class _STORAGE_PROPERTY_QUERY(ctypes.Structure):
    _fields_ = [("PropertyId", ctypes.c_ulong),
                ("QueryType", ctypes.c_ulong),
                ("AdditionalParameters", ctypes.c_ubyte * 4)]


class _DEVICE_SEEK_PENALTY_DESCRIPTOR(ctypes.Structure):
    _fields_ = [("Version", wt.DWORD),
                ("Size", wt.DWORD),
                ("IncursSeekPenalty", ctypes.c_ubyte)]


def disk_is_ssd(letter):
    """判断某个盘是固态还是机械：True=SSD，False=机械，None=没法判断。

    用 IOCTL_STORAGE_QUERY_PROPERTY + StorageDeviceSeekPenaltyProperty，
    这是 Windows 自己判断"随机读要不要付寻道代价"的接口。判断它有用是因为
    哈希的并发线程数该跟磁盘类型挂钩：机械盘随机读多了只会在磁头上来回跑，
    固态盘则越多越好、CPU 才吃得满。
    """
    if os.name != "nt":
        return None
    letter = (letter or "C").rstrip(":\\/")[:1] or "C"
    k32 = ctypes.windll.kernel32
    handle = k32.CreateFileW("\\\\.\\%s:" % letter, 0,
                             0x1 | 0x2, None, 3, 0, None)   # OPEN_EXISTING
    if handle is None or handle == -1:
        return None
    try:
        q = _STORAGE_PROPERTY_QUERY()
        q.PropertyId = _StorageDeviceSeekPenaltyProperty
        q.QueryType = 0                     # PropertyStandardQuery
        d = _DEVICE_SEEK_PENALTY_DESCRIPTOR()
        returned = wt.DWORD(0)
        ok = k32.DeviceIoControl(handle, _IOCTL_STORAGE_QUERY_PROPERTY,
                                 ctypes.byref(q), ctypes.sizeof(q),
                                 ctypes.byref(d), ctypes.sizeof(d),
                                 ctypes.byref(returned), None)
        if not ok:
            return None
        return not bool(d.IncursSeekPenalty)
    except Exception:
        return None
    finally:
        k32.CloseHandle(handle)


_IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS = 0x00560000


class _DISK_EXTENT(ctypes.Structure):
    _fields_ = [("DiskNumber", wt.DWORD),
                ("StartingOffset", ctypes.c_longlong),
                ("ExtentLength", ctypes.c_longlong)]


class _VOLUME_DISK_EXTENTS(ctypes.Structure):
    _fields_ = [("NumberOfDiskExtents", wt.DWORD),
                ("Extents", _DISK_EXTENT * 8)]


def disk_number(letter):
    """返回盘符所在的物理磁盘号（\\\\?\\PhysicalDriveN 的 N）。

    C: 和 D: 经常是同一块盘的两个分区 —— 按盘符数线程会把一块盘算成两块，
    开出两倍并发，反而把磁头/队列拖慢。
    """
    if os.name != "nt":
        return None
    letter = (letter or "C").rstrip(":\\/")[:1] or "C"
    k32 = ctypes.windll.kernel32
    handle = k32.CreateFileW("\\\\.\\%s:" % letter, 0, 0x1 | 0x2,
                             None, 3, 0, None)
    if handle is None or handle == -1:
        return None
    try:
        ext = _VOLUME_DISK_EXTENTS()
        returned = wt.DWORD(0)
        ok = k32.DeviceIoControl(handle, _IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS,
                                 None, 0, ctypes.byref(ext),
                                 ctypes.sizeof(ext),
                                 ctypes.byref(returned), None)
        if not ok or ext.NumberOfDiskExtents < 1:
            return None
        return int(ext.Extents[0].DiskNumber)
    except Exception:
        return None
    finally:
        k32.CloseHandle(handle)


def recommend_workers(roots):
    """按"几块物理盘 + 什么盘 + 多少核"给出建议的校验线程数。

    依据（在 12TB 机械盘上实测）：机械盘随机小读完全被寻道卡死，
    1 线程和 16 线程的吞吐都在 9~14 文件/秒，加线程纯属浪费内存和句柄；
    固态盘没有寻道代价，才吃得满多核。所以按物理盘分别计：
    机械盘 6 个、固态盘 8 个，再压在核数以内。
    """
    cpus = os.cpu_count() or 4
    letters = []
    for r in roots or []:
        r = str(r)
        if len(r) >= 2 and r[1] == ":":
            letters.append(r[0].upper())
    if not letters:
        letters = ["C"]
    by_disk = {}
    for i, ch in enumerate(sorted(set(letters))):
        dn = disk_number(ch)
        key = ("disk", dn) if dn is not None else ("letter", ch)
        ssd = disk_is_ssd(ch)
        # 同一块盘取"更像固态"的判断（同盘各分区类型一致，这里只是兜底）
        prev = by_disk.get(key)
        by_disk[key] = True if (prev is True or ssd is True) else (
            False if (prev is False or ssd is False) else None)
    total = sum(8 if v is True else 6 for v in by_disk.values())
    return max(2, min(cpus, total or 6))
