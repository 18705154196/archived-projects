# -*- coding: utf-8 -*-
"""
重复图判定（独立模块，可单独重跑，不影响已算好的分类结果）。

为什么不能只靠 pHash：
    pHash 只保留 8×8 低频，同一套表格模板的不同页低频布局完全一致，
    会被错误聚成几百张的"重复簇"（实测出现过 373 张一簇，全是同一份
    报件表单的不同页）。这类误判会让用户丢页，代价太高。

三层判定：
    A. 字节完全相同（SHA1）           —— 铁证，无条件算重复
    B. 感知近邻 + 像素级复核           —— 只给照片/插画用
    C. 文档/截图/图标/表情包 类只认 A  —— 整页大面积留白会让感知指标全部失效，
                                          且这类图数量大，走 SHA1 分组反而更快

阈值全部来自实测（1500 张真实 QQ 图 + 同模板表格页）：
    真重复           MAE ≤ 0.004   差异像素  0.00%
    同模板不同页     MAE 0.015~0.06 差异像素 1.2%~21%
    边界（疑似）     MAE 0.013~0.032 差异像素 1.8%~7.4%
另有一个坑：纯色图（拉伸后都是同一个灰度）MAE 恒为 0，必须靠方差拦截。

写库只动 dup_of / dup_kind 两个标记列，绝不改 cat —— 去重可以反复重跑。

用法：
    python dedup.py                 # 判定并写库
    python dedup.py --dry           # 只统计，不写库
"""
import os
import sys
import csv
import time
import hashlib
import sqlite3
import argparse
import collections

import numpy as np
from PIL import Image, ImageOps

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(BASE, "index.db")

Image.MAX_IMAGE_PIXELS = 120_000_000

# --- 感知判定一律不采信的类别：只认 SHA1
STRICT_CATS = {"08_表情包_梗图", "09_截图_界面", "10_文档_票据", "11_图标_素材"}

# --- 感知判定阈值（实测校准）
HASH_BITS = 8          # pHash 汉明距离上限
ASPECT_TOL = 0.03      # 宽高比相对差上限
DUP_MAE = 0.010        # 判重复：平均灰度差
DUP_RATIO = 0.015      # 判重复：差异像素占比
SUS_MAE = 0.035        # 判疑似：平均灰度差
SUS_RATIO = 0.10       # 判疑似：差异像素占比
FLAT_STD = 0.02        # 灰度标准差低于此值视为纯色/无内容图

SIG_N = 64
PIX_THRESH = 0.12

BUCKET_CAP = 400       # 单个 pHash 桶超过这个数就按尺寸细分，防 O(n²) 爆炸
PAIR_CAP = 2_000_000   # 候选对全局上限


# ------------------------------------------------------------------ 工具
_sha1_cache = {}


def sha1_of(path):
    if path in _sha1_cache:
        return _sha1_cache[path]
    h = hashlib.sha1()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        v = h.hexdigest()
    except OSError:
        v = ""
    _sha1_cache[path] = v
    return v


def sig_of(path, n=SIG_N):
    """读成 n×n 灰度数组，解码阶段就降采样，不吃内存。"""
    with Image.open(path) as im:
        try:
            im.draft("L", (400, 400))
        except Exception:
            pass
        im = ImageOps.exif_transpose(im).convert("L")
        return np.asarray(im.resize((n, n), Image.BILINEAR),
                          dtype=np.float32) / 255.0


def pixel_diff(a, b):
    d = np.abs(a - b)
    return float(d.mean()), float((d > PIX_THRESH).mean())


def aspect_diff(sa, sb):
    wa, ha = sa
    wb, hb = sb
    if not (wa and ha and wb and hb):
        return 1.0
    ra, rb = wa / ha, wb / hb
    return abs(ra - rb) / max(ra, rb)


