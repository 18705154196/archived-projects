# -*- coding: utf-8 -*-
"""生成重复图抽查页：把每组"保留者 vs 被归并副本"并排列出来，供人工目视确认。

去重是唯一有"判错就丢内容"风险的环节。此页按组大小分层抽样，
每组一张卡片、组内横向并排缩略图，标注分辨率/大小/文件名，
看一眼就知道判定对不对。

用法：
    .venv\\Scripts\\python.exe tools\\dedup_review.py [--n 60] [--out report\\去重抽查]
"""
import argparse
import collections
import html
import os
import random
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "index.db")
THUMB = 220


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
    ap.add_argument("--out", default=os.path.join(ROOT, "report", "去重抽查"))
    ap.add_argument("--n", type=int, default=60, help="抽多少组")
    args = ap.parse_args()

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    rows = conn.execute(
        "SELECT path,size,w,h,cat,dup_of,dup_kind FROM files "
        "WHERE dup_kind='dup' AND dup_of IS NOT NULL AND dup_of!=''").fetchall()
    conn.close()

    # 按保留者分组
    groups = collections.defaultdict(list)
    for path, size, w, h, cat, dup_of, kind in rows:
        groups[dup_of].append((path, size, w, h, cat))

    # 保留者自己的信息
    keeper_info = {}
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    q = ",".join("?" * len(groups)) if groups else "''"
    for p, size, w, h, cat in conn.execute(
            f"SELECT path,size,w,h,cat FROM files WHERE path IN ({q})",
            list(groups.keys())):
        keeper_info[p] = (size, w, h, cat)
    conn.close()

    # 分层抽样：2 张组、3~5 张组、6+ 张组各抽一部分
    buckets = {2: [], 3: [], 99: []}
    for k, members in groups.items():
        n = len(members) + 1          # 含保留者
        if n <= 2:
            buckets[2].append(k)
        elif n <= 5:
            buckets[3].append(k)
        else:
            buckets[99].append(k)
    for k in buckets:
        random.shuffle(buckets[k])

    quota = {2: args.n // 3, 3: args.n // 3, 99: args.n - 2 * (args.n // 3)}
    picked = []
    for k in (2, 3, 99):
        picked += buckets[k][:quota[k]]
    random.shuffle(picked)

    os.makedirs(args.out, exist_ok=True)
    tdir = os.path.join(args.out, "thumbs")
    os.makedirs(tdir, exist_ok=True)

    sizes = collections.Counter(len(g) + 1 for g in groups.values())
    total_dup = sum(len(g) for g in groups.values())

    cards = []
    done = 0
    t0 = time.time()
    for gi, keeper in enumerate(picked):
        members = groups[keeper]
        ks = keeper_info.get(keeper)
        items = [(keeper, ks[0] if ks else 0, ks[1] if ks else 0,
                  ks[2] if ks else 0, ks[3] if ks else "", True)]
        for m in members:
            items.append((m[0], m[1], m[2], m[3], m[4], False))
        # 按分辨率降序，保留者天然在最前
        items.sort(key=lambda x: (x[2] or 0) * (x[3] or 0), reverse=True)

        figs = []
        for ii, (p, size, w, h, cat, is_keeper) in enumerate(items):
            tn = f"{gi:03d}_{ii}.jpg"
            tp = os.path.join(tdir, tn)
            ok = make_thumb(p, tp)
            badge = ('<span class="keep">保留</span>' if is_keeper
                     else '<span class="drop">归并</span>')
            img = (f'<img src="thumbs/{tn}" loading="lazy">' if ok
                   else '<div class="noimg">无法预览</div>')
            figs.append(
                f'<figure class="{"k" if is_keeper else "d"}">{img}'
                f'<figcaption>{badge}<b>{w}×{h}</b> · {human(size)}<br>'
                f'<span class="nm" title="{html.escape(p)}">'
                f'{html.escape(os.path.basename(p))[:34]}</span></figcaption></figure>')
        cards.append(
            f'<section class="grp"><h3>第 {gi + 1} 组 · {len(items)} 张'
            f'<span class="cat">{html.escape(items[0][4])}</span></h3>'
            f'<div class="strip">{"".join(figs)}</div></section>')
        done += 1
        if done % 10 == 0:
            print(f"  已生成 {done}/{len(picked)} 组  ({time.time() - t0:.0f}s)", flush=True)

    dist = " / ".join(f"{k}张 {v:,}组" for k, v in sorted(sizes.items()) if k <= 5)
    big = sum(v for k, v in sizes.items() if k > 5)

    page = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>重复图抽查 · 共 {len(groups):,} 组</title>
<style>
*{{box-sizing:border-box}}
body{{margin:0;padding:28px 32px;background:#f6f7f9;color:#1f2328;
 font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}}
h1{{font-size:22px;margin:0 0 6px}}
.sub{{color:#59636e;margin-bottom:20px}}
.warn{{background:#fff8e6;border-left:4px solid #d4a017;padding:12px 16px;
 border-radius:6px;margin-bottom:24px;font-size:13px}}
.grp{{background:#fff;border:1px solid #e3e6ea;border-radius:10px;
 padding:14px 16px;margin-bottom:14px}}
.grp h3{{margin:0 0 10px;font-size:14px;font-weight:600;color:#3b4249}}
.cat{{margin-left:10px;font-weight:400;color:#7a828b;font-size:12px;
 background:#eef0f3;padding:2px 8px;border-radius:10px}}
.strip{{display:flex;gap:12px;flex-wrap:wrap}}
figure{{margin:0;width:232px;border-radius:8px;overflow:hidden;background:#fafbfc;
 border:2px solid #e3e6ea}}
figure.k{{border-color:#2da44e}}
figure.d{{border-color:#e3e6ea;opacity:.93}}
figure img{{width:100%;height:170px;object-fit:contain;background:#fff;display:block}}
.noimg{{width:100%;height:170px;display:flex;align-items:center;justify-content:center;
 color:#9aa2ab;font-size:12px;background:#fff}}
figcaption{{padding:7px 9px;font-size:11.5px;color:#59636e;line-height:1.5}}
.keep,.drop{{display:inline-block;padding:1px 7px;border-radius:9px;font-size:11px;
 margin-right:6px;font-weight:600}}
.keep{{background:#dafbe1;color:#1a7f37}}
.drop{{background:#eef0f3;color:#6b7480}}
.nm{{color:#8b939c}}
</style></head><body>
<h1>重复图抽查 · 共 {len(groups):,} 组 / {total_dup:,} 张副本</h1>
<div class="sub">归档时只输出<span style="color:#1a7f37;font-weight:600">绿框</span>那张，
灰框的只在清单里留记录、不进目录。</div>
<div class="warn"><b>看什么：</b>每组里绿框和灰框<b>是不是同一张图</b>。
若出现明显不同的图被归并到一起，就是误判，请记下组号告诉我 —— 我会调阈值重算，不会真的丢文件。</div>
<div class="sub">组大小分布：{dist} / 6张以上 {big:,} 组 ·
抽样 {len(picked)} 组（2张组 {quota[2]} / 3~5张组 {quota[3]} / 6张以上 {quota[99]}）</div>
{"".join(cards)}
</body></html>"""

    idx = os.path.join(args.out, "index.html")
    with open(idx, "w", encoding="utf-8") as f:
        f.write(page)
    print(f"\n抽查页 → {idx}")
    print(f"共 {len(groups):,} 组，抽了 {len(picked)} 组，缩略图 {len(os.listdir(tdir))} 张")


if __name__ == "__main__":
    main()
