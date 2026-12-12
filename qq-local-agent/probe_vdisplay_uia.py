"""验证：放在「虚拟屏（无物理面板的显示器）」上的可见窗口，UIA 还能不能操作。

为什么需要这个探针（2026-11-16）：
    已实测确认 UIA 的 DoDefaultAction 要求窗口「可见 + 前台」，
    所以 alpha=0 / 移出屏幕 / DWM cloak 全部不可用。
    虚拟显示器是唯一出路，但「虚拟屏上的窗口 UIA 是否照常可用」
    此前只是推断，没在本机验证过。

    直接拿 QQ 试风险太大（11-13 有过假死事故），
    所以这里自造一个原生 Win32 窗口 + 标准 BUTTON 子控件放到虚拟屏上，
    用四种点法分别试，谁成功谁失败一目了然，全程不碰 QQ。

四种点法：
    A. UIA InvokePattern.Invoke()      —— 界面脚本主要依赖这条
    B. UIA LegacyIAccessible DoDefaultAction
    C. SetCursorPos + mouse_event      —— video_click 的真实鼠标路径
    D. PostMessage BM_CLICK            —— video_click 的 --bg-click 路径

用法：
    python _开发自测/probe_vdisplay_uia.py [--screen INDEX]
    默认自动挑非主屏；只有一块屏时直接报「无虚拟屏」并退出。
"""

import argparse
import ctypes
import os
import sys
import threading
import time
from ctypes import wintypes

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
sys.path.insert(0, ROOT)

import vdisplay  # noqa: E402

WM_DESTROY = 0x0002
WM_COMMAND = 0x0111
WM_CLOSE = 0x0010
WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_VISIBLE = 0x10000000
WS_CHILD = 0x40000000
WS_TABSTOP = 0x00010000
BS_PUSHBUTTON = 0x00000000
COLOR_WINDOW = 5
BM_CLICK = 0x00F5
LRESULT = ctypes.c_ssize_t

WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT,
                             wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT),
                ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR)]


u32 = ctypes.WinDLL("user32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)

# ★ 必须逐条声明类型。不声明时 ctypes 一律按 c_int 传参/返回，
#   64 位句柄和 LPARAM 会被截断或直接 OverflowError，消息泵静默退出，
#   表现就是「四种点法全 FAIL」——那是探针自身假阴性，别拿它下结论。
u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT,
                               wintypes.WPARAM, wintypes.LPARAM]
u32.DefWindowProcW.restype = LRESULT
u32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
u32.RegisterClassW.restype = wintypes.ATOM
u32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                wintypes.DWORD, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
u32.CreateWindowExW.restype = wintypes.HWND
u32.DestroyWindow.argtypes = [wintypes.HWND]
u32.DestroyWindow.restype = wintypes.BOOL
u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                             wintypes.WPARAM, wintypes.LPARAM]
u32.PostMessageW.restype = wintypes.BOOL
u32.PostQuitMessage.argtypes = [ctypes.c_int]
u32.PostQuitMessage.restype = None
u32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                            wintypes.UINT, wintypes.UINT]
u32.GetMessageW.restype = ctypes.c_int
u32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
u32.TranslateMessage.restype = wintypes.BOOL
u32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
u32.DispatchMessageW.restype = LRESULT
u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
u32.GetWindowRect.restype = wintypes.BOOL
u32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
u32.SetCursorPos.restype = wintypes.BOOL
u32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
u32.GetCursorPos.restype = wintypes.BOOL
u32.SetForegroundWindow.argtypes = [wintypes.HWND]
u32.SetForegroundWindow.restype = wintypes.BOOL
u32.mouse_event.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                            wintypes.DWORD, ctypes.c_size_t]
u32.mouse_event.restype = None
u32.GetSysColorBrush.argtypes = [ctypes.c_int]
u32.GetSysColorBrush.restype = wintypes.HBRUSH
u32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
u32.LoadCursorW.restype = wintypes.HANDLE
k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
k32.GetModuleHandleW.restype = wintypes.HINSTANCE

state = {"hits": [], "hwnd": 0, "btn": 0, "alive": False, "err": ""}
ready = threading.Event()


def _proc(hwnd, msg, wp, lp):
    if msg == WM_COMMAND:
        state["hits"].append(int(time.time() * 1000))
        return 0
    if msg == WM_CLOSE:
        u32.DestroyWindow(hwnd)
        return 0
    if msg == WM_DESTROY:
        state["alive"] = False
        u32.PostQuitMessage(0)
        return 0
    return u32.DefWindowProcW(hwnd, msg, wp, lp)


_proc_ref = WNDPROC(_proc)


