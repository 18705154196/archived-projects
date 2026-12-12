# -*- coding: utf-8 -*-
"""通用工具：Windows 长路径、卷身份识别、路径规范化、格式化。

卷身份用卷序列号（GetVolumeInformationW）而不是盘符——用户换盘符、插拔新盘时
身份不变，这是"插上新盘也能做增量检测"的基础。
"""
import os
import ctypes
import ctypes.wintypes as wt
import queue
import threading
import time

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


def strip_long(p):
    """去掉 long_path 加的 \\\\?\\ 前缀，还原成用户看得懂的路径。

    ★ 必须成对使用：os.scandir/os.walk 走 long_path 才能进 >260 字符的深层
      目录，但它们返回的路径自带前缀。带前缀的路径和库里的原始路径对不上
      （比较时用 normcase），会导致"整目录删除把所有文件误判成夹带文件"、
      "结果集里的文件点位置说找不到"这类怪事。
    """
    if not p:
        return p
    if p.startswith("\\\\?\\UNC\\"):
        return "\\\\" + p[8:]
    if p.startswith("\\\\?\\"):
        return p[4:]
    return p


def is_drive_root(p):
    """E:\\ / E: 这类盘根本身。"""
    n = os.path.normcase(os.path.normpath(str(p or "")))
    return len(n.rstrip("\\")) == 2 and n[1] == ":"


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


# ---------------------------------------------------------------- 并发/缓存


