# 清空 D 盘回收站（原生 kernel32 真删，多线程加速，绕过资源管理器卡死）
# 仅清 D 盘；不动 C/E/F；不动用户源文件。
import ctypes, os, time, sys, threading
from concurrent.futures import ThreadPoolExecutor

kernel = ctypes.windll.kernel32
LPCWSTR = ctypes.c_wchar_p
kernel.DeleteFileW.argtypes = [LPCWSTR]; kernel.DeleteFileW.restype = ctypes.c_int
kernel.RemoveDirectoryW.argtypes = [LPCWSTR]; kernel.RemoveDirectoryW.restype = ctypes.c_int
kernel.GetFileAttributesW.argtypes = [LPCWSTR]; kernel.GetFileAttributesW.restype = ctypes.c_uint32
kernel.SetFileAttributesW.argtypes = [LPCWSTR, ctypes.c_uint32]; kernel.SetFileAttributesW.restype = ctypes.c_int
FILE_ATTRIBUTE_READONLY = 1
INVALID = 0xFFFFFFFF

def lp(p: str) -> str:
    p = os.path.abspath(p)
    return p if p.startswith("\\\\?\\") else "\\\\?\\" + p

def rm_file(p: str) -> None:
    try:
        attr = kernel.GetFileAttributesW(lp(p))
        if attr != INVALID and (attr & FILE_ATTRIBUTE_READONLY):
            kernel.SetFileAttributesW(lp(p), 0)
        kernel.DeleteFileW(lp(p))
    except Exception:
        pass

def rm_dir(p: str) -> None:
    try:
        kernel.RemoveDirectoryW(lp(p))
    except Exception:
        pass

ROOT = r"D:\$RECYCLE.BIN"
LOG = r"D:\unpack-tool\logs\empty_bin.log"
logf = open(LOG, "w", encoding="utf-8", buffering=1)

def log(msg):
    ts = time.strftime("%H:%M:%S")
    logf.write(f"[{ts}] {msg}\n")
    print(f"[{ts}] {msg}", flush=True)

t0 = time.time()
if not os.path.isdir(ROOT):
    log("D 盘无回收站目录，跳过")
    sys.exit(0)

sids = [os.path.join(ROOT, d) for d in os.listdir(ROOT)
        if os.path.isdir(os.path.join(ROOT, d))]
log(f"发现 {len(sids)} 个 SID 回收站文件夹，开始清空")

total_files = 0
for sid in sids:
    # 收集该 SID 下所有文件
    files = []
    dirs = []
    for dp, dns, fns in os.walk(sid):
        for fn in fns:
            files.append(os.path.join(dp, fn))
        for dn in dns:
            dirs.append(os.path.join(dp, dn))
    n = len(files)
    log(f"  SID {os.path.basename(sid)}: 文件 {n} 个，开始删除")
    # 多线程删文件
    done = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        for _ in ex.map(rm_file, files):
            done += 1
            if done % 20000 == 0:
                log(f"    已删 {done}/{n}  ({(time.time()-t0):.0f}s)")
    # 倒序删目录
    dirs.sort(key=len, reverse=True)
    for d in dirs:
        rm_dir(d)
    rm_dir(sid)
    total_files += n
    log(f"  SID {os.path.basename(sid)} 完成，累计 {total_files} 个")

log(f"全部完成：共清掉 {total_files} 个文件，耗时 {(time.time()-t0):.0f}s")
