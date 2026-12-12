# -*- coding: utf-8 -*-
"""probe_cmdline -- 不启动 powershell 拿进程命令行（NtQueryInformationProcess）。

2026-11-16：auto.py 每 30 秒查一次 QQ 进程，原来走 powershell CIM，
每次都要新起一个控制台程序（已用 CREATE_NO_WINDOW 消掉闪窗，但仍是每秒级开销）。
这里验证「纯 ctypes + Toolhelp32 + ProcessCommandLineInformation(60)」能否
在毫秒级、零子进程的情况下拿到和 CIM 一样的结果。

只读：OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION) 查命令行，不注入、不改内存。
"""
import ctypes
import ctypes.wintypes as wt
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
ntdll = ctypes.WinDLL("ntdll")
psapi = ctypes.WinDLL("psapi", use_last_error=True)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TH32CS_SNAPPROCESS = 0x00000002
MAX_PATH = 260
ProcessCommandLineInformation = 60


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * MAX_PATH),
    ]


def pids_of(name):
    """纯函数：Toolhelp32 快照里所有 exe 名匹配的 pid（不碰目标进程）。"""
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap in (0, -1):
        return []
    out = []
    try:
        e = PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            if e.szExeFile.lower() == name.lower():
                out.append((int(e.th32ProcessID), int(e.th32ParentProcessID)))
            ok = k32.Process32NextW(snap, ctypes.byref(e))
    finally:
        k32.CloseHandle(snap)
    return out


def cmdline_of(pid):
    """ProcessCommandLineInformation(60)：只读查询，失败返回 None。"""
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return None
    try:
        need = wt.ULONG(0)
        ntdll.NtQueryInformationProcess(ctypes.c_void_p(h),
                                        ProcessCommandLineInformation,
                                        None, 0, ctypes.byref(need))
        if not need.value:
            return None
        buf = ctypes.create_string_buffer(need.value)
        st = ntdll.NtQueryInformationProcess(ctypes.c_void_p(h),
                                             ProcessCommandLineInformation,
                                             buf, need.value, ctypes.byref(need))
        if st != 0:
            return None
        # UNICODE_STRING { USHORT Len; USHORT MaxLen; PWSTR Buffer; }
        length = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ushort))[0]
        ptr = ctypes.cast(ctypes.byref(buf, 8), ctypes.POINTER(ctypes.c_void_p))[0]
        return ctypes.wstring_at(ptr, length // 2)
    except Exception:
        return None
    finally:
        k32.CloseHandle(h)


def exe_of(pid):
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(1024)
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        k32.CloseHandle(h)


def main():
    t0 = time.time()
    rows = pids_of("QQ.exe")
    fast = []
    for pid, ppid in rows:
        fast.append({"pid": pid, "ppid": ppid, "exe": exe_of(pid),
                     "cmd": cmdline_of(pid) or ""})
    ms = (time.time() - t0) * 1000
    print("Toolhelp32+NtQuery 用时 %.1f ms，找到 %d 个 QQ.exe" % (ms, len(fast)))
    for r in fast:
        print("  pid %-6s ppid %-6s %s" % (r["pid"], r["ppid"], (r["cmd"] or "")[:100]))

    import check_env
    t1 = time.time()
    cim, err = check_env.qq_processes()
    print("\nCIM 用时 %.0f ms，%d 条（err=%r）" % ((time.time() - t1) * 1000, len(cim), err))
    for r in cim:
        print("  pid %-6s %s" % (r["pid"], (r["cmd"] or "")[:100]))

    fast_pids = {r["pid"] for r in fast}
    cim_pids = {int(r["pid"]) for r in cim}
    print("\nPID 集合一致:", fast_pids == cim_pids, "| 仅 fast:", fast_pids - cim_pids,
          "| 仅 cim:", cim_pids - fast_pids)
    same = all(any(f["pid"] == int(c["pid"]) and f["cmd"].strip() == (c["cmd"] or "").strip()
                   for c in cim) for f in fast)
    print("命令行逐条一致:", same)


if __name__ == "__main__":
    main()
