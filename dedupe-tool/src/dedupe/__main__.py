# -*- coding: utf-8 -*-
"""程序入口。

用法：
    DedupeTool.exe                 启动图形界面（本地网页）
    DedupeTool.exe --scan D: E:   命令行扫描，输出 JSON
    DedupeTool.exe --port 8899    指定端口
"""
import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))

from dedupe import util                                    # noqa: E402
from dedupe import server as server_mod                    # noqa: E402


def data_dir_default():
    """数据目录：优先用 EXE 同级的 data 文件夹（便携，插哪都能用）。"""
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "data")


# ---------------------------------------------------------------------------
# 浏览器探测
#
# 历史坑：早期版本只按「标准安装路径 + chrome.exe/msedge.exe」硬匹配，
# 结果本机这种**改过名的绿色版**（chromex.exe / edgex.exe）一个都找不到，
# 明明桌面上就有浏览器却弹「未能自动找到」。现在改成四路并查：
#   1) 注册表 App Paths（正规安装的浏览器）
#   2) 常见安装路径（原逻辑，保留）
#   3) 桌面 / 开始菜单里 .lnk 快捷方式的目标（绿色版通常只留在这）
#   4) 有限深度地扫便携目录，按「像浏览器」的名字 + 结构特征判定
# ---------------------------------------------------------------------------

_EXACT_BROWSER = {
    "msedge.exe": 10, "chrome.exe": 12, "chromium.exe": 14,
    "firefox.exe": 20, "brave.exe": 22, "vivaldi.exe": 24, "opera.exe": 26,
    "360se.exe": 30, "360chrome.exe": 30, "qqbrowser.exe": 32,
    "sogouexplorer.exe": 34, "2345explorer.exe": 36, "maxthon.exe": 38,
}

# 名字前缀 + 允许的尾巴（chromex / edgex / chrome64 / firefox_portable …）
_PREFIX = ("msedge", "chrome", "chromium", "edge", "firefox", "brave",
           "vivaldi", "opera", "360se", "360chrome", "qqbrowser",
           "sogouexplorer", "2345explorer", "maxthon")
_OK_SUFFIX = {"", "x", "x64", "x86", "64", "32", "p", "portable", "green",
              "_x", "-x", "_x64", "_portable", "x32"}

# 这些是浏览器目录里的辅助程序，不是浏览器本体
_BAD_WORDS = ("helper", "proxy", "update", "crashpad", "notification",
              "webview", "watcher", "elevation", "setup", "install",
              "uninstall", "diagnostic", "swreporter", "reporter")

_MAX_DIRS = 6000          # 目录遍历上限，防止在超大目录里卡住


def _name_ok(stem):
    """按文件名判断像不像浏览器。返回 'strong' / 'loose' / None。"""
    s = stem.lower()
    if not s or any(b in s for b in _BAD_WORDS):
        return None
    if (s + ".exe") in _EXACT_BROWSER:
        return "strong"
    for p in _PREFIX:
        if s.startswith(p) and s[len(p):] in _OK_SUFFIX:
            return "strong"
    # 宽松兜底：名字里带关键字且不算长（GoogleChromePortable 之类）
    if len(s) <= 26 and any(k in s for k in ("chrome", "chromium", "firefox")):
        return "loose"
    return None


def _struct_ok(exe):
    """结构确认：PE 里带 Chromium/Gecko 字样，或同级有 chrome.dll。"""
    d = os.path.dirname(exe)
    try:
        if os.path.isdir(d):
            for e in os.scandir(d):
                if e.is_file() and e.name.lower() in ("chrome.dll", "msedge.dll"):
                    return True
    except OSError:
        pass
    try:
        with open(exe, "rb") as f:
            head = f.read(3 * 1024 * 1024)
        if b"\x00" in head[:64] or b"MZ" != head[:2]:
            pass
        return any(k in head for k in (b"Chromium", b"Gecko", b"msedge",
                                       b"Google Chrome"))
    except OSError:
        return False


