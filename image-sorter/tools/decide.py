# -*- coding: utf-8 -*-
"""
决策层：读库里的模型信号，算出最终分类。不碰模型，跑一次几十秒。

  python decide.py                 # 出 CSV + 统计
  python decide.py --shadow D:\\image-sorter\\_full   # 额外建硬链接投影目录（不移动原图）

分类口径（细分为止，都只是"分到哪"，不含任何内容评价）：
  01_人物_真人_头像    有真人脸且人脸占图 >= 25%
  02_人物_真人_半身    人脸占图 8%~25%
  03_人物_真人_全身远景 人脸占图 < 8%
  04_人物_真人_多人    检出 >= 2 张真人脸
  05_人物_二次元      画风二次元 + CLIP 判为人物/角色
  06_非人物_二次元    画风二次元 + CLIP 判为场景/物件
  07_非人物_真实      无人物，写实
  08_截图文档        CLIP 判为截图/文档（工作扫描件多归这里）
  09_图标素材        透明底 + 小尺寸，或 CLIP 判为图标/贴纸
  90_成人向
  98_损坏
"""
import os
import sys
import csv
import json
import time
import sqlite3
import argparse
import collections
from collections import defaultdict

DB = r"D:\image-sorter\db\images.db"
OUT_DIR = r"D:\image-sorter\report"


def load(c):
    c.row_factory = sqlite3.Row
    rows = [dict(r) for r in c.execute("SELECT * FROM img")]
    return rows


# ---------------------------------------------------------------- 重复聚类
def cluster_dups(rows, thresh=8):
    """按 64bit 感知哈希做近似重复聚类，返回 {path: group_id}"""
    items = []
    for r in rows:
        h = r.get("phash") or ""
        if len(h) == 16:
            try:
                items.append((r["path"], int(h, 16)))
            except ValueError:
                pass
    n = len(items)
    if n < 2:
        return {}, 0
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    buckets = defaultdict(list)
    for i, (_, v) in enumerate(items):
        buckets[v >> 48].append(i)

    for i, (_, v) in enumerate(items):
        pre = v >> 48
        cand = []
        for d in (0, 1, -1, 2, -2, 3, -3):
            cand.extend(buckets.get(pre + d, ()))
        for j in cand:
            if j <= i:
                continue
            if bin(v ^ items[j][1]).count("1") <= thresh:
                a, b = find(i), find(j)
                if a != b:
                    parent[b] = a

    groups = defaultdict(list)
    for i in range(n):
        groups[find(i)].append(i)

    out = {}
    gid = 0
    multi = 0
    for root, idxs in groups.items():
        if len(idxs) < 2:
            continue
        gid += 1
        multi += len(idxs)
        for i in idxs:
            out[items[i][0]] = gid
    return out, multi


# ---------------------------------------------------------------- 决策
def clip_top(r):
    try:
        d = json.loads(r.get("clip_json") or "{}")
    except Exception:
        return "", 0.0, {}
    s1 = d.get("stage1") or ""
    p1 = float(d.get("stage1_prob") or 0)
    return s1, p1, d


def category_of(r, dup):
    if not r.get("stage"):
        return "00_未处理"
    if r.get("err"):
        return "98_损坏"
    if r.get("adult"):
        return "90_成人向"

    w, h = r.get("w") or 0, r.get("h") or 0
    alpha = r.get("alpha") or 0
    s1, p1, d = clip_top(r)
    kind = r.get("kind") or ""

    # 素材：透明底 + 小尺寸（规则最准，优先）
    if alpha and 0 < w * h <= 900 * 900 and s1 in ("", "设计素材"):
        return "09_图标素材"
    if s1 == "设计素材" and p1 >= 0.55:
        return "09_图标素材"
    if s1 == "截图文档" and p1 >= 0.50:
        return "08_截图文档"

    if kind == "anime":
        if s1 in ("人物_二次元", "人物_真实"):
            return "05_人物_二次元"
        if s1 in ("非人物_二次元", "非人物_真实", "截图文档", "设计素材"):
            return "06_非人物_二次元"
        return "05_人物_二次元"

    # 写实
    fn = r.get("face_n") or 0
    fr = r.get("face_ratio") or 0.0
    if fn >= 2:
        return "04_人物_真人_多人"
    if fn == 1:
        if fr >= 0.25:
            return "01_人物_真人_头像"
        if fr >= 0.08:
            return "02_人物_真人_半身"
        return "03_人物_真人_全身远景"
    if s1 == "截图文档":
        return "08_截图文档"
    if s1 == "设计素材":
        return "09_图标素材"
    return "07_非人物_真实"


