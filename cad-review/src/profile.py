# -*- coding: utf-8 -*-
"""
DWG/DXF 图纸特征抽取

把一张图纸"解剖"成结构化字典，供规则引擎判定。
所有字段都做了容错，单条异常不影响整体。
"""
from __future__ import annotations

import os
import re
from collections import Counter, defaultdict

import ezdxf
from ezdxf import bbox


# ---------- 工具 ----------

def _safe(fn, default=None):
    try:
        return fn()
    except Exception:  # noqa: BLE001
        return default


def _get_header(doc, name, default=None):
    try:
        return doc.header.get(name, default)
    except Exception:  # noqa: BLE001
        return default


def _ent_text(e):
    """取实体文字内容"""
    t = e.dxftype()
    try:
        if t == "TEXT":
            return e.dxf.text or ""
        if t == "MTEXT":
            return e.plain_text() if hasattr(e, "plain_text") else (e.text or "")
        if t == "ATTRIB":
            return e.dxf.text or ""
        if t == "DIMENSION":
            return e.dxf.get("text", "") or ""
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _iter_all(layout):
    """遍历布局内所有实体（含块内嵌套展开）"""
    for e in layout:
        yield e


def collect_block_texts(doc, msp, max_depth=6):
    """
    递归提取块内文字。

    很多图纸把整张图打成一个块（顶层只有 1 个 INSERT），
    不展开的话文字、标题栏全部漏掉。
    同名块只提取一次，避免多次引用导致重复计数。
    """
    out = []
    seen_blocks = set()

    def walk(entities, depth, path):
        if depth > max_depth:
            return
        for e in entities:
            t = _safe(lambda: e.dxftype(), "")
            if t in ("TEXT", "MTEXT"):
                content = _ent_text(e)
                if content.strip():
                    h = _safe(lambda: e.dxf.height if t == "TEXT" else e.dxf.char_height, 0)
                    out.append({
                        "type": t, "text": content,
                        "height": round(float(h), 2) if h else 0,
                        "x": 0, "y": 0,
                        "style": _safe(lambda: e.dxf.style, ""),
                        "layer": _safe(lambda: e.dxf.layer, "0"),
                        "handle": _safe(lambda: e.dxf.handle, ""),
                        "in_block": path,
                    })
            elif t == "ATTDEF":
                content = _safe(lambda: e.dxf.text, "") or ""
                if content.strip():
                    out.append({
                        "type": "ATTDEF", "text": content,
                        "height": round(float(_safe(lambda: e.dxf.height, 0)), 2),
                        "x": 0, "y": 0,
                        "style": _safe(lambda: e.dxf.style, ""),
                        "layer": _safe(lambda: e.dxf.layer, "0"),
                        "handle": _safe(lambda: e.dxf.handle, ""),
                        "in_block": path,
                    })
            elif t == "INSERT":
                name = _safe(lambda: e.dxf.name, "") or ""
                if not name or name in seen_blocks:
                    continue
                seen_blocks.add(name)
                blk = _safe(lambda: doc.blocks.get(name), None)
                if blk is not None:
                    walk(blk, depth + 1, path + "/" + name)

    walk(msp, 0, "")
    return out


def count_expanded(msp, doc, max_depth=3):
    """估算展开块后的实体总数（按块定义实体数 × 引用次数）"""
    total = 0
    for e in msp:
        total += 1
        if _safe(lambda: e.dxftype(), "") == "INSERT":
            name = _safe(lambda: e.dxf.name, "") or ""
            blk = _safe(lambda: doc.blocks.get(name), None)
            if blk is not None:
                total += len(blk)
    return total


def _rect_of(e):
    """尝试取实体的包围盒 (xmin,ymin,xmax,ymax)"""
    try:
        bb = bbox.extents([e], fast=True)
        if not bb.has_data:
            return None
        return (bb.extmin.x, bb.extmin.y, bb.extmax.x, bb.extmax.y)
    except Exception:  # noqa: BLE001
        return None