def _reg_app_paths():
    try:
        import winreg
    except ImportError:
        return []
    out = []
    subs = [r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths",
            r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths"]
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for sub in subs:
            for exe in ("chrome.exe", "msedge.exe", "firefox.exe",
                        "chromium.exe", "brave.exe", "opera.exe",
                        "360se.exe", "qqbrowser.exe"):
                try:
                    with winreg.OpenKey(hive, sub + "\\" + exe) as k:
                        val, _ = winreg.QueryValueEx(k, "")
                except OSError:
                    continue
                val = os.path.expandvars(str(val).strip().strip('"'))
                if os.path.isfile(val):
                    out.append(val)
    return out


def _lnk_exe(path):
    """从 .lnk 二进制里抠出目标 exe 路径（不依赖 COM）。

    快捷方式里同时存着绝对路径和 %USERPROFILE% 形式的环境变量路径，
    直接扫可读字符串比按结构解析更抗版本差异。
    """
    try:
        with open(path, "rb") as f:
            b = f.read(96 * 1024)
    except OSError:
        return None
    # 合法 .lnk：前 4 字节是 HeaderSize(0x4C)，紧跟 LinkCLSID
    # 00021401-0000-0000-C000-000000000046。别用 04 00 00 00 当魔数——
    # 那是 HeaderSize 的字节，写成常量会把所有快捷方式都挡掉。
    if len(b) < 20 or b[4:20] != b"\x01\x14\x02\x00\x00\x00\x00\x00" \
            b"\xc0\x00\x00\x00\x00\x00\x00\x46":
        return None
    texts = []
    for m in re.finditer(rb"[\x20-\x7e]{4,}", b):
        texts.append(m.group().decode("latin-1"))
    for m in re.finditer(rb"(?:[\x20-\x7e]\x00){4,}", b):
        texts.append(m.group().decode("utf-16-le", "replace"))
    best, best_score = None, -1
    for s in texts:
        s = s.strip().strip("\x00")
        low = s.lower()
        if not low.endswith(".exe"):
            continue
        if re.match(r"^[a-zA-Z]:\\", s):
            score = 2
        elif s.startswith("%"):
            score = 1
        else:
            continue
        if score > best_score:
            best, best_score = s, score
    if not best:
        return None
    best = os.path.expandvars(best)
    return best if os.path.isfile(best) else None


def _lnk_dirs():
    up = os.path.expanduser("~")
    pub = os.environ.get("PUBLIC") or r"C:\Users\Public"
    appdata = os.environ.get("APPDATA") or ""
    dirs = [os.path.join(up, "Desktop"), os.path.join(pub, "Desktop"),
            os.path.join(up, "桌面")]
    if appdata:
        dirs.append(os.path.join(appdata, "Microsoft", "Windows",
                                 "Start Menu", "Programs"))
    dirs.append(os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"),
                             "Microsoft", "Windows", "Start Menu", "Programs"))
    return [d for d in dirs if os.path.isdir(d)]


def _scan_dir_tree(roots, max_depth, budget=_MAX_DIRS):
    """有限深度遍历，收集文件名像浏览器的 exe。"""
    found = []
    stack = [(r, 0) for r in roots if os.path.isdir(r)]
    seen = 0
    while stack:
        d, depth = stack.pop()
        seen += 1
        if seen > budget:
            break
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    if depth < max_depth:
                        stack.append((e.path, depth + 1))
                elif e.name.lower().endswith(".exe"):
                    if _name_ok(e.name[:-4]):
                        found.append(e.path)
            except OSError:
                continue
    return found


_DATA_DIR = None        # main() 里赋值为实际数据目录


def _user_override():
    """用户手工指定：数据目录\\browser.txt 第一行写浏览器 exe 路径。

    数据目录优先用 main() 里确定下来的（可能是 --data 指定的），
    否则退回 EXE 同级 data。以前只看 EXE 同级，一加 --data 就失效。
    """
    if _DATA_DIR:
        base = _DATA_DIR
    elif getattr(sys, "frozen", False):
        base = os.path.join(os.path.dirname(os.path.abspath(sys.executable)),
                            "data")
    else:
        base = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "data")
    p = os.path.join(base, "browser.txt")
    try:
        with open(p, encoding="utf-8-sig") as f:
            line = f.readline().strip().strip('"')
    except OSError:
        return None
    if line and os.path.isfile(os.path.expandvars(line)):
        return os.path.expandvars(line)
    return None


