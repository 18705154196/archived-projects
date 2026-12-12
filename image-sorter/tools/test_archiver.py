# -*- coding: utf-8 -*-
"""验证归档模块：重复择优、命名冲突、目录结构。不动 index.db。"""
import os
import sys
import sqlite3
import tempfile
import shutil

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gui import archiver

TMP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_archtest")
shutil.rmtree(TMP, ignore_errors=True)
os.makedirs(TMP, exist_ok=True)

# ---------- 造真实小文件 ----------
src = os.path.join(TMP, "src")
os.makedirs(src, exist_ok=True)


def mk(name, data=b"x" * 100):
    p = os.path.join(src, name)
    with open(p, "wb") as f:
        f.write(data)
    return p


# 重复组 A：3 张同图，分辨率 800x600 / 1920x1080 / 100x100，链式 dup_of 指向最差的那张
a1 = mk("a1.jpg"); a2 = mk("a2.jpg"); a3 = mk("a3.jpg")
# 同名不同目录，同分类 → 需加 (2)
b1 = mk("same.png"); 
os.makedirs(os.path.join(src, "sub"), exist_ok=True)
b2 = os.path.join(src, "sub", "same.png")
with open(b2, "wb") as f:
    f.write(b"y" * 100)
c1 = mk("c1.png")

db = os.path.join(TMP, "t.db")
conn = sqlite3.connect(db)
conn.execute("""CREATE TABLE files(path TEXT PRIMARY KEY,size INT,mtime REAL,ext TEXT,
 source TEXT,w INT,h INT,alpha INT,phash TEXT,face_n INT,face_score REAL,style TEXT,
 photo_json TEXT,anime_json TEXT,clip_top TEXT,clip_prob REAL,clip_json TEXT,adult INT,
 edge INT,cat TEXT,conf REAL,err TEXT,ts REAL,dup_of TEXT,dup_kind TEXT)""")
rows = [
    (a1, 100, "1_插画", 800, 600, a1, "dup"),      # 指向自己（环）→ 应被组内比较
    (a2, 100, "1_插画", 1920, 1080, a1, "dup"),    # 分辨率最大 → 保留
    (a3, 100, "1_插画", 100, 100, a2, "dup"),      # 链式 a3→a2→a1
    (b1, 100, "5_截图", 400, 300, None, None),
    (b2, 100, "5_截图", 400, 300, None, None),
    (c1, 100, "5_截图", 400, 300, b1, "suspect"),
]
for p, s, cat, w, h, d, k in rows:
    conn.execute("INSERT INTO files(path,size,cat,w,h,dup_of,dup_kind) VALUES(?,?,?,?,?,?,?)",
                 (p, s, cat, w, h, d, k))
conn.commit()
conn.close()

print("== 1. dup_stats ==")
print(archiver.dup_stats(db))

print("\n== 2. build_plan ==")
for p, cat, s, w, h, act, note in archiver.build_plan(archiver._rows(db)):
    print(f"  {act:8} {os.path.basename(p):12} {w}x{h}  {cat}  {note}")

print("\n== 3. 实际建视图 ==")
out = os.path.join(TMP, "out")
linked, listed, dup, failed, man = archiver.build_views(db, out)
print(f"  硬链接 {linked} / 仅清单 {listed} / 重复跳过 {dup} / 失败 {failed}")

print("\n== 4. 目录结构 ==")
for root, dirs, files in os.walk(out):
    rel = os.path.relpath(root, out)
    for f in sorted(files):
        print(f"  {rel}\\{f}")

print("\n== 5. 清单 ==")
with open(man, encoding="utf-8-sig") as f:
    for line in f:
        print("  " + line.rstrip())

# ---------- 断言 ----------
print("\n== 6. 断言 ==")
checks = []
cat1 = os.path.join(out, "1_插画")
files1 = sorted(os.listdir(cat1))
checks.append(("重复组只剩 1 张", len(files1) == 1))
checks.append(("保留的是 a2(1920x1080)", files1 == ["a2.jpg"]))
cat5 = sorted(os.listdir(os.path.join(out, "5_截图")))
checks.append(("同名自动改名", cat5 == ["c1.png", "same (2).png", "same.png"]))
checks.append(("无源目录层级", not os.path.exists(os.path.join(out, "5_截图", "sub"))))
ok = True
for name, cond in checks:
    print(("  OK   " if cond else "  FAIL ") + name)
    ok = ok and cond

# 清理
import gc
gc.collect()
shutil.rmtree(TMP, ignore_errors=True)
print("\n结论：" + ("全部通过" if ok else "有失败项"))
sys.exit(0 if ok else 1)
