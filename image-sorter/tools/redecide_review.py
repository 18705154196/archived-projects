# -*- coding: utf-8 -*-
"""改判预览：不动库，只把"按新规则会从 A 类改到 B 类"的样本并排列出来供人工判断。

背景：ViT 对大量二次元图输出塌缩概率（sexy/hentai ≈ 0.999x，其余精确 0.0000），
导致 style 被误判成 photo，CLIP 判定的 anime_* 又被 _fuse 的 photo 分支无视，
9,176 张二次元图全落进 07_真人_其他。修好 _fuse 后需要先看一眼改判是否可信。

用法：
    .venv\\Scripts\\python.exe tools\\redecide_review.py [--out report\\改判预览]
"""
import argparse
import collections
import html
import json
import os
import random
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

from sort_all import _adult_rule, _fuse, _saturated   # noqa: E402

DB = os.path.join(ROOT, "index.db")
SKIP_CATS = {"98_损坏", "99_无法识别"}
THUMB = 220

# 取变化量最大的前几个方向，每个方向按 CLIP 概率从高到低抽（高概率还判错才说明规则有问题）
TOP_DIRS = 6
PER_DIR = 20


def human(n):
    if n >= 2 ** 30:
        return f"{n / 2 ** 30:.2f} GB"
    if n >= 2 ** 20:
        return f"{n / 2 ** 20:.1f} MB"
    return f"{n / 1024:.0f} KB"


def make_thumb(src, dst):
    from PIL import Image, ImageOps
    try:
        with Image.open(src) as im0:
            try:
                im0.draft("RGB", (THUMB * 2, THUMB * 2))
            except Exception:
                pass
            im = ImageOps.exif_transpose(im0).convert("RGB")
            im.thumbnail((THUMB, THUMB), Image.BILINEAR)
            im.save(dst, "JPEG", quality=82)
        return True
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB)
    ap.add_argument("--out", default=os.path.join(ROOT, "report", "改判预览"))
    args = ap.parse_args()

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    rows = conn.execute(
        "SELECT path,w,h,alpha,style,face_n,clip_top,clip_prob,"
        "photo_json,anime_json,adult,cat,size FROM files").fetchall()
    conn.close()

    changes = collections.defaultdict(list)
    total = 0
    for (path, w, h, alpha, style, face_n, top, prob, pj, aj, adult0, cat0, size) in rows:
        if cat0 in SKIP_CATS or not pj:
            continue
        try:
            pp = json.loads(pj)
            ap_ = json.loads(aj) if aj else {}
        except Exception:
            continue
        adult, edge = _adult_rule(pp, ap_, style or "", top or "")
        rec = {"adult": adult, "clip_top": top or "", "clip_prob": prob or 0.0,
               "w": w or 0, "h": h or 0, "alpha": alpha or 0,
               "style": style or "", "face_n": face_n or 0,
               "sat": int(_saturated(pp))}
        cat, conf = _fuse(rec)
        if cat == cat0:
            continue
        total += 1
        key = (cat0, cat)
        changes[key].append({
            "path": path, "size": size or 0, "w": w or 0, "h": h or 0,
            "top": top or "", "prob": prob or 0.0, "conf": conf,
            "sat": rec["sat"], "pp": pp,
        })

    # 只展示变化量最大的前 TOP_DIRS 个方向
    order = sorted(changes, key=lambda k: -len(changes[k]))[:TOP_DIRS]
    picked_keys = set(order)

    os.makedirs(args.out, exist_ok=True)
    tdir = os.path.join(args.out, "thumbs")
    os.makedirs(tdir, exist_ok=True)

    print(f"共 {total:,} 张会改判，涉及 {len(changes)} 个方向")
    sections = []
    gi = 0
    for key in order:
        items = changes[key]
        if not items:
            continue
        items.sort(key=lambda d: -d["prob"])
        n = min(PER_DIR, len(items))
        sample = items[:n]
        figs = []
        for it in sample:
            tn = f"{gi:03d}_{len(figs)}.jpg"
            ok = make_thumb(it["path"], os.path.join(tdir, tn))
            img = (f'<img src="thumbs/{tn}" loading="lazy">' if ok
                   else '<div class="noimg">无法预览</div>')
            sat = '<span class="sat">ViT塌缩</span>' if it["sat"] else ""
            figs.append(
                f'<figure>{img}<figcaption>'
                f'<b>CLIP {html.escape(it["top"])} {it["prob"]:.2f}</b>{sat}<br>'
                f'{it["w"]}×{it["h"]} · {human(it["size"])}<br>'
                f'<span class="nm" title="{html.escape(it["path"])}">'
                f'{html.escape(os.path.basename(it["path"]))[:30]}</span>'
                f'</figcaption></figure>')
        sections.append(
            f'<section class="grp"><h3>{html.escape(key[0])} '
            f'<span class="arrow">→</span> {html.escape(key[1])}'
            f'<span class="cnt">共 {len(items):,} 张 · 此处抽 {len(figs)} 张（按 CLIP 概率从高到低）</span>'
            f'</h3><div class="strip">{"".join(figs)}</div></section>')
        gi += 1
        print(f"  {key[0]} → {key[1]}: {len(items):,} 张，抽 {len(figs)}")

    stat_rows = "\n".join(
        f'<tr><td>{html.escape(k[0])}</td><td>→</td><td>{html.escape(k[1])}</td>'
        f'<td class="num">{len(v) if isinstance(v, list) else 0:,}</td></tr>'
        for k, v in sorted(changes.items(), key=lambda kv: -len(kv[1]))
        if isinstance(v, list) and v)

    page = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>改判预览 · {total:,} 张</title>
