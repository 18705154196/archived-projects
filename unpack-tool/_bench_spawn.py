"""微基准：本机「进程创建」吞吐在多线程/多进程下能到多少。

动机：枚举是「一条候选 = 一次 7z t」，7z 单次校验本身只要几十毫秒，
真正的天花板是 Windows 进程创建 + 父进程开销。若多线程被 GIL 卡住，
多进程应该能线性扩；若多进程也压不上去，说明是 OS 级瓶颈（过滤驱动/句柄表锁）。
"""
from __future__ import annotations

import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from multiprocessing import freeze_support

EXE = r"C:\Windows\System32\cmd.exe"


def spawn_once() -> None:
    subprocess.run([EXE, "/c", "exit"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, creationflags=0x08000000)


def job(args: tuple[int, int]) -> float:
    n = args[0]
    t0 = time.perf_counter()
    for _ in range(n):
        spawn_once()
    return time.perf_counter() - t0


def main() -> int:
    n = 60
    print("== 线程 ==")
    for c in (1, 4, 8, 16):
        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=c) as ex:
            list(ex.map(lambda _: spawn_once(), range(n)))
        el = time.perf_counter() - t0
        print(f"  线程 {c:>2}: {n/el:>7.1f} spawn/秒  单次 {el*c/n*1000:>5.1f}ms")
    print("== 进程 ==")
    for c in (2, 4, 8, 12):
        t0 = time.perf_counter()
        with ProcessPoolExecutor(max_workers=c) as ex:
            list(ex.map(job, [(n, 0)] * c))
        el = time.perf_counter() - t0
        print(f"  进程 {c:>2}: {n*c/el:>7.1f} spawn/秒  单次 {el*c/(n*c)*1000:>5.1f}ms")
    return 0


if __name__ == "__main__":
    freeze_support()
    sys.exit(main())
