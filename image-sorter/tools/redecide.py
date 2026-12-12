# -*- coding: utf-8 -*-
r"""
只重算决策层，不碰模型。

模型算出来的原始概率（photo_json / anime_json / clip_json）都已经存进库里，
调阈值、改成人向规则时没必要把 6 万张图重新跑一遍——直接读库重算即可。

用法：
    python redecide.py --db _snap.db --dry     # 只看会变多少
    python redecide.py                         # 正式写回 index.db
"""
import os
import sys
import json
import argparse
import sqlite3

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sort_all import _adult_rule, _fuse, _saturated

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(BASE, "index.db")

SKIP_CATS = ("98_损坏", "99_无法识别")


def redecide(conn, dry=False):
    rows = conn.execute(
        "SELECT path,w,h,alpha,style,face_n,clip_top,clip_prob,"
        "photo_json,anime_json,adult,edge,cat,conf FROM files"
    ).fetchall()

    upd = []
    stat = {"total": 0, "skip": 0, "adult_in": 0, "adult_out": 0, "cat_changed": 0}
    moves = {}

    for (path, w, h, alpha, style, face_n, top, prob,
         pj, aj, adult0, edge0, cat0, conf0) in rows:
        stat["total"] += 1
        if cat0 in SKIP_CATS or not pj:
            stat["skip"] += 1
            continue
        try:
            pp = json.loads(pj)
            ap = json.loads(aj) if aj else {}
        except Exception:
            stat["skip"] += 1
            continue

        adult, edge = _adult_rule(pp, ap, style or "", top or "")
        if adult0 and not adult:
            stat["adult_out"] += 1
        if adult and not adult0:
            stat["adult_in"] += 1

        rec = {"adult": adult, "clip_top": top or "", "clip_prob": prob or 0.0,
               "w": w or 0, "h": h or 0, "alpha": alpha or 0,
               "style": style or "", "face_n": face_n or 0,
               "sat": int(_saturated(pp))}
        cat, conf = _fuse(rec)

        if cat != cat0:
            stat["cat_changed"] += 1
            moves[(cat0, cat)] = moves.get((cat0, cat), 0) + 1
        if (adult, edge, cat, round(conf, 4)) != (adult0, edge0, cat0, round(conf0 or 0, 4)):
            upd.append((adult, edge, cat, conf, path))

    print(f"记录 {stat['total']:,}（跳过 {stat['skip']:,}）")
    print(f"  退出成人向 {stat['adult_out']:,} 张 / 新增 {stat['adult_in']:,} 张")
    print(f"  类别变化 {stat['cat_changed']:,} 张")
    for (a, b), n in sorted(moves.items(), key=lambda x: -x[1])[:15]:
        print(f"    {a:16s} → {b:16s} {n:>6,}")

    if dry:
        print(f"[dry] 将更新 {len(upd):,} 行，未写库")
        return

    conn.executemany("UPDATE files SET adult=?,edge=?,cat=?,conf=? WHERE path=?", upd)
    conn.commit()
    print(f"已更新 {len(upd):,} 行")


def main():
    global DB
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB)
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()
    DB = a.db
    conn = sqlite3.connect(DB)
    redecide(conn, dry=a.dry)


if __name__ == "__main__":
    main()
