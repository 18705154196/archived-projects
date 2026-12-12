# -*- coding: utf-8 -*-
"""
管线综合设计方案审查意见书（Word / .docx）

版式参考审查意见书的通行写法：一页看结论，一表看问题，逐条看依据。
"""
from __future__ import annotations

import os
from datetime import datetime

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

LEVEL_LABEL = {"P0": "必须修改", "P1": "建议修改", "P2": "提示"}
LEVEL_COLOR = {"P0": RGBColor(0xC0, 0x00, 0x00),
               "P1": RGBColor(0xBF, 0x6A, 0x00),
               "P2": RGBColor(0x1F, 0x4E, 0x79)}
LEVEL_FILL = {"P0": "FBE4E4", "P1": "FDF0DC", "P2": "E7EEF7"}


def _set_font(run, name_cn="宋体", name_en="Times New Roman", size=None, bold=None, color=None):
    run.font.name = name_en
    run._element.rPr.rFonts.set(qn("w:eastAsia"), name_cn)
    if size is not None:
        run.font.size = Pt(size)
    if bold is not None:
        run.font.bold = bold
    if color is not None:
        run.font.color.rgb = color


def _para(doc, text="", size=12, bold=False, align=None, cn="宋体",
          space_before=0, space_after=6, indent_chars=0, color=None, line=1.5):
    p = doc.add_paragraph()
    if align is not None:
        p.alignment = align
    pf = p.paragraph_format
    pf.space_before = Pt(space_before)
    pf.space_after = Pt(space_after)
    pf.line_spacing = line
    if indent_chars:
        p.paragraph_format.first_line_indent = Pt(size * indent_chars)
    if text:
        r = p.add_run(text)
        _set_font(r, cn, size=size, bold=bold, color=color)
    return p


def _heading(doc, text, level=1):
    sizes = {1: 15, 2: 13, 3: 12}
    p = doc.add_paragraph()
    pf = p.paragraph_format
    pf.space_before = Pt(16 if level == 1 else 10)
    pf.space_after = Pt(8 if level == 1 else 5)
    pf.keep_with_next = True
    r = p.add_run(text)
    _set_font(r, "黑体", size=sizes.get(level, 12), bold=True)
    return p


def _shade(cell, hex_color):
    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), hex_color)
    tcPr.append(shd)


def _cell_text(cell, text, size=10, bold=False, align=WD_ALIGN_PARAGRAPH.LEFT, color=None):
    cell.text = ""
    p = cell.paragraphs[0]
    p.alignment = align
    p.paragraph_format.space_before = Pt(2)
    p.paragraph_format.space_after = Pt(2)
    p.paragraph_format.line_spacing = 1.15
    r = p.add_run(text)
    _set_font(r, "宋体", size=size, bold=bold, color=color)


def _cell_lines(cell, lines, size=10):
    """单元格内多段文字：lines = [(text, bold, color), ...]"""
    cell.text = ""
    first = True
    for text, bold, color in lines:
        p = cell.paragraphs[0] if first else cell.add_paragraph()
        first = False
        p.paragraph_format.space_before = Pt(1)
        p.paragraph_format.space_after = Pt(1)
        p.paragraph_format.line_spacing = 1.15
        r = p.add_run(text)
        _set_font(r, "宋体", size=size, bold=bold, color=color)


def _row_props(row, header=False):
    """表头跨页重复 + 行内容不跨页断开"""
    trPr = row._tr.get_or_add_trPr()
    cant = OxmlElement("w:cantSplit")
    trPr.append(cant)
    if header:
        el = OxmlElement("w:tblHeader")
        el.set(qn("w:val"), "true")
        trPr.append(el)


def _table(doc, headers, rows, widths=None, size=10, header_fill="DCE6F1"):
    t = doc.add_table(rows=1, cols=len(headers))
    t.style = "Table Grid"
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    t.autofit = False
    hdr = t.rows[0].cells
    for i, h in enumerate(headers):
        _cell_text(hdr[i], h, size=size, bold=True, align=WD_ALIGN_PARAGRAPH.CENTER)
        _shade(hdr[i], header_fill)
        # 表头与其后首行保持同页，避免出现"孤零零的表头"
        for p in hdr[i].paragraphs:
            p.paragraph_format.keep_with_next = True
    _row_props(t.rows[0], header=True)
    for row in rows:
        cells = t.add_row().cells
        for i, v in enumerate(row):
            _cell_text(cells[i], str(v), size=size)
        _row_props(t.rows[-1])
    if widths:
        for i, w in enumerate(widths):
            t.columns[i].width = Cm(w)
        for r in t.rows:
            for i, w in enumerate(widths):
                r.cells[i].width = Cm(w)
    return t