def find_browsers(deep=True):
    """按优先级列出真实存在的浏览器 EXE（含改名的绿色版）。

    不依赖「系统默认浏览器」：不少老电脑的 http 关联还指向 IE11，
    而 IE11 已被 Win11 停用，一调就弹「不再支持 Internet Explorer 11」。
    """
    cands = []          # (优先级, 路径)

    def add(p, prio):
        if p and os.path.isfile(p):
            cands.append((prio, os.path.normpath(p)))

    # 0) 用户手写覆盖
    add(_user_override(), 0)

    # 1) 注册表
    for p in _reg_app_paths():
        add(p, 5)

    # 2) 传统安装位置
    for i, tpl in enumerate([
        r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
        r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
        r"%LocalAppData%\Google\Chrome\Application\chrome.exe",
        r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
        r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
        r"%ProgramFiles%\Mozilla Firefox\firefox.exe",
        r"%ProgramFiles(x86)%\Mozilla Firefox\firefox.exe",
    ]):
        add(os.path.expandvars(tpl), 8 + i)

    # 3) 绿色版：桌面/开始菜单快捷方式指向的目标
    for d in _lnk_dirs():
        for dirpath, _dirnames, filenames in os.walk(d):
            if dirpath.count(os.sep) - d.count(os.sep) > 2:
                continue
            for fn in filenames:
                if not fn.lower().endswith(".lnk"):
                    continue
                p = _lnk_exe(os.path.join(dirpath, fn))
                if not p:
                    continue
                stem = os.path.splitext(os.path.basename(p))[0]
                # 快捷方式名字里带浏览器字样也认（防止 exe 名太怪）
                if _name_ok(stem) or _name_ok(os.path.splitext(fn)[0]):
                    add(p, 2)

    # 4) 便携目录遍历
    if deep:
        roots = [os.environ.get("LocalAppData") or "",
                 os.environ.get("AppData") or "",
                 os.environ.get("ProgramFiles") or "",
                 os.environ.get("ProgramFiles(x86)") or "",
                 os.path.expanduser("~")]
        extra = []
        dir_kw = ("chrome", "chrom", "edge", "firefox", "browser", "浏览器",
                  "opera", "brave", "vivaldi", "portable", "便携", "绿色")
        for drv in "CDEFGH":
            r = drv + ":\\"
            if not os.path.isdir(r):
                continue
            try:
                for e in os.scandir(r):
                    if not e.is_dir(follow_symlinks=False):
                        continue
                    low = e.name.lower()
                    if any(k in low for k in dir_kw):
                        extra.append(e.path)
            except OSError:
                continue
        for p in _scan_dir_tree([r for r in roots if r],
                                max_depth=3) + _scan_dir_tree(extra, 2):
            add(p, 3)

    # 去重 + 过滤（宽松命中的要过结构确认）
    out, seen = [], set()
    for prio, p in sorted(cands, key=lambda x: x[0]):
        key = p.lower()
        if key in seen:
            continue
        seen.add(key)
        stem = os.path.splitext(os.path.basename(p))[0]
        kind = _name_ok(stem)
        if kind is None:
            continue
        if kind == "loose" and not _struct_ok(p):
            continue
        out.append(p)
    return out


