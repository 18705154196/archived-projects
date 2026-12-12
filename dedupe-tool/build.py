# -*- coding: utf-8 -*-
"""PyInstaller 打包配置：单文件 EXE（绿色便携，插哪都能跑）。

关键点：
  * ui.html 是数据文件，必须用 --add-data 打进包内（否则界面空白）
  * 打包产物放 D 盘，不占 C 盘
  * 不打包任何第三方库（只用标准库）
"""
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))      # D:\dedupe-tool
ROOT = HERE
SRC = os.path.join(ROOT, "src")
BUILD = os.path.join(ROOT, "_build")
DIST = os.path.join(ROOT, "dist")
NAME = "视频图片去重工具"


def main():
    py = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
    if not os.path.exists(py):
        py = sys.executable
    # 只清工作目录；dist 里可能放着已交付的包，不能顺手删掉
    if os.path.isdir(BUILD):
        shutil.rmtree(BUILD, ignore_errors=True)
    os.makedirs(DIST, exist_ok=True)

    sep = ";" if os.name == "nt" else ":"
    cmd = [
        py, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--onefile",
        "--windowed",
        "--name", NAME,
        "--distpath", DIST,
        "--workpath", BUILD,
        "--specpath", BUILD,
        "--add-data", os.path.join(SRC, "dedupe", "ui.html") + sep + "dedupe",
        "--hidden-import", "sqlite3",
        os.path.join(SRC, "launcher.py"),
    ]
    print("执行打包…")
    print(" ".join(cmd))
    r = subprocess.run(cmd, cwd=ROOT)
    if r.returncode != 0:
        print("打包失败")
        return 1
    exe = os.path.join(DIST, NAME + ".exe")
    if os.path.exists(exe):
        size = os.path.getsize(exe) / 1048576.0
        print("\n打包成功: %s (%.1f MB)" % (exe, size))
    else:
        print("未找到产物")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
