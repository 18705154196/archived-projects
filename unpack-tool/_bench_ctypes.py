"""用 ctypes 直接调 CreateProcessW，判断 40ms 是 Python subprocess 开销还是 OS 级。

如果 ctypes 路径同样 ~40ms，说明每次创建进程都被系统/安全策略挂了钩子，
再提高并发也没用（子进程创建被串行化）；若 ctypes 明显更快，
则瓶颈在 subprocess 模块（管道、句柄、GIL），换实现即可提速。
"""
from __future__ import annotations

import ctypes
import time
from ctypes import wintypes

k32 = ctypes.WinDLL("kernel32", use_last_error=True)


class STARTUPINFO(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


k32.CreateProcessW.argtypes = [
    wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
    wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
    ctypes.POINTER(STARTUPINFO), ctypes.POINTER(PROCESS_INFORMATION),
]
k32.CreateProcessW.restype = wintypes.BOOL
k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
k32.CloseHandle.argtypes = [wintypes.HANDLE]
CREATE_NO_WINDOW = 0x08000000


def spawn(exe: str) -> float:
    si = STARTUPINFO()
    si.cb = ctypes.sizeof(si)
    si.dwFlags |= 1  # STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    pi = PROCESS_INFORMATION()
    t0 = time.perf_counter()
    ok = k32.CreateProcessW(exe, None, None, None, False, CREATE_NO_WINDOW,
                            None, None, ctypes.byref(si), ctypes.byref(pi))
    if not ok:
        raise OSError(ctypes.get_last_error())
    k32.WaitForSingleObject(pi.hProcess, 60000)
    k32.CloseHandle(pi.hThread)
    k32.CloseHandle(pi.hProcess)
    return (time.perf_counter() - t0) * 1000


if __name__ == "__main__":
    for exe in (r"C:\Windows\System32\hostname.exe", r"D:\unpack-tool\bin\7z\7z.exe"):
        for _ in range(5):
            spawn(exe)
        n = 25
        t0 = time.perf_counter()
        for _ in range(n):
            spawn(exe)
        print(f"ctypes CreateProcess  {exe.split(chr(92))[-1]:<14} {(time.perf_counter()-t0)/n*1000:>6.1f} ms")
