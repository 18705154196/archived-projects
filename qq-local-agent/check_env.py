# -*- coding: utf-8 -*-
"""check_env -- 只读体检：确认官方 QQ 是否以无障碍模式运行，以及缓存是否可用。

绝不启动/重启/退出 QQ。重启 QQ = 一次登录尝试，是账号风控最敏感的动作，
只能由账号持有人自己决定何时做。本脚本只报告，不代做。
"""
import ctypes
import json
import os
import subprocess
import sys

QQ_EXE = r"F:\Program Files\QQ.exe"
FLAG = "--force-renderer-accessibility"

try:  # 子进程静默参数（不闪控制台）；单文件拷走时退化为只有 creationflags
    import procutil as _pu
except Exception:  # pragma: no cover
    class _pu(object):
        @staticmethod
        def hidden(**kw):
            kw["creationflags"] = 0x08000000
            return kw


def qq_processes_cim():
    """用 CIM 精确取命令行（tasklist 对中文不可靠）。

    缺点：每次要起一个 powershell（≈266 ms、约 100 MB 进程）。降级备份用。
    """
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='QQ.exe'\" | "
          "ForEach-Object { \"$($_.ProcessId)|$($_.ExecutablePath)|$($_.CommandLine)\" }")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, text=True, timeout=25, errors="ignore",
                           **_pu.hidden())
        out = r.stdout or ""
    except Exception as e:
        return [], f"CIM 查询失败: {e}"
    rows = []
    for line in out.splitlines():
        parts = line.split("|", 2)
        if len(parts) >= 3 and parts[0].strip().isdigit():
            rows.append({"pid": int(parts[0].strip()), "exe": parts[1].strip(),
                         "cmd": parts[2].strip()})
    return rows, ""


# ---------------------------------------------------------------- 零子进程查询
# 2026-11-16：auto.py 每 30 秒查一次 QQ 进程。原来走 powershell，桌面上会闪黑框，
# 且每次 ~266 ms + 一个新进程。这里改成纯 ctypes：
#   Toolhelp32 快照取 pid/exe → OpenProcess(QUERY_LIMITED) + NtQueryInformationProcess(60)
#   取命令行。实测 4.6 ms，与 CIM 结果逐条一致（10 个进程全等），不再起任何子进程。
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_ntdll = ctypes.WinDLL("ntdll")

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TH32CS_SNAPPROCESS = 0x00000002
_MAX_PATH = 260
_ProcessCommandLineInformation = 60


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_ulong),
        ("cntUsage", ctypes.c_ulong),
        ("th32ProcessID", ctypes.c_ulong),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", ctypes.c_ulong),
        ("cntThreads", ctypes.c_ulong),
        ("th32ParentProcessID", ctypes.c_ulong),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.c_ulong),
        ("szExeFile", ctypes.c_wchar * _MAX_PATH),
    ]


def _pids_of(exe_name):
    """Toolhelp32 快照里 exe 名匹配的 [(pid, ppid)]，纯只读，不碰目标进程。"""
    snap = k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if snap in (0, -1):
        return []
    out = []
    try:
        e = _PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            if e.szExeFile.lower() == exe_name.lower():
                out.append((int(e.th32ProcessID), int(e.th32ParentProcessID)))
            ok = k32.Process32NextW(snap, ctypes.byref(e))
    finally:
        k32.CloseHandle(snap)
    return out


def _image_of(pid):
    h = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        n = ctypes.c_ulong(1024)
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            return buf.value
        return ""
    finally:
        k32.CloseHandle(h)


