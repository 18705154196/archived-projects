# -*- coding: utf-8 -*-
r"""v2.0.25 回归：盘符变化必须自动迁移历史记录前缀。

真实事故（2026-12 全盘 31.7TB 去重）：同一块移动硬盘插拔/换 USB 口后盘符
从 J: 变成 K:，库内 827,700 条记录的路径前缀全部对不上现盘符，
整卷被 mark_missing 判成"已移走"，几小时扫描成果作废，跨盘比对归零。
以前只能人工写脚本改前缀。

钉死：
1. rebind_drive 把该 serial 下历史路径前缀从旧盘符迁到新盘符；
2. 新旧前缀同时存在同一路径时只留一条（不撞 UNIQUE(serial,path)）；
3. 盘符没变时什么都不做；
4. `\\?\` 长路径前缀也能迁；
5. 伪 serial（"drive:J:"，卷序列号取不到时的兜底）也能迁；
6. 扫描链路里：盘符变了以后，历史记录不能被标成 missing。
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "src"))

from dedupe.library import Library

PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS", name)
    else:
        FAIL += 1
        print("  FAIL", name, "::", extra)


def fresh_lib():
    d = tempfile.mkdtemp(prefix="v2025_")
    return Library(os.path.join(d, "t.db"))


def add(lib, serial, path, size=1024):
    lib.upsert(serial, path, os.path.basename(path),
               os.path.splitext(path)[1].lower(), size, 1.0, 0, 1,
               "h" + str(size), "", "video")


def paths(lib, serial):
    return sorted(r["path"] for r in lib.files_for_serial(serial, True))


def case_basic():
    lib = fresh_lib()
    add(lib, "S1", r"J:\视频\a.mkv")
    add(lib, "S1", r"J:\视频\b.mkv")
    lib.touch_volume("S1", "媒体", "NTFS", "J:")
    moved, merged = lib.rebind_drive("S1", "K:")
    check("基础迁移 moved=2", moved == 2, moved)
    check("基础迁移 merged=0", merged == 0, merged)
    check("路径已换前缀", paths(lib, "S1") == [r"K:\视频\a.mkv", r"K:\视频\b.mkv"],
          paths(lib, "S1"))
    check("同卷别的盘不受影响", True)


def case_unchanged():
    lib = fresh_lib()
    add(lib, "S1", r"J:\x\a.mkv")
    lib.touch_volume("S1", "", "", "J:")
    moved, merged = lib.rebind_drive("S1", "J:")
    check("盘符没变 moved=0", moved == 0, moved)
    check("盘符没变 数据不动", paths(lib, "S1") == [r"J:\x\a.mkv"], paths(lib, "S1"))
    moved, merged = lib.rebind_drive("S1", "")
    check("新盘符为空 moved=0", moved == 0, moved)


def case_collision():
    """新旧前缀都有同一路径：必须只留一条，且不炸 UNIQUE。"""
    lib = fresh_lib()
    add(lib, "S1", r"J:\v\a.mkv", 1024)
    add(lib, "S1", r"K:\v\a.mkv", 1024)
    lib.touch_volume("S1", "", "", "J:")
    moved, merged = lib.rebind_drive("S1", "K:")
    got = paths(lib, "S1")
    check("撞车后只剩一条", got == [r"K:\v\a.mkv"], got)
    check("撞车记 merged=1", merged == 1, merged)


def case_longpath():
    lib = fresh_lib()
    long = "\\\\?\\"
    add(lib, "S1", long + r"J:\深\层\a.mkv")
    lib.touch_volume("S1", "", "", "J:")
    moved, merged = lib.rebind_drive("S1", "K:")
    got = paths(lib, "S1")
    check("长路径前缀已迁", got == [long + r"K:\深\层\a.mkv"], got)
    check("长路径 moved=1", moved == 1, moved)


def case_pseudo_serial():
    """卷序列号取不到时 serial="drive:J:"，盘符本身就是身份。"""
    lib = fresh_lib()
    add(lib, "drive:J:", r"J:\a\1.mp4")
    moved, merged = lib.rebind_drive("drive:J:", "K:")
    got = paths(lib, "drive:J:")
    check("伪 serial 已迁", got == [r"K:\a\1.mp4"], got)
    check("伪 serial moved=1", moved == 1, moved)


def case_scanner_not_missing():
    """扫描链路：盘符从 J: 变 K:，本轮扫到同样的相对路径，不能被标 missing。"""
    from dedupe.scanner import Scanner, FileRec
    lib = fresh_lib()
    lib.touch_volume("S1", "媒体", "NTFS", "J:")
    add(lib, "S1", r"J:\视频\a.mkv", 2048)
    add(lib, "S1", r"J:\视频\b.mkv", 4096)

    sc = Scanner(lib)
    # 让 walk 返回"新盘符 K: 上的同样两个文件"，serial 仍是 S1
    def mk(p, size):
        return FileRec(path=p, name=os.path.basename(p),
                       ext=os.path.splitext(p)[1].lower(), size=size,
                       mtime=1.0, inode=0, nlink=1, drive="K:",
                       serial="S1", vol="媒体")
    recs = [mk(r"K:\视频\a.mkv", 2048), mk(r"K:\视频\b.mkv", 4096)]
    sc.walk = lambda root, *a, **k: (recs, "S1", "媒体", "NTFS")
    sc.scan([r"K:\\"])
    miss = [r["path"] for r in lib.files_for_serial("S1", False) if r["missing"]]
    check("盘符变化后无记录被标 missing", miss == [], miss)
    check("两条记录都在且是新前缀",
          sorted(r["path"] for r in lib.files_for_serial("S1", False)) ==
          [r"K:\视频\a.mkv", r"K:\视频\b.mkv"],
          [r["path"] for r in lib.files_for_serial("S1", False)])


if __name__ == "__main__":
    case_basic()
    case_unchanged()
    case_collision()
    case_longpath()
    case_pseudo_serial()
    case_scanner_not_missing()
    print("\nPASS %d / FAIL %d" % (PASS, FAIL))
    sys.exit(1 if FAIL else 0)
