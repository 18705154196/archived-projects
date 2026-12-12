# -*- coding: utf-8 -*-
"""v2.0.13 回归：采样哈希阶段也要中途落库。

背景：以前只有「全量校验」阶段包了定时落库，采样阶段算出的几万条指纹全在
内存里。实测 3.5 万候选跑到 90% 点停止 → 全部作废，下次从零重算（USB 盘
上一次二十分钟）。

验证方式：跑到采样阶段就 stop()，然后查库 —— 必须有非空 sample_hash。
"""
import os
import shutil
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))

from dedupe import hashing, scanner                          # noqa: E402
from dedupe.library import Library                           # noqa: E402

FAIL = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAIL.append(msg)


def main():
    root = tempfile.mkdtemp(prefix="dedupe_v2013_")
    db = os.path.join(tempfile.mkdtemp(prefix="dedupe_v2013db_"), "t.db")
    try:
        # 80 个同尺寸文件 → 全部进候选，必须算采样哈希
        n = 80
        for i in range(n):
            p = os.path.join(root, "f%03d.jpg" % i)
            with open(p, "wb") as f:
                f.write(("%08d" % i).encode() * 128)    # 1024 字节
        # 放慢采样，保证 stop 时还在采样阶段
        real_sample = hashing.sample_hash

        def slow_sample(path, size):
            time.sleep(0.03)
            return real_sample(path, size)

        lib = Library(db)
        sc = scanner.Scanner(lib)
        scanner.sample_hash = slow_sample
        scanner.PERSIST_INTERVAL = 0.2      # 缩短落库间隔，测试不用等 45 秒
        try:
            th = threading.Thread(
                target=sc.scan, args=([root],), kwargs={"hash_workers": 2},
                daemon=True)
            th.start()
            # 等它进入 sample 阶段并跑一会儿
            t0 = time.time()
            while time.time() - t0 < 6:
                if sc.progress.get("phase") == "sample" and \
                        sc.progress.get("done", 0) > 5:
                    break
                time.sleep(0.05)
            time.sleep(0.6)                 # 让落库线程至少跑两轮
            phase_at_stop = sc.progress.get("phase")
            sc.stop()
            th.join(timeout=10)
        finally:
            scanner.sample_hash = real_sample
            scanner.PERSIST_INTERVAL = 45

        check(phase_at_stop == "sample",
              "停止时确实在采样阶段（phase=%s）" % phase_at_stop)
        check(scan_never_finished(sc), "扫描是被停止的，不是自然跑完")

        rows = []
        for v in lib.all_volumes():
            rows.extend(lib.files_for_serial(v.get("serial") or "",
                                             include_missing=True))
        with_sample = [r for r in rows if r.get("sample_hash")]
        print("    库里 %d 条记录，其中 %d 条已有采样指纹" %
              (len(rows), len(with_sample)))
        check(len(with_sample) > 0,
              "停止后库里保留已算出的采样指纹（%d 条）" % len(with_sample))
        check(len(with_sample) < n,
              "确实是中途停止（%d / %d），不是全量跑完" % (len(with_sample), n))
        lib.close()
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


def scan_never_finished(sc):
    return sc.progress.get("phase") != "done"


if __name__ == "__main__":
    sys.exit(main())