# ------------------------------------------------------------------ 判定
def judge(a, b):
    """a/b 为 dict(path,size,w,h,cat)。返回 ('dup'|'suspect'|'no', 原因)。"""
    if a["size"] == b["size"]:
        if sha1_of(a["path"]) == sha1_of(b["path"]):
            return "dup", "sha1"

    if aspect_diff((a["w"], a["h"]), (b["w"], b["h"])) > ASPECT_TOL:
        return "no", "aspect"

    try:
        sa = sig_of(a["path"])
        sb = sig_of(b["path"])
    except Exception:
        return "no", "unreadable"

    # 纯色/无内容图：任何感知指标都不可信
    if sa.std() < FLAT_STD or sb.std() < FLAT_STD:
        return "no", "flat"

    mae, ratio = pixel_diff(sa, sb)
    if mae <= DUP_MAE and ratio <= DUP_RATIO:
        return "dup", "pixel"
    if mae <= SUS_MAE and ratio <= SUS_RATIO:
        return "suspect", "pixel"
    return "no", "pixel"


# ------------------------------------------------------------------ 候选对
def strict_pairs(recs, idxs):
    """文档类：按文件大小分组，同大小再比 SHA1。完全不做感知比对。"""
    out = []
    by_size = collections.defaultdict(list)
    for i in idxs:
        by_size[recs[i]["size"]].append(i)
    for grp in by_size.values():
        if len(grp) < 2:
            continue
        for k in range(len(grp)):
            for m in range(k + 1, len(grp)):
                i, j = grp[k], grp[m]
                if sha1_of(recs[i]["path"]) == sha1_of(recs[j]["path"]):
                    out.append((i, j, "sha1"))
    return out


def perceptual_pairs(recs, idxs):
    """照片/插画类：pHash 分桶找近邻。桶太大时按尺寸细分，防 O(n²)。"""
    vals = {}
    buckets = collections.defaultdict(list)
    for i in idxs:
        if not recs[i]["phash"]:
            continue
        v = int(recs[i]["phash"], 16)
        vals[i] = v
        buckets[v >> 44].append(i)

    order = sorted(buckets)

    def sub(i):
        r = recs[i]
        return (r["w"], r["h"])

    pairs = []
    used = set()
    for bi, key in enumerate(order):
        group = buckets[key]
        # 与本桶及相邻桶比较（汉明 ≤8 最多影响前缀若干位）
        cand = []
        for bk in order[bi:bi + 5]:
            cand.extend(buckets[bk])
        if len(cand) < 2:
            continue
        if len(cand) > BUCKET_CAP:
            # 超大桶：只跟同尺寸的比，真重复几乎必然同尺寸
            bydim = collections.defaultdict(list)
            for i in cand:
                bydim[sub(i)].append(i)
            chunks = [g for g in bydim.values() if len(g) > 1]
        else:
            chunks = [cand]
        for g in chunks:
            for k in range(len(g)):
                i = g[k]
                for m in range(k + 1, len(g)):
                    j = g[m]
                    if (i, j) in used:
                        continue
                    used.add((i, j))
                    if bin(vals[i] ^ vals[j]).count("1") <= HASH_BITS:
                        pairs.append((i, j, "phash"))
                        if len(pairs) >= PAIR_CAP:
                            print(f"  [警告] 候选对达到上限 {PAIR_CAP:,}，结果可能不全",
                                  flush=True)
                            return pairs
    return pairs