# ---------- 图框识别 ----------

# 注意：a0~a4 必须带词边界，否则会把匿名块 A$C70AA1BC9 里的 "a1" 当成 A1 图幅
FRAME_BLOCK_HINT = re.compile(
    r"图框|图签|会签|标题栏|边框|frame|border|title|titleblock|tk|yct|"
    r"(?<![a-z0-9])a[0-4](?![a-z0-9])|\d{3,5}[-x×]\d{3,5}",
    re.IGNORECASE,
)
# 强特征：块名直接写明这是图框或是图幅尺寸编码（yct-1189-841…），
# 这类块即使重复插入多次也仍然可信（多图幅拼接时每张图各插一个）
STRONG_FRAME_HINT = re.compile(r"图框|图签|tk|yct|\d{3,5}[-x×]\d{3,5}", re.IGNORECASE)
# 标题栏/图签内容关键词：用于判断一个块到底是不是图框
TITLE_HINT = re.compile(
    r"图名|图纸名称|工程名称|项目名称|图号|工程编号|设计|制图|校核|校对|审核|审定|批准|日期|比例|会签",
)
# 出图/打印图层也常用来放图框
FRAME_LAYER_HINT = re.compile(r"图框|图签|内框|外框|边框|title|frame|出图|打印|plot|yichu", re.IGNORECASE)

_STD_PAPER = {"A0": (1189, 841), "A1": (841, 594), "A2": (594, 420),
              "A3": (420, 297), "A4": (297, 210)}


def _paper_from_block_name(name):
    """
    从块名解析图幅。很多图框库把尺寸写进块名，如
    'yct-1189-841-118900-84100-100-0.0'（1189×841 → A0）。
    这类块实际按出图比例缩放插入，包围盒量出来不是标准尺寸，
    只能靠块名判断，否则会误判为「图幅非标准」。
    """
    for m in re.finditer(r"(\d{3,5})[-x×](\d{3,5})", name or ""):
        a, b = int(m.group(1)), int(m.group(2))
        for k in (1, 2, 5, 10, 20, 25, 50, 100, 200, 500, 1000):
            aa, bb = a / k, b / k
            for pn, (pw, ph) in _STD_PAPER.items():
                if (abs(aa - pw) <= 2 and abs(bb - ph) <= 2) or \
                   (abs(aa - ph) <= 2 and abs(bb - pw) <= 2):
                    return pn, k
    return None, 1


def _line_rects(msp, min_edge=150.0):
    """
    识别由 4 条独立 LINE 围成的图框。
    做法：图框的四条边通常足够长，先按长度筛出长线段，
    再用「两条等高线 + 两条等距垂线」两两组合成候选矩形。
    """
    h = {}   # y -> list[(x1,x2)]
    v = {}   # x -> list[(y1,y2)]
    try:
        for e in msp:
            if e.dxftype() != "LINE":
                continue
            s, t = e.dxf.start, e.dxf.end
            dx, dy = abs(t.x - s.x), abs(t.y - s.y)
            if dy < 1e-6 and dx >= min_edge:
                h.setdefault(round(s.y, 2), []).append((min(s.x, t.x), max(s.x, t.x)))
            elif dx < 1e-6 and dy >= min_edge:
                v.setdefault(round(s.x, 2), []).append((min(s.y, t.y), max(s.y, t.y)))
    except Exception:  # noqa: BLE001
        return []

    ys = sorted(h)
    xs = sorted(v)
    if len(ys) < 2 or len(xs) < 2:
        return []
    # 限制组合规模，避免大图纸爆炸
    ys, xs = ys[:120], xs[:120]

    out = []
    for i, y0 in enumerate(ys):
        for y1 in ys[i + 1:]:
            height = y1 - y0
            if height < min_edge:
                continue
            for j, x0 in enumerate(xs):
                for x1 in xs[j + 1:]:
                    width = x1 - x0
                    if width < min_edge:
                        continue
                    # 四条边都必须有对应线段覆盖
                    def covered(segs, a, b, tol=2.0):
                        return any(s0 - tol <= a and s1 + tol >= b for s0, s1 in segs)
                    if (covered(h.get(y0, []), x0, x1) and covered(h.get(y1, []), x0, x1)
                            and covered(v.get(x0, []), y0, y1) and covered(v.get(x1, []), y0, y1)):
                        out.append((x0, y0, x1, y1))
                        if len(out) >= 40:
                            return out
    return out


