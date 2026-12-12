# -*- coding: utf-8 -*-
"""v2.0.12 回归：同盘组/跨盘组重叠去重 + 统计只算可处理份数 + skip 标 missing。

复现用户实测：3 份同内容文件（2 份本次扫描、1 份历史库），旧逻辑会
  ① 同盘组 {a,b} 和跨盘组 {a,b,c} 同时显示 → 同一批文件出现两次；
  ② 顶部「可回收」= 两组相加 = 3000，实际最多只能删 2000。
  python tests/test_overlap_v2012.py
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from dedupe import server as S          # noqa: E402

ok = 0
fail = 0


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print("  PASS", name)
    else:
        fail += 1
        print("  FAIL", name, (":: " + str(detail)) if detail else "")


base = tempfile.mkdtemp(prefix="_overlap_")
a = os.path.join(base, "a.mp4")
b = os.path.join(base, "b.mp4")
c = os.path.join(base, "c.mp4")
for p in (a, b, c):
    with open(p, "wb") as f:
        f.write(b"X" * 1000)


def grp(key, paths, cross=False, size=1000):
    return {"key": key, "size": size, "kind": "dup", "cross_volume": cross,
            "files": [{"path": p, "name": os.path.basename(p), "size": size,
                       "mtime": 100} for p in paths]}


print("=== 1. 同盘组是跨盘组真子集 → 只留跨盘组 ===")
same = grp("h", [a, b])
cross = grp("x:h", [a, b, c], cross=True)
gs, gc = S._dedup_overlap([same], [cross])
check("同盘组被丢弃", len(gs) == 0, [g["key"] for g in gs])
check("跨盘组保留", len(gc) == 1, [g["key"] for g in gc])

print("=== 2. 文件集合完全相同 → 只留同盘组 ===")
same2 = grp("h", [a, b])
cross2 = grp("x:h", [a, b], cross=True)
gs, gc = S._dedup_overlap([same2], [cross2])
check("同盘组保留", len(gs) == 1)
check("跨盘组被去重", len(gc) == 0)

print("=== 3. 互有对方没有的文件 → 两组都保留 ===")
same3 = grp("h", [a, b])
cross3 = grp("x:h", [a, c], cross=True)   # 有 a,c；同盘组有 a,b → 互不包含
gs, gc = S._dedup_overlap([same3], [cross3])
check("同盘组保留", len(gs) == 1)
check("跨盘组也保留", len(gc) == 1)

print("=== 4. 统计只算「可处理」份数（排除未插盘/已移走）===")
# 3 份里 1 份在未插上的 Z 盘 → 可处理 2 份 → 可回收 1 份
g = {"key": "h", "size": 1000, "kind": "dup", "cross_volume": True,
     "files": [
         {"path": a, "name": "a.mp4", "size": 1000, "mtime": 300},
         {"path": b, "name": "b.mp4", "size": 1000, "mtime": 200},
         {"path": r"Z:\gone\c.mp4", "name": "c.mp4", "size": 1000, "mtime": 100},
     ]}
pl = S.group_payload(g)
check("count 仍显示总份数 3", pl["count"] == 3, pl["count"])
check("alive_count=2（Z 盘未插）", pl["alive_count"] == 2, pl["alive_count"])
check("可回收只算 1 份=1000", pl["reclaimable"] == 1000, pl["reclaimable"])

print("=== 5. 整组都在未插盘上 → 可回收 0 ===")
g2 = {"key": "h2", "size": 500, "kind": "dup", "cross_volume": True,
      "files": [
          {"path": r"Z:\x\1.mp4", "name": "1.mp4", "size": 500, "mtime": 1},
          {"path": r"Z:\x\2.mp4", "name": "2.mp4", "size": 500, "mtime": 2},
      ]}
pl2 = S.group_payload(g2)
check("alive_count=0", pl2["alive_count"] == 0, pl2["alive_count"])
check("reclaimable=0", pl2["reclaimable"] == 0, pl2["reclaimable"])

print("=== 6. 前端与执行器的配套改动 ===")
ui = open(os.path.join(ROOT, "src", "dedupe", "ui.html"), encoding="utf-8").read()
ex = open(os.path.join(ROOT, "src", "dedupe", "executor.py"), encoding="utf-8").read()
check("顶部统计用 alive_count", "g.alive_count==null?g.count:g.alive_count" in ui)
check("本地裁剪也重算 alive_count", "alive_count:aliveN" in ui)
check("组头标注可处理份数", "可处理" in ui)
check("skip 分支也标 missing", "gone.append(src)" in ex)

print()
print("结果: %d PASS / %d FAIL" % (ok, fail))
sys.exit(0 if fail == 0 else 1)
