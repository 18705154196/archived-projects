"""只读探测：系统托盘里的 QQ 图标在哪，叫什么名字。

为什么只读：11-13 那次假死是「对运行中的 QQ 做强制显示/UIA 探测」引起的。
托盘图标属于 explorer.exe 的任务栏，不是 QQ 的窗口树，
所以先从这里找入口；确认拿到句柄后再决定要不要点。

用法：
    python _开发自测/probe_tray_qq.py            # 只列出，不动手
    python _开发自测/probe_tray_qq.py --click    # 点一下把主面板叫出来
"""

import argparse
import ctypes
import os
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(BASE))

import vdisplay  # noqa: E402

u32 = ctypes.WinDLL("user32", use_last_error=True)
u32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
u32.FindWindowW.restype = ctypes.c_void_p


def dump(name, hwnd, depth=0, maxdepth=4, hits=None):
    import uiautomation as auto
    if not hwnd:
        print("  %s: 窗口不存在" % name)
        return
    ctrl = auto.ControlFromHandle(hwnd)
    if ctrl is None:
        print("  %s: UIA 拿不到控件" % name)
        return
    print("  %s → %s / %s" % (name, ctrl.ControlTypeName, ctrl.Name))

    def walk(c, d):
        if d > maxdepth or len(hits) > 120:
            return
        try:
            kids = c.GetChildren()
        except Exception:
            return
        for k in kids:
            try:
                nm = k.Name or ""
                ct = k.ControlTypeName
            except Exception:
                continue
            if nm.strip():
                print("%s  %-26s %r  hwnd=%s"
                      % ("    " * d, ct, nm[:60], k.NativeWindowHandle))
            if "QQ" in nm.upper():
                hits.append((k, ct, nm))
            walk(k, d + 1)

    hits = hits if hits is not None else []
    walk(ctrl, 1)
    return hits


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--click", action="store_true", help="点一下找到的 QQ 托盘图标")
    args = ap.parse_args()

    import uiautomation as auto
    auto.SetGlobalSearchTimeout(3)

    print("=== 托盘区 ===")
    hits = []
    for cls in ("Shell_TrayWnd", "NotifyIconOverflowWindow", "TopLevelWindowForOverflowXamlIsland"):
        h = u32.FindWindowW(cls, None)
        print("\n[%s] hwnd=%s" % (cls, h))
        r = dump(cls, h, hits=hits)

    print("\n=== 所有名字带 QQ 的托盘项 ===")
    if not hits:
        print("  （没找到）")
        return 2
    for k, ct, nm in hits:
        try:
            rc = k.BoundingRectangle
        except Exception:
            rc = None
        print("  %-24s %r  hwnd=%s rect=%s" % (ct, nm[:60], k.NativeWindowHandle, rc))

    if not args.click:
        print("\n（只读模式，没点。要叫出主面板加 --click）")
        return 0

    # 按「主面板」优先挑一个
    order = ["主面板", "打开主面板", "QQ"]
    pick = None
    for key in order:
        for k, ct, nm in hits:
            if key in nm:
                pick = (k, nm)
                break
        if pick:
            break
    if not pick:
        pick = (hits[0][0], hits[0][2])
    k, nm = pick
    print("\n点击：%r" % nm)
    try:
        pat = k.GetInvokePattern()
        if pat:
            pat.Invoke()
            print("  用 InvokePattern 点了")
        else:
            k.Click(simulateMove=False)
            print("  用 Click() 点了")
    except Exception as e:
        print("  点击失败：%s: %s" % (type(e).__name__, e))
        return 1

    time.sleep(1.5)
    hwnd = vdisplay.find_qq_hwnd()
    print("点完 QQ 主窗口 hwnd=%s" % hwnd)
    if hwnd:
        import win32gui
        print("  rect=%s visible=%s"
              % (win32gui.GetWindowRect(hwnd), win32gui.IsWindowVisible(hwnd)))
        ok, why = vdisplay.park(hwnd)
        print("  park: %s (%s)" % ("OK" if ok else "FAIL", why))
    return 0


if __name__ == "__main__":
    sys.exit(main())