def detect_paper_frames(doc):
    """
    在布局（图纸空间）里找图框。
    不少图纸把图框放在布局中配合视口出图，只查模型空间会误判为「无图框」。
    布局坐标即纸面毫米，可直接与标准图幅比对；图框既可能是块，也可能是多段线/直线。
    """
    out = []
    std = {"A0": (1189, 841), "A1": (841, 594), "A2": (594, 420),
           "A3": (420, 297), "A4": (297, 210)}

    def match_paper(w, h, tol=0.04, hint_name=""):
        """
        返回 (图幅名, 缩放因子)。
        注意：A0~A4 同为 1:√2 比例，同一尺寸可匹配多个图幅，只有缩放不同，
        因此优先从块名/图层名里读图幅标识（如 “A2”），否则取误差最小者。
        """
        m = re.search(r"(?:^|[^A-Za-z0-9])?A([0-4])(?![0-9])", hint_name or "", re.IGNORECASE)
        hint = f"A{m.group(1)}" if m else None
        best = (None, 1, 1e9)
        for k in (1, 2, 5, 10, 20, 25, 30, 50, 60, 100, 150, 200, 250, 300, 500, 1000):
            for name, (sw, sh) in std.items():
                if hint and name != hint:
                    continue
                for a, b in ((sw, sh), (sh, sw)):
                    e1 = abs(w / k - a) / a
                    e2 = abs(h / k - b) / b
                    if e1 <= tol and e2 <= tol:
                        err = e1 + e2
                        if err < best[2]:
                            best = (name, k, err)
        return best[0], best[1]

    for lay in doc.layouts:
        if lay.is_modelspace:
            continue
        ents = _safe(lambda: list(lay), []) or []
        for e in ents:
            t = _safe(lambda: e.dxftype(), "")
            if t not in ("LWPOLYLINE", "POLYLINE", "LINE", "INSERT"):
                continue
            if t in ("LWPOLYLINE", "POLYLINE") and not _safe(lambda: e.closed, False):
                continue
            r = _rect_of(e)
            if r is None:
                continue
            w, h = r[2] - r[0], r[3] - r[1]
            if w <= 0 or h <= 0:
                continue
            hint_name = f"{lay.name} {_safe(lambda: e.dxf.name, '') if t == 'INSERT' else ''}"
            paper, k = match_paper(w, h, hint_name=hint_name)
            if paper is None:
                continue
            name = lay.name
            if t == "INSERT":
                name = f"{lay.name}·{_safe(lambda: e.dxf.name, '图框')}"
            out.append({
                "kind": "paper", "name": name,
                "width": w / k, "height": h / k,
                "scale": k,
                "handle": _safe(lambda: e.dxf.handle, ""),
                "layer": _safe(lambda: e.dxf.layer, ""),
                "bbox": (r[0] / k, r[1] / k, r[2] / k, r[3] / k),
                "coverage": 1.0,
                "space": "paper", "paper": paper,
            })
            break  # 每个布局取一个即可
    return out


def _is_anon_name(name: str) -> bool:
    """匿名块（A$Cxxxx / *U12）是 CAD 复制粘贴自动生成的，不可能是图框块"""
    return (not name) or name.startswith("*") or "$" in name


