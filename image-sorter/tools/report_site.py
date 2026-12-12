# -*- coding: utf-8 -*-
r"""
生成零拷贝的人工核对浏览页。

不复制原图（26.7GB 复制一份毫无意义），只做两件事：
  1. 每个类别随机抽 150 张生成 256px webp 缩略图 —— 用来判断分得准不准
  2. 每个类别的完整清单以表格形式列出（可搜索/排序），含置信度与判定依据

产物：
  report\浏览\index.html         总览 + 各类别数量
  report\浏览\cat_XX.html        每类别一页（缩略图网格 + 完整清单）
  report\浏览\thumbs\*.webp      抽样缩略图

用法：
  python report_site.py                 # 全量
  python report_site.py --sample 200    # 每类抽 200 张
  python report_site.py --no-thumbs     # 只出表格，不生成缩略图
"""
import os
import sys
import json
import html
import random
import sqlite3
import argparse
import collections
import hashlib

from PIL import Image, ImageOps

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(BASE, "index.db")
SITE = os.path.join(BASE, "report", "浏览")
THUMBS = os.path.join(SITE, "thumbs")

Image.MAX_IMAGE_PIXELS = 120_000_000

CATS = [
    ("01_二次元_单人", "二次元·单人", "#6c5ce7"),
    ("02_二次元_多人", "二次元·多人", "#5f3dc4"),
    ("03_二次元_场景", "二次元·场景", "#4c6ef5"),
    ("04_二次元_其它", "二次元·其它", "#7048e8"),
    ("05_真人_单人", "真人·单人", "#0ca678"),
    ("06_真人_多人", "真人·多人", "#099268"),
    ("07_真人_其他", "真人·其他", "#087f5b"),
    ("08_表情包_梗图", "表情包·梗图", "#f59f00"),
    ("09_截图_界面", "截图·界面", "#e8590c"),
    ("10_文档_票据", "文档·票据", "#868e96"),
    ("11_图标_素材", "图标·素材", "#495057"),
    ("12_风景动物食物", "风景·动物·食物", "#2b8a3e"),
    ("90_成人向", "成人向", "#c92a2a"),
    ("96_疑似重复", "疑似重复（待核对）", "#d6336c"),
    ("97_重复图", "重复图", "#adb5bd"),
    ("99_无法识别", "无法识别（非图片）", "#343a40"),
    ("98_损坏", "损坏", "#212529"),
    ("00_待人工", "待人工确认", "#f08c00"),
]
CAT_LABEL = {c: l for c, l, _ in CATS}
CAT_COLOR = {c: k for c, _, k in CATS}
CAT_ORDER = [c for c, _, _ in CATS]


JSON_FIELDS_CACHE = {}


def thumb_of(path, size=256, quality=72):
    os.makedirs(THUMBS, exist_ok=True)
    key = hashlib.md5(path.encode("utf-8", "ignore")).hexdigest()[:20]
    out = os.path.join(THUMBS, key + ".webp")
    if os.path.exists(out):
        return key + ".webp"
    try:
        with Image.open(path) as im:
            im.draft("RGB", (size * 2, size * 2))
            im = ImageOps.exif_transpose(im).convert("RGB")
            im.thumbnail((size, size), Image.LANCZOS)
            im.save(out, "WEBP", quality=quality, method=4)
        return key + ".webp"
    except Exception:
        return ""


def human(n):
    if n >= 1 << 30:
        return f"{n/(1<<30):.1f} GB"
    if n >= 1 << 20:
        return f"{n/(1<<20):.0f} MB"
    return f"{n/1024:.0f} KB"


