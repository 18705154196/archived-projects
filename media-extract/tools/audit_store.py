# -*- coding: utf-8 -*-
"""[历史工具] 只读盘点：统计目录的文件数/逻辑大小/真实占用/硬链接分布。

真实占用按 (st_dev, st_ino) 去重，避免硬链接重复计数。

状态：**已被 ``tools/export_stage.py audit`` 完全覆盖**（2026-12-06 审查确认）。
  export_stage 的 audit 输出的信息严格是本工具的超集：
  文件数 / 逻辑体积 / 真实占用 / 跨根硬链接分布 / 剪切后可释放多少空间。
本文件**没有任何其它模块 import 它**（全仓 grep 只命中自身），保留仅为历史参考。
要盘点归档暂存区，请改用：
    python tools\\export_stage.py audit --root F:\\媒体提取
"""
import os
import sys
from collections import defaultdict


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return "%.2f %s" % (n, unit)
        n /= 1024.0


def scan(root):
    seen = {}
    stat_by_top = defaultdict(lambda: {"files": 0, "logical": 0, "real": 0, "hard": 0, "dirs": 0})
    hard_samples = []
    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            it = os.scandir(cur)
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        rel = os.path.relpath(e.path, root).split(os.sep)[0]
                        stat_by_top[rel]["dirs"] += 1
                        stack.append(e.path)
                    elif e.is_file(follow_symlinks=False):
                        # Windows 上 scandir 的 DirEntry.stat() 来自 FindFirstFile，
                        # st_ino 恒为 0、st_nlink 恒为 1，必须先判 size 再 os.stat 拿真实 inode
                        _quick = e.stat(follow_symlinks=False)
                        st = os.stat(e.path, follow_symlinks=False) if _quick.st_size else _quick
                        rel = os.path.relpath(e.path, root).split(os.sep)[0]
                        d = stat_by_top[rel]
                        d["files"] += 1
                        d["logical"] += st.st_size
                        key = (st.st_dev, st.st_ino)
                        if st.st_nlink > 1:
                            d["hard"] += 1
                            if len(hard_samples) < 20:
                                hard_samples.append((e.path, st.st_nlink, st.st_size))
                        if key not in seen:
                            seen[key] = st.st_size
                            d["real"] += st.st_size
                except OSError:
                    pass
    return stat_by_top, seen, hard_samples


def main():
    roots = sys.argv[1:]
    if not roots:
        print("usage: audit_store.py <dir> [dir...]")
        return 2
    for root in roots:
        print("=" * 78)
        print("ROOT:", root)
        if not os.path.isdir(root):
            print("  (不存在)")
            continue
        tops, seen, samples = scan(root)
        tf = tl = tr = th = 0
        print("  %-22s %8s %8s %12s %12s" % ("子目录", "文件数", "硬链接", "逻辑大小", "真实占用"))
        for k in sorted(tops, key=lambda x: -tops[x]["real"]):
            d = tops[k]
            tf += d["files"]; tl += d["logical"]; tr += d["real"]; th += d["hard"]
            print("  %-22s %8d %8d %12s %12s" % (k[:22], d["files"], d["hard"], human(d["logical"]), human(d["real"])))
        print("  %-22s %8d %8d %12s %12s" % ("合计", tf, th, human(tl), human(tr)))
        if samples:
            print("  硬链接样本:")
            for p, n, s in samples[:8]:
                print("    nlink=%d %10s  %s" % (n, human(s), p))
    return 0


USAGE = """audit_store.py —— [历史工具] 只读盘点目录的文件数/逻辑大小/真实占用/硬链接分布

用法:
    python tools/audit_store.py <目录> [目录...]
    python tools/audit_store.py --help

注意: 本工具的功能已被 tools/export_stage.py audit 完全覆盖，
      请优先用:  python tools/export_stage.py audit --root <目录>
"""

if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    # --help 必须只打印帮助：否则会被忽略后直接进主流程
    #（retry_forever 会启动无限重判循环、mem_probe 会真跑一轮判定）
    if '-h' in sys.argv or '--help' in sys.argv:
        print(USAGE)
        raise SystemExit(0)
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.exit(main())
