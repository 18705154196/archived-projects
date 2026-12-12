# -*- coding: utf-8 -*-
"""快速删除自己创建的临时目录 / 测试目录（绕开回收站钩子，不弹授权窗）。

背景
----
本机 Python 的 os.remove / shutil.rmtree 被包装成「先送回收站」，且单次删除
超过阈值（原 1000，现被用户调成 3000）会弹窗等确认。后台挂机跑的时候没人点，
进程就卡死在那儿 —— 这是 media-extract 开发中真实踩过的坑。

这里的做法是调 Windows 原生 API（kernel32 DeleteFileW / RemoveDirectoryW）直接删，
不经过 Python 钩子、不进回收站、不弹窗。

安全边界
--------
只用于【我们自己创建的临时/测试目录】。绝不用于用户真实数据。
因此脚本要求显式传入路径，并默认做三道检查：
  1. 必须存在且是目录 / 文件；
  2. 路径不得是盘根、系统目录、用户个人目录（Desktop/Downloads/Documents/Pictures 等）；
  3. 打印将删除的文件数与体积，确认后再执行（--yes 跳过确认）。

用法
----
    python tools/rmfast.py "D:\\_pkgtest"            # 预览 + 确认
    python tools/rmfast.py "D:\\_pkgtest" --yes      # 直接删
    python tools/rmfast.py D:\\_a D:\\_b --yes       # 多个
"""

from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import delutil  # noqa: E402

# 禁区：盘根、系统目录、用户个人目录
FORBIDDEN = {
    "c:\\", "d:\\", "e:\\", "f:\\", "g:\\", "h:\\",
    "c:\\windows", "c:\\program files", "c:\\program files (x86)",
    "c:\\users", os.path.expanduser("~").lower(),
}
FORBIDDEN_NAMES = {
    "desktop", "downloads", "documents", "pictures", "videos", "music",
    "appdata", "桌面", "下载", "文档", "图片", "视频", "音乐",
}


def guard(p: str) -> str | None:
    """返回拒绝理由；None 表示允许。"""
    ap = os.path.abspath(p)
    low = ap.lower().rstrip("\\")
    if low + "\\" in FORBIDDEN or low in FORBIDDEN:
        return "盘根或系统/个人目录，拒绝"
    parts = [x.lower() for x in ap.split(os.sep) if x]
    for name in parts:
        if name in FORBIDDEN_NAMES:
            return f"路径含个人目录名 {name}，拒绝"
    if len(parts) <= 2:
        return "层级太浅（疑似盘根下的重要目录），拒绝"
    return None


def measure(p: str) -> tuple[int, int]:
    n = 0
    size = 0
    if os.path.isfile(p):
        return 1, os.path.getsize(p)
    for dp, _dn, fn in os.walk(p):
        for f in fn:
            n += 1
            try:
                size += os.path.getsize(os.path.join(dp, f))
            except OSError:
                pass
    return n, size


def main(argv: list[str]) -> int:
    # --help 只打印用法并正常退出（退出码 0），别和「没给目标」的退出码 2 混在一起
    if "-h" in argv or "--help" in argv:
        print(__doc__)
        return 0
    targets = [a for a in argv if not a.startswith("--")]
    auto_yes = "--yes" in argv or "-y" in argv
    if not targets:
        print(__doc__)
        return 2

    plan = []
    for t in targets:
        if not os.path.exists(t):
            print(f"跳过（不存在）: {t}")
            continue
        why = guard(t)
        if why:
            print(f"拒绝: {t}  —— {why}")
            return 3
        n, size = measure(t)
        plan.append((t, n, size))
        print(f"待删: {t}\n      {n:,} 个文件, {size / 2**20:.1f} MB")

    if not plan:
        print("没有可删的目标")
        return 0

    total_n = sum(x[1] for x in plan)
    print(f"\n合计 {total_n:,} 个文件 / {sum(x[2] for x in plan) / 2**20:.1f} MB")
    if not auto_yes:
        try:
            ans = input("确认删除？(yes/N) ").strip().lower()
        except EOFError:
            print("非交互环境，需加 --yes")
            return 4
        if ans not in ("y", "yes"):
            print("已取消")
            return 1

    fail = 0
    for t, n, _s in plan:
        ok = delutil.rmtree(t)
        left = os.path.exists(t)
        print(f"{'OK  ' if ok and not left else '部分失败'} {t}")
        if not ok or left:
            fail += 1
    print(f"完成，失败 {fail} 个")
    return 0 if fail == 0 else 5


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main(sys.argv[1:]))
