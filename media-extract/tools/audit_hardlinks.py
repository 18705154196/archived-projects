# -*- coding: utf-8 -*-
"""[历史工具] 审计目录内的硬链接：找出每个多链接文件的全部路径，判断"另一份"是否在本目录内。

用途：确认剪切（跨卷复制+删除源）后本机会残留多少共享数据。

状态：**已被 ``tools/export_stage.py audit`` 完全覆盖**（2026-12-06 审查确认）。
  export_stage 的 audit 同样用 fsutil 解析跨根硬链接，并额外给出「剪切后能真正
  释放多少空间」的结论。本文件**没有任何其它模块 import 它**（全仓 grep 只命中
  自身），保留仅为历史参考。
要盘点归档暂存区，请改用：
    python tools\\export_stage.py audit --root F:\\媒体提取
"""
import os
import subprocess
import sys


def hardlink_paths(path):
    try:
        out = subprocess.run(["fsutil", "hardlink", "list", path],
                             capture_output=True, text=True, encoding="gbk", errors="replace")
    except OSError:
        return []
    if out.returncode != 0:
        return []
    paths = []
    for line in out.stdout.splitlines():
        line = line.strip()
        if not line or line.startswith("\\") is False:
            continue
        paths.append(line)
    return paths


def main():
    root = sys.argv[1] if len(sys.argv) > 1 else r"F:\媒体提取"
    root_norm = os.path.normcase(root.rstrip("\\"))
    outside = {}
    inside = 0
    total_hard = 0
    for dp, dn, fn in os.walk(root):
        for f in fn:
            p = os.path.join(dp, f)
            try:
                st = os.stat(p)
            except OSError:
                continue
            if st.st_nlink <= 1:
                continue
            total_hard += 1
            others = []
            for rel in hardlink_paths(p):
                drive = root_norm[:2]
                full = os.path.normcase(drive + rel)
                if full == os.path.normcase(p):
                    continue
                others.append(full)
            out_of_root = [o for o in others if not o.startswith(root_norm + os.sep)]
            if out_of_root:
                for o in out_of_root:
                    d = outside.setdefault(o, {"size": st.st_size, "src": p})
                    d["size"] = st.st_size
            else:
                inside += 1
    print("扫描根:", root)
    print("多链接文件数:", total_hard)
    print("另一端也在本根内（剪切安全）:", inside)
    print("另一端在本根外（剪切后本机仍占用）:", len(outside))
    tot = 0
    for o in sorted(outside, key=lambda x: -outside[x]["size"]):
        tot += outside[o]["size"]
        print("  %8.2f GB  %s" % (outside[o]["size"] / 2 ** 30, o))
    print("外部共享合计: %.2f GB" % (tot / 2 ** 30))


USAGE = """audit_hardlinks.py —— [历史工具] 审计目录内的硬链接，判断"另一份"是否在本目录内

用法:
    python tools/audit_hardlinks.py [目录]   # 默认 F:\媒体提取
    python tools/audit_hardlinks.py --help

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