CSS = """
:root{
  --bg:#f6f7f9; --card:#fff; --ink:#1f2328; --dim:#6a737d;
  --line:#e3e6ea; --accent:#2f6fed; --radius:10px;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
  font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
header{background:var(--card);border-bottom:1px solid var(--line);
  padding:22px 32px;position:sticky;top:0;z-index:20}
h1{margin:0 0 4px;font-size:20px;font-weight:650;letter-spacing:.2px}
.sub{color:var(--dim);font-size:13px}
.wrap{padding:24px 32px 64px;max-width:1560px;margin:0 auto}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(268px,1fr));gap:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
  padding:16px 18px;transition:.14s}
.card:hover{border-color:#c9d3e3;box-shadow:0 2px 10px rgba(31,35,40,.06)}
.card .nm{font-weight:600;font-size:14px;display:flex;align-items:center;gap:8px}
.dot{width:9px;height:9px;border-radius:50%;flex:none}
.card .num{font-size:26px;font-weight:680;letter-spacing:-.5px;margin:8px 0 2px}
.card .pct{color:var(--dim);font-size:12.5px}
.bar{height:5px;background:#eef0f3;border-radius:3px;overflow:hidden;margin-top:10px}
.bar i{display:block;height:100%;border-radius:3px}
.thumbs{display:grid;grid-template-columns:repeat(auto-fill,minmax(132px,1fr));gap:10px;margin:6px 0 26px}
.ph{background:#fff;border:1px solid var(--line);border-radius:8px;overflow:hidden;
  position:relative;aspect-ratio:1}
.ph img{width:100%;height:100%;object-fit:cover;display:block}
.ph .cap{position:absolute;left:0;right:0;bottom:0;background:linear-gradient(transparent,rgba(0,0,0,.72));
  color:#fff;font-size:11px;padding:14px 6px 4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ph .badge{position:absolute;top:5px;right:5px;background:rgba(255,255,255,.92);
  color:#1f2328;font-size:10.5px;padding:1px 5px;border-radius:4px;font-weight:600}
table{width:100%;border-collapse:collapse;background:#fff;border-radius:var(--radius);
  overflow:hidden;border:1px solid var(--line);font-size:12.5px}
th,td{padding:7px 10px;text-align:left;border-bottom:1px solid #f0f2f5;vertical-align:top}
th{background:#fafbfc;font-weight:600;color:var(--dim);position:sticky;top:0;white-space:nowrap}
td.p{word-break:break-all;max-width:760px;font-family:ui-monospace,Consolas,monospace;font-size:11.5px;color:#3d4450}
tr:hover td{background:#fcfdff}
.tag{display:inline-block;padding:0 6px;border-radius:4px;font-size:11px;
  background:#eef2ff;color:#3b5bdb;font-weight:600}
.toolbar{display:flex;gap:10px;align-items:center;margin:0 0 16px;flex-wrap:wrap}
input[type=search]{padding:7px 11px;border:1px solid var(--line);border-radius:7px;
  font:inherit;font-size:13px;min-width:280px;background:#fff}
.btn{padding:7px 13px;border:1px solid var(--line);border-radius:7px;background:#fff;
  font:inherit;font-size:13px;cursor:pointer}
.btn:hover{border-color:#c9d3e3}
.btn.on{background:var(--accent);color:#fff;border-color:var(--accent)}
.note{background:#fff;border:1px solid var(--line);border-left:3px solid var(--accent);
  border-radius:8px;padding:13px 16px;margin:0 0 22px;font-size:13px;color:#3d4450}
.note b{color:var(--ink)}
.empty{color:var(--dim);padding:30px 0;text-align:center}
"""


def esc(s):
    return html.escape(str(s), quote=True)


