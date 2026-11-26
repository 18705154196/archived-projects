# -*- coding: utf-8 -*-
"""v2.0.6 回归：修复"中转目录断链"导致整目录去重删错方向。

真实事故：某 AI 图片目录 A（1966 文件 / 869MB）被判定"完整包含于"
另一目录 B（45 文件 / 348MB），界面建议删 A 留 B —— 完全颠倒。

根因：FolderIndex._children 原来只遍历 self.direct（有直接文件的目录），
一个"本身没文件、文件全在子目录里"的中转目录不会被挂到父亲的 children 上，
于是它整棵子树的指纹在算父目录时被漏掉，父目录 nfiles 只剩几个零散文件，
而 bytes 在 build 阶段按祖先累加仍是全量 -> 数量与体积口径不一致 -> 误判包含。

本测试锁定两点：
  1. 父子链必须包含中转目录（nfiles 与 bytes 口径一致）；
  2. 任何输出组都不得出现 drop 体积/数量 > keep（守恒安全网）。
"""
import os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))
from dedupe.folders import FolderIndex, build_folder_groups

ok = fail = 0
def check(name, cond, extra=None):
    global ok, fail
    if cond:
        ok += 1; print("  PASS", name)
    else:
        fail += 1; print("  FAIL", name, "" if extra is None else extra)

def rec(path, size, h):
    return {"path": path, "size": size, "sample": h, "full": None}

print("=== 1. 中转目录断链：nfiles 必须等于整棵子树文件数 ===")
# A 的全部文件都在两层子目录里，A 自己没有直接文件
A = "Z:\\A"
deep = os.path.join(A, "中转", "子层")
recs = [rec(os.path.join(deep, "f%03d.jpg" % i), 100, "h%03d" % i) for i in range(50)]
idx = FolderIndex(); idx.build(recs)
check("中转目录被挂进 A 的 children",
      any(os.path.normcase(os.path.join(A, "中转")) == os.path.normcase(c)
          for c in idx._children.get(A, set())),
      [c[-30:] for c in idx._children.get(A, set())])
check("A 的 nfiles 包含整棵子树(50)", idx.nfiles.get(A) == 50, idx.nfiles.get(A))
check("A 的 bytes 与 nfiles 口径一致(50*100)",
      idx.bytes.get(A) == 50 * 100, idx.bytes.get(A))

print("\n=== 2. 守恒安全网：drop 体积/数量不得超过 keep ===")
# 构造"数量少但体积大"的 drop，和一个"数量多但体积小"的 keep。
# drop 里 2 个大文件的指纹都能在 keep 里找到 —— 旧算法会据此误判"包含"。
BIG = "Z:\\bigdir"
KEEP = "Z:\\keepdir"
r = []
for i in range(2):
    r.append(rec(os.path.join(BIG, "big%d.mp4" % i), 900, "shared%d" % i))
    r.append(rec(os.path.join(KEEP, "copy%d.mp4" % i), 900, "shared%d" % i))
for i in range(43):
    r.append(rec(os.path.join(KEEP, "small%d.jpg" % i), 10, "k%d" % i))
groups = build_folder_groups(r, min_files=2, log=lambda m: None)
bad = [g for g in groups if g["drop_bytes"] > g["keep_bytes"] or g["drop_files"] > g["keep_files"]]
check("没有违反守恒的组", not bad,
      [(g["drop"], g["drop_bytes"], g["keep_bytes"]) for g in bad])

print("\n=== 3. 真实库回归：不再出现绿满江湖误判 ===")
db = r"C:\存储测试区\视频图片去重工具-v2.0.5-20261121\data\dedupe.db"
if os.path.isfile(db):
    import sqlite3
    con = sqlite3.connect(db)
    rows = con.execute("select path,size,sample_hash,full_hash from files where missing=0").fetchall()
    con.close()
    recs = [{"path": p, "size": s, "sample": sh, "full": fh} for p, s, sh, fh in rows]
    gs = build_folder_groups(recs, min_files=2, log=lambda m: None)
    bad2 = [g for g in gs if g["drop_bytes"] > g["keep_bytes"] or g["drop_files"] > g["keep_files"]]
    check("真实库无守恒违例", not bad2, len(bad2))
    lmc = [g for g in gs if "绿满江湖" in g["drop"]]
    check("绿满江湖不再被建议删除", not lmc,
          [(g["drop"], g["drop_bytes"] / 1048576, g["keep_bytes"] / 1048576) for g in lmc])
else:
    print("  SKIP (库文件不存在)")

print("\n结果: %d PASS / %d FAIL" % (ok, fail))
sys.exit(1 if fail else 0)
