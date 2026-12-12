# -*- coding: utf-8 -*-
"""probe_access -- 【事故复盘工具，默认禁用】不重启 QQ 能否唤起完整 UIA 树。

★★ 2026-11-13 实测结论：这条探测**有害，别在日常跑**。
   实测四种手段，节点数 7 → 7 → 7 → 8，全部无效；但探测后 QQ 界面进入
   「窗口 enabled、未 hung、cloak=0、WM_NULL 秒回、CPU 增量为 0，却点不动」的假死，
   与 11-06 交接单记录的「合成输入进不去」是同一现象。
   嫌疑按证据排序：
     ① SW_SHOWNOACTIVATE 把原本隐藏的主窗口强制显示 → QQ 内部托盘状态与
        窗口实际可见不一致，输入路由没切过去（事发时的直接差异，已还原隐藏）；
     ② SPI_SETSCREENREADER + WM_SETTINGCHANGE 广播 → Chromium 进程级启用 AX 模式，
        关闭标志未必能回退；
     ③ 对未开无障碍的 QQ 反复 UIA GetChildren 跨进程 COM 遍历；
     ④ WM_GETOBJECT（11-06 曾把它当「解冻」手段，此处反用）。
   ★ 结论：**不要试图运行时解锁 QQ 的无障碍开关**。要自动点开，只能由账号持有人
     正常退出 QQ 后，用带 --force-renderer-accessibility 的启动器启动一次。

默认行为：只打印只读窗口状态报告，不向 QQ 发任何消息、不改系统标志。
只有显式加 --i-understand-this-may-freeze-qq 才会跑那四步主动探测。
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import ctypes
import sys
import time

u32 = ctypes.windll.user32
k32 = ctypes.windll.kernel32

SPI_GETSCREENREADER = 0x0046
SPI_SETSCREENREADER = 0x0047
SPIF_UPDATEINIFILE = 0x01
SPIF_SENDCHANGE = 0x02
WM_SETTINGCHANGE = 0x001A
WM_GETOBJECT = 0x003D
OBJID_CLIENT = 0xFFFFFFFC
HWND_BROADCAST = 0xFFFF
SW_SHOWNOACTIVATE = 4

try:
    import win32gui
    import uiautomation as auto
except Exception as e:
    print("[错误] 缺依赖:", e)
    print("        pip install uiautomation pywin32")
    sys.exit(2)


def qq_windows():
    out = []

    def cb(h, _):
        try:
            if win32gui.GetClassName(h) != "Chrome_WidgetWin_1":
                return True
            title = win32gui.GetWindowText(h)
            if title != "QQ":
                return True
            l, t, r, b = win32gui.GetWindowRect(h)
            out.append({
                "hwnd": h,
                "area": (r - l) * (b - t),
                "visible": bool(win32gui.IsWindowVisible(h)),
                "iconic": bool(win32gui.IsIconic(h)),
                "rect": (l, t, r, b),
            })
        except Exception:
            pass
        return True

    win32gui.EnumWindows(cb, None)
    out.sort(key=lambda x: -x["area"])
    return out


def node_count(hwnd, cap=350, max_depth=6):
    """遍历 UIA 树返回节点数；带总时限，避免在无响应窗口上卡死。"""
    auto.SetGlobalSearchTimeout(2)
    deadline = time.time() + 8
    n = [0]
    names = []

    def walk(c, d=0):
        if d > max_depth or n[0] >= cap or time.time() > deadline:
            return
        n[0] += 1
        try:
            nm = str(c.Name or "")
            if nm and d >= 2 and len(names) < 8:
                names.append((d, nm[:36]))
        except Exception:
            pass
        try:
            for ch in c.GetChildren():
                walk(ch, d + 1)
                if n[0] >= cap or time.time() > deadline:
                    return
        except Exception:
            pass

    try:
        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return 0, []
        walk(root)
    except Exception as e:
        return n[0], [("err", str(e)[:60])]
    return n[0], names


def get_screenreader():
    v = ctypes.c_int(0)
    ok = u32.SystemParametersInfoW(SPI_GETSCREENREADER, 0, ctypes.byref(v), 0)
    return bool(ok), bool(v.value)


def set_screenreader(on):
    return bool(u32.SystemParametersInfoW(
        SPI_SETSCREENREADER, 1 if on else 0, None,
        SPIF_UPDATEINIFILE | SPIF_SENDCHANGE))


def broadcast_setting():
    u32.SendMessageTimeoutW(HWND_BROADCAST, WM_SETTINGCHANGE, 0,
                            ctypes.c_wchar_p("Accessibility"), 0x0002, 800,
                            ctypes.byref(ctypes.c_ulong()))


def main():
    import argparse
    ap = argparse.ArgumentParser(description="QQ 无障碍运行时探测（事故复盘用，默认禁用）")
    ap.add_argument("--i-understand-this-may-freeze-qq", action="store_true",
                    dest="allow", help="明知可能让 QQ 界面假死，仍执行主动探测")
    args = ap.parse_args()

    wins = qq_windows()
    print("QQ 顶层窗口数:", len(wins))
    for w in wins[:4]:
        print("   hwnd=%-9s area=%-9s visible=%-5s iconic=%-5s rect=%s" %
              (w["hwnd"], w["area"], w["visible"], w["iconic"], w["rect"]))
    if not wins:
        print("[失败] 找不到 QQ 主窗口（QQ 可能没运行）")
        return 2

    if not args.allow:
        print("\n[只读模式] 未向 QQ 发任何消息、未改系统标志、未改窗口状态。")
        print("[只读模式] 主动探测已于 2026-11-13 证实会让 QQ 界面假死，默认禁用。")
        print("[只读模式] 详见本文件顶部事故复盘。日常请用 一键归集.cmd。")
        return 0
    print("\n[警告] 已启用主动探测，可能让 QQ 界面再次假死；Ctrl+C 可中止。")

    h = wins[0]["hwnd"]
    ok, orig_sr = get_screenreader()
    print("\n系统屏幕阅读器标志: 读取%s, 原值=%s" % ("成功" if ok else "失败", orig_sr))

    results = []
    try:
        n, names = node_count(h)
        results.append(("0 基线", n))
        print("\n[0 基线] UIA 节点数 =", n, "| 样本", names[:3])

        # 1) WM_GETOBJECT：触发 UIA / MSAA provider
        u32.SendMessageTimeoutW(h, WM_GETOBJECT, 0, OBJID_CLIENT, 0x0002, 800,
                                ctypes.byref(ctypes.c_ulong()))
        time.sleep(0.6)
        n, names = node_count(h)
        results.append(("1 WM_GETOBJECT", n))
        print("[1 WM_GETOBJECT] 节点数 =", n, "| 样本", names[:3])

        # 2) 系统屏幕阅读器标志 + 广播
        set_screenreader(True)
        broadcast_setting()
        time.sleep(2.0)
        n, names = node_count(h)
        results.append(("2 屏幕阅读器标志", n))
        print("[2 屏幕阅读器标志] 节点数 =", n, "| 样本", names[:3])

        # 3) 唤起主窗口（不抢焦点），再测
        u32.ShowWindow(h, SW_SHOWNOACTIVATE)
        time.sleep(1.2)
        n, names = node_count(h)
        results.append(("3 唤起窗口", n))
        print("[3 唤起窗口] 节点数 =", n, "| 样本", names[:4])
        w2 = qq_windows()
        print("   唤起后可见窗口数:", sum(1 for x in w2 if x["visible"]))

    finally:
        # 无论成功失败都还原系统标志
        try:
            set_screenreader(orig_sr)
            broadcast_setting()
            ok2, cur = get_screenreader()
            print("\n[还原] 屏幕阅读器标志 ->", cur, "| 一致" if ok2 and cur == orig_sr else "| 需人工核对")
        except Exception as e:
            print("[警告] 还原系统标志失败:", e)

    best = max(v for _, v in results)
    print("\n==== 结论 ====")
    for k, v in results:
        print("  %-22s %s" % (k, v))
    if best > 30:
        print("→ 不用重启 QQ：运行时手段已能拿到完整无障碍树（节点 %s）。" % best)
        print("  可直接跑： python watch_ui.py --probe")
    else:
        print("→ 运行时手段无效（最高 %s 个节点）。自动点开需带参数重启一次官方 QQ。" % best)
        print("  注意：媒体落盘不依赖这一步，手动点开转发后跑 一键归集.cmd 即可。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
