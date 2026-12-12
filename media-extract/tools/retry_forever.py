# -*- coding: utf-8 -*-
"""失败重判守护：自己会重来，直到没有进展为止。

为什么需要它：
  cli.py retry-errors 本身是「可续跑」的（只挑 err 非空的记录，成功后覆盖写
  并清掉 err），但一次跑两小时的进程很容易被外部原因打断——会话结束、终端关闭、
  内存吃紧。打断后不会丢数据，可必须有人再拉起来，否则就白白停在半路。

它做的事：
  1. 循环调用 cli.py retry-errors，每轮结束后统计「还剩多少条带 err」；
  2. 只要剩余数量还在下降就继续下一轮，直到归零或不再下降（剩下的都是
     真损坏 / 非图片文件，再跑也是失败）；
  3. 每轮开跑前记录可用内存，低于阈值自动把 workers 降到 1，避免 OOM。
"""
import ctypes
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = os.path.join(ROOT, "python", "python.exe")
DB = os.path.join(ROOT, "data", "index.db")
LOG = os.path.join(ROOT, "logs", "retry_forever.log")
CHILD_LOG = os.path.join(ROOT, "logs", "retry_child.log")

MAX_ROUNDS = 12
MEM_FLOOR_MB = 700          # 低于这个就降并发
THREADS = 4


class _MEMSTAT(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def avail_mb():
    st = _MEMSTAT()
    st.dwLength = ctypes.sizeof(_MEMSTAT)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
    return st.ullAvailPhys // (1024 * 1024), st.dwMemoryLoad


def remaining():
    """还剩多少条带 err 的记录。用独立连接，避免和子进程抢锁。"""
    import sqlite3
    if not os.path.exists(DB):
        return -1
    try:
        c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
        try:
            return c.execute("select count(*) from files where err != ''").fetchone()[0]
        finally:
            c.close()
    except Exception as e:                                    # noqa: BLE001
        say(f"读库失败：{e}")
        return -1


def say(msg):
    line = time.strftime("[%H:%M:%S] ") + msg
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def main():
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    env["PYTHONHOME"] = ""
    env["PYTHONIOENCODING"] = "utf-8"

    say("=" * 60)
    say("失败重判守护启动")
    left = remaining()
    say(f"起始剩余失败：{left:,}")
    if left == 0:
        say("已经没有失败记录，无需重判")
        return 0

    for rnd in range(1, MAX_ROUNDS + 1):
        before = remaining()
        if before <= 0:
            say("剩余归零，收工")
            return 0

        am, load = avail_mb()
        workers = 2 if am >= MEM_FLOOR_MB else 1
        say(f"第 {rnd} 轮：待重判 {before:,}，可用内存 {am} MB（负载 {load}%），"
            f"workers={workers} threads={THREADS}")

        cmd = [PY, "cli.py", "retry-errors",
               "--threads", str(THREADS), "--workers", str(workers), "--no-extract"]
        t0 = time.time()
        try:
            # 子进程输出单独一个文件：父子进程写同一个文件会互相踩偏移，
            # 曾经把日志写成夹 NUL 的乱码，排查时很坑。
            with open(CHILD_LOG, "a", encoding="utf-8", errors="replace") as lf:
                lf.write(f"\n===== 第 {rnd} 轮 {time.strftime('%H:%M:%S')} =====\n")
                lf.flush()
                p = subprocess.run(cmd, cwd=ROOT, env=env, stdout=lf,
                                   stderr=subprocess.STDOUT)
            rc = p.returncode
        except Exception as e:                                # noqa: BLE001
            say(f"拉起子进程失败：{e}")
            rc = -1
        dur = (time.time() - t0) / 60

        after = remaining()
        say(f"第 {rnd} 轮结束：退出码 {rc}，耗时 {dur:.1f} 分钟，"
            f"剩余 {after:,}（本轮消灭 {before - after:,}）")

        if after < 0:
            say("读不到库，保守等待 60 秒再试")
            time.sleep(60)
            continue
        if after == 0:
            say("全部重判完毕")
            return 0
        if after >= before:
            say(f"本轮没有进展，剩下的 {after:,} 条属于无法判定的文件，停止")
            return 0
        if rc != 0:
            say("子进程非正常退出，10 秒后继续下一轮")
            time.sleep(10)

    say(f"已达最大轮数 {MAX_ROUNDS}，退出（剩余 {remaining():,}）")
    return 0


USAGE = """retry_forever.py —— 失败重判守护（自己会重来，直到没有进展为止）

用法:
    python tools/retry_forever.py          # 循环跑 cli.py retry-errors，直到不再有进展
    python tools/retry_forever.py --help   # 只打印本帮助

注意: 本脚本会**长时间反复**调用 cli.py retry-errors（最多 12 轮，每轮之间
      会等 10 秒），别在没打算跑的时候误启动。
"""

if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    # --help 必须只打印帮助：否则会被忽略后直接进主流程
    #（retry_forever 会启动无限重判循环、mem_probe 会真跑一轮判定）
    if '-h' in sys.argv or '--help' in sys.argv:
        print(USAGE)
        raise SystemExit(0)
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.exit(main())
