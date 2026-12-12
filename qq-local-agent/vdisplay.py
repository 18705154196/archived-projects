"""把 QQ 窗口挪到「不接物理屏幕」的显示器上，让界面作业不打扰本地桌面。

背景（2026-11-16）：
    实测已确认，UIA 的 DoDefaultAction 要求窗口「可见 + 前台」，
    所以 alpha=0 / 移出屏幕 / DWM cloak / 分层窗口 这些隐藏手法全部不可用
    （详见 README 的事故复盘与隐藏手法全表）。

    但「可见」不等于「必须出现在你眼前」：Windows 允许存在一块
    没有物理面板的显示器（虚拟显示器驱动，如 VirtualDisplayDriver / IddSampleDriver）。
    把 QQ 挪到那块屏上，窗口仍然是正常可见窗口（UIA 照常可用），
    而你面前的物理屏上什么都没有。

    这就是用户最早问的「移到桌面可见范围之外」——当时判断做不到，
    是因为机器上只有一块屏；装上虚拟显示器之后这件事就成立了。

降级策略：
    机器上只有一块显示器时，本模块所有函数都是 no-op，
    返回 (False, 原因)，调用方照原样跑，不改变任何现有行为。
"""

import ctypes
import json
import os
import time
from ctypes import wintypes

SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010

# 经典版（老）QQ 的安装结构是 ...\Tencent\QQ\Bin\QQ.exe。
# 它跟 QQNT 共用进程名 QQ.exe，但对我们完全没用：不登录目标号、不参与归集，
# 我们也操作不了它的界面。2026-11-16 实测它就因为同名被顺手挪到了藏身屏，
# 用户一眼就发现了——所以这里必须按「安装路径」而不是「进程名」区分。
LEGACY_QQ_MARK = os.path.normcase(os.sep + "tencent" + os.sep + "qq" + os.sep + "bin" + os.sep)


def is_qqnt_row(row):
    """纯函数：这个进程是不是我们要操作的 QQNT（而不是经典版老 QQ）。

    判据只看 exe 路径里的 `\\Tencent\\QQ\\Bin\\` 段：
      经典版  F:\\Program Files (x86)\\Tencent\\QQ\\Bin\\QQ.exe  → False
      QQNT    F:\\Program Files\\QQ.exe                        → True
    拿不到路径时按 QQNT 处理（fast 查询走 QueryFullProcessImageName，正常都有路径）。
    """
    exe = (row or {}).get("exe") or ""
    if not exe:
        return True
    return LEGACY_QQ_MARK not in os.path.normcase(exe)


def qqnt_pids(rows):
    """纯函数：从进程表里挑出 QQNT 的 pid 集合。"""
    return {int(r["pid"]) for r in (rows or []) if is_qqnt_row(r)}


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD),
                ("szDevice", ctypes.c_wchar * 32)]


_MONITORENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_int, wintypes.HMONITOR,
                                      wintypes.HDC, ctypes.POINTER(wintypes.RECT),
                                      wintypes.LPARAM)


def _u32():
    return ctypes.WinDLL("user32", use_last_error=True)


def monitors():
    """枚举显示器。返回 [{device, rect:(l,t,r,b), primary}]，按 device 名排序。"""
    u32 = _u32()
    out = []

    def cb(hmon, hdc, lprc, lp):
        mi = MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(mi)
        if u32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            out.append({
                "device": mi.szDevice,
                "rect": (mi.rcMonitor.left, mi.rcMonitor.top,
                         mi.rcMonitor.right, mi.rcMonitor.bottom),
                "primary": bool(mi.dwFlags & 1),
            })
        return 1

    try:
        u32.EnumDisplayMonitors(None, None, _MONITORENUMPROC(cb), 0)
    except Exception:
        return []
    out.sort(key=lambda m: m["device"])
    return out


def choose(ms, target=None):
    """从显示器列表里挑一块用来藏 QQ 的屏；挑不到返回 None。

    纯函数，便于单测：不碰系统。
      - 指定 target（设备名前缀）时优先用它；
      - 否则取「非主屏」里面积最小的那块（虚拟屏一般给小分辨率）。
    """
    if not ms:
        return None
    if target:
        t = str(target).lower()
        for m in ms:
            if m["device"].lower().startswith(t) or t in m["device"].lower():
                return m
    others = [m for m in ms if not m["primary"]]
    if not others:
        return None
    others.sort(key=lambda m: (m["rect"][2] - m["rect"][0]) *
                (m["rect"][3] - m["rect"][1]))
    return others[0]


