# -*- coding: utf-8 -*-
"""v2.0.17 回归：ETA 失真 + 停止时丢掉最后几十秒的指纹。

两个都是用户实际撞到的：
1) 界面写"还需 2 分钟"，实际 15 分钟还没完 —— 快速校验每文件只读 1.5MB，
   但代码把整个文件大小记成已读字节，速率被算成 460MB/s。
2) 点「停止」时最后不到 45 秒算出的指纹直接丢（1~2 千条，机械盘上十几分钟）。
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


def test_read_cost():
    MB = 1024 * 1024
    check(hashing.read_cost(600 * MB, True) == hashing.DEEP_POINTS *
          hashing.DEEP_BLOCK, "快速校验 600MB 文件只按 1.5MB 计")
    check(hashing.read_cost(4 * MB, True) == 4 * MB, "8MB 以下整读，按实际大小计")
    check(hashing.read_cost(600 * MB, False) == 600 * MB, "全量校验按文件大小计")
    check(hashing.read_cost(0, True) == 0, "0 字节返回 0")


def test_eta_by_files():
    lib = Library(os.path.join(tempfile.mkdtemp(prefix="dedupe_eta_"), "t.db"))
    try:
        sc = scanner.Scanner(lib)
        sc.fast_verify = True
        sc._reset_bytes(1000)
        sc._phase_t0 = time.time() - 10.0        # 已跑 10 秒
        sc._bytes_last = 0.0
        sc._set_progress(done=10, total=100)     # 已完成 10 / 100 个文件
        sc._add_bytes(15 * 1024 * 1024)
        p = dict(sc.progress)
        eta = p.get("eta")
        # 文件速率 = 1 个/秒 → 还剩 90 个 → 90 秒
        check(eta is not None and 80 <= eta <= 100,
              "快速校验 ETA 按文件速率算（%s 秒，期望 ~90）" % eta)
        check(eta > 60, "不再出现\"还需 2 分钟\"那种严重乐观值")
        check(p.get("bytes_total") == 1000, "bytes_total 用实际要读的字节数")
    finally:
        lib.close()


def test_persist_on_stop():
    root = tempfile.mkdtemp(prefix="dedupe_stop_")
    dbdir = tempfile.mkdtemp(prefix="dedupe_stopdb_")
    db = os.path.join(dbdir, "t.db")
    real_sample = hashing.sample_hash
    try:
        n = 60
        for i in range(n):
            with open(os.path.join(root, "f%03d.jpg" % i), "wb") as f:
                f.write(("%08d" % i).encode() * 128)

        def slow_sample(path, size):
            time.sleep(0.05)
            return real_sample(path, size)

        lib = Library(db)
        logs = []
        sc = scanner.Scanner(lib, log=logs.append)
        scanner.sample_hash = slow_sample
        scanner.PERSIST_INTERVAL = 3600      # 关掉定时落库，只看停止时那一次
        try:
            th = threading.Thread(
                target=sc.scan, args=([root],), kwargs={"hash_workers": 2},
                daemon=True)
            th.start()
            t0 = time.time()
            while time.time() - t0 < 8:
                if sc.progress.get("phase") == "sample" and \
                        sc.progress.get("done", 0) >= 5:
                    break
                time.sleep(0.03)
            sc.stop()
            th.join(timeout=15)
        finally:
            scanner.sample_hash = real_sample
            scanner.PERSIST_INTERVAL = 45

        rows = []
        for v in lib.all_volumes():
            rows.extend(lib.files_for_serial(v.get("serial") or "",
                                             include_missing=True))
        with_sample = [r for r in rows if r.get("sample_hash")]
        print("    停止后库里 %d 条，其中 %d 条有采样指纹" %
              (len(rows), len(with_sample)))
        check(len(with_sample) >= 5,
              "停止时补存生效，最后算出的指纹没丢（%d 条）" % len(with_sample))
        check(any("停止前补存" in l for l in logs),
              "日志明确写了「停止前补存」")
        missing = [r for r in rows if r.get("missing")]
        check(len(missing) == 0, "停止时补存不标 missing（%d 条被误标）" % len(missing))
        lib.close()
    finally:
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(dbdir, ignore_errors=True)


def main():
    test_read_cost()
    test_eta_by_files()
    test_persist_on_stop()
    print("\nRESULT:", "PASS" if not FAIL else "FAIL(%d)" % len(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
