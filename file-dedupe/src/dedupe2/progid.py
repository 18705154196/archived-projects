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


# ---------------------------------------------------------------- v2.4 安装根
#
# 踩过的坑（v2.3 实扫）：Git 一个安装被拆成
#     git\  git\bin\  git\cmd\  git\mingw64\bin\  git\mingw64\libexec\git-core\
# 五个目录，每个都直接含 exe、都能读出同一份版本资源，于是各算一个"程序"，
# 界面上报出「Git x16」——用户根本不知道 16 指的是什么，更不敢点执行。
#
# 这里的做法：这些子目录名是安装布局的通用约定（FHS / MSVC / MinGW 都这么摆），
# 见到就往上归并一层，直到名字不再是布局名。归并后一个安装 = 一行。
INSTALL_SUBDIR = frozenset("""
bin bin32 bin64 cmd lib lib32 lib64 libexec share etc include sbin man
mingw32 mingw64 mingw usr x64 x86 x86_64 amd64 arm64 ia32 win32 win64
git-core dlls jre jdk sdk
plugins plugin extensions extension addons addon components component
modules module loaders loader
resources resource res assets static locale locales lang langs language
i18n scripts script venv
""".split())

# 这些词太常见（C:\PF\App、D:\tools、E:\build 都是人名随手起的目录名），
# 当布局名用会一路归到不该去的地方，交给 resolve_install_root 的校验去判。
WEAK_SUBDIR = {
    "nt": ("scripts",),
    "posix": ("scripts",),
}

# 归并最多上溯几层（防病态路径把整个盘当成一个安装）
INSTALL_MAX_UP = 5

# 这些目录是"多家共用"的容器，绝不能被当成某一个程序的安装根
SHARED_CONTAINERS = frozenset((
    "program files", "program files (x86)", "programdata", "users",
    "windows", "common files", "windowsapps", "documents and settings",
    "appdata", "local", "roaming", "documents", "desktop", "downloads",
))

# 长得像安装根的标志性子目录（至少命中一个才算）
_INSTALL_MARKERS = frozenset((
    "bin", "lib", "cmd", "mingw64", "mingw32", "usr", "libexec", "include",
    "etc", "share", "plugins", "sdk", "jre", "jdk", "dlls", "scripts",
))


def _base_name(p):
    return (p or "").rstrip("\\").rsplit("\\", 1)[-1].lower()


def _too_shallow(p):
    """盘根 / 系统级共用容器：归并到这一层就没有"安装"可言了。

    只拦**系统级**的那一层（C:\\Program Files），不能只看名字：
    AutoCAD 安装包里有个 "acad\\Program Files\\Root" 的模拟目录，按名字一刀切
    会把整个 Root 以下十几个组件全拦住，又变回一堆碎目录。
    """
    s = (p or "").rstrip("\\")
    if len(s) <= 2:
        return True
    if _base_name(s) not in SHARED_CONTAINERS:
        return False
    parent = s.rsplit("\\", 1)[0]
    return len(parent) <= 2 or parent.endswith(":")


# 用户自己的目录绝不是"程序安装位置"。
# 实扫踩过：桌面上放了一个 XiaoManPanel.exe，于是「C:\\Users\\Administrator\\Desktop」
# 被当成一份程序安装，界面上显示「XiaoManPanel x5」，其中一份是整个桌面 ——
# 用户勾选执行就是删桌面。
PERSONAL_DIRS = frozenset((
    "desktop", "documents", "downloads", "pictures", "music", "videos",
    "桌面", "文档", "下载", "图片", "音乐", "视频", "我的文档", "我的图片",
    "我的音乐", "我的视频", "onedrive", "dropbox", "百度网盘",
))

# 安装包/光盘镜像内部的结构目录：这里的"多份"是安装包自带的组件，
# 删了以后安装包就装不完整了，只能当清单看。
MIRROR_HINTS = ("\\support\\", "\\redist\\", "\\installers\\", "\\setup\\",
                "\\安装包\\", "\\dvd\\", "\\iso\\", "\\crack\\",
                "\\注册机\\", "\\keygen\\", "\\patch\\")