def _cmdline_of(pid):
    """ProcessCommandLineInformation(60)：只读查询命令行，失败返回 None。"""
    h = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        need = ctypes.c_ulong(0)
        _ntdll.NtQueryInformationProcess(ctypes.c_void_p(h),
                                         _ProcessCommandLineInformation,
                                         None, 0, ctypes.byref(need))
        if not need.value:
            return None
        buf = ctypes.create_string_buffer(need.value)
        st = _ntdll.NtQueryInformationProcess(ctypes.c_void_p(h),
                                              _ProcessCommandLineInformation,
                                              buf, need.value, ctypes.byref(need))
        if st != 0:
            return None
        # UNICODE_STRING { USHORT Length; USHORT MaxLen; PWSTR Buffer; }
        length = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ushort))[0]
        ptr = ctypes.cast(ctypes.byref(buf, 8), ctypes.POINTER(ctypes.c_void_p))[0]
        return ctypes.wstring_at(ptr, length // 2)
    except Exception:
        return None
    finally:
        k32.CloseHandle(h)


def qq_processes_fast():
    """零子进程版：毫秒级返回同样结构的 [(pid, exe, cmd)]。"""
    rows = []
    for pid, _ppid in _pids_of("QQ.exe"):
        rows.append({"pid": pid, "exe": _image_of(pid), "cmd": _cmdline_of(pid) or ""})
    return rows, ""


def qq_processes(prefer="auto"):
    """默认走 fast；拿不到或结果为空时回退 CIM（例如权限/沙箱限制）。"""
    if prefer != "cim":
        try:
            rows, err = qq_processes_fast()
            if rows or prefer == "fast":
                return rows, err
        except Exception as e:
            if prefer == "fast":
                return [], "fast 查询失败: %s: %s" % (type(e).__name__, e)
    return qq_processes_cim()


def visible_windows():
    import win32gui
    cands = []

    def cb(h, _):
        try:
            if win32gui.GetClassName(h) == "Chrome_WidgetWin_1" and win32gui.GetWindowText(h) == "QQ":
                l, t, r, b = win32gui.GetWindowRect(h)
                cands.append({"hwnd": h, "area": (r - l) * (b - t),
                              "visible": bool(win32gui.IsWindowVisible(h))})
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(cb, None)
    except Exception:
        pass
    return cands


def cache_stats(uin, data_root):
    base = os.path.join(data_root, str(uin), "nt_qq", "nt_data")
    out = {"base": base, "exists": os.path.isdir(base), "pic": 0, "video": 0,
           "mp4": 0, "bytes": 0, "newest": 0}
    if not out["exists"]:
        return out
    for kind in ("Pic", "Video"):
        top = os.path.join(base, kind)
        if not os.path.isdir(top):
            continue
        for dp, dn, fn in os.walk(top):
            for f in fn:
                try:
                    st = os.stat(os.path.join(dp, f))
                except OSError:
                    continue
                out[kind.lower()] += 1
                out["bytes"] += st.st_size
                out["newest"] = max(out["newest"], st.st_mtime)
                if f.lower().endswith(".mp4"):
                    out["mp4"] += 1
    return out


def main():
    rows, err = qq_processes()
    mains = [r for r in rows if "--type=" not in r["cmd"] and QQ_EXE.lower() in r["exe"].lower()]
    with_flag = [r for r in rows if FLAG in r["cmd"]]
    wins = visible_windows()
    big = [w for w in wins if w["area"] > 300 * 250]

    # 藏身屏：有第二块显示器（虚拟显示器/副屏）时，界面作业会把 QQ 挪上去，
    # 你面前的物理屏上就不会出现窗口。只有一块屏时这里是空字符串。
    try:
        import vdisplay as _vd
        _ms = _vd.monitors()
        _tgt = _vd.choose(_ms)
        # 顺手查「有没有 QQ 窗口跑到屏幕外」：这是用户说「看不到 QQ」时最常见的真因
        _off = 0
        _prim = next((m for m in _ms if m["primary"]), None)
        if _prim:
            for _h in _vd.qq_windows(include_legacy=True):
                if not _vd.center_in(_h, _prim["rect"]):
                    _off += 1
        park_info = {"count": len(_ms), "device": _tgt["device"] if _tgt else "",
                     "off_screen_windows": _off}
    except Exception as e:
        park_info = {"count": -1, "device": "", "off_screen_windows": -1,
                     "error": "%s: %s" % (type(e).__name__, e)}

    report = {
        "qq_exe_exists": os.path.isfile(QQ_EXE),
        "qq_process_count": len(rows),
        "main_processes": [{"pid": r["pid"], "cmd": r["cmd"][:120]} for r in mains],
        "accessibility_flag_found": bool(with_flag),
        "flag_pids": [r["pid"] for r in with_flag],
        "window_candidates": len(wins),
        "main_windows": big,
        "window_visible": any(w["visible"] for w in big),
        "park_screen": park_info,
        "cim_error": err,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))

    print("\n---- 结论 ----")
    issues = []
    if not report["qq_exe_exists"]:
        issues.append("找不到官方 QQ 主程序，检查 QQ_EXE 路径")
    if not mains:
        issues.append("官方 QQ 当前未运行")
    if not report["accessibility_flag_found"]:
        issues.append("QQ 未带 --force-renderer-accessibility：无障碍树只有框架层，无法自动点开转发卡片")
    if big and not report["window_visible"]:
        issues.append("QQ 主窗口不可见（收进托盘/被最小化），UIA 读取会失败")
    if park_info.get("off_screen_windows", 0) > 0:
        issues.append("有 %d 个 QQ 窗口在当前屏幕之外（多半是被挪到了藏身屏）："
                      "看不到就双击 启动QQ-无障碍.cmd，它会自动归位" % park_info["off_screen_windows"])
    if not issues:
        print("OK：官方 QQ 已带无障碍开关且窗口可见，可以跑 watch_ui.py --probe 复检。")
    else:
        for i, s in enumerate(issues, 1):
            print(f"{i}. {s}")

    if park_info.get("device"):
        print("藏身屏：检测到 %d 块显示器，界面作业会把 QQ 挪到 %s。"
              % (park_info["count"], park_info["device"]))
    else:
        print("藏身屏：只有 %d 块显示器，界面作业时 QQ 会显示在你面前。"
              % max(0, park_info.get("count", 0)))
        print("        想要「看不见」的效果，需要装一块虚拟显示器（见 使用说明.txt 第三节）。")

    # 缓存检查与 UIA 状态独立：即使 UIA 没就绪，媒体归集照样能跑
    cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
    uin, root = "<UIN>", r"D:\Documents\Tencent Files"
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, encoding="utf-8") as f:
                c = json.load(f)
            uin = str(c.get("uin") or uin)
            root = c.get("data_root") or root
        except Exception:
            pass
    cs = cache_stats(uin, root)
    import time
    print(f"\n缓存（uin={uin}）：Pic {cs['pic']} / Video {cs['video']} / mp4 {cs['mp4']} "
          f"/ {cs['bytes']/1024/1024:.1f} MB / 最近写入 "
          f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(cs['newest'])) if cs['newest'] else '-'}")
    if cs["exists"] and cs["mp4"]:
        print("媒体归集链路可用：即使不重启 QQ，手动点开转发后跑 media_sink.py 也能落盘。")

    if not report["accessibility_flag_found"] and mains:
        print("\n要启用自动点开（需账号持有人自行决定，本脚本不会代做）：")
        print("  1. 先正常退出 QQ（不要杀进程，避免登录态异常）")
        print(f'  2. 用带参数的快捷方式启动： "{QQ_EXE}" {FLAG}')
        print("  3. 跑 python watch_ui.py --probe，node_count 应远大于 30")
        print("  注意：每重启一次 QQ 就是一次登录尝试，别反复重启。")
    return 0


if __name__ == "__main__":
    import procutil as _pu          # 输出编码兜底
    _pu.harden_stdio()
    sys.exit(main())