def _block_has_title(doc, name, depth=0):
    """块内（递归）是否含标题栏/图签类文字"""
    if depth > 3:
        return False
    blk = _safe(lambda: doc.blocks.get(name), None)
    if blk is None:
        return False
    for e in blk:
        t = _safe(lambda: e.dxftype(), "")
        if t in ("TEXT", "MTEXT", "ATTDEF"):
            if TITLE_HINT.search(_ent_text(e) or ""):
                return True
        elif t == "INSERT" and depth < 3:
            if _block_has_title(doc, _safe(lambda: e.dxf.name, "") or "", depth + 1):
                return True
    return False


def detect_frames(doc, ent_centers=None):
    """
    识别图框：图框的本质特征是「框住绝大多数图形」，
    而不是「面积最大的矩形」—— 大型构筑物轮廓往往比图框还大。
    因此按实体覆盖率筛选候选。

    三种典型场景要分别对待：
      1. 单图幅：一个图框覆盖全图，覆盖率接近 1；
      2. 多图幅拼接：一张模型空间里并排 5~10 张图，每框只覆盖 1/n 实体，
         覆盖率必然很低，需靠「同尺寸成套」特征识别；
      3. 建筑底图块：住宅楼栋/户型块也被块包围盒填满（coverage=1），
         但它们是重复插入的构件，不是图框，必须排除。
    """
    msp = doc.modelspace()
    cands = []
    ins_count = {}
    for e in msp:
        if e.dxftype() == "INSERT":
            n = _safe(lambda: e.dxf.name, "") or ""
            ins_count[n] = ins_count.get(n, 0) + 1

    # 1. 命名图框块（可信度高，但要做匿名块与重复构件块过滤）
    for e in msp:
        if e.dxftype() != "INSERT":
            continue
        name = _safe(lambda: e.dxf.name, "") or ""
        if _is_anon_name(name):
            continue
        if not FRAME_BLOCK_HINT.search(name):
            continue
        # 同名块重复插入，且块名没有强图框特征、块内也没有标题栏文字
        # → 构件/楼栋块，不是图框
        strong = bool(STRONG_FRAME_HINT.search(name))
        if (ins_count.get(name, 0) > 1 and not strong
                and not _block_has_title(doc, name)):
            continue
        r = _rect_of(e)
        if r:
            paper, pk = _paper_from_block_name(name)
            cands.append({
                "kind": "block", "name": name,
                "width": r[2] - r[0], "height": r[3] - r[1],
                "handle": _safe(lambda: e.dxf.handle, ""),
                "layer": _safe(lambda: e.dxf.layer, ""),
                "bbox": r, "score": 1.0,
                "paper": paper, "paper_from_name": bool(paper),
            })

    # 2. 闭合多段线（含圆角图框，故不限制顶点数）
    for e in msp:
        if e.dxftype() not in ("LWPOLYLINE", "POLYLINE"):
            continue
        if not _safe(lambda: e.closed, False):
            continue
        r = _rect_of(e)
        if r is None:
            continue
        w, h = r[2] - r[0], r[3] - r[1]
        if w <= 0 or h <= 0:
            continue
        lay = _safe(lambda: e.dxf.layer, "") or ""
        cands.append({
            "kind": "polyline", "name": "闭合矩形",
            "width": w, "height": h,
            "handle": _safe(lambda: e.dxf.handle, ""),
            "layer": lay,
            "bbox": r, "score": 0.0,
            # 画在「图框」图层上的矩形，可信度远高于普通矩形
            "layer_hint": bool(FRAME_LAYER_HINT.search(lay)),
        })

    # 3. 四条直线围成的矩形
    for r in _line_rects(msp):
        cands.append({
            "kind": "polyline", "name": "直线围合图框",
            "width": r[2] - r[0], "height": r[3] - r[1],
            "handle": "", "layer": "",
            "bbox": r, "score": 0.0, "layer_hint": False,
        })

    if not cands:
        return []

    # 4. 成套图框识别：同尺寸矩形出现 ≥2 次 → 多图幅拼接
    def _fp(c, step=8.0):
        return (round(c["width"] / step), round(c["height"] / step))

    fp_count = {}
    for c in cands:
        if c["kind"] != "block":
            fp_count[_fp(c)] = fp_count.get(_fp(c), 0) + 1
    for c in cands:
        if c["kind"] != "block":
            c["dup_size"] = fp_count.get(_fp(c), 1)

    # 文字坐标（判断框内是否真有图名图签）
    tpts = []
    for e in msp:
        if _safe(lambda: e.dxftype(), "") in ("TEXT", "MTEXT"):
            p = _safe(lambda: e.dxf.insert, None)
            if p is not None:
                tpts.append((p.x, p.y))

    def _texts_in(b, pad=2.0):
        x0, y0, x1, y1 = b[0] - pad, b[1] - pad, b[2] + pad, b[3] + pad
        return sum(1 for px, py in tpts if x0 <= px <= x1 and y0 <= py <= y1)

    # 5. 计算覆盖率
    pts = ent_centers or []
    n = len(pts)
    for c in cands:
        if c["kind"] == "block":
            continue
        if n == 0:
            c["score"] = 0.0
            continue
        x0, y0, x1, y1 = c["bbox"]
        # 允许 2% 外扩，容忍压边的图框线
        pad_x = (x1 - x0) * 0.02
        pad_y = (y1 - y0) * 0.02
        x0, y0, x1, y1 = x0 - pad_x, y0 - pad_y, x1 + pad_x, y1 + pad_y
        inside = 0
        for px, py in pts:
            if x0 <= px <= x1 and y0 <= py <= y1:
                inside += 1
        c["score"] = inside / n

    # 6. 筛选：块直接入选；矩形需覆盖率达标，且不被已选图框包含
    cands.sort(key=lambda c: (-(1 if c["kind"] == "block" else 0),
                              -(1 if c.get("layer_hint") else 0),
                              -c["score"],
                              -(c["width"] * c["height"])))
    picked = []
    for c in cands:
        if c["kind"] == "polyline":
            need = 0.15 if c.get("layer_hint") else 0.5
            area = c["width"] * c["height"]
            ratio = c["width"] / c["height"] if c["height"] else 0
            # 多图幅拼接：同尺寸矩形成组出现、面积不小于 A4、长宽比接近 A 系列、
            # 框内确有文字（图名/图签）→ 放宽覆盖率要求
            if (c.get("dup_size", 1) >= 2 and area >= 0.8 * 297 * 210
                    and 1.15 <= ratio <= 1.75):
                tc = _texts_in(c["bbox"])
                if tc >= 5:
                    need = 0.03
                    c["multi_sheet"] = True
            if c["score"] < need:
                continue
            if area < 0.5 * 297 * 210 and not c.get("layer_hint"):
                continue
        contained = False
        for p in picked:
            b1, b2 = c["bbox"], p["bbox"]
            if (b1[0] >= b2[0] - 1 and b1[1] >= b2[1] - 1
                    and b1[2] <= b2[2] + 1 and b1[3] <= b2[3] + 1):
                contained = True
                break
            # 图框块内部画了外框线时，矩形与块几乎重合，算同一个图框
            if p["kind"] == "block" and c["kind"] != "block":
                dxc = abs((b1[0] + b1[2]) - (b2[0] + b2[2])) / 2
                dyc = abs((b1[1] + b1[3]) - (b2[1] + b2[3])) / 2
                if dxc < 0.04 * p["width"] and dyc < 0.04 * p["height"]:
                    contained = True
                    break
        if contained:
            continue
        picked.append(c)
        if len(picked) >= 12:
            break

    # 回填覆盖率供报告展示
    for p in picked:
        p["coverage"] = round(p["score"], 3)
    return picked