def open_ui(url):
    """打开操作界面。

    只显式调用 Edge/Chrome/Firefox 这类现代浏览器，**绝不**走系统默认
    浏览器（很多老电脑的 http 关联还指向已被停用的 IE11，一调就会被
    系统弹出「不再支持 Internet Explorer 11」）。如果连现代浏览器都找
    不到，就弹一个提示框把访问地址告诉用户，由用户手动打开。
    """
    for exe in find_browsers():
        try:
            subprocess.Popen([exe, url], close_fds=True)
            return
        except OSError:
            continue
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(
            None,
            "未能自动找到浏览器（已试过 Edge / Chrome / Firefox 及绿色版）。\n\n"
            "请手动打开任意一款浏览器，在地址栏粘贴下面的地址：\n\n"
            "%s\n\n"
            "也可以打开程序目录里 data\\界面地址.txt 查看该地址。\n\n"
            "如果你用的是改名过的绿色版浏览器，可把它的 exe 路径单独写一行\n"
            "保存到 data\\browser.txt，下次就能自动打开了。\n\n"
            "关闭本提示不会退出工具。" % url,
            "视频图片去重工具", 0x40)
    except Exception:
        pass


# ---------------------------------------------------------------- 单实例
#
# ★ v2.0.14：以前双击 exe 就是无脑再起一个服务。用户不小心关掉页面后重新
#   打开程序，得到的是一个全新的空实例 —— 真正在跑扫描的那个实例还活着，
#   但界面上什么都看不到，看起来像"进度丢了"。更糟的是两个实例共用同一个
#   dedupe.db，谁都能写，结果集和 missing 标记会互相打架。
#
#   现在：按数据目录建一个命名互斥量。拿不到互斥量 = 已有实例在跑，
#   于是只做一件事 —— 读 data\界面地址.txt 探测它、把浏览器指过去、自己退出。

_MUTEX_HANDLE = None            # 必须持有引用，被 GC 掉互斥量就释放了
_ERROR_ALREADY_EXISTS = 183


def acquire_instance(data_dir):
    """抢占本数据目录的实例锁。True=我是唯一实例；False=已有实例在跑。"""
    global _MUTEX_HANDLE
    if os.name != "nt":
        return True
    import ctypes
    import hashlib
    import ctypes.wintypes as wt
    key = os.path.normcase(os.path.abspath(data_dir))
    name = "Local\\DedupeTool_" + hashlib.md5(
        key.encode("utf-8")).hexdigest()[:16]
    # ★ 必须 use_last_error=True + ctypes.get_last_error()：直接调
    #   ctypes.windll.kernel32.GetLastError() 会被 ctypes 内部的其它调用
    #   覆盖，偶尔读到 0 —— 于是"已有实例在跑"被判成"我是第一个"，起出
    #   第二个实例共用同一个库，进度/结果互相打架（v2.0.14 那个 bug 会以
    #   极低概率复活）。CloseHandle 也要声明 argtypes，否则 64 位句柄被
    #   按 c_int 截断，关不掉。
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = ctypes.c_void_p
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = wt.BOOL
    h = k32.CreateMutexW(None, False, name)
    err = ctypes.get_last_error()
    if not h:
        return True             # 建不出来就当没锁，别把人挡在门外
    if err == _ERROR_ALREADY_EXISTS:
        k32.CloseHandle(ctypes.c_void_p(h))
        return False
    _MUTEX_HANDLE = h           # 活到进程结束，由系统自动释放
    return True


def _probe(url, data_dir, timeout=1.5):
    """探测 url 上是不是"同一个数据目录"的实例在跑，是就返回 /api/state。"""
    import urllib.request
    db = os.path.normcase(os.path.abspath(
        os.path.join(data_dir, "dedupe.db")))
    try:
        req = urllib.request.Request(url.rstrip("/") + "/api/state")
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with op.open(req, timeout=timeout) as r:
            info = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None
    got = info.get("db_path") or ""
    if os.path.normcase(os.path.abspath(got)) != db:
        return None
    return info


def find_running(data_dir, tries=8, gap=0.4):
    """已有实例的 (界面地址, 版本)；没有就 (None, None)。

    地址来自 data\\界面地址.txt。刚启动的实例可能还没写完这个文件，
    所以带重试 —— 双击两次的间隔往往不到一秒。
    """
    path = os.path.join(data_dir, "界面地址.txt")
    for i in range(tries):
        try:
            with open(path, "r", encoding="utf-8") as f:
                url = f.readline().strip()
        except OSError:
            url = ""
        if url.startswith("http://127.0.0.1"):
            info = _probe(url, data_dir)
            if info:
                return url, (info.get("version") or "")
        if i < tries - 1:
            time.sleep(gap)
    return None, None


