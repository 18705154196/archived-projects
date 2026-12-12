"""一键停止：只关本目录拉起的进程，绝不按进程名批量杀。

★ 为什么不用 tasklist / 按名字杀
  - `taskkill /IM python.exe` 会连用户自己长跑的 Python 任务一起干掉（本机有这种事）。
  - tasklist 对中文路径不可靠，拿不到真实 exe 路径就没法判断"是不是我们拉起的"。

所以这里用 Toolhelp32 枚举 + QueryFullProcessImageNameW 取真实路径，
只终止 exe 落在本运行包目录下的进程。

★ QQ 进程不在本目录，靠命令行认（2026-11-01 逆向结论，见《NapCat加载机制分析》）
  `NapCatWinBootMain.exe` 用 CreateProcess 拉 QQ 时固定加上 `--enable-logging`，
  这是唯一能区分"NapCat 拉起的 QQ"和"用户自己点开的 QQ"的特征（管道名带 PID，跨会话不可用）。
  默认**只报告不杀**：万一判断有误，误杀掉用户正在聊天的 QQ 代价太大。
  确实要一并关，加 `--qq`。

顺序有讲究：先杀 launcher/机器人（它们会自动重启子进程），再杀内核，最后杀 QQ 子进程。
"""
from __future__ import annotations

import ctypes
import os
import sys
import time
from ctypes import wintypes

BASE = os.path.dirname(os.path.abspath(__file__)).lower()
TH32CS_SNAPPROCESS = 0x00000002
PROCESS_TERMINATE = 0x0001
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010

k32 = ctypes.windll.kernel32
ntdll = ctypes.windll.ntdll


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def _exe_path(pid: int) -> str:
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        k32.CloseHandle(h)


# ---------------------------------------------------------------- 命令行读取
class _UNICODE_STRING(ctypes.Structure):
    _fields_ = [("Length", wintypes.USHORT),
                ("MaximumLength", wintypes.USHORT),
                ("Buffer", ctypes.c_void_p)]


class _PROCESS_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [("Reserved1", ctypes.c_void_p),
                ("PebBaseAddress", ctypes.c_void_p),
                ("Reserved2", ctypes.c_void_p * 2),
                ("UniqueProcessId", ctypes.c_void_p),
                ("Reserved3", ctypes.c_void_p)]


def _cmdline(pid: int) -> str:
    """读目标进程命令行（原生 PEB，不依赖 PowerShell / WMI）。

    64 位进程布局：PEB+0x20 → ProcessParameters → +0x70 → CommandLine(UNICODE_STRING)
    读不到就返回空串（权限不足或位数不匹配），上层按"不是 NapCat 拉起的"处理。
    """
    h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
    if not h:
        return ""
    try:
        pbi = _PROCESS_BASIC_INFORMATION()
        ret = ntdll.NtQueryInformationProcess(
            wintypes.HANDLE(h), 0, ctypes.byref(pbi),
            ctypes.sizeof(pbi), None)
        if ret != 0 or not pbi.PebBaseAddress:
            return ""
        # PEB.ProcessParameters
        pp_ptr = ctypes.c_void_p()
        if not k32.ReadProcessMemory(wintypes.HANDLE(h),
                                     ctypes.c_void_p(pbi.PebBaseAddress + 0x20),
                                     ctypes.byref(pp_ptr), ctypes.sizeof(pp_ptr), None):
            return ""
        if not pp_ptr.value:
            return ""
        us = _UNICODE_STRING()
        if not k32.ReadProcessMemory(wintypes.HANDLE(h),
                                     ctypes.c_void_p(pp_ptr.value + 0x70),
                                     ctypes.byref(us), ctypes.sizeof(us), None):
            return ""
        if not us.Buffer or not us.Length:
            return ""
        n = us.Length // 2
        buf = ctypes.create_unicode_buffer(n + 1)
        if not k32.ReadProcessMemory(wintypes.HANDLE(h), ctypes.c_void_p(us.Buffer),
                                     buf, us.Length, None):
            return ""
        return buf.value
    except Exception:
        return ""
    finally:
        k32.CloseHandle(h)


def scan() -> list[tuple[int, str, str]]:
    """返回 [(pid, 进程名, 完整路径)]。"""
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == -1:
        return []
    out: list[tuple[int, str, str]] = []
    try:
        e = PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            out.append((int(e.th32ProcessID), str(e.szExeFile), _exe_path(int(e.th32ProcessID))))
            ok = k32.Process32NextW(snap, ctypes.byref(e))
    finally:
        k32.CloseHandle(snap)
    return out


def napcat_qq() -> list[tuple[int, str]]:
    """找出由 NapCatWinBootMain 拉起的 QQ.exe（命令行含 --enable-logging）。

    这是逆向分析里确认的唯一可靠特征：QQ 本体不在运行包目录下，
    靠路径判断不出来；靠进程名会连用户自己开的 QQ 一起算进去。
    管道名 `\\\\.\\pipe\\NapCat_<PID>` 带 PID，跨会话不可用于反查。
    """
    me = os.getpid()
    hit = []
    for pid, name, _path in scan():
        if pid == me or name.lower() != "qq.exe":
            continue
        cmd = _cmdline(pid)
        if "--enable-logging" in cmd:
            hit.append((pid, cmd))
    return hit



# 优先级：数字小的先杀
ORDER = {"python.exe": 0, "pythonw.exe": 0, "node.exe": 1,
         "NapCatWinBootMain.exe": 2, "napcatwinbootmain.exe": 2}


def rank(name: str) -> int:
    return ORDER.get(name.lower(), 3)


def targets() -> list[tuple[int, str, str]]:
    me = os.getpid()
    hit = []
    for pid, name, path in scan():
        if pid == me or not path:
            continue
        if not path.lower().startswith(BASE):
            continue
        hit.append((pid, name, path))
    hit.sort(key=lambda x: (rank(x[1]), x[0]))
    return hit


def kill(pid: int) -> bool:
    h = k32.OpenProcess(PROCESS_TERMINATE, False, pid)
    if not h:
        return False
    try:
        return bool(k32.TerminateProcess(h, 1))
    finally:
        k32.CloseHandle(h)


def main() -> int:
    items = targets()
    if not items:
        print("  没有找到需要关闭的进程（归集器当前没在跑）。")
    else:
        print(f"  发现 {len(items)} 个归集器进程，开始关闭：")
        for pid, name, _p in items:
            ok = kill(pid)
            print(f"    {'✓' if ok else '✗'} {name} (PID {pid})")
        time.sleep(2)
        left = targets()
        print()
        if left:
            print(f"  仍有 {len(left)} 个进程没关掉（可能正在退出，稍等再试一次）：")
            for pid, name, _p in left:
                print(f"    · {name} (PID {pid})")
            return 1
        print("  已全部关闭。3001 / 6099 / 8770 端口会随之释放。")

    # ---- 由 NapCat 拉起的 QQ 进程（命令行含 --enable-logging）----
    qqs = napcat_qq()
    if qqs:
        print()
        print(f"  另发现 {len(qqs)} 个由 NapCat 拉起的 QQ.exe：")
        for pid, cmd in qqs:
            print(f"    · PID {pid}   {cmd[:100]}")
        if "--qq" in sys.argv:
            for pid, _cmd in qqs:
                print(f"    {'✓' if kill(pid) else '✗'} QQ.exe (PID {pid})")
        else:
            print("    默认不动它（避免误杀用户自己开的 QQ）。")
            print("    确实要一并关闭，用：停止.cmd --qq")
    return 0


if __name__ == "__main__":
    sys.exit(main())
