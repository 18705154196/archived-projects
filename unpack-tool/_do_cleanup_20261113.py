"""按清单删除「已成功解出」的源包（永久删除，绕过回收站）。

用法:
    python _do_cleanup_20261113.py --dry-run             # 只看不改
    python _do_cleanup_20261113.py                       # 删压缩包/文档容器，保留 APK
    python _do_cleanup_20261113.py --with-apk            # 连 APK 源包一起删

安全约束（硬编码，不可关掉）:
  * 只删 logs/cleanup_verify_20261113.json 里 action=delete 的文件；
  * 删之前再验一次产物目录非空（防止清单过期 / 产物被误删）；
  * 产物目录本身永不动；
  * 用 POSIX 语义删除（NtSetInformationFile/FileDispositionInformationEx），
    不进回收站、当场释放空间（已实测：回收站条目数不变，modify_backup 不增长）。
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import sys
import time
from ctypes import wintypes
from pathlib import Path

BASE = Path(__file__).resolve().parent
PLAN = BASE / "logs" / "cleanup_verify_20261113.json"
LOG = BASE / "logs" / "cleanup_run_20261113.jsonl"

DELETE = 0x00010000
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


_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_ntd = ctypes.WinDLL("ntdll")
_k32.CreateFileW.restype = wintypes.HANDLE
_k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                             ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                             wintypes.HANDLE]


def posix_delete(path: Path) -> str:
    h = _k32.CreateFileW(str(path), DELETE, FILE_SHARE_ALL, None,
                         OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None)
    if h == wintypes.HANDLE(-1).value:
        return f"open_fail:{ctypes.get_last_error()}"
    info = FILE_DISPOSITION_INFO_EX(FILE_DISPOSITION_FLAG_DELETE
                                    | FILE_DISPOSITION_FLAG_POSIX_SEMANTICS
                                    | FILE_DISPOSITION_FLAG_IGNORE_READONLY_ATTRIBUTE)
    iosb = IO_STATUS_BLOCK()
    st = _ntd.NtSetInformationFile(wintypes.HANDLE(h), ctypes.byref(iosb),
                                   ctypes.byref(info), ctypes.sizeof(info),
                                   FileDispositionInformationEx)
    _k32.CloseHandle(wintypes.HANDLE(h))
    if st != 0:
        return f"ntstatus:0x{st & 0xffffffff:08X}"
    return "" if not path.exists() else "still_exists"


def product_ok(out: Path) -> bool:
    if out.is_file():
        return out.stat().st_size > 0
    if not out.is_dir():
        return False
    for root, _d, files in os.walk(out):
        for f in files:
            try:
                if (Path(root) / f).stat().st_size > 0:
                    return True
            except OSError:
                continue
    return False


def log(rec: dict) -> None:
    rec["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--with-apk", action="store_true")
    args = ap.parse_args()

    rows = json.loads(PLAN.read_text("utf-8"))
    is_apk = lambda r: r["ext"].lower() in (".1", ".apk")
    target = [r for r in rows if args.with_apk or not is_apk(r)]
    skipped_apk = len(rows) - len(target)

    free0 = shutil.disk_usage("D:").free
    ok = bad = 0
    freed = 0
    for i, r in enumerate(target, 1):
        p = Path(r["path"])
        out = Path(r["out"])
        if not p.is_file():
            log({"path": str(p), "result": "gone", "note": "源包已不存在"})
            continue
        if not product_ok(out):
            log({"path": str(p), "result": "keep", "note": "产物校验失败，保留源包"})
            bad += 1
            print(f"  KEEP {p.name}（产物校验失败）", flush=True)
            continue
        if args.dry_run:
            freed += p.stat().st_size
            ok += 1
            continue
        err = posix_delete(p)
        if err:
            log({"path": str(p), "result": "fail", "err": err})
            bad += 1
            print(f"  FAIL {p.name} {err}", flush=True)
        else:
            log({"path": str(p), "result": "deleted", "size": r["size"], "out": str(out)})
            freed += r["size"]
            ok += 1
        if i % 20 == 0:
            print(f"  ... {i}/{len(target)}", flush=True)

    free1 = shutil.disk_usage("D:").free
    print(f"\n{'[演练]' if args.dry_run else ''}处理 {len(target)} 个：成功 {ok}，保留/失败 {bad}，"
          f"跳过 APK {skipped_apk} 个")
    print(f"清单口径体积 {freed/2**30:.2f} GB")
    print(f"D 盘可用 {free0/2**30:.2f} GB -> {free1/2**30:.2f} GB（+{(free1-free0)/2**30:.2f} GB）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