def _toast(text, title="视频图片去重工具"):
    """无控制台 exe 里唯一能让用户看到的提示方式。"""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x40)
    except Exception:
        print(text)


def _attach(url, ver, args):
    """把用户领到已经在跑的那个实例上（保住它的扫描进度）。"""
    cur = server_mod.VERSION
    print("已有实例在运行（v%s），打开它的界面：%s" % (ver or "?", url))
    if not args.no_browser:
        # 先开页面再弹提示：弹窗是模态的，先弹会挡住浏览器启动
        threading.Timer(0.3, open_ui, args=(url,)).start()
    if ver and ver != cur:
        # 跨版本：不硬闯，只把话说清楚，别让用户以为升级没生效
        _toast("检测到 v%s 正在运行（可能还有扫描任务或结果）。\n\n"
               "现在先打开它的界面；要换成本版本 v%s，"
               "请在旧界面点「退出工具」，再双击一次本程序。\n\n%s"
               % (ver, cur, url))
    elif args.no_browser:
        # 带 --no-browser 的多半是脚本/排查，打日志就够，别弹模态框卡住调用方
        print("地址：%s" % url)


def browser_check(data_dir):
    """只做浏览器检测，把结果打印并写进 data\\浏览器检测.txt。

    打包成无控制台 exe 后看不到 print，所以改成落文件，排查时直接看文件。
    """
    bs = find_browsers()
    lines = ["检测时间：%s" % time.strftime("%Y-%m-%d %H:%M:%S"),
             "探测到 %d 个可用浏览器：" % len(bs), ""]
    for i, b in enumerate(bs, 1):
        lines.append("  %d. %s" % (i, b))
    if not bs:
        lines.append("  （一个也没找到）")
        lines.append("")
        lines.append("可以把浏览器 exe 的完整路径单独写一行，保存到本目录下的")
        lines.append("browser.txt，下次启动就会直接用它。")
    lines.append("")
    lines.append("用户指定：%s" % (_user_override() or "（未设置 browser.txt）"))
    text = "\n".join(lines)
    print(text)
    try:
        with open(os.path.join(data_dir, "浏览器检测.txt"), "w",
                  encoding="utf-8") as f:
            f.write(text + "\n")
    except OSError:
        pass
    return 0


