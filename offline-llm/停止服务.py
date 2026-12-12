#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""停止离线模型服务：先把已加载的模型卸载，再按精确 PID 结束 ollama serve。

只结束命令行里带 "serve" 的 ollama.exe —— 不会碰 "ollama app.exe"（托盘程序），
也不会按进程名批量杀别的东西。
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ollamac  # noqa: E402


def enumerate_serve_pids() -> list[tuple[int, str]]:
    ps = (
        "Get-CimInstance Win32_Process -Filter \"Name='ollama.exe'\" | "
        "ForEach-Object { \"$($_.ProcessId)|$($_.CommandLine)\" }"
    )
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, text=True, timeout=40,
                           encoding="utf-8", errors="replace")
    except Exception as e:
        print(f"枚举进程失败：{e}")
        return []
    out = []
    for ln in (r.stdout or "").splitlines():
        ln = ln.strip()
        if "|" not in ln:
            continue
        pid, cmd = ln.split("|", 1)
        if not pid.isdigit():
            continue
        if "serve" in cmd.lower():
            out.append((int(pid), cmd.strip()))
    return out


def main() -> int:
    # 1) 优雅卸载模型（释放内存/显存）
    exe = ollamac.find_ollama()
    if ollamac.server_alive() and exe:
        for m in ollamac.list_models():
            name = m.get("name")
            try:
                r = subprocess.run([exe, "stop", name], capture_output=True,
                                   text=True, timeout=30,
                                   encoding="utf-8", errors="replace")
                msg = ((r.stdout or "") + (r.stderr or "")).strip()
                print(f"卸载 {name}：{msg or 'OK'}")
            except Exception:
                pass
        time.sleep(1)

    # 2) 精确 PID 结束 serve
    targets = enumerate_serve_pids()
    if not targets:
        print("没有正在运行的 ollama serve。")
        return 0
    for pid, cmd in targets:
        print(f"结束 PID {pid}：{cmd[:100]}")
        subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                       capture_output=True, text=True, timeout=20)
    time.sleep(1)
    left = enumerate_serve_pids()
    print("已停止。" if not left else f"仍有残留：{left}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
