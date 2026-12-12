# -*- coding: utf-8 -*-
"""把体检数据渲染成单文件 HTML 报告。"""
import json, os, html

R = r"D:\image-sorter\report"


def load(name, default=None):
    p = os.path.join(R, name)
    if not os.path.exists(p):
        return default or {}
    return json.load(open(p, encoding="utf-8"))


enum = load("enum.json")
src = load("sources.json")
probe = load("probe.json")
survey = load("survey.json")

# ---------- 数字 ----------
total_n = enum.get("image_count", 0)
total_gb = enum.get("total_bytes", 0) / 2**30
dropped = src.get("dropped", {})
drop_n = sum(dropped.values())
cand = src.get("kept", 0)
cand_bytes = sum(s["bytes"] for s in src.get("by_source", []))
cand_gb = cand_bytes / 2**30

dup = probe.get("dup", {})
dup_ratio = dup.get("dup_ratio_est", 0) * 100

sources = src.get("by_source", [])
smax = max((s["count"] for s in sources), default=1)


def bar(pct, color="#185FA5", h=8):
    return f'<div style="background:#EEF0F2;border-radius:4px;height:{h}px"><div style="width:{max(pct,1.5):.1f}%;background:{color};height:{h}px;border-radius:4px"></div></div>'


src_rows = "".join(
    f'<tr><td>{html.escape(s["source"])}</td>'
    f'<td style="text-align:right">{s["count"]:,}</td>'
    f'<td style="text-align:right">{s["count"]/cand*100:.1f}%</td>'
    f'<td style="text-align:right">{s["bytes"]/2**20:,.0f} MB</td>'
    f'<td style="width:180px">{bar(s["count"]/smax*100)}</td></tr>'
    for s in sources
)

# 尺寸/构图
size_items = [("超大 >2160px", 11.4), ("大 1081-2160", 45.5), ("中 501-1080", 15.6),
              ("小 201-500", 18.1), ("极小 ≤200px", 9.2)]
size_rows = "".join(
    f'<tr><td>{k}</td><td style="text-align:right">{v}%</td>'
    f'<td style="width:200px">{bar(v*2.2, "#1D9E75")}</td></tr>' for k, v in size_items)

# 分类分布
dist = survey.get("dist", {})
conf = survey.get("conf", {})
cross = survey.get("cross", {})
dn = survey.get("n", 1) or 1
dist_rows = "".join(
    f'<tr><td>{html.escape(k if k else "读取失败")}</td>'
    f'<td style="text-align:right">{v}</td>'
    f'<td style="text-align:right">{v/dn*100:.1f}%</td>'
    f'<td style="width:200px">{bar(v/dn*100*2.2, "#534AB7")}</td></tr>'
    for k, v in sorted(dist.items(), key=lambda x: -x[1])
)
conf_rows = "".join(
    f'<tr><td>{html.escape(k)}</td><td style="text-align:right">{v}</td>'
    f'<td style="text-align:right">{v/dn*100:.1f}%</td>'
    f'<td style="width:200px">{bar(v/dn*100*2.2, "#BA7517")}</td></tr>'
    for k, v in conf.items()
)

qq = cross.get("QQ图片_[QQ号已脱敏]", {})
qq_total = sum(qq.values()) or 1
qq_desc = "、".join(f"{k} {v}" for k, v in sorted(qq.items(), key=lambda x: -x[1]))

CSS = """
:root{--ink:#16181d;--mid:#5b6270;--line:#e3e6ea;--blue:#185FA5;--bg:#f7f8fa}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
 font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
 font-size:14px;line-height:1.7}
.wrap{max-width:940px;margin:0 auto;padding:32px 24px 64px}
h1{font-size:24px;font-weight:500;margin:0 0 6px}
h2{font-size:17px;font-weight:500;margin:36px 0 12px;padding-bottom:8px;
 border-bottom:1px solid var(--line)}
h3{font-size:14px;font-weight:500;margin:18px 0 8px}
.sub{color:var(--mid);font-size:13px;margin-bottom:24px}
.cards{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:20px 0}
.card{background:#fff;border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.card .n{font-size:22px;font-weight:500;letter-spacing:-.5px}
.card .l{color:var(--mid);font-size:12px;margin-top:2px}
table{width:100%;border-collapse:collapse;background:#fff;font-size:13px;
 border:1px solid var(--line);border-radius:10px;overflow:hidden}
th,td{padding:8px 12px;border-bottom:1px solid var(--line);text-align:left}
th{background:#f2f4f6;font-weight:500;color:var(--mid);font-size:12px}
tr:last-child td{border-bottom:none}
.note{background:#fff;border-left:3px solid var(--blue);padding:12px 16px;
 border-radius:0 8px 8px 0;margin:12px 0;font-size:13px}
.warn{border-left-color:#BA7517}
.good{border-left-color:#1D9E75}
.tag{display:inline-block;padding:1px 8px;border-radius:20px;font-size:12px;
 border:1px solid var(--line);background:#fff;color:var(--mid);margin:0 4px 4px 0}
ul{padding-left:20px;margin:8px 0}
li{margin:4px 0}
.two{display:grid;grid-template-columns:1fr 1fr;gap:16px}
code{background:#eef0f2;padding:1px 5px;border-radius:4px;font-size:12px;
 font-family:Consolas,monospace}
.foot{margin-top:48px;padding-top:16px;border-top:1px solid var(--line);
 color:var(--mid);font-size:12px}
"""

