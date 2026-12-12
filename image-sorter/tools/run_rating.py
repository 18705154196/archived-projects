# -*- coding: utf-8 -*-
"""
分级影子测试：抽一批图，跑分级，把结果「投影」到一个独立测试目录。

关键：只建硬链接，不移动、不复制、不修改任何原图。
     删掉测试目录里的链接，原图完好无损。

用法：
  python run_rating.py --source QQ图片_[QQ号已脱敏] --n 1000
  python run_rating.py --list my.txt --n 200 --out D:\\image-sorter\\_test2
"""
import os
import sys
import csv
import json
import html
import time
import random
import argparse
import collections

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from rating import Rater, evaluate, MOSAIC_THRESH
from PIL import Image, ImageOps

SRC_CSV = r"D:\image-sorter\report\candidates.csv"


def pick(source=None, n=1000, seed=2026):
    rows = []
    with open(SRC_CSV, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            if source and r["source"] != source:
                continue
            if "_tmb" in r["name"].lower() or "\\emoji" in r["path"].lower():
                continue
            if r["ext"].lower() == ".psd":
                continue
            rows.append(r)
    random.seed(seed)
    if n and len(rows) > n:
        rows = random.sample(rows, n)
    return rows


def shadow_link(rows, out_dir):
    """按判定类别建硬链接目录结构。返回 (link_ok, copy_fallback, extra_bytes)"""
    ok = copy = 0
    extra = 0
    for i, r in enumerate(rows):
        cat = r["category"]
        d = os.path.join(out_dir, "分类结果", cat)
        os.makedirs(d, exist_ok=True)
        base = os.path.basename(r["path"])
        dst = os.path.join(d, f"{i:05d}_{base}")
        if os.path.exists(dst):
            continue
        try:
            os.link(r["path"], dst)
            ok += 1
        except OSError:
            try:
                import shutil
                shutil.copy2(r["path"], dst)
                copy += 1
                extra += os.path.getsize(dst)
            except OSError:
                pass
    return ok, copy, extra


def build_sheet(rows, out_html, thumb=200):
    base = os.path.dirname(out_html)
    tdir = os.path.join(base, "thumbs")
    os.makedirs(tdir, exist_ok=True)
    groups = collections.OrderedDict()
    order = ["90_成人向", "分类正常", "98_损坏"]
    for cat in order:
        groups[cat] = []
    for r in rows:
        groups.setdefault(r["category"], []).append(r)

    secs = []
    idx_of = {id(r): i for i, r in enumerate(rows)}
    for cat, items in groups.items():
        if not items:
            continue
        cards = []
        for r in items:
            idx = idx_of[id(r)]
            tp = os.path.join(tdir, f"{idx:05d}.jpg")
            src = ""
            try:
                with Image.open(r["path"]) as im:
                    im = ImageOps.exif_transpose(im).convert("RGB")
                    im.thumbnail((thumb, thumb), Image.BICUBIC)
                    im.save(tp, "JPEG", quality=82)
                src = "thumbs/" + os.path.basename(tp)
            except Exception:
                pass
            pp = r.get("photo_probs") or {}
            ap = r.get("anime_probs") or {}
            top = sorted(pp.items(), key=lambda x: -x[1])[:2]
            detail = " / ".join(f"{k} {v:.2f}" for k, v in top)
            if r["kind"] == "anime" and ap:
                detail += f" ｜ 动漫 r18 {ap.get('r18', 0):.2f} r15 {ap.get('r15', 0):.2f}"
            else:
                detail += f" ｜ sexy {pp.get('sexy', 0):.2f}"
            edge = ' <b style="color:#BA7517">边缘</b>' if r["edge"] else ""
            face = f'脸{r["face_count"]}' if r.get("face_score") else ""
            cards.append(
                f'<div class="c"><img src="{src}" loading="lazy" alt="">'
                f'<div class="m"><span class="f">{html.escape(os.path.basename(r["path"])[:34])}</span>'
                f'<span>{html.escape(detail)}{edge}</span>'
                f'<span class="s">{html.escape(r["kind"])} {face}</span>'
                f'</div></div>')
        secs.append(
            f'<h3>{html.escape(cat)} <span class="cnt">{len(items)}</span></h3>'
            f'<div class="g">{"".join(cards)}</div>')

    doc = ("<!DOCTYPE html><meta charset='utf-8'><title>分级测试核对</title>"
           "<style>body{font-family:'Microsoft YaHei',sans-serif;background:#f7f8fa;"
           "margin:0;padding:24px 28px;color:#16181d}"
           "h2{font-size:17px;font-weight:500;margin:0 0 6px}"
           "h3{font-size:14px;font-weight:500;margin:28px 0 10px;color:#3c3489}"
           ".cnt{color:#8b919c;font-weight:400}"
           ".g{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:10px}"
           ".c{background:#fff;border:1px solid #e3e6ea;border-radius:8px;overflow:hidden}"
           ".c img{width:100%;height:170px;object-fit:cover;display:block;background:#eee}"
           ".m{padding:6px 8px;font-size:11px;line-height:1.45;display:flex;"
           "flex-direction:column;gap:2px;color:#5b6270}"
           ".m .f{color:#16181d;font-size:12px}.s{color:#9aa0aa}"
           ".sub{color:#5b6270;font-size:12px;margin-bottom:8px}</style>"
           f"<h2>分级测试核对（{len(rows)} 张）</h2>"
           "<div class='sub'>缩略图仅存本地；判定只看分数，不含任何内容评价。</div>"
           + "".join(secs))
    open(out_html, "w", encoding="utf-8").write(doc)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default="QQ图片_[QQ号已脱敏]")
    ap.add_argument("--n", type=int, default=1000)
    ap.add_argument("--seed", type=int, default=2026)
    ap.add_argument("--out", default=r"D:\image-sorter\_test")
    ap.add_argument("--threads", type=int, default=8)
    args = ap.parse_args()

    rows_in = pick(args.source, args.n, args.seed)
    print(f"抽到 {len(rows_in)} 张（source={args.source}）")

    rater = Rater(args.threads)
    res = []
    t0 = time.time()
    for i, r in enumerate(rows_in, 1):
        e = evaluate(rater, r["path"])
        e["source"] = r["source"]
        e["size"] = r["size"]
        res.append(e)
        if i % 100 == 0:
            print(f"  ... {i}/{len(rows_in)}  {time.time()-t0:.0f}s", flush=True)

    os.makedirs(args.out, exist_ok=True)
    csv_path = os.path.join(args.out, "results.csv")
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["path", "source", "kind", "det", "face_n", "face_score",
                    "photo_top", "anime", "adult", "edge", "category", "err"])
        for r in res:
            pp = r.get("photo_probs") or {}
            ap_ = r.get("anime_probs") or {}
            top = max(pp.items(), key=lambda x: x[1]) if pp else ("", 0)
            w.writerow([r["path"], r["source"], r["kind"], r["det"],
                        r.get("face_count", 0), r.get("face_score", 0),
                        f"{top[0]}:{top[1]:.3f}",
                        f"safe:{ap_.get('safe',0):.3f}/r15:{ap_.get('r15',0):.3f}/r18:{ap_.get('r18',0):.3f}",
                        r["adult"], r["edge"], r["category"], r["err"]])

    ok, cp, extra = shadow_link(res, args.out)
    build_sheet(res, os.path.join(args.out, "分级核对.html"))

    cnt = collections.Counter(r["category"] for r in res)
    err = sum(1 for r in res if r["err"])
    print(f"\n完成 {len(res)} 张，{time.time()-t0:.0f}s，平均 {(time.time()-t0)/max(1,len(res))*1000:.0f} ms/张")
    print(f"硬链接 {ok} 个，退回复制 {cp} 个（额外占用 {extra/2**20:.1f} MB）")
    print(f"读取失败 {err} 个")
    print("\n--- 判定分布 ---")
    for k, v in cnt.most_common():
        print(f"  {k:14s} {v:>5}  {v/len(res)*100:>5.1f}%")
    json.dump({"n": len(res), "dist": cnt, "err": err,
               "elapsed": round(time.time() - t0, 1), "links": ok, "copies": cp},
              open(os.path.join(args.out, "summary.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    print(f"\n输出目录 {args.out}")


if __name__ == "__main__":
    main()