def parallel_map(items, fn, workers=2, stop=None, on_done=None):
    """共享队列并行执行：谁空谁抢下一个。

    ★ 为什么不能按连续切段分给线程：切段分配下，某一段里大文件扎堆的话，
      那个线程要一个人收尾到底，其余线程早早退出干等。实测扫大视频库时
      3 个线程全部空转，只剩 1 个线程在爬剩下的 2TB —— 进度条看着像卡死。
      scanner 和 crossmatch 以前各自实现了一份，crossmatch 那份还是切段的，
      这里统一成一份，避免改一处漏一处。

    返回实际执行成功的条数（fn 抛异常的算失败，但不影响其它项）。
    """
    items = list(items or ())
    total = len(items)
    if not total:
        return 0
    q = queue.Queue()
    for it in items:
        q.put(it)
    n = max(1, min(int(workers or 1), total))
    done = [0]
    lock = threading.Lock()

    def run():
        while True:
            if stop is not None and stop.is_set():
                return
            try:
                it = q.get_nowait()
            except queue.Empty:
                return
            try:
                fn(it)
            except Exception:
                pass
            d = 0
            with lock:
                done[0] += 1
                d = done[0]
            if on_done:
                try:
                    on_done(d, total)
                except Exception:
                    pass

    threads = [threading.Thread(target=run, daemon=True) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return done[0]


class DriveReadyCache(object):
    """"这个盘符此刻在不在"的短时缓存。

    ★ 一次 /api/results 会对成千上万个文件问同一个问题。不缓存的话每个文件
      一次 os.path.exists，离线盘（移动硬盘没插）每次都要走一遍失败路径，
      结果接口能慢到十几秒。TTL 很短（3 秒），插拔盘后马上能反映出来。
    """

    def __init__(self, ttl=3.0):
        self.ttl = ttl
        self._map = {}
        self._lock = threading.Lock()

    def ready(self, path):
        d = str(path or "")[:2].upper()
        if len(d) != 2 or d[1] != ":":
            return True          # UNC / 相对路径：不归这里管，别拦
        now = time.time()
        with self._lock:
            hit = self._map.get(d)
            if hit is not None and now - hit[1] < self.ttl:
                return hit[0]
        try:
            v = os.path.exists(d + "\\")
        except OSError:
            v = False
        with self._lock:
            self._map[d] = (v, now)
        return v

    def invalidate(self):
        with self._lock:
            self._map.clear()


DRIVE_READY = DriveReadyCache(3.0)

_SNAP = {"t": 0.0, "v": None}
_SNAP_LOCK = threading.Lock()


def disk_snapshot(max_age=5.0):
    """一次拿全所有盘的信息：盘符/卷标/剩余空间 + 介质类型 + 物理盘号 +
    建议并发数。

    ★ /api/state 会被界面反复调用，而 disk_kind/disk_number 每个盘都要
      CreateFile 打开卷再发 IOCTL —— 5 块盘一次就是 20+ 次句柄操作，
      扫描正在读盘时还会互相抢。这里整体缓存几秒，插拔盘后点「刷新磁盘」
      会带 fresh=1 强制绕过。
    """
    now = time.time()
    with _SNAP_LOCK:
        if _SNAP["v"] is not None and now - _SNAP["t"] < max_age:
            return _SNAP["v"]
    drives = list_drives()
    media, disks = {}, {}
    for d in drives:
        ch = (d.get("root") or "C")[0].upper()
        media[ch] = disk_kind(ch)
        dn = disk_number(ch)
        if dn is not None:
            disks[ch] = dn
    try:
        rec = recommend_workers([d.get("root", "") for d in drives],
                                kinds=media, disks=disks)
    except Exception:
        rec = 6
    v = {"drives": drives, "media": media, "disks": disks, "recommend": rec}
    with _SNAP_LOCK:
        _SNAP["t"] = now
        _SNAP["v"] = v
    return v


def disk_snapshot_reset():
    """强制下次 disk_snapshot() 重新探测（用户点「刷新磁盘」时用）。"""
    with _SNAP_LOCK:
        _SNAP["t"] = 0.0
        _SNAP["v"] = None
    DRIVE_READY.invalidate()


# ---------------------------------------------------------------- 格式化

def human_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return "%.1f %s" % (n, unit) if unit != "B" else "%d B" % n
        n /= 1024.0
    return "%.1f TB" % n


def human_time(ts):
    """时间戳转字符串。**绝不能抛异常** —— 它被 /api/results 逐文件调用，
    一条坏记录就会让整个结果接口崩掉、界面上一个结果都显示不出来。

    实测踩过：E 盘有 11 个压缩包解出来的文件 mtime = -28800（打包机的时区
    偏移被当成时间戳存了下来），Windows 的 time.localtime(-28800) 直接
    OSError: [Errno 22] Invalid argument。
    """
    if not ts:
        return "-"
    import time
    try:
        ts = float(ts)
    except (TypeError, ValueError):
        return "-"
    # 1970 之前 / 2100 之后的都当"未知"：这种值多半是打包或搬运时写坏的，
    # 显示出来也没有意义，还会让 localtime 在 Windows 上直接报错。
    if ts <= 0 or ts > 4102444800:
        return "-"
    try:
        lt = time.localtime(ts)
    except (OSError, OverflowError, ValueError):
        return "-"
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


_STORAGE_DEVICE_PROPERTY = 0
_BUS_USB = 7          # STORAGE_BUS_TYPE: BusTypeUsb
_BUS_NVME = 17


class _STORAGE_DEVICE_DESCRIPTOR(ctypes.Structure):
    _fields_ = [("Version", wt.DWORD),
                ("Size", wt.DWORD),
                ("DeviceType", ctypes.c_ubyte),
                ("DeviceTypeModifier", ctypes.c_ubyte),
                ("RemovableMedia", ctypes.c_ubyte),
                ("CommandQueueing", ctypes.c_ubyte),
                ("VendorIdOffset", wt.DWORD),
                ("ProductIdOffset", wt.DWORD),
                ("ProductRevisionOffset", wt.DWORD),
                ("SerialNumberOffset", wt.DWORD),
                ("BusType", wt.DWORD),
                ("RawPropertiesLength", wt.DWORD)]


def disk_bus(letter):
    """返回盘符所在设备的总线类型（STORAGE_BUS_TYPE 数值），取不到返回 None。

    ★ 为什么需要它：USB 外置盒（JMicro、ASM1153 这类桥接芯片）对
      StorageDeviceSeekPenaltyProperty 往往直接返回失败，disk_is_ssd()
      于是得到 None —— 被当成"判断不出"按 6 线程算。实测一块 9.1TB USB
      机械盘在 16 线程下：活动时间 100%、读取只有 725KB/s、队列 15、
      平均延迟 25ms。瓶颈不在磁头而在 USB 桥的 IOPS 和 UASP 队列深度，
      多开线程只会把队列堵死。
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
        q = _STORAGE_PROPERTY_QUERY()
        q.PropertyId = _STORAGE_DEVICE_PROPERTY
        q.QueryType = 0
        d = _STORAGE_DEVICE_DESCRIPTOR()
        returned = wt.DWORD(0)
        ok = k32.DeviceIoControl(handle, _IOCTL_STORAGE_QUERY_PROPERTY,
                                 ctypes.byref(q), ctypes.sizeof(q),
                                 ctypes.byref(d), ctypes.sizeof(d),
                                 ctypes.byref(returned), None)
        if not ok or returned.value < 28:
            return None
        return int(d.BusType)
    except Exception:
        return None
    finally:
        k32.CloseHandle(handle)


def disk_kind(letter):
    """盘的介质类型：'usb' / 'ssd' / 'hdd' / '?'（判断不出）。

    USB 优先于 SSD/HDD 判定：外置盒里就算插的是固态，桥接芯片和
    UASP 队列深度仍是瓶颈，并发策略按 USB 走。
    """
    bus = disk_bus(letter)
    if bus == _BUS_USB:
        return "usb"
    ssd = disk_is_ssd(letter)
    if ssd is True:
        return "ssd"
    if ssd is False:
        return "hdd"
    return "?"


# 每块盘"能喂饱它"的并发数。数值来自实测：
#   SSD 8（无寻道，吃满多核）
#   HDD 6（寻道受限，再多只是排队）
#   USB 3（桥接芯片 IOPS 低、UASP 队列浅，实测 16 线程只有 0.7MB/s）
#   ?   4（判断不出时保守取中）
WORKERS_BY_KIND = {"ssd": 8, "hdd": 6, "usb": 3, "?": 4}


def recommend_workers(roots, kinds=None, disks=None):
    """建议的哈希并发线程数。

    ★ v2.0.13 改了算法：以前是"各盘相加再压到 CPU 核数"，5 块盘相加 30 →
      取 16。但哈希任务是**一条全局队列**、且同一目录的文件在队列里是连着的，
      16 个线程实际会全压在同一块盘上 —— 于是那块 USB 机械盘被 16 路随机读
      打穿（活动 100%、吞吐 0.7MB/s、队列 15），另外几块盘闲着。
      现在改成按**最弱的那块盘**取值：并发永远不超过最慢盘能承受的量，
      多盘时任务自然会在盘之间轮转，谁也不会被堵死。

    kinds / disks: 已经探测好的 {盘符: 介质} / {盘符: 物理盘号}。
      传了就不再重复 CreateFile 探测（/api/state 用 disk_snapshot 一次拿全）。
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
    for ch in sorted(set(letters)):
        if disks is not None:
            dn = disks.get(ch)
        else:
            dn = disk_number(ch)
        key = ("disk", dn) if dn is not None else ("letter", ch)
        if kinds is not None:
            kind = kinds.get(ch) or "?"
        else:
            kind = disk_kind(ch)
        prev = by_disk.get(key)
        # 同一块盘取"最能限制并发"的判定：usb > hdd > ? > ssd
        rank = {"usb": 0, "hdd": 1, "?": 2, "ssd": 3}
        if prev is None or rank.get(kind, 2) < rank.get(prev, 2):
            by_disk[key] = kind
    weights = [WORKERS_BY_KIND.get(k, 4) for k in by_disk.values()] or [6]
    return max(2, min(cpus, min(weights)))