# ------------------------------------------------------------------ 主流程
def run_dedup(conn, dry=False, verbose=True):
    t0 = time.time()
    cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
    for c in ("dup_of", "dup_kind"):
        if c not in cols:
            conn.execute(f"ALTER TABLE files ADD COLUMN {c} TEXT")
    conn.commit()

    if not dry:
        conn.execute("UPDATE files SET dup_of=NULL, dup_kind=NULL")
        conn.commit()

    rows = conn.execute(
        "SELECT path,size,w,h,cat,phash FROM files "
        "WHERE cat NOT IN ('98_损坏','99_无法识别')"
    ).fetchall()
    recs = [{"path": r[0], "size": r[1], "w": r[2], "h": r[3],
             "cat": r[4], "phash": r[5] or ""} for r in rows]
    n = len(recs)

    strict_idx = [i for i, r in enumerate(recs) if r["cat"] in STRICT_CATS]
    perc_idx = [i for i, r in enumerate(recs) if r["cat"] not in STRICT_CATS]
    if verbose:
        print(f"参与去重 {n:,} 张（严格档 {len(strict_idx):,} / 感知档 {len(perc_idx):,}）",
              flush=True)

    pairs = strict_pairs(recs, strict_idx)
    if verbose:
        print(f"  SHA1 命中对 {len(pairs):,}", flush=True)
    pp = perceptual_pairs(recs, perc_idx)
    if verbose:
        print(f"  pHash 候选对 {len(pp):,}", flush=True)
    pairs += pp

    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    dup_pairs = []
    sus_pairs = []
    for k, (i, j, why) in enumerate(pairs):
        if why == "sha1":
            kind = "dup"
        else:
            kind, _ = judge(recs[i], recs[j])
        if kind == "dup":
            dup_pairs.append((i, j, why))
            union(i, j)
        elif kind == "suspect":
            sus_pairs.append((i, j, why))
        if verbose and k and k % 3000 == 0:
            print(f"  复核 {k:,}/{len(pairs):,}", flush=True)

    groups = collections.defaultdict(list)
    for i in range(n):
        groups[find(i)].append(i)

    def rank(i):
        r = recs[i]
        px = (r["w"] or 0) * (r["h"] or 0)
        name = os.path.basename(r["path"]).lower()
        is_thumb = 1 if ("tmb" in name or "thumb" in name or "_s." in name) else 0
        return (px, -is_thumb, r["size"])

    upd_dup = []
    dup_groups = 0
    for g in groups.values():
        if len(g) < 2:
            continue
        dup_groups += 1
        best = max(g, key=rank)
        bp = recs[best]["path"]
        for i in g:
            if i != best:
                upd_dup.append((bp, recs[i]["path"]))

    upd_sus = []
    seen_sus = set()
    for i, j, why in sus_pairs:
        p = i if rank(i) < rank(j) else j
        q = j if p == i else i
        if recs[p]["path"] in seen_sus:
            continue
        seen_sus.add(recs[p]["path"])
        upd_sus.append((recs[q]["path"], recs[p]["path"]))

    total = conn.execute("SELECT COUNT(*) FROM files WHERE cat NOT IN ('98_损坏','99_无法识别')").fetchone()[0]
    pct = len(upd_dup) * 100.0 / total if total else 0

    if dry:
        print(f"[dry] 真重复 {len(upd_dup):,} 张（{pct:.2f}%）/ {dup_groups:,} 簇；"
              f"疑似 {len(upd_sus):,} 张；候选对 {len(pairs):,}", flush=True)
        return

    conn.executemany("UPDATE files SET dup_of=?, dup_kind='dup' WHERE path=?", upd_dup)
    conn.executemany("UPDATE files SET dup_of=?, dup_kind='suspect' WHERE path=?", upd_sus)
    conn.commit()

    if verbose:
        print(f"真重复 {len(upd_dup):,} 张（{pct:.2f}%）/ {dup_groups:,} 簇 → 只挂到 97_重复图")
        print(f"疑似重复 {len(upd_sus):,} 张 → 原类别保留，另挂一份到 96_疑似重复")
        print(f"耗时 {time.time()-t0:.0f}s", flush=True)

    p = os.path.join(BASE, "report", "去重明细.csv")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["类型", "依据", "主本", "副本", "副本类别"])
        for i, j, why in dup_pairs:
            best = i if rank(i) >= rank(j) else j
            other = j if best == i else i
            w.writerow(["真重复", why, recs[best]["path"], recs[other]["path"],
                        recs[other]["cat"]])
        for i, j, why in sus_pairs:
            p1 = i if rank(i) >= rank(j) else j
            p2 = j if p1 == i else i
            w.writerow(["疑似", why, recs[p1]["path"], recs[p2]["path"], recs[p2]["cat"]])
    if verbose:
        print(f"明细 {p}")
    return len(upd_dup)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB)
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()
    conn = sqlite3.connect(a.db)
    run_dedup(conn, dry=a.dry)


if __name__ == "__main__":
    main()
