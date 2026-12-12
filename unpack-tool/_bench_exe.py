"""对比不同 exe 的单次冷启动耗时，定位「进程创建 48ms」是 OS 级还是某个程序特例。"""
from __future__ import annotations

import subprocess
import sys
import time

CASES = [
    ("cmd /c exit", r"C:\Windows\System32\cmd.exe", ["/c", "exit"]),
    ("reg.exe 用法", r"C:\Windows\System32\reg.exe", []),
    ("hostname.exe", r"C:\Windows\System32\hostname.exe", []),
    ("7z.exe 帮助", r"D:\unpack-tool\bin\7z\7z.exe", []),
    ("python -c pass", sys.executable, ["-c", "pass"]),
]


def bench(exe: str, args: list[str], n: int = 25) -> float:
    for _ in range(3):
        subprocess.run([exe] + args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, creationflags=0x08000000)
    t0 = time.perf_counter()
    for _ in range(n):
        subprocess.run([exe] + args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, creationflags=0x08000000)
    return (time.perf_counter() - t0) / n * 1000


if __name__ == "__main__":
    for label, exe, args in CASES:
        try:
            print(f"{label:<16}{bench(exe, args):>7.1f} ms")
        except Exception as e:  # noqa: BLE001
            print(f"{label:<16} 失败 {e}")
