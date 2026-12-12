# -*- coding: utf-8 -*-
"""MI6 私有云连接自检：看谁在线、SMB 是否通、另一台手机有没有真的入网。"""
import os
import re
import socket
import subprocess
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLI = os.path.join(BASE, "easytier-home", "easytier-windows-x86_64", "easytier-cli.exe")
RPC = "127.0.0.1:15888"

MI6 = "10.144.144.1"
SEP = "=" * 56


def run_cli():
    try:
        p = subprocess.run([CLI, "-p", RPC, "peer"], capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=20)
        return p.stdout or "", p.stderr or ""
    except FileNotFoundError:
        return "", "缺少 easytier-cli.exe"
    except subprocess.TimeoutExpired:
        return "", "查询超时"


def tcp_ok(host, port, timeout=3.0):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def main():
    print(SEP)
    print(" MI6 私有云 · 连接自检")
    print(SEP)

    out, err = run_cli()
    if not out.strip():
        print("[1] 电脑端 EasyTier : 没在运行，或查询失败")
        if err:
            print("    原因：" + err.strip().splitlines()[0])
        print("    → 先双击 easytier-home\\一键连接私有云.bat，再跑本检查。")
        return

    ips = []
    for line in out.splitlines():
        for m in re.finditer(r"(10\.144\.144\.\d+)/24", line):
            ip = m.group(1)
            if ip not in ips:
                ips.append(ip)
    ips.sort(key=lambda s: int(s.rsplit(".", 1)[1]))

    local = [ip for ip in ips if ip == "10.144.144.2"]
    print("[1] 电脑端 EasyTier : 运行中 %s" % (local[0] if local else "(本机地址未识别)"))
    print("[2] 私有云网络内节点 (10.144.144.0/24)")

    if not ips:
        print("    （一个都没有，电脑自己都没连上网络）")
    for ip in ips:
        tag = " ← MI6 主机（私有云本机）" if ip == MI6 else ""
        if ip in local:
            tag = " ← 这台电脑"
        print("    %-15s%s" % (ip, tag))

    others = [ip for ip in ips if ip not in (MI6, "10.144.144.2")]
    print("    → 除 MI6 与电脑外，另有 %d 台设备入网" % len(others))

    ok = tcp_ok(MI6, 445)
    print("[3] 共享目录 %s:445 : %s" % (MI6, "可以连接" if ok else "连不上"))

    print("-" * 56)
    if others:
        print("结论：另一台手机已经进来了。")
        print("      CX 文件管理器 → 添加 SMB：")
        print("        主机      10.144.144.1")
        print("        用户名    mi6")
        print("        密码      [密码已脱敏]")
        print("        （或者勾选“匿名”直接进，不用填账号密码）")
    else:
        print("结论：另一台手机还不在这个网络里。")
        print("      判断依据：它的虚拟 IP 必须是 10.144.144.x。")
        print("      如果显示 10.126.126.1 这类别的网段，就是网络密码填错了。")
    print(SEP)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        print("自检出错：%s" % exc)
        sys.exit(1)
