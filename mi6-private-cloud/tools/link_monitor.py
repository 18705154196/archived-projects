# -*- coding: utf-8 -*-
"""链路稳定性监测：每 15 秒记录一次 ping 与 SMB 445 响应，用于判断息屏是否断开。

用法（在 D:/mi6-lineage 下）：
    python tools/link_monitor.py            # 默认跑 40 分钟
    python tools/link_monitor.py 60         # 跑 60 分钟

输出：tools/link_monitor.log（追加），格式：
    时间  结果  ping延迟  smb延迟
"""
import subprocess
import sys
import re
import socket
import time
import os
from datetime import datetime

HOST = "10.144.144.1"
LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "link_monitor.log")
INTERVAL = 15


def ping_once(timeout_ms=3000):
    """返回 (是否通, 延迟ms)；延迟取不到返回 None"""
    try:
        p = subprocess.run(
            ["ping", "-n", "1", "-w", str(timeout_ms), HOST],
            capture_output=True, timeout=timeout_ms / 1000 + 3,
        )
        txt = p.stdout.decode("gbk", "replace")
        if p.returncode == 0:
            m = re.search(r"时间[=<]([0-9]+)ms", txt)
            return True, (int(m.group(1)) if m else None)
        return False, None
    except Exception:
        return False, None


def smb_once(timeout=10.0):
    """返回 (是否通, 建连耗时ms)"""
    s = socket.socket()
    s.settimeout(timeout)
    t = time.time()
    try:
        s.connect((HOST, 445))
        return True, int((time.time() - t) * 1000)
    except Exception:
        return False, None
    finally:
        try:
            s.close()
        except Exception:
            pass


def main():
    minutes = int(sys.argv[1]) if len(sys.argv) > 1 else 40
    end = time.time() + minutes * 60
    down_streak = 0
    worst = 0
    print(f"监测开始，目标 {HOST}，每 {INTERVAL}s 一次，共 {minutes} 分钟 -> {LOG}")

    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"\n===== 监测开始 {datetime.now():%Y-%m-%d %H:%M:%S} ({minutes}min) =====\n")
        f.write("时间\tping\tsmb\tping延迟(ms)\tsmb延迟(ms)\n")
        while time.time() < end:
            ok_p, lat_p = ping_once()
            ok_s, lat_s = smb_once()

            ts = datetime.now().strftime("%H:%M:%S")
            if ok_p and ok_s:
                verdict = "UP"
                down_streak = 0
            elif ok_p:
                verdict = "SMB-DOWN"   # 隧道通但共享不通
                down_streak += 1
            else:
                verdict = "DOWN"
                down_streak += 1

            row = f"{ts}\t{verdict}\t{'-' if lat_p is None else lat_p}\t{'-' if lat_s is None else lat_s}"
            print(row, flush=True)
            f.write(row + "\n")
            f.flush()

            if lat_s and lat_s > worst:
                worst = lat_s
            # 连续 3 次不通就写一条醒目记录
            if down_streak == 3:
                f.write(f"!!! 连续 3 次不可达，起点约 {ts}\n")
                f.flush()

            time.sleep(INTERVAL)

    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"===== 监测结束 {datetime.now():%Y-%m-%d %H:%M:%S}，最大 SMB 延迟 {worst}ms =====\n")
    print(f"监测结束，最大 SMB 建连延迟 {worst}ms")


if __name__ == "__main__":
    main()
