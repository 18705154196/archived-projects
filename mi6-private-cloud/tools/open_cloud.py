# -*- coding: utf-8 -*-
r"""
打开 MI6 私有云（电脑侧，走 5GHz 热点局域网）

不依赖固定 IP：先试主机名，再回退到扫描热点网段找 445 端口。
找到后用资源管理器打开 \\IP\cloud。

用法：
    python tools/open_cloud.py            直接打开
    python tools/open_cloud.py --find     只探测并打印结果，不打开
"""
import os
import sys
import time
import socket
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed

# ---- 输出编码（控制台是 GBK，避免 UnicodeEncodeError）----
try:
    sys.stdout.reconfigure(encoding="gbk", errors="replace")
    sys.stderr.reconfigure(encoding="gbk", errors="replace")
except Exception:
    pass

SHARE = "cloud"

# 主机名候选：都不依赖 IP，DHCP 换地址也能用
HOST_CANDIDATES = [
    r"\\mi6cloud\cloud",            # Samba 的 netbios name，绑在设备上
    r"\\MI-6.mshome.net\cloud",     # ICS 自带 DNS 的域名
    r"\\MI-6\cloud",
]

# 兜底扫描的网段（Windows 移动热点固定 192.168.137.0/24）
SCAN_PREFIXES = ["192.168.137.", "192.168.203.", "192.168.1."]


def dir_ok(path, timeout=4.0):
    """判断 UNC 目录是否可列。Windows 上没有原生超时，用线程兜住。"""
    box = {"ok": False}

    def _probe():
        try:
            if os.path.isdir(path):
                os.listdir(path)
                box["ok"] = True
        except Exception:
            pass

    import threading

    t = threading.Thread(target=_probe, daemon=True)
    t.start()
    t.join(timeout)
    return box["ok"]


def port_open(ip, port=445, timeout=0.35):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except Exception:
        return False


def scan_hosts():
    """扫描常见网段，找开着 445 且共享为 cloud 的主机。"""
    found = []
    for prefix in SCAN_PREFIXES:
        ips = ["%s%d" % (prefix, i) for i in range(2, 255)]
        alive = []
        with ThreadPoolExecutor(max_workers=128) as ex:
            futs = {ex.submit(port_open, ip): ip for ip in ips}
            for f in as_completed(futs):
                if f.result():
                    alive.append(futs[f])
        for ip in sorted(alive, key=lambda x: int(x.split(".")[-1])):
            if dir_ok(r"\\%s\%s" % (ip, SHARE), timeout=6.0):
                found.append(ip)
        if found:
            break
    return found


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--find", action="store_true", help="只探测，不打开")
    args = ap.parse_args()

    t0 = time.time()

    # 1) 主机名
    for path in HOST_CANDIDATES:
        if dir_ok(path):
            ip = path.split("\\")[2]
            print("[OK] 通过主机名找到：%s" % path)
            if not args.find:
                os.startfile(path)
                print("     已在资源管理器中打开。")
            print("     耗时 %.1f 秒" % (time.time() - t0))
            return 0
        print("[--] %s 不可用" % path)

    # 2) 扫描回退
    print("[..] 主机名都不通，开始扫描热点网段（最多约 10 秒）...")
    hosts = scan_hosts()
    if hosts:
        ip = hosts[0]
        path = r"\\%s\%s" % (ip, SHARE)
        print("[OK] 扫描到：%s" % path)
        if len(hosts) > 1:
            print("     还有其他候选：%s" % ", ".join(hosts[1:]))
        if not args.find:
            os.startfile(path)
            print("     已在资源管理器中打开。")
        print("     耗时 %.1f 秒" % (time.time() - t0))
        return 0

    print("[!!] 没找到私有云，按下面顺序排查：")
    print("     1) 手机是否开机（插电后要长按电源键 3 秒）")
    print("     2) 手机是否连着名为 WiFi 的热点")
    print("     3) 电脑热点是否开着：运行同目录的 热点管理.cmd 选 3")
    print("     4) 手机上的 Samba 容器是否起来了（开机后约 1 分钟）")
    return 1


if __name__ == "__main__":
    sys.exit(main())