def build(sample=150, no_thumbs=False, seed=20261023):
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
    if "dup_of" not in cols:
        conn.execute("ALTER TABLE files ADD COLUMN dup_of TEXT")
    if "dup_kind" not in cols:
        conn.execute("ALTER TABLE files ADD COLUMN dup_kind TEXT")
    conn.commit()

    rows = conn.execute(
        "SELECT path,size,w,h,source,style,face_n,clip_top,clip_prob,cat,conf,"
        "adult,edge,dup_of,dup_kind,err FROM files"
    ).fetchall()
    by_cat = collections.defaultdict(list)
    for r in rows:
        by_cat[r["cat"] or "00_待人工"].append(r)

    total = sum(len(v) for v in by_cat.values())
    total_bytes = sum(r["size"] or 0 for r in rows)
    os.makedirs(SITE, exist_ok=True)

    rnd = random.Random(seed)
    stats = []
    for cat in CAT_ORDER:
        items = by_cat.get(cat, [])
        stats.append((cat, len(items),
                      sum(i["size"] or 0 for i in items)))

    # ---------------- 每个类别一页
    for cat in CAT_ORDER:
        items = by_cat.get(cat, [])
        if not items:
            continue
        picks = items if len(items) <= sample else rnd.sample(items, sample)
        cards = []
        for it in picks:
            tb = "" if no_thumbs else thumb_of(it["path"])
            conf = it["conf"] or 0
            badge = f"{conf*100:.0f}%"
            label = it["clip_top"] or it["style"] or "-"
            name = os.path.basename(it["path"])
            if tb:
                cards.append(
                    f'<a class="ph" href="#" data-p="{esc(it["path"])}" title="{esc(it["path"])}">'
                    f'<img src="thumbs/{tb}" loading="lazy" alt="">'
                    f'<span class="badge">{badge}</span>'
                    f'<span class="cap">{esc(label)} · {esc(name[:34])}</span></a>')
            else:
                cards.append(
                    f'<div class="ph" data-p="{esc(it["path"])}" title="{esc(it["path"])}">'
                    f'<span class="badge">{badge}</span>'
                    f'<span class="cap">{esc(label)} · {esc(name[:34])}</span></div>')

        table_rows = []
        for it in items:
            flags = []
            if it["dup_kind"] == "dup":
                flags.append('<span class="tag">重复</span>')
            elif it["dup_kind"] == "suspect":
                flags.append('<span class="tag">疑似重复</span>')
            if it["adult"]:
                flags.append('<span class="tag">成人向</span>')
            table_rows.append(
                "<tr>"
                f'<td class="p">{esc(it["path"])}</td>'
                f'<td>{esc(it["cat"])}</td>'
                f'<td><b>{(it["conf"] or 0)*100:.0f}%</b></td>'
                f'<td>{esc(it["clip_top"] or "-")}</td>'
                f'<td>{(it["clip_prob"] or 0)*100:.0f}%</td>'
                f'<td>{esc(it["style"] or "-")}</td>'
                f'<td>{it["face_n"] or 0}</td>'
                f'<td>{esc(it["source"] or "-")}</td>'
                f'<td>{" ".join(flags)}</td>'
                "</tr>")

        label = CAT_LABEL.get(cat, cat)
        color = CAT_COLOR.get(cat, "#888")
        body = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>{esc(label)} · {len(items):,} 张</title><style>{CSS}</style></head><body>
<header>
  <h1><span class="dot" style="display:inline-block;background:{color}"></span> {esc(label)}</h1>
  <div class="sub">共 <b>{len(items):,}</b> 张 · 抽样展示 {len(picks):,} 张 · 
    <a href="index.html">← 返回总览</a></div>
</header>
<div class="wrap">
  <div class="note"><b>看抽样图判断分得准不准。</b>
    缩略图按序号随机抽取，不是全部。点图可在新窗口打开原图。
    下方清单是该类别的<b>完整</b>列表，可用搜索框过滤路径/来源。</div>
  <div class="toolbar">
    <input type="search" id="q" placeholder="搜索路径 / 来源 / 判定词…">
    <span class="sub" id="hint"></span>
  </div>
  <div class="thumbs" id="g">{''.join(cards)}</div>
  <h3 style="margin:0 0 10px;font-size:15px">完整清单（{len(items):,} 张）</h3>
  <table id="t"><thead><tr>
    <th>路径</th><th>类别</th><th>置信</th><th>CLIP</th><th>CLIP%</th>
    <th>画风</th><th>人脸</th><th>来源</th><th>标记</th>
  </tr></thead><tbody>{''.join(table_rows)}</tbody></table>