def is_personal_dir(path):
    s = (path or "").rstrip("\\")
    if _base_name(s) in PERSONAL_DIRS:
        return True
    parent = s.rsplit("\\", 1)[0]
    return _base_name(parent) == "users"


def is_pkg_mirror(path):
    low = ("\\" + str(path or "").lower().replace("/", "\\") + "\\")
    return any(h in low for h in MIRROR_HINTS)


# 依赖库 / 备份 / 缓存目录：里面的"程序"是库自带的工具，不是软件安装。
# 实扫踩过：site-packages\torch 目录里有 protoc.exe（产品名 Protocol Buffers），
# 两份 torch 被聚成「Protocol Buffers x2，可回收 3.9GB」—— 数字是对的（确实是
# 两份同样的 torch），但标签完全误导，用户以为是 protobuf 装了两遍。
LIBRARY_TREE_HINTS = (
    "\\site-packages\\", "\\dist-packages\\", "\\node_modules\\",
    "\\__pycache__\\", "\\bower_components\\", "\\jspm_packages\\",
    "\\modify_backup", "\\snapshots\\", "\\commits\\", "\\.cache\\",
    "\\appdata\\local\\temp\\",
)


def in_library_tree(path):
    low = ("\\" + str(path or "").lower().replace("/", "\\") + "\\")
    return any(h in low for h in LIBRARY_TREE_HINTS)


# 随别的软件一起装进来的运行环境（vendor/runtime/py310…）。
# 这类目录算"一份 Python/Git"没错，但删掉它等于把宿主软件拆了 ——
# 实扫里 novelai-webui 自带的 py310 有 4.9GB，两份完全相同，界面上
# 「Python 可回收 5GB」看着很香，删了那个项目就起不来。
EMBED_PARENTS = (
    "\\vendor\\", "\\runtime\\", "\\third_party\\", "\\third-party\\",
    "\\deps\\", "\\externals\\", "\\binaries\\", "\\bundle\\",
    "\\resources\\", "\\app.asar.unpacked\\",
)


def is_embedded_runtime(path):
    low = ("\\" + str(path or "").lower().replace("/", "\\") + "\\")
    if any(h in low for h in EMBED_PARENTS):
        return True
    # py310 / py38 这种名字只可能是嵌进项目里的解释器
    name = _base_name(path)
    return (len(name) >= 4 and name.startswith("py") and name[2:].isdigit())


def looks_like_install_root(subdirs):
    """一个目录的子目录名里，是否有安装布局的标志（bin/lib/usr/...）。"""
    for s in subdirs or ():
        if str(s).lower() in _INSTALL_MARKERS:
            return True
    return False


def install_root(dir_path):
    """把一个「含 exe 的目录」沿布局名上溯，返回候选根链（**浅 → 深**）。

    只做纯路径判断，不读盘。调用方从浅往深挑第一个"真的像安装根"的
    （looks_like_install_root），挑不到就用 dir_path 自己。

    为什么返回整条链而不是一个答案：光看路径分不清
        ...\\python\\Lib\\venv\\scripts\\nt   → 该归到 ...\\python
        ...\\proj\\venv\\Scripts             → 该归到 ...\\proj\\venv
    两者路径形状一样，只有"哪一层真的有 Lib/bin 结构"能区分。
    """
    chain = [(dir_path or "").rstrip("\\")]
    cur = chain[0]
    for _ in range(INSTALL_MAX_UP):
        base = _base_name(cur)
        parent = cur.rsplit("\\", 1)[0]
        if base in INSTALL_SUBDIR:
            pass
        elif base in WEAK_SUBDIR:
            # 弱布局名：父目录（也就是即将上升到的这一层）必须符合条件
            if _base_name(parent) not in WEAK_SUBDIR[base]:
                break
        else:
            break
        if not parent or _too_shallow(parent):
            break
        chain.append(parent)
        cur = parent
    chain.reverse()
    return chain


