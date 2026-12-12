# -*- coding: utf-8 -*-
"""probe_query_loop -- 连续调 N 次 QQ 进程查询，报告耗时与是否走了 powershell。

配合 probe_console_watch 做 AB 对照：查询循环在跑的同时盯桌面，
旧实现每 30 秒闪一个 powershell 窗口，新实现应当一个都不闪。
用法：python probe_query_loop.py [次数] [间隔秒]
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import check_env as C  # noqa: E402

n = int(sys.argv[1]) if len(sys.argv) > 1 else 12
gap = float(sys.argv[2]) if len(sys.argv) > 2 else 5.0

spawned = []
orig_cim = C.qq_processes_cim


def counted_cim():
    spawned.append(time.time())
    return orig_cim()


C.qq_processes_cim = counted_cim

tot = 0.0
for i in range(n):
    t0 = time.time()
    rows, err = C.qq_processes()
    ms = (time.time() - t0) * 1000
    tot += ms
    print("  #%02d %6.1f ms  %d 个 QQ 进程  err=%r" % (i + 1, ms, len(rows), err or ""),
          flush=True)
    if i + 1 < n:
        time.sleep(gap)

print("合计 %d 次，平均 %.1f ms；其中走 powershell/CIM 的次数 = %d"
      % (n, tot / max(1, n), len(spawned)))