def find_qq_hwnd():
    """找 QQ 可见主窗口（按面积取最大）。找不到返回 0。"""
    try:
        import win32gui
        import win32process
        from check_env import qq_processes
    except Exception:
        return 0
    rows, err = qq_processes()
    if err or not rows:
        return 0
    pids = qqnt_pids(rows)
    best = [0, 0]

    def cb(h, _):
        try:
            if not win32gui.IsWindowVisible(h):
                return True
            if win32gui.GetClassName(h) != "Chrome_WidgetWin_1":
                return True
            _, pid = win32process.GetWindowThreadProcessId(h)
            if pid not in pids:
                return True
            l, t, r, b = win32gui.GetWindowRect(h)
            area = max(0, r - l) * max(0, b - t)
            if area > best[0]:
                best[0], best[1] = area, h
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(cb, None)
    except Exception:
        return 0
    return int(best[1])


def fit_rect(win_w, win_h, rect, margin=40, min_w=560, min_h=400):
    """算出窗口在目标屏上的落点与尺寸；屏太小就缩进屏内。纯函数。

    返回 (x, y, w, h)；屏小到连最小窗口都放不下时返回 None。

    为什么要缩：QQ 主窗口常见尺寸 1180x940。虚拟屏如果只有 800x600，
    窗口会跨过屏边界、露出一半在物理屏上——那就白藏了。
    """
    ml, mt, mr, mb = rect
    avail_w = (mr - ml) - 2 * margin
    avail_h = (mb - mt) - 2 * margin
    if avail_w < min_w or avail_h < min_h:
        return None
    w = min(int(win_w), avail_w)
    h = min(int(win_h), avail_h)
    x = ml + margin + (avail_w - w) // 2
    y = mt + margin + (avail_h - h) // 2
    return x, y, w, h


def park(hwnd=0, target=None, margin=40):
    """把 QQ 窗口挪到藏身屏。返回 (ok, 中文原因)。"""
    u32 = _u32()
    if not hwnd:
        hwnd = find_qq_hwnd()
    if not hwnd:
        return False, "找不到可见的 QQ 主窗口（可能在托盘里）"

    ms = monitors()
    tgt = choose(ms, target)
    if not tgt:
        return False, "只有 %d 块显示器，没有可以藏 QQ 的屏" % len(ms)

    try:
        if u32.IsZoomed(wintypes.HWND(hwnd)):
            # 不自动还原最大化窗口：那要走 ShowWindow，属于 11-13 事故的敏感动作。
            return False, "QQ 窗口是最大化状态，不自动还原"
        rc = wintypes.RECT()
        if not u32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rc)):
            return False, "读不到窗口位置"
        w, h = rc.right - rc.left, rc.bottom - rc.top
        if w <= 0 or h <= 0:
            return False, "窗口尺寸异常（%dx%d）" % (w, h)
        fit = fit_rect(w, h, tgt["rect"], margin=margin)
        if fit is None:
            ml, mt, mr, mb = tgt["rect"]
            return False, "藏身屏太小（%dx%d），放不下 QQ 窗口" % (mr - ml, mb - mt)
        x, y, nw, nh = fit
        if (rc.left, rc.top) == (x, y) and (w, h) == (nw, nh):
            return True, "已经在那块屏上（%s）" % tgt["device"]
        ok = u32.SetWindowPos(wintypes.HWND(hwnd), None, int(x), int(y),
                              int(nw), int(nh), SWP_NOZORDER | SWP_NOACTIVATE)
        if not ok:
            return False, "SetWindowPos 失败（err=%s）" % ctypes.get_last_error()
        rc2 = wintypes.RECT()
        u32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rc2))
        if abs(rc2.left - x) > 3 or abs(rc2.top - y) > 3:
            return False, "挪到 (%d,%d) 后实际停在 (%d,%d)" % (x, y, rc2.left, rc2.top)
        mr2, mb2 = tgt["rect"][2], tgt["rect"][3]
        if rc2.right > mr2 or rc2.bottom > mb2:
            return False, ("窗口没能完全收进藏身屏（右下 %d/%d，屏 %d/%d），会跨屏露出"
                           % (rc2.right, rc2.bottom, mr2, mb2))
        return True, "已挪到 %s (%d,%d) %dx%d" % (
            tgt["device"], rc2.left, rc2.top,
            rc2.right - rc2.left, rc2.bottom - rc2.top)
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)


def ensure_parked(target=None):
    """供界面脚本调用：有藏身屏就挪过去，没有就静默返回。"""
    ok, why = park(0, target=target)
    return ok, why


