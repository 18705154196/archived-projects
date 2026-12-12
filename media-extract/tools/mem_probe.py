# -*- coding: utf-8 -*-
"""4 线程并发判大图，采样自身工作集峰值，验证降采样补丁是否压住内存尖峰。"""
import ctypes
import ctypes.wintypes as wt
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.runner import Runner                      # noqa: E402


class PMC(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD), ("PageFaultCount", wt.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
        ("PrivateUsage", ctypes.c_size_t),
    ]


_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_psapi = ctypes.WinDLL("psapi", use_last_error=True)
_psapi.GetProcessMemoryInfo.argtypes = [wt.HANDLE, ctypes.POINTER(PMC), wt.DWORD]
_psapi.GetProcessMemoryInfo.restype = wt.BOOL
_k32.GetCurrentProcess.restype = wt.HANDLE


def mem_mb():
    c = PMC()
    c.cb = ctypes.sizeof(PMC)
    ok = _psapi.GetProcessMemoryInfo(_k32.GetCurrentProcess(), ctypes.byref(c), c.cb)
    if not ok:
        raise OSError(ctypes.get_last_error())
    return c.WorkingSetSize // 2**20, c.PeakWorkingSetSize // 2**20


_peak = [0]
_stop = threading.Event()


def _sampler():
    while not _stop.is_set():
        try:
            cur, _pk = mem_mb()
            _peak[0] = max(_peak[0], cur)
        except OSError:
            pass
        time.sleep(0.1)


USAGE = """mem_probe.py —— 4 线程并发判大图，采样工作集峰值（内存探针）

用法:
    python tools/mem_probe.py <图片目录>    # 跑一轮并发判定并采样内存峰值
    python tools/mem_probe.py --help        # 只打印本帮助

注意: 不带参数直接跑会真的开始一轮 4 线程判定（耗时按图片量算，可能好几分钟）。
"""

if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    # --help 必须只打印帮助：否则会被忽略后直接进主流程
    #（retry_forever 会启动无限重判循环、mem_probe 会真跑一轮判定）
    if '-h' in sys.argv or '--help' in sys.argv:
        print(USAGE)
        raise SystemExit(0)
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    folder = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "_tmp", "many")
    files = [os.path.join(folder, f) for f in sorted(os.listdir(folder))]
    r = Runner(out_root=os.path.join(os.path.dirname(folder), "out"),
               do_extract=False, workers=1, threads=4)
    print("基线内存 %d MB，样本 %d 个" % (mem_mb()[0], len(files)), flush=True)

    th = threading.Thread(target=_sampler, daemon=True)
    th.start()
    t = time.time()
    st = r.run_items([(p, "image", os.path.getsize(p), 0.0) for p in files])
    dur = time.time() - t
    _stop.set()
    th.join(1)

    cur, pk = mem_mb()
    print("判定结果 %s  错误 %d  耗时 %.1fs" % (st["tiers"], st["errors"], dur))
    print("采样峰值 %d MB（结束后回落到 %d MB）" % (_peak[0], cur))
