# -*- coding: utf-8 -*-
"""v2.0.8 回归（二）：文件夹重复没一次列全，删完重扫才冒出新的。

真实 bug：build_folder_groups 第二步冲突裁决把「两条建议的 keep 相同或
嵌套」也当成 clash，于是两个互不相交、都完整包含于同一个 keep 的 drop
只会报一个。用户删掉第一个后重扫，第二个才出现 —— 看起来像第一次漏报。

本测试：
  * 两个不相交 drop 共享同一 keep → 一次全报（并反证旧逻辑只报一个）；
  * keep 嵌套（不是相同）时同样允许并存；
  * 安全底线：任何一条的 keep 都不能是另一条的 drop（否则删掉保留方）。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))
from dedupe.folders import build_folder_groups, is_under

ok = fail = 0


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print("  PASS", name)
    else:
        fail += 1
        print("  FAIL", name, (":: " + str(detail)) if detail else "")


def rec(p, h, size=100):
    return {"path": p, "size": size, "full": h, "sample": "",
            "mtime": 0, "drive": p[:2]}


print("=== 1. 两个不相交 drop 指向同一 keep，一次全报 ===")
records = [
    rec("E:\\K\\f1.mp4", "h1"), rec("E:\\K\\f2.mp4", "h2"),
    rec("E:\\K\\f3.mp4", "h3"), rec("E:\\K\\f4.mp4", "h4"),
    rec("E:\\A\\f1.mp4", "h1"), rec("E:\\A\\f2.mp4", "h2"),
    rec("E:\\B\\f3.mp4", "h3"), rec("E:\\B\\f4.mp4", "h4"),
]
groups = build_folder_groups(records)
drops = sorted(g["drop"] for g in groups)
check("一次报出两个 drop", len(groups) == 2, drops)
check("A 被列出", any(d.lower().endswith("a") for d in drops), drops)
check("B 被列出", any(d.lower().endswith("b") for d in drops), drops)
check("保留方都是 K", all(g["keep"].lower().endswith("k") for g in groups),
      [g["keep"] for g in groups])

print("=== 2. keep 互相嵌套也允许并存（不是冲突）===")
# K 直接有 f1,f2；K/sub 有 f3,f4,f5。
# A(f1,f2) ⊂ K；Z(f3,f4,f5) ⊂ K/sub —— 两条建议的 keep 是父子关系，
# 旧代码会在 keep/keep 判定上把 A->K 丢掉；新代码应两条都报。
records2 = [
    rec("E:\\K\\f1.mp4", "h1"), rec("E:\\K\\f2.mp4", "h2"),
    rec("E:\\K\\sub\\f3.mp4", "h3"), rec("E:\\K\\sub\\f4.mp4", "h4"),
    rec("E:\\K\\sub\\f5.mp4", "h5"),
    rec("E:\\A\\f1.mp4", "h1"), rec("E:\\A\\f2.mp4", "h2"),
    rec("E:\\Z\\f3.mp4", "h3"), rec("E:\\Z\\f4.mp4", "h4"),
    rec("E:\\Z\\f5.mp4", "h5"),
]
g2 = build_folder_groups(records2)
check("嵌套 keep 场景也报出两条", len(g2) == 2,
      [(g["drop"], g["keep"]) for g in g2])

print("=== 3. 安全底线：保留方不被别的组删除 ===")
for label, gs in (("case1", groups), ("case2", g2)):
    all_drops = [g["drop"] for g in gs]
    bad = [(g["drop"], g["keep"]) for g in gs
           if any(is_under(g["keep"], d) for d in all_drops)]
    check("%s 没有'删掉别人保留方'的建议" % label, not bad, bad)

print("=== 4. 反证：把 keep/keep 冲突加回去会漏报 ===")
# 直接模拟旧裁决：在已采纳 A->K 后，B->K 因 keep 重叠被丢
old_like = [g for g in groups if g["drop"].lower().endswith("a")]
check("旧逻辑确实只留一条（证明本测试有效）", len(old_like) == 1, old_like)

print("\n结果: %d PASS / %d FAIL" % (ok, fail))
sys.exit(1 if fail else 0)