def main():
    ap = argparse.ArgumentParser(description="视频图片去重工具")
    ap.add_argument("--scan", nargs="*", metavar="ROOT",
                    help="命令行扫描指定目录/盘符")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--data", default=None, help="数据目录")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--min-size", type=int, default=0)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--json", default=None, help="结果输出为 JSON 文件")
    ap.add_argument("--cross", action="store_true", help="启用跨盘匹配")
    ap.add_argument("--no-skip-app", action="store_true",
                    help="不跳过程序资源图标（默认跳过程序目录里 <8KB 的小图标）")
    ap.add_argument("--strict", action="store_true",
                    help="严格全量校验（默认用多点采样的快速校验）")
    ap.add_argument("--browser-check", action="store_true",
                    help="只检测可用浏览器并输出报告（排查打不开界面用）")
    ap.add_argument("--idle-exit", type=int, default=5, metavar="MIN",
                    help="界面关闭后多少分钟自动退出（0=不自动退出，默认 5）")
    ap.add_argument("--new-instance", action="store_true",
                    help="已有实例在跑时也强制再开一个（一般用不到）")
    args = ap.parse_args()

    data_dir = args.data or data_dir_default()
    os.makedirs(data_dir, exist_ok=True)

    global _DATA_DIR
    _DATA_DIR = data_dir

    if args.browser_check:
        return browser_check(data_dir)

    if args.scan:
        return cli_scan(args, data_dir)

    # ★ 单实例：已有实例在跑就接管它的页面，不再起第二个服务。
    #   扫描状态只存在进程内存里，第二个实例永远是空的 —— 用户就会以为
    #   "进度丢了"，其实活还在老实例那儿，只是没人把页面指回去。
    solo = args.new_instance or acquire_instance(data_dir)
    if not solo:
        url, ver = find_running(data_dir)
        if url:
            _attach(url, ver, args)
            return 0
        _toast("检测到工具已经在运行，但没能连上它的界面。\n\n"
               "请稍等几秒后再双击一次；如果一直这样，用任务管理器结束"
               "「视频图片去重工具」进程后重新打开。")
        return 1
    # 抢到锁不代表没有别人：v2.0.13 及更早的实例没有互斥量。旧实例上可能
    # 正跑着扫描，直接起新的会把它的活晾在那里、还共用一个库。
    if not args.new_instance:
        url, ver = find_running(data_dir, tries=2, gap=0.3)
        if url:
            _attach(url, ver, args)
            return 0

    httpd, url = server_mod.serve(args.port, data_dir,
                                  idle_exit=args.idle_exit)
    try:
        with open(os.path.join(data_dir, "界面地址.txt"), "w",
                  encoding="utf-8") as f:
            f.write(url + "\n")
    except OSError:
        pass
    print("去重工具已启动: %s" % url)
    print("数据目录: %s" % data_dir)
    if args.idle_exit > 0:
        print("退出方式：界面上的「退出工具」按钮 / 关掉界面 %d 分钟后自动退出 / Ctrl+C"
              % args.idle_exit)
    else:
        print("退出方式：界面上的「退出工具」按钮 / Ctrl+C")
    if not args.no_browser:
        threading.Timer(0.8, open_ui, args=(url,)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
    return 0


def cli_scan(args, data_dir):
    """命令行模式：扫描并把结果写成 JSON，方便脚本/定时任务使用。"""
    from dedupe.library import Library
    from dedupe.scanner import Scanner
    from dedupe.crossmatch import CrossMatcher

    lib = Library(os.path.join(data_dir, "dedupe.db"))
    sc = Scanner(lib, log=lambda m: print(m, flush=True))
    roots = args.scan
    t0 = time.time()
    # ★ 历史尺寸必须在扫描**之前**取走，并按本次扫描根排除：扫完之后再查，
    #   本轮每个文件的尺寸都成了"历史尺寸"，跨盘匹配会把所有新文件都当候选
    #   去算全量哈希 —— 实测 13.3 TB / 5.9 万文件，从 19 分钟变成十几个小时。
    pre_sizes = None
    if args.cross:
        try:
            pre_sizes = lib.all_sizes(exclude_prefixes=roots)
        except Exception:
            pre_sizes = set()
    res = sc.scan(roots, min_size=args.min_size, hash_workers=args.workers,
                  fast_verify=not args.strict,
                  skip_app_resources=not args.no_skip_app)
    out = {
        "stats": res.stats,
        "groups": [{
            "size": g["size"], "size_h": util.human_size(g["size"]),
            "kind": g["kind"], "count": len(g["files"]),
            "reclaimable_h": util.human_size(g["size"] * (len(g["files"]) - 1)),
            "files": [f.to_dict() for f in g["files"]],
        } for g in res.groups],
    }
    if args.cross:
        cm = CrossMatcher(lib, log=lambda m: print(m, flush=True))
        # ★ 复用 sc.scan() 已经遍历并算好指纹的记录：以前这里重新 walk 一遍，
        #   同一块盘被遍历两次、磁盘白转一圈（大库上十几分钟），而且新记录
        #   没有 sample/full，跨盘匹配又得从头算一遍全量哈希。
        cg = cm.match(list(sc.last_records), hash_workers=args.workers,
                      hist_sizes=pre_sizes)
        out["cross"] = [{
            "size": g["size"], "size_h": util.human_size(g["size"]),
            "count": len(g["files"]),
            "reclaimable_h": util.human_size(g["size"] * (len(g["files"]) - 1)),
            "files": g["files"],
        } for g in cg]
    out["elapsed"] = round(time.time() - t0, 2)

    text = json.dumps(out, ensure_ascii=False, indent=2)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            f.write(text)
        print("结果已写入 %s" % args.json)
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
