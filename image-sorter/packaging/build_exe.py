# -*- coding: utf-8 -*-
"""一键打包：生成绿色免安装文件夹。

用法：
    .venv\\Scripts\\python.exe packaging\\build_exe.py

产物：
    dist\\图片分类整理器\\            ← 整个文件夹拷走即可运行
    dist\\图片分类整理器.zip          ← 便于传输的压缩包
"""
import os
import sys
import shutil
import subprocess
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = os.path.join(ROOT, "packaging", "app.spec")
DIST = os.path.join(ROOT, "dist")
BUILD = os.path.join(ROOT, "build")
OUT_NAME = "图片分类整理器"


def human(n):
    return f"{n / 2 ** 30:.2f} GB" if n > 2 ** 30 else f"{n / 2 ** 20:.0f} MB"


def check_env():
    problems = []
    models = os.path.join(ROOT, "models")
    for f in ("clip-b32/model.onnx", "nsfw/model.onnx", "nsfw/anime_rating.onnx",
              "yunet.onnx"):
        p = os.path.join(models, f.replace("/", os.sep))
        if not os.path.exists(p):
            problems.append(f"缺少模型：{p}")
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        problems.append("未安装 PyInstaller，请先 pip install pyinstaller")
    try:
        import PySide6  # noqa: F401
    except ImportError:
        problems.append("未安装 PySide6")
    return problems


def main():
    ps = check_env()
    if ps:
        print("打包前检查未通过：")
        for p in ps:
            print("  -", p)
        return 1

    print("清理旧的构建产物…")
    for d in (DIST, BUILD):
        if os.path.exists(d):
            shutil.rmtree(d, ignore_errors=True)

    print("开始打包（模型 1.1 GB 需要复制，请耐心等待）…")
    t0 = time.time()
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm",
           "--clean", "--distpath", DIST, "--workpath", BUILD, SPEC]
    r = subprocess.run(cmd, cwd=ROOT)
    if r.returncode != 0:
        print("打包失败，退出码", r.returncode)
        return r.returncode

    app_dir = os.path.join(DIST, OUT_NAME)
    if not os.path.isdir(app_dir):
        print("没有找到产物目录：", app_dir)
        return 1

    # 把 exe 改成中文名，并补上使用说明
    src_exe = os.path.join(app_dir, "ImageSorter.exe")
    dst_exe = os.path.join(app_dir, f"{OUT_NAME}.exe")
    if os.path.exists(src_exe):
        try:
            os.replace(src_exe, dst_exe)
        except OSError as e:
            print("重命名 exe 失败（不影响运行，手动改也行）：", e)

    readme = os.path.join(ROOT, "使用说明.txt")
    if os.path.exists(readme):
        shutil.copy2(readme, os.path.join(app_dir, "使用说明.txt"))

    total = 0
    for cur, _, files in os.walk(app_dir):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(cur, f))
            except OSError:
                pass

    print()
    print("打包完成，用时 %.1f 分钟" % ((time.time() - t0) / 60))
    print("  目录：", app_dir)
    print("  体积：", human(total))
    print("  入口：", dst_exe if os.path.exists(dst_exe) else src_exe)
    return 0


if __name__ == "__main__":
    sys.exit(main())