# ---------- 主抽取 ----------

def extract(dxf_path: str, deep_text: bool = True) -> dict:
    t0 = __import__("time").time()
    doc = ezdxf.readfile(dxf_path)
    msp = doc.modelspace()

    prof = {}
    prof["file"] = {
        "path": os.path.abspath(dxf_path),
        "name": os.path.basename(dxf_path),
        "size_kb": round(os.path.getsize(dxf_path) / 1024, 1),
        "dxf_version": doc.dxfversion,
        "encoding": _safe(lambda: doc.encoding, ""),
    }

    # ---- 头变量 ----
    insunits = _get_header(doc, "$INSUNITS", 0)
    unit_map = {0: "无单位", 1: "英寸", 2: "英尺", 4: "毫米", 5: "厘米", 6: "米"}
    prof["header"] = {
        "INSUNITS": insunits,
        "INSUNITS_NAME": unit_map.get(insunits, f"其他({insunits})"),
        "LTSCALE": _get_header(doc, "$LTSCALE", 1.0),
        "CELTSCALE": _get_header(doc, "$CELTSCALE", 1.0),
        "DIMSCALE": _get_header(doc, "$DIMSCALE", 1.0),
        "MEASUREMENT": _get_header(doc, "$MEASUREMENT", 1),
        "CLAYER": _get_header(doc, "$CLAYER", "0"),
        "TEXTSTYLE": _get_header(doc, "$TEXTSTYLE", "Standard"),
        "DIMSTYLE": _get_header(doc, "$DIMSTYLE", "Standard"),
        "EXTMIN": _safe(lambda: tuple(doc.header["$EXTMIN"])[:2], None),
        "EXTMAX": _safe(lambda: tuple(doc.header["$EXTMAX"])[:2], None),
        "PDMODE": _get_header(doc, "$PDMODE", 0),
        "PSTYLE": _safe(lambda: doc.header["$PSTYLEMODE"], None),
    }

    # ---- 图层 ----
    layers = []
    for lay in doc.layers:
        layers.append({
            "name": lay.dxf.name,
            "color": _safe(lambda: lay.dxf.color, None),
            "linetype": _safe(lambda: lay.dxf.linetype, ""),
            "lineweight": _safe(lambda: lay.dxf.lineweight, -3),
            "off": _safe(lambda: lay.is_off(), False),
            "frozen": _safe(lambda: lay.is_frozen(), False),
            "locked": _safe(lambda: lay.is_locked(), False),
            "plot": _safe(lambda: lay.dxf.plot, 1),
            "true_color": _safe(lambda: lay.dxf.hasattr("true_color"), False),
        })
    prof["layers"] = layers

    # ---- 块 ----
    blocks, xrefs = [], []
    for blk in doc.blocks:
        bname = blk.name
        if bname.startswith("*"):
            continue
        is_xref = False
        try:
            is_xref = bool(blk.block.dxf.get("flags", 0) & 4)
        except Exception:  # noqa: BLE001
            pass
        if is_xref:
            xrefs.append(bname)
        else:
            blocks.append({"name": bname, "entity_count": len(blk)})
    prof["blocks"] = blocks
    prof["xrefs"] = xrefs

    # ---- 实体统计 ----
    type_counter = Counter()
    layer_counter = Counter()
    layer_entities = defaultdict(list)
    texts = []
    total = 0

    for e in msp:
        total += 1
        t = e.dxftype()
        type_counter[t] += 1
        lay = _safe(lambda: e.dxf.layer, "0") or "0"
        layer_counter[lay] += 1

        if deep_text and t in ("TEXT", "MTEXT", "INSERT"):
            if t in ("TEXT", "MTEXT"):
                content = _ent_text(e)
                if content.strip():
                    h = _safe(lambda: e.dxf.height if t == "TEXT" else e.dxf.char_height, 0)
                    ins = _safe(lambda: tuple(e.dxf.insert)[:2], (0, 0))
                    style = _safe(lambda: e.dxf.style, "")
                    texts.append({
                        "type": t,
                        "text": content,
                        "height": round(float(h), 2) if h else 0,
                        "x": round(float(ins[0]), 2),
                        "y": round(float(ins[1]), 2),
                        "style": style,
                        "layer": lay,
                        "color": _safe(lambda: e.dxf.color, 256),
                        "handle": _safe(lambda: e.dxf.handle, ""),
                    })
            else:
                # 块参照里的属性文字
                for attr in _safe(lambda: list(e.attribs), []) or []:
                    content = _ent_text(attr)
                    if content.strip():
                        texts.append({
                            "type": "ATTRIB",
                            "text": content,
                            "height": round(float(_safe(lambda: attr.dxf.height, 0)), 2),
                            "x": 0, "y": 0,
                            "style": _safe(lambda: attr.dxf.style, ""),
                            "layer": lay,
                            "handle": _safe(lambda: attr.dxf.handle, ""),
                        })

    # 块内文字（整图打成一个块的情况很常见，不展开会漏掉标题栏）
    block_text_count = 0
    if deep_text:
        extra = collect_block_texts(doc, msp)
        block_text_count = len(extra)
        texts.extend(extra)

    prof["entity_total"] = total
    prof["entity_expanded"] = count_expanded(msp, doc) if total else total
    prof["block_text_count"] = block_text_count
    prof["entity_types"] = dict(type_counter)
    prof["layer_entity_count"] = dict(layer_counter)
    prof["texts"] = texts

    # ---- 实体几何索引（供图框外图形、重复图元判定）----
    ent_index = []
    sig_counter = Counter()
    MAX_IDX = 80000
    for e in msp:
        if len(ent_index) >= MAX_IDX:
            break
        t = e.dxftype()
        r = _rect_of(e)
        if r is None:
            continue
        rr = tuple(round(v, 2) for v in r)
        lay = _safe(lambda: e.dxf.layer, "0") or "0"
        ent_index.append({
            "h": _safe(lambda: e.dxf.handle, ""),
            "t": t,
            "l": lay,
            "b": rr,
        })
        sig = (t, lay, rr[0], rr[1], rr[2], rr[3])
        sig_counter[sig] += 1

    prof["ent_index"] = ent_index
    prof["ent_index_truncated"] = len(ent_index) >= MAX_IDX

    dups = [{"sig": list(k), "count": v} for k, v in sig_counter.items() if v > 1]
    dups.sort(key=lambda d: -d["count"])
    prof["duplicates"] = dups[:200]
    prof["duplicate_groups"] = len(dups)

    # ---- 图框（用实体中心点算覆盖率）----
    centers = [((e["b"][0] + e["b"][2]) / 2, (e["b"][1] + e["b"][3]) / 2) for e in ent_index]
    prof["frames"] = detect_frames(doc, centers)
    prof["paper_frames"] = detect_paper_frames(doc)

    # ---- 布局 ----
    layouts = []
    for lay in doc.layouts:
        layouts.append({
            "name": lay.name,
            "entity_count": _safe(lambda: len(lay), 0),
            "is_modelspace": lay.is_modelspace,
        })
    prof["layouts"] = layouts

    # ---- 文字样式的字体 ----
    text_styles = []
    for st in doc.styles:
        text_styles.append({
            "name": st.dxf.name,
            "font": _safe(lambda: st.dxf.font, ""),
            "bigfont": _safe(lambda: st.dxf.bigfont, ""),
        })
    prof["text_styles"] = text_styles

    # ---- 线型 ----
    prof["linetypes"] = [_safe(lambda: lt.dxf.name, "") for lt in doc.linetypes]

    prof["extract_seconds"] = round(__import__("time").time() - t0, 2)
    return prof


if __name__ == "__main__":
    import json
    import sys
    p = sys.argv[1] if len(sys.argv) > 1 else r"D:\cad-review\out\_probe.dxf"
    pr = extract(p)
    pr2 = dict(pr)
    pr2["texts"] = pr2["texts"][:20]
    print(json.dumps(pr2, ensure_ascii=False, indent=2, default=str)[:4000])
