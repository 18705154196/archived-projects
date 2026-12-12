# -*- coding: utf-8 -*-
"""probe_console_watch -- 盯 N 秒，报告桌面上有没有「新冒出来的控制台窗口」。

用来 AB 对照 auto.py 每 30 秒查 QQ 进程那一下到底闪不闪：
  旧实现（powershell）→ 每 30 秒应能抓到 1 个新的 ConsoleWindowClass
  新实现（ctypes / CREATE_NO_WINDOW）→ 一个都不该有

只读：EnumWindows + IsWindowVisible，不改任何窗口状态。
用法：python probe_console_watch.py [秒数]
"""
import ctypes
import ctypes.wintypes as wt
import sys
import time

u32 = ctypes.WinDLL("user32", use_last_error=True)
u32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
u32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
u32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]

CONSOLE_CLASSES = {"ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS",
                   "PseudoConsoleWindow"}


def enum_console_windows():
    out = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(h, _):
        cls = ctypes.create_unicode_buffer(256)
        u32.GetClassNameW(h, cls, 256)
        if cls.value in CONSOLE_CLASSES and u32.IsWindowVisible(h):
            title = ctypes.create_unicode_buffer(512)
            u32.GetWindowTextW(h, title, 512)
            pid = wt.DWORD(0)
            u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
            out.append((int(h), title.value, int(pid.value)))
        return True

    u32.EnumWindows(cb, 0)
    return out


def main():
    secs = int(sys.argv[1]) if len(sys.argv) > 1 else 70
    base = {h for h, _t, _p in enum_console_windows()}
    print("基线：桌面已有 %d 个可见控制台窗口 %s" % (len(base), sorted(base)))
    seen = {}
    t0 = time.time()
    while time.time() - t0 < secs:
        for h, title, pid in enum_console_windows():
            if h not in base and h not in seen:
                seen[h] = (round(time.time() - t0, 1), title, pid)
                print("  [闪] t=%.1fs hwnd=%s pid=%s title=%r"
                      % (seen[h][0], h, pid, title))
        time.sleep(0.08)
    print("\n%.0f 秒内新冒出的控制台窗口：%d 个" % (secs, len(seen)))
    for h, (t, title, pid) in sorted(seen.items(), key=lambda kv: kv[1][0]):
        print("   t=%5.1fs pid=%-6s %r" % (t, pid, title))
    return 0 if not seen else 1


if __name__ == "__main__":
    sys.exit(main())