def _footer(section, text=""):
    p = section.footer.paragraphs[0]
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    if text:
        r0 = p.add_run(text + "    ")
        _set_font(r0, "宋体", size=9, color=RGBColor(0x77, 0x77, 0x77))
    r = p.add_run("第 ")
    _set_font(r, "宋体", size=9)
    fld = OxmlElement("w:fldSimple")
    fld.set(qn("w:instr"), "PAGE")
    p._p.append(fld)
    r2 = p.add_run(" 页")
    _set_font(r2, "宋体", size=9)


def build_report(prof: dict, issues: list, rules: dict, out_path: str,
                 reviewer: str = "", project: str = "", project_type: str = "",
                 prev_compare: list = None, prev_label: str = "") -> str:
    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
    sec.left_margin, sec.right_margin = Cm(2.4), Cm(2.0)
    sec.top_margin, sec.bottom_margin = Cm(2.2), Cm(2.0)
    _footer(sec, "管线综合设计方案审查意见")

    st = doc.styles["Normal"]
    st.font.name = "Times New Roman"
    st.font.size = Pt(12)
    st.element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")

    now = datetime.now()
    f = prof["file"]
    h = prof["header"]

    # ===== 标题 =====
    _para(doc, "管线综合设计方案审查意见", size=21, bold=True, cn="黑体",
          align=WD_ALIGN_PARAGRAPH.CENTER, space_before=14, space_after=4)
    _para(doc, f"（CAD 图纸自动审查　编号 CAD-{now:%Y%m%d-%H%M}）",
          size=9.5, align=WD_ALIGN_PARAGRAPH.CENTER,
          color=RGBColor(0x70, 0x70, 0x70), space_after=14)

    # ===== 一、项目与图纸信息 =====
    frames = prof.get("frames") or prof.get("paper_frames") or []
    frame_desc = "未识别到图框"
    if frames:
        fr = max(frames, key=lambda x: x["width"] * x["height"])
        where = "（布局）" if fr.get("space") == "paper" else ""
        n = len(frames)
        if fr.get("paper_from_name") and fr.get("paper"):
            # 图框块按出图比例缩放插入，包围盒量出来不是标准尺寸，
            # 显示量测值会让阅图人误以为图幅不合规，故按块名标注的图幅写
            frame_desc = f"{fr['paper']} 标准图幅{where}，共 {n} 个图框"
        else:
            size = f"{fr['width']:.0f}×{fr['height']:.0f} mm"
            head = f"{fr['paper']} " if fr.get("paper") else ""
            if n > 1:
                multi = "多图幅拼接，" if any(x.get("multi_sheet") for x in frames) else ""
                frame_desc = f"{head}{size}{where}，共 {n} 个图框（{multi}逐张核查）"
            else:
                frame_desc = f"{head}{size}{where}"
            if fr.get("scale", 1) > 1:
                frame_desc += f"，按 1:{fr['scale']} 插入"

    type_label = {"residential": "住宅类", "commercial": "商业/公建类",
                  "municipal": "室外管线综合类"}.get(project_type, "通用")
    unit_name = h.get("INSUNITS_NAME") or "—"
    if unit_name == "无单位":
        unit_name = "未设置（INSUNITS=0）"
    info = [
        ("工程名称", project or "—"),
        ("项目类型", type_label),
        ("送审图纸", f.get("source_name") or f["name"]),
        ("图纸路径", f.get("source_path") or f["path"]),
        ("图幅 / 图框", frame_desc),
        ("绘图单位", unit_name),
        ("图层数量", f"{len(prof['layers'])} 个"),
        ("实体数量", f"{(prof.get('entity_expanded') or prof['entity_total']):,} 个"),
        ("审查日期", f"{now:%Y 年 %m 月 %d 日}"),
    ]
    _table(doc, ["项　目", "内　容"], info, widths=[3.2, 13.4], size=10)

    # ===== 二、审查结论 =====
    c = {"P0": 0, "P1": 0, "P2": 0}
    for i in issues:
        c[i["level"]] = c.get(i["level"], 0) + 1

    _heading(doc, "一、审查结论", 1)
    p = doc.add_paragraph()
    p.paragraph_format.space_after = Pt(6)
    r1 = p.add_run("审查结论：")
    _set_font(r1, "黑体", size=13, bold=True)
    if c["P0"] > 0:
        verdict, vcolor = "不通过，需修改后重新报审", LEVEL_COLOR["P0"]
    elif c["P1"] > 0:
        verdict, vcolor = "原则通过，建议按意见完善", LEVEL_COLOR["P1"]
    else:
        verdict, vcolor = "通过", RGBColor(0x00, 0x70, 0x30)
    r2 = p.add_run(verdict)
    _set_font(r2, "黑体", size=14, bold=True, color=vcolor)

    _para(doc, f"本次审查共提出意见 {len(issues)} 条，其中必须修改 {c['P0']} 条、"
               f"建议修改 {c['P1']} 条、提示 {c['P2']} 条。",
          size=11.5, space_after=8)

    if issues:
        cats = {}
        for i in issues:
            cats.setdefault(i["category"], {"P0": 0, "P1": 0, "P2": 0})
            cats[i["category"]][i["level"]] += 1
        rows = [[k, v["P0"] or "", v["P1"] or "", v["P2"] or "", sum(v.values())]
                for k, v in cats.items()]
        rows.append(["合计", c["P0"], c["P1"], c["P2"], len(issues)])
        t = _table(doc, ["问题类别", "必须修改", "建议修改", "提示", "小计"], rows,
                   widths=[6.4, 2.6, 2.6, 2.2, 2.2], size=10)
        for cell in t.rows[-1].cells:
            for pp in cell.paragraphs:
                for rr in pp.runs:
                    rr.font.bold = True
            _shade(cell, "F2F2F2")

    # ===== 三、审查意见 =====
    if issues:
        _heading(doc, "二、审查意见", 1)
        note = _para(doc, "按严重程度排列。「涉及对象」中的句柄可在 CAD 命令行执行 "
                          "（handent \"句柄\"）直接定位到对应图元。",
                     size=9.5, color=RGBColor(0x66, 0x66, 0x66), space_after=6)
        note.paragraph_format.keep_with_next = True
        note.paragraph_format.keep_together = True

        t = doc.add_table(rows=1, cols=5)
        t.style = "Table Grid"
        t.alignment = WD_TABLE_ALIGNMENT.CENTER
        t.autofit = False
        heads = ["序号", "类别", "审查意见", "整改要求", "程度"]
        widths = [1.2, 1.9, 8.1, 3.2, 2.2]
        for i, hh in enumerate(heads):
            _cell_text(t.rows[0].cells[i], hh, size=10, bold=True,
                       align=WD_ALIGN_PARAGRAPH.CENTER)
            _shade(t.rows[0].cells[i], "DCE6F1")
            for pp in t.rows[0].cells[i].paragraphs:
                pp.paragraph_format.keep_with_next = True
        _row_props(t.rows[0], header=True)

        for idx, it in enumerate(issues, 1):
            cells = t.add_row().cells
            _row_props(t.rows[-1])
            lvl = it["level"]
            _cell_text(cells[0], str(idx), size=10, align=WD_ALIGN_PARAGRAPH.CENTER)
            _cell_text(cells[1], it["category"], size=9.5)
            # 审查意见：标题 + 详情 + 涉及对象（限 6 条）
            lines = [(it["title"], True, LEVEL_COLOR.get(lvl)),
                     (it["detail"], False, None)]
            if it.get("items"):
                head = "、".join(str(x) for x in it["items"][:6])
                if len(it["items"]) > 6:
                    head += f" 等 {len(it['items'])} 项"
                lines.append((f"涉及对象：{head}", False, RGBColor(0x50, 0x50, 0x50)))
            _cell_lines(cells[2], lines, size=9.5)
            _cell_text(cells[3], it.get("suggestion", ""), size=9)
            _cell_text(cells[4], LEVEL_LABEL.get(lvl, lvl), size=9,
                       bold=True, align=WD_ALIGN_PARAGRAPH.CENTER,
                       color=LEVEL_COLOR.get(lvl))
            _shade(cells[4], LEVEL_FILL.get(lvl, "FFFFFF"))

        for i, w in enumerate(widths):
            t.columns[i].width = Cm(w)
        for r in t.rows:
            for i, w in enumerate(widths):
                r.cells[i].width = Cm(w)

    # ===== 上一版意见复核（修改稿才有）=====
    sec_no = 3
    if prev_compare:
        _heading(doc, "三、上一版意见复核", 1)
        pnote = _para(doc, f"对照上一版图纸（{prev_label or '上一版'}）核查意见落实情况，"
                           f"「本版实测」为自动核查结果，供复核参考。",
                      size=9.5, color=RGBColor(0x66, 0x66, 0x66), space_after=6)
        # 标题与说明若留在页尾、表格到了下一页，会出现「孤行标题」
        pnote.paragraph_format.keep_with_next = True
        rows = []
        for i, c in enumerate(prev_compare, 1):
            rows.append([str(i), c.get("opinion", ""), c.get("reply", ""),
                         c.get("finding", ""), c.get("verdict", "")])
        t = _table(doc, ["序号", "上一轮意见", "设计单位回复", "本版实测", "结论"],
                   rows, widths=[1.4, 3.2, 2.8, 6.0, 2.2], size=9)
        # 结论列按整改情况着色
        for ri, c in enumerate(prev_compare, 1):
            v = c.get("verdict", "")
            cell = t.rows[ri].cells[4]
            color = (RGBColor(0xC0, 0x00, 0x00) if "未见" in v
                     else RGBColor(0x1F, 0x6B, 0x3A) if "已" in v
                     else RGBColor(0x70, 0x70, 0x70))
            for para in cell.paragraphs:
                for run in para.runs:
                    run.font.color.rgb = color
                    run.font.bold = True
        _para(doc, "", size=6, space_after=4)
        sec_no = 4

    # ===== 审查依据 =====
    cn_num = {3: "三", 4: "四", 5: "五"}.get(sec_no, str(sec_no))
    _heading(doc, f"{cn_num}、审查依据", 1)
    meta = rules.get("_meta", {})
    _para(doc, f"主要依据：{meta.get('based_on', '')}", size=10.5, space_after=3)
    for ref in meta.get("references", []):
        _para(doc, f"· {ref}", size=10.5, indent_chars=1, space_after=2)

    enabled = [r for r in rules.get("rules", []) if r.get("enabled", True)]
    _para(doc, "", size=6, space_after=4)
    _para(doc, f"本次共执行 {len(enabled)} 项审查要点，明细如下：",
          size=10.5, space_after=5)
    rule_rows = [[r.get("id", ""), r.get("category", ""), r.get("title", ""),
                  LEVEL_LABEL.get(r.get("level"), r.get("level"))] for r in enabled]
    _table(doc, ["编号", "类别", "审查要点", "程度"], rule_rows,
           widths=[2.4, 2.4, 9.8, 2.0], size=9)

    # ===== 签署 =====
    doc.add_paragraph()
    _table(doc, ["审查人", "复核人", "审查日期"],
           [[reviewer or "　　　　　", "　　　　　", f"{now:%Y-%m-%d}"]],
           widths=[5.3, 5.3, 5.4], size=10)
    _para(doc, "", size=6, space_after=2)
    _para(doc, "说明：本意见由 CAD 图纸自动审查系统依据上述管理要求与规范生成，"
               "仅覆盖可量化、可自动判别的条目；管线碰撞、节点做法、竖向衔接等需专业判断的内容，"
               "仍需人工复核。",
          size=9, color=RGBColor(0x80, 0x80, 0x80))

    # ===== 附件：整改条目清单（便于直接转交设计人逐条回复）=====
    if issues:
        doc.add_page_break()
        _heading(doc, "附件　整改条目清单", 1)
        _para(doc, "按条目逐项整改，整改完成后填写回复意见并回传。",
              size=9.5, color=RGBColor(0x66, 0x66, 0x66), space_after=8)

        for idx, it in enumerate(issues, 1):
            lvl = it["level"]
            p = doc.add_paragraph()
            pf = p.paragraph_format
            pf.space_before = Pt(4)
            pf.space_after = Pt(2)
            pf.line_spacing = 1.45
            pf.left_indent = Cm(0.85)
            pf.first_line_indent = Cm(-0.85)
            r0 = p.add_run(f"{idx}. ")
            _set_font(r0, "宋体", size=10.5, bold=True)
            r1 = p.add_run(f"[{LEVEL_LABEL.get(lvl, lvl)}] ")
            _set_font(r1, "黑体", size=10.5, bold=True, color=LEVEL_COLOR.get(lvl))
            r2 = p.add_run(it["title"])
            _set_font(r2, "宋体", size=10.5, bold=True)
            brief = (it.get("suggestion") or "").strip()
            if brief:
                r3 = p.add_run(f"　{brief}")
                _set_font(r3, "宋体", size=10.5)

        _para(doc, "", size=6, space_after=6)
        n_p0 = sum(1 for x in issues if x.get("level") == "P0")
        _table(doc, ["审查意见条数", "设计单位回复", "回复日期"],
               [[f"共 {len(issues)} 条（必须修改 {n_p0} 条）", "", ""]],
               widths=[5.6, 6.4, 4.6], size=10)

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    doc.save(out_path)
    return out_path


if __name__ == "__main__":
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from profile import extract
    from checker import load_rules, run_checks

    base = os.path.dirname(os.path.abspath(__file__))
    dxf = sys.argv[1] if len(sys.argv) > 1 else r"D:\cad-review\out\_t1.dxf"
    rules = load_rules(os.path.join(base, "rules.json"))
    prof = extract(dxf)
    issues = run_checks(prof, rules)
    out = os.path.join(r"D:\cad-review\out", "report_test.docx")
    build_report(prof, issues, rules, out, reviewer="自动审查")
    print("已生成:", out, "| 问题数:", len(issues))