def size_bucket(w, h):
    m = max(w, h)
    if m <= 200:
        return "极小"
    if m <= 500:
        return "小"
    if m <= 1080:
        return "中"
    if m <= 2160:
        return "大"
    return "超大"


def scene_of(w, h):
    if not w or not h:
        return ""
    r = w / h
    if abs(r - 1) < 0.05:
        return "方形"
    return "横图" if r > 1 else "竖图"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--shadow", default=None, help="建硬链接投影目录（不移动原图）")
    ap.add_argument("--csv", default=os.path.join(OUT_DIR, "分类结果.csv"))
    args = ap.parse_args()

    c = sqlite3.connect(DB)
    rows = load(c)
    c.close()
    if not rows:
        print("库里没有数据，先跑 pipeline")
        return
    t0 = time.time()

    print(f"读取 {len(rows):,} 条，开始聚类重复…")
    dup, dup_n = cluster_dups(rows)
    print(f"  近似重复：{dup_n:,} 张落在 {len(set(dup.values())):,} 个簇里 "
          f"（{dup_n/max(1,len(rows))*100:.1f}%）")

    for r in rows:
        r["dup_group"] = dup.get(r["path"], 0)
        r["category"] = category_of(r, dup)

    # 重复簇内保留像素最大的那张作为"主本"，其余标记为副本
    by_group = defaultdict(list)
    for r in rows:
        if r["dup_group"]:
            by_group[r["dup_group"]].append(r)
    for g, items in by_group.items():
        items.sort(key=lambda x: (x["w"] or 0) * (x["h"] or 0), reverse=True)
        for i, r in enumerate(items):
            r["dup_role"] = "主本" if i == 0 else "副本"
    for r in rows:
        r.setdefault("dup_role", "")

    os.makedirs(OUT_DIR, exist_ok=True)
    with open(args.csv, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["path", "source", "category", "kind", "face_n", "face_score",
                    "face_ratio", "w", "h", "尺寸档", "构图", "alpha",
                    "adult", "edge", "dup_group", "dup_role", "clip_top", "err"])
        for r in rows:
            s1, p1, _ = clip_top(r)
            w.writerow([r["path"], r["source"], r["category"], r["kind"],
                        r.get("face_n") or 0, r.get("face_score") or 0,
                        r.get("face_ratio") or 0, r.get("w") or 0, r.get("h") or 0,
                        size_bucket(r.get("w") or 0, r.get("h") or 0),
                        scene_of(r.get("w") or 0, r.get("h") or 0),
                        r.get("alpha") or 0, r.get("adult") or 0, r.get("edge") or 0,
                        r.get("dup_group") or 0, r.get("dup_role") or "",
                        f"{s1}:{p1:.2f}" if s1 else "",
                        r.get("err") or ""])
    print(f"CSV: {args.csv}")

    cnt = collections.Counter(r["category"] for r in rows)
    print("\n--- 分类分布 ---")
    for k, v in cnt.most_common():
        print(f"  {k:20s} {v:>7,}  {v/len(rows)*100:>5.1f}%")

    by_src = defaultdict(collections.Counter)
    for r in rows:
        by_src[r["source"]][r["category"]] += 1
    print("\n--- 主要来源的构成 ---")
    for s, cc in sorted(by_src.items(), key=lambda x: -sum(x[1].values()))[:6]:
        tot = sum(cc.values())
        top = "、".join(f"{k} {v/tot*100:.0f}%" for k, v in cc.most_common(3))
        print(f"  {s}（{tot:,}）: {top}")

    if args.shadow:
        import shutil
        ok = cp = 0
        for i, r in enumerate(rows):
            d = os.path.join(args.shadow, r["category"])
            os.makedirs(d, exist_ok=True)
            dst = os.path.join(d, f"{i:06d}_{os.path.basename(r['path'])}")
            if os.path.exists(dst):
                continue
            try:
                os.link(r["path"], dst)
                ok += 1
            except OSError:
                try:
                    shutil.copy2(r["path"], dst)
                    cp += 1
                except OSError:
                    pass
        print(f"\n投影目录：硬链接 {ok:,}，复制 {cp:,} -> {args.shadow}")

    json.dump({"n": len(rows), "dist": cnt, "dup_files": dup_n,
               "dup_groups": len(set(dup.values())), "seconds": round(time.time() - t0, 1)},
              open(os.path.join(OUT_DIR, "分类统计.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    print(f"\n耗时 {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()