def build_window(rect):
    """在指定屏幕矩形里造一个窗口 + 按钮。返回 (hwnd, btn)。"""
    hinst = k32.GetModuleHandleW(None)
    cls = "QQLA_ProbeWnd_%d" % os.getpid()
    wc = WNDCLASSW()
    wc.style = 0
    wc.lpfnWndProc = _proc_ref
    wc.cbClsExtra = 0
    wc.cbWndExtra = 0
    wc.hInstance = hinst
    wc.hIcon = None
    wc.hCursor = u32.LoadCursorW(None, ctypes.c_void_p(32512))  # IDC_ARROW
    wc.hbrBackground = u32.GetSysColorBrush(COLOR_WINDOW)
    wc.lpszMenuName = None
    wc.lpszClassName = cls
    if not u32.RegisterClassW(ctypes.byref(wc)):
        err = ctypes.get_last_error()
        if err != 1410:  # ERROR_CLASS_ALREADY_EXISTS
            raise OSError("RegisterClassW failed err=%s" % err)

    fit = vdisplay.fit_rect(760, 460, rect, margin=20, min_w=320, min_h=240)
    if fit is None:
        raise OSError("目标屏太小")
    x, y, w, h = fit
    hwnd = u32.CreateWindowExW(0, cls, "UIA 虚拟屏探针",
                               WS_OVERLAPPEDWINDOW | WS_VISIBLE,
                               x, y, w, h, None, None, hinst, None)
    if not hwnd:
        raise OSError("CreateWindowExW failed err=%s" % ctypes.get_last_error())

    btn = u32.CreateWindowExW(0, "BUTTON", "PROBE-BUTTON",
                              WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON,
                              40, 40, 300, 90, hwnd, 1001, hinst, None)
    if not btn:
        raise OSError("CreateWindowExW(BUTTON) failed err=%s" % ctypes.get_last_error())
    state["hwnd"], state["btn"] = hwnd, btn
    return hwnd, btn


def run_loop():
    msg = wintypes.MSG()
    state["alive"] = True
    while True:
        r = u32.GetMessageW(ctypes.byref(msg), None, 0, 0)
        if r <= 0:
            break
        u32.TranslateMessage(ctypes.byref(msg))
        u32.DispatchMessageW(ctypes.byref(msg))
    state["alive"] = False


def build_and_pump(rect):
    """★ 建窗口和泵消息必须在同一个线程。

    Windows 的窗口过程是在「创建该窗口的线程」里被调用的，
    而 GetMessage 只取「调用线程自己的」消息队列。
    之前把建窗口放主线程、循环放子线程，结果消息投递成功但永不派发，
    四种点法全部"投递=True 命中+0"，看着像虚拟屏不支持，其实是线程放错了。
    """
    try:
        build_window(rect)
    except Exception as e:
        state["err"] = "%s: %s" % (type(e).__name__, e)
        ready.set()
        return
    ready.set()
    run_loop()


def where(hwnd):
    rc = wintypes.RECT()
    u32.GetWindowRect(hwnd, ctypes.byref(rc))
    return (rc.left, rc.top, rc.right, rc.bottom)