<style>
*{{box-sizing:border-box}}
body{{margin:0;padding:28px 32px;background:#f6f7f9;color:#1f2328;
 font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}}
h1{{font-size:22px;margin:0 0 6px}}
.sub{{color:#59636e;margin-bottom:18px}}
.warn{{background:#eef6ff;border-left:4px solid #0969da;padding:12px 16px;
 border-radius:6px;margin-bottom:20px;font-size:13px}}
table{{border-collapse:collapse;margin-bottom:26px;font-size:13px;background:#fff;
 border:1px solid #e3e6ea;border-radius:8px;overflow:hidden}}
th,td{{padding:6px 14px;text-align:left;border-bottom:1px solid #eef0f3}}
th{{background:#f6f7f9;font-weight:600;color:#3b4249}}
td.num{{text-align:right;font-variant-numeric:tabular-nums}}
.grp{{background:#fff;border:1px solid #e3e6ea;border-radius:10px;
 padding:14px 16px;margin-bottom:14px}}
.grp h3{{margin:0 0 10px;font-size:14px;font-weight:600;color:#3b4249}}
.arrow{{color:#0969da;margin:0 4px}}
.cnt{{margin-left:12px;font-weight:400;color:#7a828b;font-size:12px}}
.strip{{display:flex;gap:12px;flex-wrap:wrap}}
figure{{margin:0;width:232px;border-radius:8px;overflow:hidden;background:#fafbfc;
 border:2px solid #e3e6ea}}
figure img{{width:100%;height:170px;object-fit:contain;background:#fff;display:block}}
.noimg{{width:100%;height:170px;display:flex;align-items:center;justify-content:center;
 color:#9aa2ab;font-size:12px;background:#fff}}
figcaption{{padding:7px 9px;font-size:11.5px;color:#59636e;line-height:1.5}}
.sat{{display:inline-block;margin-left:5px;padding:0 6px;border-radius:8px;
 background:#fff1e5;color:#bc4c00;font-size:10.5px}}
.nm{{color:#8b939c}}
</style></head><body>
<h1>改判预览 · {total:,} 张</h1>
<div class="sub">这是<b>只算给你看</b>的，还没有写进数据库。你点头之后我才执行重算。</div>
<div class="warn"><b>问题根源：</b>ViT 对二次元图经常输出塌缩概率
（<code>sexy</code> 或 <code>hentai</code> ≈ 0.9999，其余精确 0.0000），
导致画风被判成“真人”；而 CLIP 明明判定为 <code>anime_*</code>，却被旧规则无视，
于是 9,176 张动漫图全落进 <code>07_真人_其他</code>。<br>
<b>新规则：</b>CLIP ≥0.75、或 ViT 塌缩且 CLIP ≥0.60 → 改判二次元；
CLIP 0.45~0.60 → 转 <code>00_待人工</code> 让你自己看；更低则维持原样。
成人向判定<b>完全不受影响</b>（0 张进出）。</div>
<table><thead><tr><th>原分类</th><th></th><th>新分类</th><th class="num">张数</th></tr></thead>
<tbody>{stat_rows}</tbody></table>
{"".join(sections)}
</body></html>"""

    idx = os.path.join(args.out, "index.html")
    with open(idx, "w", encoding="utf-8") as f:
        f.write(page)
    print(f"\n预览页 → {idx}")


if __name__ == "__main__":
    main()