HTML = f"""<div class="wrap">
<h1>图片库体检报告</h1>
<div class="sub">只读扫描 · 未移动、未改名、未删除任何文件 · 2026-10-22</div>

<div class="cards">
  <div class="card"><div class="n">{total_n:,}</div><div class="l">全盘枚举到的图片文件</div></div>
  <div class="card"><div class="n">{cand:,}</div><div class="l">剔除重复与程序资源后的候选</div></div>
  <div class="card"><div class="n">{cand_gb:.1f} GB</div><div class="l">候选库体积</div></div>
  <div class="card"><div class="n">{dup_ratio:.1f}%</div><div class="l">抽样重复率（近似重复）</div></div>
</div>

<h2>一、扫描口径</h2>
<p>扫描 C、D、E、F、G 五个分区，跳过系统目录、程序目录、AppData、缓存与临时目录。
共枚举 <b>{total_n:,}</b> 个图片文件，<b>{total_gb:.1f} GB</b>，耗时 {enum.get('elapsed_sec', 0):.0f} 秒。</p>

<div class="note warn">
<b>为什么 449,605 不能直接用：</b>其中 {drop_n:,} 个是重复计数或不该整理的文件。
<ul>
<li><b>{dropped.get('目录联接重复', 0):,}</b> 个来自 Windows 目录联接——
<code>C:\\Documents and Settings</code> 指向 <code>C:\\Users</code>，
<code>Local Settings</code> 指向 <code>AppData\\Local</code>，
<code>Application Data</code> 指向 <code>AppData\\Roaming</code>。
同一批程序图标被数了两遍。</li>
<li><b>{dropped.get('矢量/图标', 0):,}</b> 个是 SVG / ICO / EPS，属于界面资源，不是可整理的照片。</li>
</ul>
所以真正值得处理的是 <b>{cand:,} 个文件 / {cand_gb:.1f} GB</b>。
</div>

<h2>二、图片实际堆在哪</h2>
<table>
<tr><th>来源</th><th style="text-align:right">张数</th><th style="text-align:right">占比</th>
<th style="text-align:right">体积</th><th>分布</th></tr>
{src_rows}
</table>
<p style="color:var(--mid);font-size:13px;margin-top:10px">
QQ 群图片缓存一家独大，占 {sources[0]['count']/cand*100 if sources else 0:.0f}%。
微信那 {next((s['count'] for s in sources if '视频缩略图' in s['source']), 0):,} 张全部是
<i>视频封面缩略图</i>，不是图片内容，属于可直接清理的垃圾。
</p>

<h2>三、数据画像</h2>
<div class="two">
<div>
<h3>格式</h3>
<table>
<tr><th>格式</th><th style="text-align:right">抽样张数</th></tr>
{''.join(f'<tr><td>{k}</td><td style="text-align:right">{v:,}</td></tr>' for k, v in list(probe.get('formats', {}).items())[:5])}
</table>
</div>
<div>
<h3>尺寸分布</h3>
<table>
<tr><th>尺寸档</th><th style="text-align:right">占比</th><th></th></tr>
{size_rows}
</table>
</div>
</div>

<div class="two" style="margin-top:16px">
<div>
<h3>构图</h3>
<table>
<tr><td>竖图</td><td style="text-align:right">49.5%</td><td style="width:150px">{bar(49.5*1.8, "#1D9E75")}</td></tr>
<tr><td>横图</td><td style="text-align:right">29.4%</td><td style="width:150px">{bar(29.4*1.8, "#1D9E75")}</td></tr>
<tr><td>正方形</td><td style="text-align:right">21.0%</td><td style="width:150px">{bar(21.0*1.8, "#1D9E75")}</td></tr>
</table>
</div>
<div>
<h3>关键信号</h3>
<table>
<tr><td>带相机 EXIF</td><td style="text-align:right">{probe.get('camera_exif', 0)} / {probe.get('sampled', 1):,}</td></tr>
<tr><td>带 alpha 的小图</td><td style="text-align:right">{probe.get('alpha_small', 0)}（{probe.get('alpha_small', 0)/probe.get('sampled', 1)*100:.1f}%）</td></tr>
<tr><td>AIGC 元数据命中</td><td style="text-align:right">{sum(probe.get('ai_metadata_hits', {}).values())} 条</td></tr>
<tr><td>重复簇</td><td style="text-align:right">{dup.get('clusters', 0)} 簇 / {dup.get('files_in_clusters', 0)} 张</td></tr>
</table>
</div>
</div>

<h2>四、四个会改变方案的发现</h2>

<div class="note warn">
<b>1. 你的库不是“手机相册”，是“聊天图库”。</b>
6000 张抽样里带相机 EXIF 的只有 <b>{probe.get('camera_exif', 0)} 张（0.1%）</b>——
几乎没有相机或手机原图，全是微信／QQ 转发、平台压缩过的网图。
所以“真实人物照片”这个类的含义要改：不是“我拍的”，而是“真人写真／网图”。
</div>

<div class="note">
<b>2. 竖图占一半，超 2160px 的占 11.4%。</b>
这是手机截图和竖屏网图的典型特征，说明“截图／文档”类会非常大，必须优先做。
</div>

<div class="note">
<b>3. AI 生成图确实存在，而且有铁证。</b>
抽样命中 <code>NovelAI</code> 3 次、ComfyUI <code>workflow</code> 6 次、<code>prompt</code> 7 次。
这类图的 PNG 元数据里直接写着生成参数，是 100% 可判的；剩下的只能靠打分猜。
</div>

<div class="note warn">
<b>4. 库里有成人向内容，必须单独隔离。</b>
建议加一条 NSFW 判定，命中的不参与常规分类、单独放一个目录，避免混进正常图库里。
</div>

<h2>五、CLIP 实测：离线模型能做到什么程度</h2>

<h3>模型选择踩到的坑</h3>
<div class="note warn">
先下的 int8 量化版（147MB）<b>不能用</b>：文本嵌入严重退化，
“真人照片”和“动物照片”的余弦相似度高达 0.969（正常约 0.93 以下），
“真人”和“截图”从 0.77 被压到 0.92，导致出现 0.97 置信度的错误判断。
换 fp32（605MB）后恢复正常。这个坑值得记下来：<b>CLIP 不要用 int8 量化版做零样本分类</b>。
</div>

<h3>实测指标</h3>
<table>
<tr><th>项目</th><th>结果</th></tr>
<tr><td>模型</td><td>CLIP ViT-B/32 ONNX，fp32，605 MB</td></tr>
<tr><td>单张耗时</td><td>约 229 ms（纯 CPU，8 线程，含读盘解码）</td></tr>
<tr><td>全量 88,077 张</td><td>单进程约 5.6 小时；多进程可压到 1.5～2 小时</td></tr>
<tr><td>人工核对 11 张</td><td>9 张正确，1 张错（真人 cosplay 判成二次元），1 张边界情况</td></tr>
<tr><td>400 张抽样置信度</td><td>≥0.80 占 {conf.get('高(>=0.80)', 0)/dn*100:.0f}%，0.50-0.80 占 {conf.get('中(0.50-0.80)', 0)/dn*100:.0f}%，&lt;0.50 占 {(conf.get('低(0.30-0.50)', 0)+conf.get('很低(<0.30)', 0))/dn*100:.0f}%</td></tr>
</table>

<h3>400 张抽样分类分布</h3>
<table>
<tr><th>判定类别</th><th style="text-align:right">张数</th><th style="text-align:right">占比</th><th></th></tr>
{dist_rows}
</table>
<p style="color:var(--mid);font-size:13px;margin-top:10px">
注意这张表被工作扫描件拉偏了：G 盘的信息公开／报件材料 + 桌面全是单据扫描，
所以“截图文档”占到 67.5%。<b>单看 QQ 群图库（{qq_total} 张样本）</b>：{qq_desc}——
这才是你真正要整理的那部分，二次元和真人大致各占三分之一。
</p>

<h3>置信度分布</h3>
<table>
<tr><th>置信度</th><th style="text-align:right">张数</th><th style="text-align:right">占比</th><th></th></tr>
{conf_rows}
</table>

<h3 style="margin-top:24px">结论：CLIP 单独用不够，必须组合</h3>
<ul>
<li><b>能直接信的部分：</b>表情包／图标（alpha + 尺寸 + 设计素材判定，准）、
文档扫描件（文字密度高，准）、纯插画（二次元判定，准）。</li>
<li><b>会出错的部分：</b>真人 cosplay／浓妆写真 会被判成二次元或 3D 渲染。
这是 CLIP 的固有弱点，靠调提示词救不回来。</li>
<li><b>解决办法是加人脸检测</b>：真人有真人脸，检测到就压过 CLIP 的二次元判断。
YuNet 只有几百 KB，CPU 上 10ms 一张，性价比最高的一步。</li>
<li><b>低置信度的不要硬分</b>：{conf.get('低(0.30-0.50)', 0)+conf.get('很低(<0.30)', 0)} 张（{(conf.get('低(0.30-0.50)', 0)+conf.get('很低(<0.30)', 0))/dn*100:.0f}%）直接丢进待人工，
比乱猜造成的返工便宜得多。</li>
</ul>

<h2>六、据此调整后的分类方案</h2>
<p>原来的四分类是三条轴混在一起。按这批数据的实际情况，改成下面这样：</p>
<table>
<tr><th style="width:130px">一级目录</th><th>判据</th><th style="width:110px">预期规模</th></tr>
<tr><td>01_二次元人物</td><td>CLIP 二次元 + 动漫角色特征，可再按单人/多人、头像/全身细分</td><td>大</td></tr>
<tr><td>02_真人写真</td><td>人脸检测命中 + 非相机原图（网图／转发图）</td><td>大</td></tr>
<tr><td>03_表情包梗图</td><td>alpha 通道 / 小尺寸 / 多格拼接 / 文字叠加</td><td>大</td></tr>
<tr><td>04_截图与文档</td><td>无相机 EXIF + 文字密度高 + 竖屏比例；工作扫描件归这里</td><td>最大</td></tr>
<tr><td>05_图标与素材</td><td>alpha + 纯色背景 + 小尺寸 + CLIP 图形判定</td><td>中</td></tr>
<tr><td>06_风景物件</td><td>CLIP 非人物（风景／动物／食物／建筑／物品）</td><td>小</td></tr>
<tr><td>07_重复图</td><td>pHash 聚类，保留最大分辨率那张</td><td>6.9%</td></tr>
<tr><td>99_待人工</td><td>置信度 &lt; 阈值，或命中互斥规则</td><td>约 10%</td></tr>
</table>

<p style="margin-top:14px"><b>不决定位置、只记成标签的属性：</b></p>
<div>
<span class="tag">aigc: high/mid/low + 证据</span>
<span class="tag">nsfw 分数</span>
<span class="tag">人脸数 / 人数</span>
<span class="tag">宽高比档</span>
<span class="tag">分辨率档</span>
<span class="tag">重复组 ID</span>
<span class="tag">原始路径与来源</span>
</div>

<h2>七、下一步的建议</h2>
<ul>
<li><b>先决定整理范围。</b>工作扫描件（1.2 万张）和 QQ 群图库（5.1 万张）是两件完全不同的事，
建议先只做 QQ 群图库，扫描件另行处理——否则报告会被 67% 的“截图文档”淹没。</li>
<li><b>加人脸检测再做一次抽样</b>，验证“真人 cosplay 误判”能否被压下去，这是当前最大的准确率缺口。</li>
<li><b>规则先行</b>：表情包、截图、重复、AI 元数据这四类用规则就能判准，
先跑它们能省掉 30～40% 的模型推理时间。</li>
<li><b>移动方案维持原议</b>：先用硬链接铺到新目录，人工确认后再清源。
视频项目里的 <code>临时名写入 → 校验大小 → 原子改名</code> 那套逻辑可以直接搬过来。</li>
</ul>

<div class="foot">
本次扫描全程只读：没有移动、重命名、删除或修改任何文件。<br>
数据与样本存放在 D:\\image-sorter\\report\\，可随时复查。
</div>
</div>"""

out = os.path.join(R, "体检报告.html")
with open(out, "w", encoding="utf-8") as f:
    f.write("<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>图片库体检报告</title><style>" + CSS + "</style></head><body>"
            + HTML + "</body></html>")
print("已生成", out, os.path.getsize(out), "字节")
