# -*- coding: utf-8 -*-
"""枚举进程，找出我们自己的去重工具残留。

任务名可能有中文，tasklist 编码又不可靠，用 ctypes 调 Win32 API 直接枚举。
"""
import ctypes
import ctypes.wintypes as wt

KEYWORDS = ("dedupe", "去重", "视频图片")
SELF = "dedupe_tool_probe"


def enum_processes():
    """返回 [(pid, name, cmdline)]。"""
    out = []
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    k32 = ctypes.windll.kernel32

    snapshot = k32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if snapshot == -1:
        return out

    class PROCESSENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD),
            ("th32ProcessID", wt.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
            ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260),
        ]

    pe = PROCESSENTRY32()
    pe.dwSize = ctypes.sizeof(PROCESSENTRY32)
    if not k32.Process32FirstW(snapshot, ctypes.byref(pe)):
        k32.CloseHandle(snapshot)
        return out

    while True:
        pid = pe.th32ProcessID
        name = pe.szExeFile
        cmd = ""
        try:
            h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if h:
                size = wt.DWORD(32768)
                buf = ctypes.create_unicode_buffer(size.value)
                if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                    cmd = buf.value
                k32.CloseHandle(h)
        except Exception:
            pass
        out.append((pid, name, cmd))
        if not k32.Process32NextW(snapshot, ctypes.byref(pe)):
            break
    k32.CloseHandle(snapshot)
    return out


if __name__ == "__main__":
    procs = enum_processes()
    print("系统进程总数: %d\n" % len(procs))
    hits = []
    for pid, name, cmd in procs:
        blob = "%s %s" % (name, cmd)
        if any(k.lower() in blob.lower() for k in KEYWORDS):
            # 排除本探测脚本自身
            if "dedupe_tool_probe" in blob:
                continue
            hits.append((pid, name, cmd))
    if hits:
        print("★ 找到去重工具相关进程 %d 个：" % len(hits))
        for pid, name, cmd in hits:
            print("   PID %-6d %-30s %s" % (pid, name, cmd[:90]))
    else:
        print("★ 没有找到任何去重工具残留进程 ✅")
