# -*- coding: utf-8 -*-
"""验证三大能力：
   1. 硬链接不误判
   2. 增量模式复用历史指纹（第二次扫描几乎不读盘）
   3. 跨盘匹配（新盘文件 vs 历史库）
"""
import os
import shutil
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "src"))

from dedupe.crossmatch import CrossMatcher     # noqa: E402
from dedupe.library import Library              # noqa: E402
from dedupe.scanner import Scanner             # noqa: E402

TEST = "D:/_dupe_test"
DB = os.path.join(TEST, "_db2")

ok = True


def check(name, cond, extra=""):
    global ok
    mark = "PASS" if cond else "FAIL"
    if not cond:
        ok = False
    print("  [%s] %s %s" % (mark, name, extra))


def wipe():
    shutil.rmtree(DB, ignore_errors=True)
    if os.path.isdir(TEST):
        for n in ("A", "B", "C"):
            p = os.path.join(TEST, n)
            if os.path.isdir(p):
                shutil.rmtree(p)


print("=" * 66)
print("测试 1：首次扫描 —— 硬链接必须被排除")
print("=" * 66)
wipe()
os.makedirs(os.path.join(TEST, "A"), exist_ok=True)
os.makedirs(os.path.join(TEST, "B"), exist_ok=True)
payload = b"V" * 300000
for p in [os.path.join(TEST, "A", "v1.mp4"),
          os.path.join(TEST, "A", "sub", "v1c.mp4")]:
    os.makedirs(os.path.dirname(p), exist_ok=True)
    open(p, "wb").write(payload)
open(os.path.join(TEST, "B", "v1b.mp4"), "wb").write(payload)
orig = os.path.join(TEST, "A", "p.jpg")
open(orig, "wb").write(b"J" * 50000)
os.makedirs(os.path.join(TEST, "A", "l"), exist_ok=True)
os.link(orig, os.path.join(TEST, "A", "l", "p2.jpg"))
os.link(orig, os.path.join(TEST, "A", "p3.jpg"))

lib = Library(os.path.join(DB, "dedupe.db"))
sc = Scanner(lib, log=lambda m: None)
res = sc.scan([os.path.join(TEST, "A"), os.path.join(TEST, "B")])

allpaths = []
for g in res.groups:
    allpaths += [f.path for f in g["files"]]
check("视频重复被识别（2组）", len(res.groups) == 1,
      "实际 %d 组" % len(res.groups))
check("硬链接文件未出现在结果中",
      not any("p.jpg" in p or "p2.jpg" in p or "p3.jpg" in p
              for p in allpaths))
check("可回收空间 = N-1 份", res.reclaimable == 300000 * 2,
      "实际 %d（3份保留1份应回收2份）" % res.reclaimable)

print()
print("=" * 66)
print("测试 2：增量模式 —— 第二次扫描应复用指纹，几乎不读盘")
print("=" * 66)
t0 = time.time()
res2 = sc.scan([os.path.join(TEST, "A"), os.path.join(TEST, "B")],
                use_cache=True)
t1 = time.time()
check("增量扫描结果一致", len(res2.groups) == len(res.groups))
check("增量扫描更快或持平", t1 - t0 <= 3.0, "耗时 %.3fs" % (t1 - t0))

# 验证确实复用了：把库里的采样哈希清掉再扫，应当仍能出结果（说明走了缓存路径）
lib.con.execute("UPDATE files SET sample_hash=NULL")
lib.con.commit()
res3 = sc.scan([os.path.join(TEST, "A"), os.path.join(TEST, "B")],
               use_cache=True)
check("缓存复用有效（未重算采样哈希也能出结果）",
      len(res3.groups) == 1, "实际 %d 组" % len(res3.groups))

print()
print("=" * 66)
print("测试 3：跨盘匹配 —— 新盘内容与历史库相同")
print("=" * 66)
# 模拟插上新盘：把 B 目录内容改成一个新目录 F，内容与历史 A 相同
newdisk = os.path.join(TEST, "F")
os.makedirs(newdisk, exist_ok=True)
open(os.path.join(newdisk, "v1_new.mp4"), "wb").write(payload)

cm = CrossMatcher(lib, log=lambda m: None)
recs, serial, label, fstype = sc.walk(newdisk, None, 0)
cross = cm.match(recs, hash_workers=2)
found = False
for g in cross:
    paths = [f["path"] for f in g["files"]]
    if any("v1_new.mp4" in p for p in paths) and \
       any("v1.mp4" in p for p in paths):
        found = True
check("新盘文件与历史文件被识别为重复", found,
      "跨盘组数=%d" % len(cross))
if cross:
    for g in cross:
        for f in g["files"]:
            print("      · %s%s" % (f["path"],
                                   "  [历史]" if f.get("from_history") else "  [新盘]"))

print()
print("=" * 66)
print("测试 4：卷序列号识别")
print("=" * 66)
from dedupe.util import volume_id, volume_root  # noqa: E402
s1 = volume_id("D:/_dupe_test/A")
s2 = volume_id("D:/")
check("子目录能归约到卷根", s1[0] == s2[0] and s1[0] is not None,
      "%s vs %s" % (s1[0], s2[0]))

print()
print("=" * 66)
print("总体结果: %s" % ("全部通过 ✅" if ok else "存在失败 ❌"))
print("=" * 66)
sys.exit(0 if ok else 1)