# QQ 各个部分用不同窗口类：主面板/聊天窗是 Chrome_WidgetWin_1，
# 播放器和浮层是 TXGuiFoundation。只认 Chrome_WidgetWin_1 会漏掉弹出来的视频窗。
QQ_CLASSES = ("Chrome_WidgetWin_1", "TXGuiFoundation", "TXGFLayerMask")


def qq_windows(pids=None, min_area=12000, classes=QQ_CLASSES, include_legacy=False):
    """枚举 QQ 进程里「可见且有实际尺寸」的顶层窗口。

    为什么要批量：主面板挪到藏身屏之后，点开「XX的聊天记录」、弹出视频播放器
    都是**新窗口**，它们会照旧出现在物理屏上——单挪主窗口等于只挡了一半。

    include_legacy=False（默认）：只认 QQNT。经典版老 QQ 的窗口类也叫
    TXGuiFoundation，按进程名筛会把它一起挪走——它跟我们毫无关系，
    挪走只会让用户莫名其妙（2026-11-16 实测踩到）。
    只有「把窗口还回主屏」时才需要 include_legacy=True。
    """
    try:
        import win32gui
        import win32process
    except Exception:
        return []
    if pids is None:
        try:
            from check_env import qq_processes
            rows, err = qq_processes()
            if err:
                return []
            pids = ({int(r["pid"]) for r in rows} if include_legacy
                    else qqnt_pids(rows))
        except Exception:
            return []
    pids = {int(p) for p in pids}
    out = []

    def cb(h, _):
        try:
            if not win32gui.IsWindowVisible(h):
                return True
            if win32gui.GetClassName(h) not in classes:
                return True
            _, pid = win32process.GetWindowThreadProcessId(h)
            if pid not in pids:
                return True
            l, t, r, b = win32gui.GetWindowRect(h)
            if max(0, r - l) * max(0, b - t) < min_area:
                return True
            out.append(int(h))
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(cb, None)
    except Exception:
        return []
    return out


def park_all(target=None, pids=None):
    """把 QQ 所有可见窗口都挪到藏身屏。返回 (成功数, 总数, 失败明细列表)。"""
    ms = monitors()
    if choose(ms, target) is None:
        return 0, 0, []
    wins = [h for h in (qq_windows(pids=pids) or []) if h]
    okn, fails = 0, []
    for h in wins:
        ok, why = park(h, target=target)
        if ok:
            okn += 1
        else:
            fails.append((h, why))
    return okn, len(wins), fails


def window_rect(hwnd):
    """读窗口矩形；读不到返回 None。"""
    rc = wintypes.RECT()
    if not _u32().GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rc)):
        return None
    return (rc.left, rc.top, rc.right, rc.bottom)


def center_in(hwnd, rect):
    """窗口中心是否落在 rect 里——用来判断「它本来就看得见」。"""
    rc = window_rect(hwnd)
    if not rc:
        return False
    cx = (rc[0] + rc[2]) // 2
    cy = (rc[1] + rc[3]) // 2
    return rect[0] <= cx < rect[2] and rect[1] <= cy < rect[3]


def back_to_primary(hwnd=0, margin=60):
    """把窗口挪回主屏中央（停止收集时用，别把 QQ 留在一块看不见的屏上）。"""
    u32 = _u32()
    if not hwnd:
        hwnd = find_qq_hwnd()
    if not hwnd:
        return False, "找不到可见的 QQ 主窗口"
    prim = next((m for m in monitors() if m["primary"]), None)
    if not prim:
        return False, "没有主屏"
    try:
        rc = wintypes.RECT()
        if not u32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rc)):
            return False, "读不到窗口位置"
        w, h = rc.right - rc.left, rc.bottom - rc.top
        if w <= 0 or h <= 0:
            return False, "窗口尺寸异常（%dx%d）" % (w, h)
        ml, mt, mr, mb = prim["rect"]
        x = max(ml, ml + (mr - ml - w) // 2)
        y = max(mt, mt + (mb - mt - h) // 3)
        # ★ 必须带 SWP_NOSIZE：cx/cy 传 0 且不带这个标志时，
        #   Win32 会把窗口尺寸真的设成 0×0（不是"保持不变"）。
        #   实测 QQ 会自己把尺寸纠正回来，但别的窗口不会——别赌。
        if not u32.SetWindowPos(wintypes.HWND(hwnd), None, int(x), int(y), 0, 0,
                                SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE):
            return False, "SetWindowPos 失败（err=%s）" % ctypes.get_last_error()
        rc2 = wintypes.RECT()
        u32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rc2))
        if abs(rc2.left - x) > 3 or abs(rc2.top - y) > 3:
            return False, "挪到 (%d,%d) 后实际停在 (%d,%d)" % (x, y, rc2.left, rc2.top)
        return True, "已挪回主屏 (%d,%d)" % (rc2.left, rc2.top)
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e)


