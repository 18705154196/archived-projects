# -*- coding: utf-8 -*-
"""把 image-sorter 的最终产物归档到 F:\\文件整理。

归档结构：
  图片分类整理器_20261026\\
    图片分类整理器-portable.zip   exe 便携版
    源码\\                         tools / gui / packaging / 文档 / launch.cmd
    报告\\                         人工核对页 / 分类汇总 / 改判预览 / 去重抽查 / 清单
    归档说明.txt

安全约束：只写这个新目录，不覆盖 F 盘任何已有文件。
"""
import os
import shutil
import subprocess
import sys
import time

SRC = r"D:\image-sorter"
DST = r"F:\文件整理\图片分类整理器_20261026"
SEVENZ = r"C:\Program Files\7-Zip\7z.exe"

DIST = os.path.join(SRC, "dist", "图片分类整理器")
DIST_EXE = os.path.join(DIST, "图片分类整理器.exe")

# 源码：目录 -> 是否整体复制
SRC_DIRS = ["tools", "gui", "packaging"]
SRC_FILES = ["launch.cmd"]
DOC_FILES = ["最终程序规划.md", "使用说明.txt", "进度存档.txt", "待决策.md"]

REPORT_DIRS = [("report/浏览", "人工核对页"),
               ("report/改判预览", "改判预览"),
               ("report/去重抽查", "去重抽查")]
REPORT_FILES = ["report/分类汇总.html", "report/体检报告.html",
                "report/分类结果.csv", "report/去重明细.csv",
                "report/重复清理清单_20261023_2056.csv"]

IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "*.log", "_archtest")


def check_dist():
    if not os.path.exists(DIST_EXE):
        print("! 找不到 exe:", DIST_EXE)
        return False
    exe_t = os.path.getmtime(DIST_EXE)
    arc = os.path.getmtime(os.path.join(SRC, "gui", "archiver.py"))
    print(f"  exe   时间: {time.strftime('%m-%d %H:%M', time.localtime(exe_t))}")
    print(f"  archiver : {time.strftime('%m-%d %H:%M', time.localtime(arc))}")
    if exe_t < arc:
        print("! exe 比源码旧，先重打包再归档")
        return False
    return True


def main():
    if not check_dist():
        sys.exit(2)
    if os.path.exists(DST):
        print(f"! 目标目录已存在，不覆盖：{DST}")
        sys.exit(3)

    os.makedirs(DST)
    print(f"目标目录：{DST}\n")

    # 1. exe -> zip
    zpath = os.path.join(DST, "图片分类整理器-portable.zip")
    print("[1/4] 压缩 exe（约 1.2 GB，需要几分钟）…", flush=True)
    t0 = time.time()
    cmd = [SEVENZ, "a", "-tzip", "-mx3", "-bso0", "-bsp0", zpath,
           os.path.join(DIST, "*"), "-r"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        print("  ! 7z 失败:", r.stderr[:300])
        sys.exit(4)
    print(f"  OK {os.path.getsize(zpath)/2**20:.0f} MB，用时 {time.time()-t0:.0f} 秒")

    # 2. 源码
    print("[2/4] 复制源码…", flush=True)
    sdir = os.path.join(DST, "源码")
    os.makedirs(sdir)
    for d in SRC_DIRS:
        s = os.path.join(SRC, d)
        if os.path.isdir(s):
            shutil.copytree(s, os.path.join(sdir, d), ignore=IGNORE)
            print(f"  {d}/")
    for f in SRC_FILES + DOC_FILES:
        p = os.path.join(SRC, f)
        if os.path.exists(p):
            shutil.copy2(p, os.path.join(sdir, f))
            print(f"  {f}")

    # 3. 报告
    print("[3/4] 复制报告…", flush=True)
    rdir = os.path.join(DST, "报告")
    os.makedirs(rdir)
    for rel, name in REPORT_DIRS:
        s = os.path.join(SRC, rel)
        if os.path.isdir(s):
            shutil.copytree(s, os.path.join(rdir, name), ignore=IGNORE)
            print(f"  {name}/")
    for rel in REPORT_FILES:
        p = os.path.join(SRC, rel)
        if os.path.exists(p):
            shutil.copy2(p, os.path.join(rdir, os.path.basename(rel)))
            print(f"  {os.path.basename(rel)}")

    # 4. 说明
    print("[4/4] 写归档说明…", flush=True)
    txt = f"""图片分类整理器 归档
生成时间：{time.strftime('%Y-%m-%d %H:%M')}

一、内容
  图片分类整理器-portable.zip   Windows 便携版，解压即用，离线运行（含三个本地模型）
  源码\\                        完整 Python 源码
  报告\\                        分类结果与人工核对页

二、怎么用
  1) 解压 图片分类整理器-portable.zip 到任意目录（路径不要有特殊字符）
  2) 双击 图片分类整理器.exe
  3) 首次使用：选目录 -> 开始分类；分类并发保持 2 进程 x 3 线程（3 进程会内存不足）
  4) 详细操作见 源码\\使用说明.txt

三、本次分类结果
  [本段涉及分类数量、重复数量与内容分级统计，已按脱敏要求中性化]
  [原始统计请回本机归档内的「归档说明.txt」查阅]

四、尚未执行的两件事
  1) 分类改判：tools/redecide.py 已修好两处决策层 bug（部分判定结果会改判），
     数据库尚未写入，需执行 python tools/redecide.py --apply
  2) 分类视图重建：现有 分类结果\\ 是旧命名规则（带序号前缀、97_重复图），
     需按新规则（分类\\原文件名）重建

五、注意
  - 分类并发固定 --workers 2 --threads 3；4 线程实测更慢，3 进程必 OOM
  - 本机 C 盘空间小，输出目录请指到 D 盘或 F 盘
"""
    with open(os.path.join(DST, "归档说明.txt"), "w", encoding="utf-8-sig") as f:
        f.write(txt)

    print("\n归档完成：")
    total = 0
    for root, dirs, files in os.walk(DST):
        for f in files:
            total += os.path.getsize(os.path.join(root, f))
    print(f"  总大小 {total/2**30:.2f} GB")
    for n in sorted(os.listdir(DST)):
        p = os.path.join(DST, n)
        if os.path.isfile(p):
            print(f"  {os.path.getsize(p)/2**20:>9,.0f} kB  {n}")
        else:
            print(f"  <目录>          {n}")


if __name__ == "__main__":
    main()
