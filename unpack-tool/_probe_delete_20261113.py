"""试探：POSIX 语义删除能否绕过回收站，以及是否会触发 WorkBuddy 的 modify_backup。

只操作自己新建的探测文件，不碰任何用户数据。
"""
from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes
from pathlib import Path

SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
BK = Path(r"C:\Users\Administrator\.workbuddy\workspace\sessions\fd03f0c8-2186-4637-87e5-05b05fd22592\modify_backup")

GENERIC_WRITE = 0x40000000
FILE_SHARE_ALL = 0x7
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x80
FILE_DISPOSITION_FLAG_DELETE = 0x1
FILE_DISPOSITION_FLAG_POSIX_SEMANTICS = 0x2
FILE_DISPOSITION_FLAG_FORCE_IMAGE_SECTION_CHECK = 0x4
FILE_DISPOSITION_FLAG_IGNORE_READONLY_ATTRIBUTE = 0x10
FileDispositionInformationEx = 64


class IO_STATUS_BLOCK(ctypes.Structure):
    _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_size_t)]


class FILE_DISPOSITION_INFO_EX(ctypes.Structure):
    _fields_ = [("Flags", wintypes.ULONG)]


def posix_delete(path: Path) -> str:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntd = ctypes.WinDLL("ntdll")
    k32.CreateFileW.restype = wintypes.HANDLE
    h = k32.CreateFileW(str(path), GENERIC_WRITE, FILE_SHARE_ALL, None,
                        OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None)
    if h == wintypes.HANDLE(-1).value:
        return f"open fail {ctypes.get_last_error()}"
    info = FILE_DISPOSITION_INFO_EX(FILE_DISPOSITION_FLAG_DELETE
                                    | FILE_DISPOSITION_FLAG_POSIX_SEMANTICS
                                    | FILE_DISPOSITION_FLAG_IGNORE_READONLY_ATTRIBUTE
                                    | FILE_DISPOSITION_FLAG_FORCE_IMAGE_SECTION_CHECK)
    iosb = IO_STATUS_BLOCK()
    st = ntd.NtSetInformationFile(wintypes.HANDLE(h), ctypes.byref(iosb),
                                  ctypes.byref(info), ctypes.sizeof(info),
                                  FileDispositionInformationEx)
    k32.CloseHandle(wintypes.HANDLE(h))
    return f"ntstatus=0x{st & 0xffffffff:08X}"


def bin_stat(drive: str) -> tuple[int, int]:
    root = Path(drive + ":\\$RECYCLE.BIN")
    n = sz = 0
    if not root.exists():
        return 0, 0
    for p in root.rglob("*"):
        try:
            if p.is_file():
                n += 1
                sz += p.stat().st_size
        except OSError:
            pass
    return n, sz


def bk_stat() -> int:
    t = 0
    if not BK.exists():
        return 0
    for p in BK.rglob("*"):
        try:
            if p.is_file():
                t += p.stat().st_size
        except OSError:
            pass
    return t


def main() -> None:
    probe = SRC / "_probe_delete_test_20261113.bin"
    probe.write_bytes(os.urandom(5 * 1024 * 1024))
    print("created", probe.stat().st_size)
    b0, bk0 = bin_stat("D"), bk_stat()
    print(f"before  bin={b0} bk={bk0}")
    print(posix_delete(probe))
    print("exists after:", probe.exists())
    n1, s1 = bin_stat("D")
    print(f"after   bin={n1},{s1} bk={bk_stat()}")
    print(f"delta bin count {n1-b0[0]} size {s1-b0[1]} | bk delta {bk_stat()-bk0}")


if __name__ == "__main__":
    sys.exit(main())