def home_all(include_legacy=True, margin=60, only_outside=True):
    """把「跑到屏幕外」的 QQ 窗口全部挪回主屏；本来就在主屏的一律不动。

    方向与 park_all 相反，是「保你看得见」的动作，用在三个时机：
      1. 停止自动收集之后（别把 QQ 留在一块看不见的屏上）；
      2. 启动 QQ 之后（防它自己记住上次的虚拟屏坐标，导致登录界面看不见）；
      3. 手动 `vdisplay.py home`。

    默认 include_legacy=True：经典版老 QQ 如果被之前的版本误挪走，也要顺手带回来。
    返回 (移回数, 屏幕外个数, 失败列表)——第二个数只统计「真的需要动」的窗口，
    本来就在主屏的不计入，这样日志里「屏幕外 N 个」不会虚高。
    """
    prim = next((m for m in monitors() if m["primary"]), None)
    if not prim:
        return 0, 0, []
    wins = qq_windows(include_legacy=include_legacy)
    moved, outside, fails = 0, 0, []
    for h in wins:
        if only_outside and center_in(h, prim["rect"]):
            continue
        outside += 1
        ok, why = back_to_primary(h, margin=margin)
        if ok:
            moved += 1
        else:
            fails.append((h, why))
    return moved, outside, fails


def status():
    ms = monitors()
    tgt = choose(ms)
    return {"monitors": ms, "count": len(ms),
            "park_device": tgt["device"] if tgt else "",
            "can_park": bool(tgt)}


STILL_ACTIVE = 259


def _pid_alive(pid):
    """Windows 上判断进程是否还活着（只读，不发信号）。"""
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        try:
            code = wintypes.DWORD(0)
            if not k32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))
    except Exception:
        return False


def autopilot_alive(status_path=None):
    """总开关（auto.py）现在是否在跑：看它写的心跳 + 那个 pid 还在不在。

    ★ 刻意不 import switch 来判断：本模块会被 switch 反向引用
      （qq_visibility_line 里用到），顶层互导会成环。
    判据保守：没心跳、心跳超过 2 分钟（它 3 秒一次）、或 pid 已经死了，都算没在跑。
    """
    p = status_path or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "auto_status.json")
    try:
        with open(p, encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        return False
    if not st.get("running"):
        return False
    try:
        pid = int(st.get("pid") or 0)
        stamp = int(st.get("stamp") or 0)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if stamp and time.time() - stamp > 120:
        return False
    return _pid_alive(pid)


def leave_hidden_if_standalone():
    """界面脚本**单独**跑完时，把 QQ 送回主屏；经总开关跑则保持藏身。

    为什么必须区分这两种：
      · 经开关（auto 在跑）→ 总开关的语义是「开着就一直藏着」，
        这里要是也归位，就等于把用户刚定下的规则又破坏了一次。
      · 手动单独跑（`group_hunt.py` / `forward_images.py`）→ 没有开关这个状态可依赖，
        跑完必须还回来，否则你会遇到「命令跑完了，QQ 却不见了」。

    返回 (是否动了窗口, 中文说明)。单屏、或总开关在跑，都直接返回不动。
    """
    if choose(monitors()) is None:
        return False, "只有一块屏，不需要归位"
    if autopilot_alive():
        return False, "总开关在跑，保持藏身（归位由开关负责）"
    moved, outside, fails = home_all()
    if not outside:
        return False, "窗口本来就在主屏"
    return True, "这是开关之外单独运行的，跑完把 %d 个窗口送回主屏%s" % (
        moved, ("，%d 个没挪动" % len(fails)) if fails else "")


if __name__ == "__main__":
    import json
    import sys

    cmd = (sys.argv[1] if len(sys.argv) > 1 else "status").lower()
    if cmd == "park":
        ok, tot, fails = park_all()
        print("已挪 %d/%d 个 QQ 窗口到藏身屏" % (ok, tot))
        for h, why in fails:
            print("  未挪动 hwnd=%s：%s" % (h, why))
    elif cmd in ("home", "back"):
        moved, tot, fails = home_all()
        print("屏幕外 QQ 窗口 %d 个，已挪回主屏 %d 个" % (tot, moved))
        for h, why in fails:
            print("  未挪动 hwnd=%s：%s" % (h, why))
    else:
        st = status()
        print(json.dumps(st, ensure_ascii=False, indent=2))
        print("chosen:", choose(st["monitors"]))
        print("\n用法：vdisplay.py [status|park|home]")
