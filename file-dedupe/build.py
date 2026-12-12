# -*- coding: utf-8 -*-
"""PyInstaller 打包：单文件 EXE（绿色便携，插哪都能跑）。

要点：
  * ui.html 必须用 --add-data 打进包内，否则界面空白的经典坑
  * 产物放 D 盘，不占 C 盘
  * 只用标准库，不打包第三方依赖
"""
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(ROOT, "src")
# 中间产物（_build）可用 FD_BUILD_DIR 改到别的盘：D 盘忙别的重活时避开抢 IO。
# 只是 workpath/specpath，最终 EXE 仍落 ROOT\dist。
BUILD = os.environ.get("FD_BUILD_DIR") or os.path.join(ROOT, "_build")
DIST = os.path.join(ROOT, "dist")
NAME = "文件去重工具"


def find_python():
    for p in (os.path.join(ROOT, ".venv", "Scripts", "python.exe"),
              r"D:\dedupe-tool\.venv\Scripts\python.exe",
              sys.executable):
        if os.path.exists(p):
            try:
                subprocess.run([p, "-c", "import PyInstaller"],
                               check=True, capture_output=True)
                return p
            except Exception:
                continue
    return sys.executable


# dist\ 是"交付 + 归档"目录，不是中间产物目录：历史版本（v2.2 的 zip / exe /
# 说明）都躺在那里，属于不可再生资产。所以打包动作对 dist\ **只增不删**。
DIST_KEEP_SUFFIXES = (".zip",)


def dist_archives(dist):
    """列出 dist 目录里已归档的交付 zip（这些文件丢了就找不回来）。

    Args:
        dist: 产物目录。

    Returns:
        list: 归档 zip 的绝对路径，按名字排序；目录不存在或不可读返回空列表。
    """
    try:
        names = sorted(os.listdir(dist))
    except OSError:
        return []
    return [os.path.join(dist, n) for n in names
            if os.path.splitext(n)[1].lower() in DIST_KEEP_SUFFIXES]


def guard_dist(dist, will_delete=()):
    """护栏：任何会删到 dist 下归档 zip 的打包计划，一律拒绝执行。

    为什么要有这道护栏
        历史版本的 main() 对 DIST 也做了 ``shutil.rmtree(DIST, ignore_errors=True)``。
        DIST 里躺着已交付的 v2.2 归档三件 —— 任何人误跑一次 ``python build.py``
        就永久丢失，而且 ``ignore_errors=True`` 连报错都不会有。
        现在 dist\\ 只增不删，本函数是留给未来的自己的一道明码护栏：
        删中间产物可以，删交付归档不行。

    Args:
        dist: 产物目录（默认 ``<ROOT>/dist``）。
        will_delete: 本次打包计划删除的路径列表。正常情况下应为空 ——
            产物 exe 由 PyInstaller 的 ``--noconfirm`` 直接覆盖，不需要先删。

    Returns:
        list: dist 下已归档的 zip 绝对路径（供调用方打印提醒）。

    Raises:
        SystemExit: 计划删除的路径里含有归档 zip 时，立刻拒绝执行。
    """
    archives = dist_archives(dist)
    norm = set(os.path.normcase(os.path.abspath(p)) for p in archives)
    hit = [p for p in will_delete
           if os.path.normcase(os.path.abspath(p)) in norm]
    if hit:
        raise SystemExit(
            "[拒绝执行] 本次打包会删掉 dist 下的归档文件：\n  %s\n"
            "  dist\\ 里是已交付的历史版本（如 v2.2 归档），删了不可恢复。\n"
            "  Win10/11 正常版请用 build_std.py，Win7 兼容版请用 "
            "build_win7.py —— 它们各有独立产物目录，不会碰 dist\\。"
            % "\n  ".join(hit))
    if archives:
        print("提醒：dist 下已有 %d 个归档，本次打包不会删除它们："
              % len(archives))
        for p in archives:
            print("  %s" % p)
    return archives


def main():
    py = find_python()
    # 只清中间产物 BUILD（_build，可再生，删了没损失）。
    # **不再 rmtree(DIST)**：dist\ 是交付/归档目录，只增不删；
    # 产物 exe 由 PyInstaller 的 --noconfirm 直接覆盖，无需预先删除。
    if os.path.isdir(BUILD):
        shutil.rmtree(BUILD, ignore_errors=True)
    # 护栏：显式声明本次打包"不删除 dist\ 下任何文件"
    guard_dist(DIST, will_delete=())
    sep = ";" if os.name == "nt" else ":"
    cmd = [
        py, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", NAME,
        "--distpath", DIST, "--workpath", BUILD, "--specpath", BUILD,
        "--add-data", os.path.join(SRC, "dedupe2", "ui.html") + sep + "dedupe2",
        "--hidden-import", "sqlite3",
        os.path.join(SRC, "launcher.py"),
    ]
    print("打包中…（约 1-2 分钟）")
    r = subprocess.run(cmd, cwd=ROOT)
    if r.returncode != 0:
        print("打包失败")
        return 1
    exe = os.path.join(DIST, NAME + ".exe")
    if not os.path.exists(exe):
        print("未找到产物")
        return 1
    print("打包成功: %s (%.1f MB)" % (exe, os.path.getsize(exe) / 1048576.0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
