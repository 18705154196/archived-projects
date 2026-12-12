# -*- coding: utf-8 -*-
"""v2.0.9 回归：超过 4000 文件的大目录也必须能识别为整目录重复。

用户实测反馈：两个各 5020 张图片的文件夹内容完全一样，却没出现在
"按文件夹看"里，只能在"按文件看"里删两批。根因是 max_dir_files 默认
4000，_merge() 直接把 5020 文件的目录 subtree 置 None 跳过。
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from dedupe.folders import build_folder_groups  # noqa: E402


def check(name, cond, extra=""):
    print(("PASS" if cond else "FAIL"), name, extra if extra else "")
    if not cond:
        raise SystemExit(1)


def rec(p, h, s=100):
    return dict(path=p, size=s, full=h, sample="", mtime=0)


# 复现用户场景：两个 5020 文件的文件夹，内容完全一致
A = "F:\\qq保存\\动\\pcr涩图\\二次元h图5020张【7】"
B = "F:\\迅雷下载\\电脑ai图2(1)\\二次元h图5020张【7】"
records = []
for i in range(5020):
    h = "h%05d" % i
    records.append(rec(os.path.join(A, "photo_%05d.jpg" % i), h))
    records.append(rec(os.path.join(B, "photo_%05d.jpg" % i), h))
# 两个文件夹的父目录各放一个独有文件，避免父目录也被判成"整目录重复"——
# 真实场景里这两个父目录（电脑ai图2(1) / pcr涩图）下本来就有别的内容。
records.append(rec("F:\\qq保存\\动\\pcr涩图\\_独有.jpg", "qq_only"))
records.append(rec("F:\\迅雷下载\\电脑ai图2(1)\\_独有.jpg", "xunlei_only"))

print("=== 1. 默认参数下大目录必须被识别 ===")
gs = build_folder_groups(records)
big = [g for g in gs if g["drop_files"] >= 5000]
check("5020 文件的整目录重复被报出", len(big) == 1,
      [(os.path.basename(g["drop"]), g["drop_files"]) for g in gs])
g = big[0]
check("drop/keep 是这两个大目录之一",
      g["drop"] in (A, B) and g["keep"] in (A, B), (g["drop"], g["keep"]))
check("保留方文件数一致", g["keep_files"] == 5020)
check("可回收字节数正确", g["drop_bytes"] == 5020 * 100)
check("内容完全匹配", g["matched_files"] == 5020 and g["orphan_hint"] == 0)

print("=== 2. 反证：旧的 4000 上限确实漏报 ===")
gs_old = build_folder_groups(records, max_dir_files=4000)
check("旧上限下 5020 文件目录不出现",
      not [x for x in gs_old if x["drop_files"] >= 5000],
      [(os.path.basename(x["drop"]), x["drop_files"]) for x in gs_old])

print("=== 3. 大目录建议会吸收子目录，不重复报 ===")
records2 = list(records)
for i in range(3):
    records2.append(rec(os.path.join(A, "小图", "s%d.jpg" % i), "s%d" % i))
    records2.append(rec(os.path.join(B, "小图", "s%d.jpg" % i), "s%d" % i))
gs2 = build_folder_groups(records2)
# 子目录的 drop 与父目录 drop 有父子关系，裁决阶段会把子目录那条去掉，
# 只留"一次删掉整个文件夹"的父目录建议 —— 这是设计使然，不是漏报。
check("只报父目录，子目录被吸收", len(gs2) == 1,
      [os.path.basename(x["drop"]) for x in gs2])
check("父目录文件数含子目录", gs2 and gs2[0]["drop_files"] == 5023,
      [x["drop_files"] for x in gs2])

print("全部通过")
