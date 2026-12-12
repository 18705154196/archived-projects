# -*- coding: utf-8 -*-
"""程序身份识别：判断"这堆文件属于哪个软件"。

只靠文件名猜程序是没用的（两个版本的 setup.exe 长得一模一样）。
真正的身份藏在 PE 的版本资源里 —— ProductName / CompanyName / FileVersion。
这些字段由软件厂商在编译时写死，是最可靠的程序身份证。

Windows 提供 version.dll 的 VerQueryValue 系列 API 直接读取，纯标准库，
不用装 pefile，也不用起子进程（起子进程会触发一堆终端告警）。

三类判定：
  1. 这是不是一个程序目录？   -> 有主 exe 且能读出产品名
  2. 这是不是一个安装包？     -> NSIS / Inno Setup / MSI 特征串 + 体积
  3. 两个目录是不是同一个程序？ -> (公司, 产品) 相同；再看版本号和内容签名
"""
import ctypes
import ctypes.wintypes as wt
import os

from .util import long_path

_ver = None
if os.name == "nt":
    try:
        _ver = ctypes.WinDLL("version.dll")
    except OSError:
        _ver = None

# 安装包特征串（在文件首尾搜）。这两个是覆盖率最高的两个安装器。
_PKG_MARK = (b"NullsoftInst",                    # NSIS
             b"Inno Setup Setup Data",           # Inno Setup
             b"Inno Setup Ldr",                  # Inno Setup 引导
             b"WixBundle",                       # WiX Burn
             b"InstallShield")                   # InstallShield

_PKG_NAME_HINT = ("setup", "install", "安装", "installer", "_setup",
                  "uninst", "install_", "-setup")


def read_version_info(path):
    """读 PE 版本资源，返回 dict（可能为空）。

    键：product / company / version / descr / original
    """
    empty = {}
    if _ver is None:
        return empty
    try:
        p = long_path(path)
        size = _ver.GetFileVersionInfoSizeW(ctypes.c_wchar_p(p), None)
        if not size:
            return empty
        buf = ctypes.create_string_buffer(size)
        if not _ver.GetFileVersionInfoW(ctypes.c_wchar_p(p), 0, size, buf):
            return empty

        ptr = ctypes.c_void_p()
        ln = ctypes.c_uint()
        pairs = []
        if _ver.VerQueryValueW(buf, ctypes.c_wchar_p("\\VarFileInfo\\Translation"),
                               ctypes.byref(ptr), ctypes.byref(ln)):
            n = ln.value // 4
            if n > 0 and ptr.value:
                arr = (ctypes.c_ushort * (n * 2)).from_address(ptr.value)
                pairs = [(arr[i * 2], arr[i * 2 + 1]) for i in range(n)]
        if not pairs:
            pairs = [(0x0409, 0x04B0), (0x0804, 0x04B0)]

        def q(lang, cp, field):
            sub = "\\StringFileInfo\\%04x%04x\\%s" % (lang, cp, field)
            pp = ctypes.c_void_p()
            ll = ctypes.c_uint()
            if _ver.VerQueryValueW(buf, ctypes.c_wchar_p(sub),
                                   ctypes.byref(pp), ctypes.byref(ll)):
                if pp.value and ll.value:
                    try:
                        return ctypes.wstring_at(pp.value).strip()
                    except Exception:
                        return ""
            return ""

        out = {}
        fields = {"product": "ProductName", "company": "CompanyName",
                  "version": "ProductVersion", "descr": "FileDescription",
                  "original": "OriginalFilename"}
        for key, api in fields.items():
            val = ""
            for lang, cp in pairs:
                val = q(lang, cp, api)
                if val:
                    break
            out[key] = val
        if not out.get("version"):
            for lang, cp in pairs:
                v = q(lang, cp, "FileVersion")
                if v:
                    out["version"] = v
                    break
        if not any(out.values()):
            return empty
        return out
    except Exception:
        return empty