</div>
<script>
const q=document.getElementById('q'), t=document.getElementById('t'),
      hint=document.getElementById('hint');
q.addEventListener('input',()=>{{
  const v=q.value.trim().toLowerCase(); let n=0;
  [...t.tBodies[0].rows].forEach(tr=>{{
    const hit=!v||tr.textContent.toLowerCase().includes(v);
    tr.style.display=hit?'':'none'; if(hit)n++;
  }});
  hint.textContent=v?('匹配 '+n+' 条'):'';
}});
document.querySelectorAll('[data-p]').forEach(el=>{{
  el.addEventListener('click',e=>{{
    e.preventDefault();
    const p=el.dataset.p;
    window.open('file:///'+encodeURI(p.replace(/\\\\/g,'/')),'_blank');
  }});
}});
</script></body></html>"""
        fn = os.path.join(SITE, f"cat_{CAT_ORDER.index(cat):02d}.html")
        with open(fn, "w", encoding="utf-8") as f:
            f.write(body)

    # ---------------- 总览页
    cards = []
    for i, (cat, n, b) in enumerate(stats):
        label = CAT_LABEL.get(cat, cat)
        color = CAT_COLOR.get(cat, "#888")
        pct = n * 100.0 / total if total else 0
        link = f"cat_{i:02d}.html" if n else None
        inner = f"""
      <div class="nm"><span class="dot" style="background:{color}"></span>{esc(label)}</div>
      <div class="num">{n:,}</div>
      <div class="pct">{pct:.2f}% · {human(b)}</div>
      <div class="bar"><i style="width:{max(pct,0.4):.2f}%;background:{color}"></i></div>"""
        if link:
            cards.append(f'<a class="card" href="{link}">{inner}</a>')
        else:
            cards.append(f'<div class="card" style="opacity:.5">{inner}</div>')

    idx = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>图片分类 · 核对总览</title><style>{CSS}</style></head><body>
<header>
  <h1>图片分类 · 核对总览</h1>
  <div class="sub">共 <b>{total:,}</b> 张 · 合计 {human(total_bytes)} ·
    原图一张都没有移动，这里只是分类结果</div>
</header>
<div class="wrap">
  <div class="note">
    <b>怎么用：</b>点任意类别进入该类别页面，先看顶部抽样缩略图判断分得准不准，
    再用搜索框在完整清单里定位。缩略图是另存的 256px 小图，原图始终没动。
    <br><b>关于重复：</b>「重复图」是已用像素级比对确认过的真重复；
    「疑似重复」只是 pHash 相近、没通过严格复核，原类别里还保留着，需要你看着定。
  </div>
  <div class="grid">{''.join(cards)}</div>
</div></body></html>"""
    with open(os.path.join(SITE, "index.html"), "w", encoding="utf-8") as f:
        f.write(idx)

    print(f"总览 {os.path.join(SITE,'index.html')}")
    print(f"共 {total:,} 张 / {human(total_bytes)}")
    for cat, n, b in stats:
        if n:
            print(f"  {cat:16s} {n:>7,}  {human(b):>8s}")


def build_site(db, site, sample=150, no_thumbs=False):
    """供 GUI 直接调用的入口：指定数据库和输出目录，不依赖命令行。"""
    global DB, SITE, THUMBS
    DB = db
    SITE = site
    THUMBS = os.path.join(site, "thumbs")
    build(sample=sample, no_thumbs=no_thumbs)
    return SITE


def main():
    global DB, SITE, THUMBS
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB)
    ap.add_argument("--site", default=SITE, help="核对页输出目录")
    ap.add_argument("--sample", type=int, default=150)
    ap.add_argument("--no-thumbs", action="store_true")
    a = ap.parse_args()
    DB = a.db
    SITE = a.site
    THUMBS = os.path.join(SITE, "thumbs")
    build(sample=a.sample, no_thumbs=a.no_thumbs)


if __name__ == "__main__":
    main()
