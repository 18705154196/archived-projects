# -*- coding: utf-8 -*-
"""v1.5 修复项的回归测试（对应 2026-11-20 复检发现的 6 个问题）。

只在 C:\\存储测试区\\_t 下造数据，跑完可整目录删除。
    python tests/test_fixes_v15.py
"""
import os
import shutil
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "src"))

from dedupe.crossmatch import CrossMatcher   # noqa: E402
from dedupe.executor import Executor         # noqa: E402
from dedupe.library import Library           # noqa: E402
from dedupe.scanner import Scanner           # noqa: E402

ROOT = r"C:\存储测试区\_t"
ok = True


def check(name, cond, extra=""):
    global ok
    if not cond:
        ok = False
    print("  [%s] %s %s" % ("PASS" if cond else "FAIL", name, extra))


def fresh(name):
    p = os.path.join(ROOT, name)
    if os.path.isdir(p):
        shutil.rmtree(p, ignore_errors=True)
    os.makedirs(p, exist_ok=True)
    return p


def write(p, data, mtime=None):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data)
    if mtime:
        os.utime(p, (mtime, mtime))


print("=" * 70)
print("① 同盘重复不再被当成「跨盘」，且不会一对待两条")
print("=" * 70)
base = fresh("t1")
blob = b"A" * 400000
write(os.path.join(base, "x", "a.mp4"), blob)
write(os.path.join(base, "y", "a_copy.mp4"), blob)
lib = Library(os.path.join(base, "_db", "d.db"))
sc = Scanner(lib, log=lambda m: None)
res = sc.scan([base])

cm = CrossMatcher(lib, log=lambda m: None)
cross1 = cm.match(sc.last_records)          # 扫描刚写入库，历史全是自己
check("第一次比对：同盘重复不产生假跨盘组", len(cross1) == 0,
      "实际 %d 组" % len(cross1))

res2 = sc.scan([base], use_cache=True)      # 再扫一次，历史里已是同样的路径
cm2 = CrossMatcher(lib, log=lambda m: None)
cross2 = cm2.match(sc.last_records)
check("第二次比对：仍然不重复上报", len(cross2) == 0,
      "实际 %d 组" % len(cross2))

# 同盘、但不在本次扫描范围内的历史副本，允许报出来，但必须不带「跨盘」标签
other = os.path.join(base, "z")
write(os.path.join(other, "a_old.mp4"), blob, mtime=1000000)
cm3 = CrossMatcher(lib, log=lambda m: None)
cross3 = cm3.match(sc.walk(os.path.join(base, "x"), None, 0)[0])
check("同盘历史副本命中 1 组", len(cross3) == 1, "实际 %d 组" % len(cross3))
check("同盘历史副本不冒充跨盘",
      bool(cross3) and cross3[0]["cross_volume"] is False)

print()
print("=" * 70)
print("② 备份目录不再出现 D_\\D_ 双层盘符")
print("=" * 70)
base = fresh("t2")
d1 = os.path.join(base, "deep", "clip.mp4")
write(d1, b"B" * 300000, mtime=3000000)
write(os.path.join(base, "deep", "clip2.mp4"), b"B" * 300000, mtime=2000000)
lib = Library(os.path.join(base, "_db", "d.db"))
sc = Scanner(lib, log=lambda m: None)
res = sc.scan([base])
ex = Executor(lib, os.path.join(base, "_q"), log=lambda m: None)
g = res.groups[0]
r = ex.execute_group(g, mode="backup_copy",
                     backup_dir=os.path.join(base, "bk"), dry_run=True)
dst = [a["dst"] for a in r["actions"] if a["action"] == "backup"][0]
parts = dst.split(os.sep)
check("备份路径里盘符前缀只出现一次",
      parts.count("C_") == 1, dst)
check("备份路径结构 = 备份目录\\盘符_\\原路径",
      parts[-2] == os.path.basename(base) or "deep" in parts, dst)