def detect_installer(path, size):
    """判断一个可执行文件是不是安装包。返回 (bool, 依据)。"""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".msi":
        return True, "MSI 安装包"
    if ext not in (".exe", ""):
        return False, ""
    name = os.path.basename(path).lower()
    hint = any(h in name for h in _PKG_NAME_HINT)

    marks = []
    try:
        with open(long_path(path), "rb") as f:
            head = f.read(260 * 1024)
            for m in _PKG_MARK:
                if m in head:
                    marks.append(m)
            if size > 1024 * 1024 and not marks:
                # NSIS 的特征串通常压在文件尾部
                f.seek(max(0, size - 1200 * 1024))
                tail = f.read()
                for m in _PKG_MARK:
                    if m in tail:
                        marks.append(m)
    except OSError:
        pass

    if marks:
        word = marks[0].decode("ascii", "ignore")
        if "Nullsoft" in word:
            return True, "NSIS 安装包"
        if "Inno" in word:
            return True, "Inno Setup 安装包"
        if "Wix" in word:
            return True, "WiX 安装包"
        if "InstallShield" in word:
            return True, "InstallShield 安装包"
        return True, "安装包（特征串）"
    if hint and size >= 512 * 1024:
        return True, "文件名像安装包且体积较大"
    return False, ""


def _is_exe(name):
    return name.lower().endswith((".exe", ".com"))


def pick_main_exe(exe_paths):
    """从目录里的 exe 中挑出"主程序"。

    优先级：有产品名描述 > 不在 uninstall/i18n 之类辅助目录 > 体积大。
    """
    best = None
    best_score = None
    for p in exe_paths:
        name = os.path.basename(p).lower()
        score = 0
        if any(k in name for k in ("uninst", "setup", "update", "helper",
                                   "crash", "report", "vcredist", "dxsetup")):
            score -= 100
        try:
            size = os.path.getsize(long_path(p))
        except OSError:
            size = 0
        score += min(size / (1024 * 1024), 200)
        if best_score is None or score > best_score:
            best_score = score
            best = p
    return best


class ProgInfo(object):
    """一个目录的程序身份。"""

    __slots__ = ("dir", "exe", "product", "company", "version", "descr",
                 "is_pkg", "pkg_reason", "files", "size", "score")

    def __init__(self, d):
        self.dir = d
        self.exe = ""
        self.product = ""
        self.company = ""
        self.version = ""
        self.descr = ""
        self.is_pkg = False
        self.pkg_reason = ""
        self.files = 0
        self.size = 0
        self.score = 0

    @property
    def name(self):
        return self.product or self.descr or (
            os.path.splitext(os.path.basename(self.exe))[0]
            if self.exe else os.path.basename(self.dir))

    @property
    def key(self):
        """同一程序的身份键。公司 + 产品（版本号不进键，多版本才能聚到一起）。"""
        comp = (self.company or "").strip().lower()
        prod = (self.name or "").strip().lower()
        return "%s|%s" % (comp, prod)

    def to_dict(self):
        return {
            "dir": self.dir,
            "exe": self.exe,
            "product": self.name,
            "company": self.company,
            "version": self.version,
            "descr": self.descr,
            "is_pkg": self.is_pkg,
            "pkg_reason": self.pkg_reason,
            "files": self.files,
            "size": self.size,
        }


def identify_dir(dir_path, exe_names, lib=None, serial=None, log=None):
    """识别一个目录，返回 ProgInfo 或 None。

    exe_names 是该目录下的 .exe 文件名列表（非递归）。
    """
    exes = [n for n in exe_names if _is_exe(n)]
    if not exes:
        return None
    paths = [os.path.join(dir_path, n) for n in exes]
    main = pick_main_exe(paths)
    if not main:
        return None

    info = None
    if lib is not None and serial:
        try:
            st = os.stat(long_path(main))
            info = lib.get_exeinfo(serial, main, st.st_size, st.st_mtime)
        except OSError:
            info = None
    if info is None:
        info = read_version_info(main)
        if lib is not None and serial:
            try:
                st = os.stat(long_path(main))
                lib.put_exeinfo(serial, main, st.st_size, st.st_mtime, info)
            except OSError:
                pass

    pi = ProgInfo(dir_path)
    pi.exe = main
    pi.product = info.get("product", "")
    pi.company = info.get("company", "")
    pi.version = info.get("version", "")
    pi.descr = info.get("descr", "")

    # 安装包判定：目录里唯一的 exe 且像安装包
    try:
        size = os.path.getsize(long_path(main))
    except OSError:
        size = 0
    if len(exes) == 1:
        yes, why = detect_installer(main, size)
        pi.is_pkg = yes
        pi.pkg_reason = why
    return pi
