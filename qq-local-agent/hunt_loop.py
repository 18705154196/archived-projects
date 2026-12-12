# -*- coding: utf-8 -*-
"""hunt_loop -- 常驻盯群：每隔 N 秒跑一次 group_hunt，替你看群里有没有人发合并转发。

为什么要独立一层：`group_hunt.py` 是一次性的（进群 → 找卡片 → 收视频 → 退出），
用户要的是「你自己盯着群里」。这一层只做调度，真正的动作全在子进程里，
好处是每轮都是全新进程 —— UIA 句柄/窗口状态不会累积，崩一轮也不影响下一轮。

安全：同一时刻只允许一个实例（命名互斥体）；QQ 没带无障碍开关、或主窗口不在桌面时
只记日志跳过，**绝不**去强制显示窗口（11-13 假死事故）。
"""
import argparse
import ctypes
import os
import subprocess
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import procutil as _pu  # noqa: E402  子进程静默（不闪黑框）

LOG = os.path.join(BASE, "hunt.log")
LOG_LIMIT = 1024 * 1024
MUTEX_NAME = "QQ_LOCAL_AGENT_HUNT_LOOP"
PY = os.path.join(BASE, "runtime", "python", "python.exe")
if not os.path.isfile(PY):
    PY = sys.executable


def log(msg, echo=True):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    if echo:
        print(line, flush=True)
    try:
        if os.path.getsize(LOG) >= LOG_LIMIT:
            old = LOG + ".1"
            if os.path.exists(old):
                os.remove(old)
            os.replace(LOG, old)
    except OSError:
        pass
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def hunt_argv(dry_run=False):
    argv = [PY, os.path.join(BASE, "group_hunt.py")]
    if dry_run:
        return argv + ["--max-groups", "3"]
    return argv + ["--commit", "--i-allow-ui-clicks", "--ghost", "--sink",
                   "--max-groups", "8", "--max-cards-per-group", "3",
                   "--max-videos", "6", "--player-guard", "4"]


def parse_summary(text):
    """从 group_hunt 输出里取「收到视频 N 个」，取不到返回 -1。"""
    key = "收到视频 "
    if key not in (text or ""):
        return -1
    tail = text.split(key, 1)[1]
    num = ""
    for ch in tail:
        if ch.isdigit():
            num += ch
        else:
            break
    return int(num) if num else -1


def parse_sessions(text):
    """取「会话] 列表读到 N 项」，用来判断是否真的读到了界面。"""
    key = "列表读到 "
    if key not in (text or ""):
        return -1
    tail = text.split(key, 1)[1]
    num = ""
    for ch in tail:
        if ch.isdigit():
            num += ch
        else:
            break
    return int(num) if num else -1


def main(argv=None):
    ap = argparse.ArgumentParser(description="常驻盯群：定时巡一遍群里的合并转发")
    ap.add_argument("--interval", type=int, default=300, help="两轮之间隔多少秒，最小 60，默认 300")
    ap.add_argument("--rounds", type=int, default=0, help="跑几轮，0=一直跑")
    ap.add_argument("--dry-run", action="store_true", help="只报告不点（照常切群，最多 3 个）")
    args = ap.parse_args(argv)

    interval = max(60, args.interval)
    import serve
    handle, first = serve.acquire_single_instance(MUTEX_NAME)
    if not first:
        print("[拒绝] 已经有一个盯群进程在跑了（互斥体 %s）。" % MUTEX_NAME)
        return 2

    log("启动：间隔 %ss，%s" % (interval, "只报告" if args.dry_run else "真收"),
        echo=False)
    print("============================================================")
    print(" 常驻盯群已启动：每 %d 秒巡一遍群里的合并转发" % interval)
    print(" 日志：%s" % LOG)
    print(" 停止：按 Ctrl+C；或直接关掉这个窗口")
    print(" ⚠ 巡群时 QQ 主窗口会自己切换聊天（这是切群的正常动作）")
    print("============================================================")
    print()

    rounds = 0
    videos = 0
    started = time.time()
    try:
        while True:
            rounds += 1
            t0 = time.time()
            try:
                r = subprocess.run(hunt_argv(args.dry_run), cwd=BASE,
                                   capture_output=True, text=True,
                                   errors="ignore", timeout=max(300, interval * 3),
                                   **_pu.hidden())
                out = (r.stdout or "") + (r.stderr or "")
            except subprocess.TimeoutExpired:
                log("[超时] 本轮超过 %d 秒没结束，强制进入下一轮" % max(300, interval * 3))
                out = ""
            n = parse_summary(out)
            s = parse_sessions(out)
            if s == 0 or "[停止]" in out:
                log("本轮跳过：QQ 主窗口不在桌面或会话列表没加载（不动它，等下一轮）")
            elif n >= 0:
                videos += max(0, n)
                log("本轮收到视频 %d 个（耗时 %ds）" % (n, int(time.time() - t0)))
            else:
                log("本轮结束（未解析到统计，耗时 %ds）" % int(time.time() - t0))
            if args.rounds and rounds >= args.rounds:
                break
            time.sleep(interval)
    except KeyboardInterrupt:
        print()
    finally:
        log("停止：共 %d 轮，累计收到 %d 个视频，运行 %d 秒"
            % (rounds, videos, int(time.time() - started)))
        print("已停止。")
    return 0


if __name__ == "__main__":
    import procutil as _pu          # 输出编码兜底
    _pu.harden_stdio()
    sys.exit(main())
