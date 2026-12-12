# -*- coding: utf-8 -*-
"""生成分类汇总报告（单文件 HTML，离线可看）。

与 report_site.py 的分工：
  - 本脚本：给「看总体」用 —— 分布、来源交叉、置信度、疑难清单
  - report_site.py：给「看样本」用 —— 每类抽样缩略图 + 完整清单

用法：
    python final_report.py [--db index.db] [--out report/分类汇总.html]
"""
import os
import sys
import html
import sqlite3
import argparse
import collections
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(BASE, "index.db")
OUT = os.path.join(BASE, "report", "分类汇总.html")

CAT_COLOR = {
    "01_二次元_单人": "#6c5ce7", "02_二次元_多人": "#5f3dc4",
    "03_二次元_场景": "#7048e8", "04_二次元_其它": "#845ef7",
    "05_真人_单人": "#0b7285", "06_真人_多人": "#1098ad",
    "07_真人_其他": "#15aabf",
    "08_表情包_梗图": "#e8590c", "09_截图_界面": "#f08c00",
    "10_文档_票据": "#5c940d", "11_图标_素材": "#82c91e",
    "12_风景动物食物": "#2b8a3e",
    "90_成人向": "#c92a2a",
    "96_疑似重复": "#868e96", "97_重复图": "#adb5bd",
    "98_损坏": "#495057", "99_无法识别": "#343a40",
    "00_待人工": "#d6336c",
}


def human(n):
    if n >= 2 ** 30:
        return f"{n / 2 ** 30:.2f} GB"
    if n >= 2 ** 20:
        return f"{n / 2 ** 20:.1f} MB"
    return f"{n / 1024:.0f} KB"


def pct(a, b):
    return f"{a * 100.0 / b:.1f}%" if b else "0.0%"


def collect(db):
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    d = {}

    d["total"] = conn.execute("SELECT COUNT(*) c FROM files").fetchone()["c"]
    d["bytes"] = conn.execute("SELECT COALESCE(SUM(size),0) s FROM files").fetchone()["s"]

    d["cats"] = conn.execute(
        "SELECT cat, COUNT(*) n, COALESCE(SUM(size),0) b, "
        "COALESCE(AVG(conf),0) c FROM files GROUP BY cat ORDER BY n DESC"
    ).fetchall()

    d["sources"] = conn.execute(
        "SELECT source, COUNT(*) n FROM files GROUP BY source ORDER BY n DESC LIMIT 14"
    ).fetchall()

    d["cross"] = conn.execute(
        "SELECT source, cat, COUNT(*) n FROM files GROUP BY source, cat"
    ).fetchall()

    d["conf_buckets"] = conn.execute(
        "SELECT CASE WHEN conf>=0.85 THEN 'high' "
        "WHEN conf>=0.60 THEN 'mid' ELSE 'low' END k, COUNT(*) n "
        "FROM files WHERE cat NOT IN ('98_损坏','99_无法识别') GROUP BY k"
    ).fetchall()

    d["adult"] = conn.execute(
        "SELECT COUNT(*) n FROM files WHERE adult=1").fetchone()["n"]
    d["edge"] = conn.execute(
        "SELECT COUNT(*) n FROM files WHERE edge=1").fetchone()["n"]
    d["style"] = conn.execute(
        "SELECT COALESCE(style,'') s, COUNT(*) n FROM files GROUP BY s ORDER BY n DESC"
    ).fetchall()

    cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
    if "dup_kind" in cols:
        d["dups"] = conn.execute(
            "SELECT CASE WHEN dup_kind IS NULL THEN 'none' ELSE dup_kind END k, "
            "COUNT(*) n FROM files GROUP BY k"
        ).fetchall()
    else:
        d["dups"] = []

    d["hard"] = conn.execute(
        "SELECT path, cat, conf, clip_top, COALESCE(err,'') e FROM files "
        "WHERE cat IN ('00_待人工','98_损坏','99_无法识别') OR conf < 0.45 "
        "ORDER BY conf ASC LIMIT 200"
    ).fetchall()

    d["errors"] = conn.execute(
        "SELECT substr(COALESCE(err,''),1,80) e, COUNT(*) n FROM files "
        "WHERE COALESCE(err,'') != '' GROUP BY substr(COALESCE(err,''),1,80) "
        "ORDER BY n DESC LIMIT 10"
    ).fetchall()

    conn.close()
    return d


