# -*- coding: utf-8 -*-
"""v1.7 回归测试：并行分配、快速校验、中途落库、字节进度。

对应问题：
1. 4 个哈希线程按"连续切段"分活，大文件扎堆的那段要一个人收尾，
   其余线程全部空转 —— 界面上看起来像卡死。
2. 进度只按"每 20 个文件"刷新，一个大视频能跑几分钟，数字纹丝不动。
3. 指纹库只在扫描结束时写一次，扫几小时中途停掉就全白扫。
4. 全量 SHA256 把 600MB 视频整个读一遍，机械盘上几千个文件要几小时。
"""
import os
import shutil
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))

from dedupe.hashing import DEEP_PREFIX, deep_sample, full_hash  # noqa: E402
from dedupe.library import Library                              # noqa: E402
from dedupe.scanner import Scanner                              # noqa: E402

ok = True
BASE = os.path.join(os.environ.get("TEMP", "."), "_dedupe_v17")
if os.path.isdir(BASE):
    shutil.rmtree(BASE, ignore_errors=True)
os.makedirs(BASE, exist_ok=True)


def check(name, cond, extra=""):
    global ok
    print("  [%s] %s %s" % ("PASS" if cond else "FAIL", name, extra))
    if not cond:
        ok = False


print("=" * 70)
print("① 快速校验：多点采样")
print("=" * 70)
big = os.path.join(BASE, "big.bin")
data = bytes(bytearray((i * 37) % 251 for i in range(1024))) * 4000   # ~4MB
with open(big, "wb") as f:
    f.write(data)
same = os.path.join(BASE, "same.bin")
with open(same, "wb") as f:
    f.write(data)