def sect(hwnd):
    """窗口中心落在哪块显示器上。"""
    l, t, r, b = where(hwnd)
    cx, cy = (l + r) // 2, (t + b) // 2
    for m in vdisplay.monitors():
        ml, mt, mr, mb = m["rect"]
        if ml <= cx < mr and mt <= cy < mb:
            return m["device"], m["primary"]
    return "(屏外)", None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--screen", type=int, default=-1, help="显示器下标（默认自动挑非主屏）")
    ap.add_argument("--keep", type=float, default=1.0, help="每步之间留多少秒")
    args = ap.parse_args()

    ms = vdisplay.monitors()
    print("显示器 %d 块：" % len(ms))
    for i, m in enumerate(ms):
        print("  [%d] %-14s rect=%s primary=%s"
              % (i, m["device"], m["rect"], m["primary"]))
    if len(ms) < 2:
        print("\n[SKIP] 只有一块屏，没有虚拟屏可测。")
        return 2

    tgt = ms[args.screen] if args.screen >= 0 else vdisplay.choose(ms)
    print("\n目标屏：%s rect=%s primary=%s"
          % (tgt["device"], tgt["rect"], tgt["primary"]))

    try:
        threading.Thread(target=build_and_pump, args=(tgt["rect"],), daemon=True).start()
        ready.wait(5.0)
        if state["err"]:
            raise OSError(state["err"])
        if not state["hwnd"]:
            raise OSError("窗口没建出来（5 秒超时）")
        hwnd, btn = state["hwnd"], state["btn"]
    except Exception as e:
        print("[FAIL] 建窗口失败：%s" % e)
        return 1
    time.sleep(0.5)
    print("消息泵：%s  hwnd=%s btn=%s"
          % ("运行中" if state["alive"] else "已退出", hwnd, btn))

    dev, prim = sect(hwnd)
    print("窗口 rect=%s → 落在 %s（primary=%s）" % (where(hwnd), dev, prim))
    if dev != tgt["device"]:
        print("[WARN] 窗口没落在目标屏上，后续结论可能不代表虚拟屏")

    results = []

    def mark(name, ok, note=""):
        results.append((name, ok, note))
        print("  %s %-30s %s" % ("[OK]  " if ok else "[FAIL]", name, note))

    # ---- A. UIA InvokePattern ----
    print("\n--- A. UIA InvokePattern.Invoke() ---")
    try:
        import uiautomation as auto
        n0 = len(state["hits"])
        ctrl = auto.ControlFromHandle(btn)
        if ctrl is None:
            mark("A UIA Invoke", False, "ControlFromHandle 返回 None")
        else:
            print("  UIA 控件：Name=%r ControlType=%s BoundingRect=%s"
                  % (ctrl.Name, ctrl.ControlTypeName, ctrl.BoundingRectangle))
            pat = ctrl.GetInvokePattern()
            if pat is None:
                mark("A UIA Invoke", False, "没有 InvokePattern")
            else:
                pat.Invoke()
                time.sleep(0.4)
                mark("A UIA Invoke", len(state["hits"]) > n0,
                     "命中 +%d" % (len(state["hits"]) - n0))
    except Exception as e:
        mark("A UIA Invoke", False, "%s: %s" % (type(e).__name__, e))
    time.sleep(args.keep)

    # ---- B. LegacyIAccessible DoDefaultAction ----
    print("\n--- B. LegacyIAccessible.DoDefaultAction() ---")
    try:
        import uiautomation as auto
        n0 = len(state["hits"])
        ctrl = auto.ControlFromHandle(btn)
        lp = ctrl.GetLegacyIAccessiblePattern()
        if lp is None:
            mark("B Legacy DoDefaultAction", False, "没有 Legacy 模式")
        else:
            lp.DoDefaultAction()
            time.sleep(0.4)
            mark("B Legacy DoDefaultAction", len(state["hits"]) > n0,
                 "命中 +%d" % (len(state["hits"]) - n0))
    except Exception as e:
        mark("B Legacy DoDefaultAction", False, "%s: %s" % (type(e).__name__, e))
    time.sleep(args.keep)

    # ---- C. SetCursorPos + mouse_event ----
    print("\n--- C. SetCursorPos + mouse_event（真实鼠标）---")
    try:
        brc = wintypes.RECT()
        u32.GetWindowRect(btn, ctypes.byref(brc))
        cx, cy = (brc.left + brc.right) // 2, (brc.top + brc.bottom) // 2
        print("  目标屏幕坐标 (%d, %d)" % (cx, cy))
        n0 = len(state["hits"])
        old = wintypes.POINT()
        u32.GetCursorPos(ctypes.byref(old))
        if not u32.SetCursorPos(int(cx), int(cy)):
            mark("C 真实鼠标点击", False, "SetCursorPos 失败 err=%s"
                 % ctypes.get_last_error())
        else:
            got = wintypes.POINT()
            u32.GetCursorPos(ctypes.byref(got))
            landed = abs(got.x - cx) <= 2 and abs(got.y - cy) <= 2
            print("  光标实际落在 (%d, %d)，%s"
                  % (got.x, got.y, "到位" if landed else "没到位"))
            u32.SetForegroundWindow(hwnd)
            time.sleep(0.2)
            u32.mouse_event(0x0002, 0, 0, 0, 0)   # LEFTDOWN
            time.sleep(0.06)
            u32.mouse_event(0x0004, 0, 0, 0, 0)   # LEFTUP
            time.sleep(0.4)
            mark("C 真实鼠标点击", len(state["hits"]) > n0,
                 "命中 +%d，光标%s到位" % (len(state["hits"]) - n0,
                                          "" if landed else "未"))
        u32.SetCursorPos(old.x, old.y)
    except Exception as e:
        mark("C 真实鼠标点击", False, "%s: %s" % (type(e).__name__, e))
    time.sleep(args.keep)

    # ---- D. PostMessage ----
    print("\n--- D. PostMessage BM_CLICK（后台，不移动鼠标）---")
    try:
        n0 = len(state["hits"])
        ok = u32.PostMessageW(btn, BM_CLICK, 0, 0)
        time.sleep(0.4)
        mark("D PostMessage BM_CLICK", len(state["hits"]) > n0,
             "投递=%s 命中 +%d" % (bool(ok), len(state["hits"]) - n0))
    except Exception as e:
        mark("D PostMessage BM_CLICK", False, "%s: %s" % (type(e).__name__, e))

    # ---- 汇总 ----
    print("\n=== 汇总 ===")
    for name, ok, note in results:
        print("  %-30s %s  %s" % (name, "PASS" if ok else "FAIL", note))
    a_ok = next((ok for n, ok, _ in results if n.startswith("A ")), False)
    b_ok = next((ok for n, ok, _ in results if n.startswith("B ")), False)
    c_ok = next((ok for n, ok, _ in results if n.startswith("C ")), False)
    d_ok = next((ok for n, ok, _ in results if n.startswith("D ")), False)
    print("\n结论：UIA Invoke %s；Legacy %s；真实鼠标 %s；PostMessage %s。"
          % ("可点" if a_ok else "不可点",
             "可点" if b_ok else "不可点",
             "可点" if c_ok else "不可点",
             "可点" if d_ok else "不可点"))

    u32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    time.sleep(0.5)
    return 0 if (a_ok or b_ok) else 1


if __name__ == "__main__":
    sys.exit(main())