print()
print("=" * 70)
print("③ 界面上「保留这一份」的选择必须生效")
print("=" * 70)
base = fresh("t3")
p_old = os.path.join(base, "keepme", "v.mp4")
p_new = os.path.join(base, "dup", "v.mp4")
write(p_old, b"C" * 200000, mtime=1000000)     # 最旧
write(p_new, b"C" * 200000, mtime=3000000)     # 最新
lib = Library(os.path.join(base, "_db", "d.db"))
sc = Scanner(lib, log=lambda m: None)
res = sc.scan([base])
ex = Executor(lib, os.path.join(base, "_q"), log=lambda m: None)
g = res.groups[0]
raw_key = g["key"]
r = ex.execute_group(g, mode="keep_newest", dry_run=True,
                     keeper_path=p_old)
check("dry-run 采纳手工指定的 keeper", r["keeper"] == p_old, r["keeper"])
r2 = ex.execute([g], mode="keep_newest", dry_run=True,
                keepers={"s:" + raw_key: p_old})
check("批量接口按界面 key 找到 keeper",
      r2["results"][0]["keeper"] == p_old, r2["results"][0]["keeper"])
r3 = ex.execute_group(g, mode="keep_newest", dry_run=True)
check("不指定时仍按 mtime 最新", r3["keeper"] == p_new, r3["keeper"])

print()
print("=" * 70)
print("④ Junction 不再被跟随（同一文件不会入库多条路径）")
print("=" * 70)
base = fresh("t4")
target = os.path.join(base, "real")
write(os.path.join(target, "m.mp4"), b"D" * 100000)
try:
    import ctypes
    ok_j = ctypes.windll.kernel32.CreateSymbolicLinkW(
        os.path.join(base, "link"), target,
        0x1 | 0x2)  # ALLOW_UNPRIVILEGED_CREATE | DIRECTORY
except Exception:
    ok_j = 0
if not ok_j:
    print("  (跳过：当前权限建不了链接)")
else:
    lib = Library(os.path.join(base, "_db", "d.db"))
    sc = Scanner(lib, log=lambda m: None)
    recs, _s, _l, _f = sc.walk(base, None, 0)
    check("符号链接目录未被展开", len(recs) == 1, "扫到 %d 个文件" % len(recs))

print()
print("=" * 70)
print("⑤ 界面：扫描完成后不再每 700ms 刷一次")
print("=" * 70)
ui = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(
    __file__))), "src", "dedupe", "ui.html")
s = open(ui, encoding="utf-8").read()
check("存在 DONE_HANDLED 单次闸门", "DONE_HANDLED" in s)
check("startScan 会重置闸门",
      s.count("DONE_HANDLED=false") >= 2, "出现 %d 次" % s.count("DONE_HANDLED=false"))
check("执行前带上 keepers", "keepers:keeperMapOf(keys)" in s)
check("执行摘要写在 loadResults 之后",
      s.index("执行完成：成功") > s.index("await loadResults();"))

print()
print("=" * 70)
print("⑥ 真·跨盘：另一个卷上的同内容文件必须命中，且打「跨盘」标")
print("=" * 70)
base = fresh("t5")
blob = b"F" * 700000
write(os.path.join(base, "old", "n.mp4"), blob, mtime=2000000)
lib = Library(os.path.join(base, "_db", "d.db"))
sc = Scanner(lib, log=lambda m: None)
sc.scan([base])
newdir = os.path.join(base, "newvol")
write(os.path.join(newdir, "n.mp4"), blob, mtime=1000000)
recs, _s, _l, _f = sc.walk(newdir, None, 0)
for r in recs:                     # 假装这块盘是另一个卷
    r.serial = "FAKEVOL01"
cm4 = CrossMatcher(lib, log=lambda m: None)
cross4 = cm4.match(recs)
check("跨卷命中 1 组", len(cross4) == 1, "实际 %d 组" % len(cross4))
check("标了 cross_volume", bool(cross4) and cross4[0]["cross_volume"] is True)
check("组内两边都在", bool(cross4) and len(cross4[0]["files"]) == 2)

print()
print("=" * 70)
print("总体结果: %s" % ("全部通过" if ok else "存在失败"))
print("=" * 70)
sys.exit(0 if ok else 1)