diff = os.path.join(BASE, "diff.bin")
d2 = bytearray(data)
d2[len(d2) // 2] ^= 0xFF          # 只改中间一个字节
with open(diff, "wb") as f:
    f.write(bytes(d2))

h1 = deep_sample(big, os.path.getsize(big))
h2 = deep_sample(same, os.path.getsize(same))
h3 = deep_sample(diff, os.path.getsize(diff))
check("返回带 ~ 前缀", (h1 or "").startswith(DEEP_PREFIX), h1 and h1[:12])
check("同内容指纹相同", h1 == h2)
check("中间改一字节能被发现", h1 != h3)
check("和全量 SHA256 不是同一种值",
      h1 != full_hash(big, os.path.getsize(big)))

tiny = os.path.join(BASE, "tiny.jpg")
open(tiny, "wb").write(b"x" * 1000)
check("小文件也能算", bool(deep_sample(tiny, 1000)))
# 8MB 以下整份读：改一个字节必须能发现（照片只改 EXIF 的场景）
big9 = os.path.join(BASE, "big9.bin")
d9 = bytearray((data * 2)[:6 * 1024 * 1024])   # 6MB，落在"整份读"区间内
open(big9, "wb").write(bytes(d9))
d9[len(d9) // 2] ^= 0xFF
diff9 = os.path.join(BASE, "big9b.bin")
open(diff9, "wb").write(bytes(d9))
check("6MB 文件中间改一字节也能发现",
      deep_sample(big9, os.path.getsize(big9)) !=
      deep_sample(diff9, os.path.getsize(diff9)))

print()
print("=" * 70)
print("② 并行池必须「谁空谁抢」：不能让一个线程收尾")
print("=" * 70)
sc = Scanner(None)
peak = [0]
lock = threading.Lock()
cur = [0]


def worker(it):
    with lock:
        cur[0] += 1
        peak[0] = max(peak[0], cur[0])
    time.sleep(it)          # 用耗时模拟"大文件"
    with lock:
        cur[0] -= 1


items = [0.01] * 32 + [0.25] * 8      # 后 8 个是"大文件"
t0 = time.time()
sc._hash_pool(items, worker, 4)
cost = time.time() - t0
# 连续切段：某线程独吞 8×0.25=2.0s；共享队列：全部并行 ≈ 0.5s
check("总耗时不被单个线程拖住", cost < 1.2, "%.2fs" % cost)
check("4 个线程真的同时在跑", peak[0] >= 3, "峰值并发 %d" % peak[0])

print()
print("=" * 70)
print("③ 中途落库不能把还没扫到的文件标成 missing")
print("=" * 70)
db = os.path.join(BASE, "_db", "t.db")
lib = Library(db)
lib.touch_volume("VOL1", "测试卷", "NTFS", "C")
lib.upsert("VOL1", r"C:\a\old.jpg", "old.jpg", ".jpg", 100, 1.0, 0, 1,
           "s1", "f1", "image")
sc2 = Scanner(lib)
from dedupe.scanner import FileRec                            # noqa: E402
rec = FileRec(path=r"C:\a\new.jpg", name="new.jpg", ext=".jpg",
              size=200, mtime=2.0, inode=2, nlink=1, drive="C",
              serial="VOL1", vol="测试卷")
rec.sample, rec.full = "s2", "f2"
sc2._persist([rec], mark_missing=False)
old = lib.get_by_path("VOL1", r"C:\a\old.jpg")
check("旧记录没被误标 missing", old and old["missing"] == 0,
      "missing=%s" % (old and old["missing"]))
check("新记录已入库", bool(lib.get_by_path("VOL1", r"C:\a\new.jpg")))

sc2._persist([rec], mark_missing=True)
old = lib.get_by_path("VOL1", r"C:\a\old.jpg")
check("正常结束时仍会标 missing", old and old["missing"] == 1,
      "missing=%s" % (old and old["missing"]))
lib.close()

print()
print("=" * 70)
print("④ 两种校验模式的指纹不能混用")
print("=" * 70)
srcdir = os.path.join(BASE, "pic")
os.makedirs(os.path.join(srcdir, "1"), exist_ok=True)
os.makedirs(os.path.join(srcdir, "2"), exist_ok=True)
blob = b"DUPTEST" * 200000
for sub in ("1", "2"):
    with open(os.path.join(srcdir, sub, "a.mp4"), "wb") as f:
        f.write(blob)

db2 = os.path.join(BASE, "_db2", "t.db")
lib2 = Library(db2)
s_strict = Scanner(lib2, log=lambda m: None)
r_strict = s_strict.scan([srcdir], use_cache=False, hash_workers=2,
                         fast_verify=False)
check("严格模式出 1 组", len(r_strict.groups) == 1,
      "%d 组" % len(r_strict.groups))
row = lib2.get_by_path(
    [v for v in [lib2.all_volumes()][0]][0]["serial"],
    os.path.join(srcdir, "1", "a.mp4")) if lib2.all_volumes() else None
full_vals = [lib2.get_by_path(v["serial"], os.path.join(srcdir, "1", "a.mp4"))
             for v in lib2.all_volumes()]
full_vals = [x for x in full_vals if x]
check("严格模式存的是 SHA256（无 ~ 前缀）",
      bool(full_vals) and not (full_vals[0]["full_hash"] or "").startswith("~"),
      (full_vals[0]["full_hash"] or "")[:10] if full_vals else "无记录")

s_fast = Scanner(lib2, log=lambda m: None)
r_fast = s_fast.scan([srcdir], use_cache=True, hash_workers=2,
                     fast_verify=True)
check("切到快速模式后仍是 1 组（没被旧指纹带偏）",
      len(r_fast.groups) == 1, "%d 组" % len(r_fast.groups))
vals = [lib2.get_by_path(v["serial"], os.path.join(srcdir, "1", "a.mp4"))
        for v in lib2.all_volumes()]
vals = [x for x in vals if x]
check("快速模式覆盖成 ~ 前缀的采样值",
      bool(vals) and (vals[0]["full_hash"] or "").startswith("~"),
      (vals[0]["full_hash"] or "")[:10] if vals else "无记录")
lib2.close()

print()
print("=" * 70)
print("⑤ 校验强度建议")
print("=" * 70)
from dedupe.util import disk_is_ssd, recommend_workers        # noqa: E402
for d in ("C", "E", "F"):
    print("    %s: %s" % (d, "SSD" if disk_is_ssd(d) else
                          ("HDD" if disk_is_ssd(d) is False else "未知")))
rec_w = recommend_workers(["E:\\", "F:\\"])
check("建议线程数在合理区间", 2 <= rec_w <= (os.cpu_count() or 8),
      "%d 线程 / %d 核" % (rec_w, os.cpu_count() or 0))

shutil.rmtree(BASE, ignore_errors=True)
print()
print("=" * 70)
print("总体结果: %s" % ("全部通过" if ok else "存在失败"))
print("=" * 70)
sys.exit(0 if ok else 1)