def build_html(d, db):
    ts = time.strftime("%Y-%m-%d %H:%M")
    total = d["total"] or 1
    cat_n = {r["cat"]: r["n"] for r in d["cats"]}

    parts = []
    A = parts.append
    A(f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>图片分类汇总报告</title>
<style>
:root{{--bg:#f6f7f9;--card:#fff;--line:#e4e7ec;--tx:#1f2328;--dim:#667085;}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--tx);
font:14px/1.6 "Microsoft YaHei",system-ui,sans-serif}}
.wrap{{max-width:1120px;margin:0 auto;padding:28px 20px 60px}}
h1{{font-size:22px;margin:0 0 4px}}
.sub{{color:var(--dim);font-size:13px;margin-bottom:22px}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-bottom:22px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}}
.card .k{{color:var(--dim);font-size:12px}}
.card .v{{font-size:22px;font-weight:600;margin-top:2px}}
.sec{{background:var(--card);border:1px solid var(--line);border-radius:12px;
padding:18px 20px;margin-bottom:18px}}
.sec h2{{font-size:16px;margin:0 0 12px}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th{{text-align:left;color:var(--dim);font-weight:500;border-bottom:1px solid var(--line);
padding:8px 6px;font-size:12px}}
td{{padding:7px 6px;border-bottom:1px solid #f0f2f5}}
tr:last-child td{{border-bottom:none}}
.bar{{height:8px;border-radius:4px;min-width:2px}}
.num{{text-align:right;font-variant-numeric:tabular-nums}}
.tag{{display:inline-block;padding:1px 7px;border-radius:99px;font-size:11px;
background:#eef0f3;color:#475467}}
tr:hover td{{background:#fafbfc}}
.path{{font-family:Consolas,monospace;font-size:12px;color:#475467;word-break:break-all}}
.note{{color:var(--dim);font-size:12px;margin-top:10px}}
</style></head><body><div class="wrap">""")

    A(f"<h1>图片分类汇总报告</h1>")
    A(f'<div class="sub">生成时间 {ts} · 数据库 {html.escape(os.path.basename(db))} · '
      f'全部数据本地生成，未联网</div>')

    # ---------------- 总览
    low = sum(r["n"] for r in d["conf_buckets"] if r["k"] == "low")
    broken = cat_n.get("98_损坏", 0) + cat_n.get("99_无法识别", 0)
    manual = cat_n.get("00_待人工", 0)
    A('<div class="cards">')
    for k, v in [("已分类图片", f"{d['total']:,}"),
                 ("占用空间", human(d["bytes"])),
                 ("低置信度", f"{low:,}（{pct(low, total)}）"),
                 ("待人工/异常", f"{manual + broken:,}"),
                 ("成人向", f"{d['adult']:,}（{pct(d['adult'], total)}）")]:
        A(f'<div class="card"><div class="k">{k}</div><div class="v">{v}</div></div>')
    A("</div>")

    # ---------------- 分类分布
    A('<div class="sec"><h2>分类分布</h2><table>')
    A("<tr><th>分类</th><th class='num'>张数</th><th class='num'>占比</th>"
      "<th class='num'>大小</th><th class='num'>平均置信度</th><th style='width:38%'>分布</th></tr>")
    mx = max([r["n"] for r in d["cats"]] or [1])
    for r in d["cats"]:
        color = CAT_COLOR.get(r["cat"], "#98a2b3")
        w = max(2, int(r["n"] * 100 / mx))
        A(f'<tr><td>{html.escape(r["cat"])}</td>'
          f'<td class="num">{r["n"]:,}</td>'
          f'<td class="num">{pct(r["n"], total)}</td>'
          f'<td class="num">{human(r["b"])}</td>'
          f'<td class="num">{r["c"]:.2f}</td>'
          f'<td><div class="bar" style="width:{w}%;background:{color}"></div></td></tr>')
    A("</table>")
    A('<div class="note">勾选「核对页」可按类别看抽样缩略图，确认分类是否准确。</div>')
    A("</div>")

    # ---------------- 来源交叉
    srcs = [r["source"] for r in d["sources"]]
    cross = collections.defaultdict(lambda: collections.Counter())
    src_total = collections.Counter()
    for r in d["cross"]:
        cross[r["source"]][r["cat"]] = r["n"]
        src_total[r["source"]] += r["n"]
    top_cats = [r["cat"] for r in d["cats"][:8]]
    A('<div class="sec"><h2>来源 × 分类</h2><table>')
    A("<tr><th>来源目录</th><th class='num'>总计</th>" +
      "".join(f"<th class='num'>{html.escape(c.split('_',1)[-1])}</th>" for c in top_cats) +
      "</tr>")
    for s in srcs:
        A(f'<tr><td class="path">{html.escape(s)}</td>'
          f'<td class="num">{src_total[s]:,}</td>' +
          "".join(f'<td class="num">{cross[s].get(c, 0):,}</td>' for c in top_cats) +
          "</tr>")
    A("</table></div>")

    # ---------------- 置信度 & 画风
    A('<div class="sec"><h2>置信度与画风</h2><table>')
    A("<tr><th>置信度区间</th><th class='num'>张数</th><th class='num'>占比</th></tr>")
    label = {"high": "高 (≥0.85)", "mid": "中 (0.60~0.85)", "low": "低 (<0.60)"}
    for r in sorted(d["conf_buckets"], key=lambda x: {"high": 0, "mid": 1, "low": 2}[x["k"]]):
        A(f'<tr><td>{label.get(r["k"], r["k"])}</td>'
          f'<td class="num">{r["n"]:,}</td>'
          f'<td class="num">{pct(r["n"], total)}</td></tr>')
    A("</table>")
    A("<table style='margin-top:14px'><tr><th>画风判定</th><th class='num'>张数</th></tr>")
    for r in d["style"]:
        A(f'<tr><td>{html.escape(r["s"] or "未判定")}</td>'
          f'<td class="num">{r["n"]:,}</td></tr>')
    A("</table></div>")

    # ---------------- 重复
    dup_map = {r["k"]: r["n"] for r in d["dups"]}
    if dup_map.get("dup") or dup_map.get("suspect"):
        A('<div class="sec"><h2>重复图</h2><table>')
        A("<tr><th>状态</th><th class='num'>张数</th></tr>")
        for k, name in (("dup", "确认重复（非主本）"), ("suspect", "疑似重复")):
            A(f'<tr><td>{name}</td><td class="num">{dup_map.get(k, 0):,}</td></tr>')
        A("</table>")
        A('<div class="note">文档/截图类只按文件字节判定重复；照片类用 pHash + 像素复核。</div>')
        A("</div>")

    # ---------------- 疑难清单
    if d["hard"]:
        A(f'<div class="sec"><h2>疑难样本（共 {len(d["hard"])} 条，最多显示 200）</h2>')
        A("<table><tr><th>路径</th><th>分类</th><th class='num'>置信度</th>"
          "<th>CLIP 判定</th><th>说明</th></tr>")
        for r in d["hard"]:
            A(f'<tr><td class="path">{html.escape(r["path"])}</td>'
              f'<td>{html.escape(r["cat"])}</td>'
              f'<td class="num">{r["conf"]:.2f}</td>'
              f'<td>{html.escape(r["clip_top"] or "-")}</td>'
              f'<td class="path">{html.escape((r["e"] or "")[:60])}</td></tr>')
        A("</table></div>")

    if d["errors"]:
        A('<div class="sec"><h2>错误类型统计</h2><table>')
        A("<tr><th>错误</th><th class='num'>条数</th></tr>")
        for r in d["errors"]:
            A(f'<tr><td class="path">{html.escape(r["e"])}</td>'
              f'<td class="num">{r["n"]:,}</td></tr>')
        A("</table></div>")

    A("</div></body></html>")
    return "".join(parts)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=DB)
    ap.add_argument("--out", default=OUT)
    a = ap.parse_args()
    d = collect(a.db)
    html_text = build_html(d, a.db)
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as f:
        f.write(html_text)
    print(f"已生成 {a.out}")
    print(f"  共 {d['total']:,} 张 / {human(d['bytes'])}")
    for r in d["cats"][:8]:
        print(f"  {r['cat']:<16}{r['n']:>8,}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