def resolve_install_root(dir_path, subdirs_of):
    """在候选链里挑出真正的安装根。

    subdirs_of(p) -> 该目录的子目录名列表，取不到返回 None。
    从**最浅**往深找第一个命中的：宁可归得高一点（一个安装一行），
    也不要归得太细（一行变五行，用户又看不懂 x16 了）。
    """
    chain = install_root(dir_path)
    for cand in chain:
        subs = subdirs_of(cand)
        if subs and looks_like_install_root(subs):
            return cand, len(chain) - 1 - chain.index(cand)
    return (dir_path or "").rstrip("\\"), 0


# ---------------------------------------------------------------- v2.4 通用名
#
# 「Microsoft® Windows® Operating System」是所有 Windows 自带 exe 的公共
# 产品名（memtest / msinfo32 / wordpad / wmplayer / dism 全算），拿它当程序
# 身份会把 21 个毫不相干的系统组件聚成一组，还给一个"可回收"数字 —— 照着删
# 就是把系统拆了。这类组只能当清单看。
_GENERIC_PRODUCT_HINTS = (
    "windows operating system",        # 去掉 ® 之后统一命中
    "microsoft windows operating system",
)

_GENERIC_EXACT = frozenset((
    "msi 3.1", "msi 2.0", "msi 4.5", "windows installer",
    # 这些产品名出现在几十个互不相关的软件里，按它聚组等于没聚
    "launcher", "installer", "setup", "updater", "update", "uninstall",
    "helper", "service", "main", "app", "application", "tool", "client",
))

_CAUTION_PRODUCT_HINTS = (
    "visual c++", "redistributable", ".net framework", "directx",
    "windows sdk", "windows app sdk", "windows app runtime",
)


def classify_product(product, company, dirs=()):
    """给一个程序身份判"这组能不能当重复处理"。

    返回 (kind, note)：
      kind = "generic"   系统组件/托管包 —— 只做清单，不给可回收、不可勾选
      kind = "caution"   运行库/框架 —— 可处理但要谨慎（多版本共存是常态）
      kind = ""          普通程序
    """
    p = (product or "").strip().lower().replace("®", "").replace("™", "")
    comp = (company or "").strip().lower()
    if any(h in p for h in _GENERIC_PRODUCT_HINTS):
        return "generic", "Windows 自带组件共用同一个产品名，互相不是副本"
    if p in _GENERIC_EXACT:
        return "generic", "安装器/引导组件，随各安装包各带一份"
    low_dirs = [str(d or "").lower().replace("/", "\\") for d in dirs]
    if low_dirs and all("\\windowsapps\\" in d for d in low_dirs):
        return "generic", "应用商店托管包（WindowsApps 受系统保护）"
    if comp == "microsoft corporation" and any(
            h in p for h in _CAUTION_PRODUCT_HINTS):
        return "caution", "系统运行库，多版本共存是常态"
    return "", ""


# 只有这些位置才是"碰一下就出事"的系统目录。
# 注意**不含** Program Files：第三方软件本来就装在那里，把它标成"系统位置"
# 会让每一组程序都带红标签，标签也就失去意义了。
SYS_PROG_DIRS = (
    "\\windows\\", "\\system32\\", "\\syswow64\\", "\\winsxs\\",
    "\\windowsapps\\", "\\boot\\", "\\$recycle.bin", "\\programdata\\",
    "\\recovery\\", "$winre", "\\system volume information",
)


def is_system_prog_dir(path):
    low = ("\\" + str(path or "").lower().replace("/", "\\") + "\\")
    low = low.replace("\\\\", "\\")
    return any(h in low for h in SYS_PROG_DIRS)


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
                 "is_pkg", "pkg_reason", "files", "size", "score",
                 "root", "up", "kind", "note")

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
        # v2.4：归并到的安装根（与 dir 相同表示它自己就是根）
        self.root = d
        self.up = 0
        # v2.4："" / "caution" / "generic"（见 classify_product）
        self.kind = ""
        self.note = ""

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
            "root": self.root,
            "up": self.up,
            "kind": self.kind,
            "note": self.note,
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
