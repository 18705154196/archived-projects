# -*- coding: utf-8 -*-
"""
CAD 图纸审查引擎

输入：profile（图纸特征字典）+ rules（规则配置）
输出：Issue 列表

设计原则：
- 每条规则独立、可关；参数全在 rules.json 里，改规则不用改代码
- 判定器只依赖 profile，不重复读图，保证大图纸性能
- 每条问题都带「定位信息」，便于在 CAD 里回查
"""
from __future__ import annotations

import json
import os
import re

LEVEL_ORDER = {"P0": 0, "P1": 1, "P2": 2}


def _issue(rule, level, category, title, detail, items=None, suggestion=None):
    return {
        "rule_id": rule.get("id", ""),
        "level": level or rule.get("level", "P1"),
        "category": category or rule.get("category", ""),
        "title": title,
        "detail": detail,
        "basis": rule.get("basis", ""),
        "suggestion": suggestion or rule.get("suggestion", ""),
        "items": items or [],
    }


# ---------------- 各判定器 ----------------

def chk_insunits(prof, params):
    rule = params["_rule"]
    got = prof["header"].get("INSUNITS", 0)
    expect = params.get("expect", 4)
    allow = params.get("allow", [])
    if got == expect or got in allow:
        return []
    return [_issue(rule, None, None,
                   f"图纸单位为「{prof['header'].get('INSUNITS_NAME')}」，建议为「{params.get('expect_name','毫米')}」",
                   f"当前 INSUNITS = {got}，请核对绘图单位与出图比例是否匹配")]


# ---------------- 管线图层规范（管理要求 三.1） ----------------

def _spec_pipes(params):
    return params.get("_layer_spec", {}).get("管线", []) or []


def _layer_map(prof):
    return {l["name"].lower(): l for l in prof["layers"]}


def _active_layers(prof):
    return {k.lower() for k, v in prof["layer_entity_count"].items() if v > 0}


def chk_pipe_layer_exists(prof, params):
    rule = params["_rule"]
    spec = _spec_pipes(params)
    if not spec:
        return []
    lm = _layer_map(prof)
    active = _active_layers(prof)
    present = []
    for s in spec:
        name = s["图层"].lower()
        if name in lm and name in active:
            present.append(s)

    # 规定图层一个都没有时，先看是不是「画了管线但没用规定命名」
    if not present:
        suspects = [l["name"] for l in prof["layers"]
                    if LINE_HINT.search(l["name"])
                    and prof["layer_entity_count"].get(l["name"], 0) > 0
                    and l["name"].lower() not in ("0", "defpoints")]
        if suspects:
            return [_issue(rule, "P1",
                           None,
                           f"管线图层未采用规定的分层名称（发现 {len(suspects)} 个管线相关图层）",
                           "管理要求 三.1 规定各类专业管线应按 JS/js/jsx/M/mz/md/DL/dl/pd/ld/Y/y/W/w/T/t 分层绘制",
                           items=[f"现有管线类图层：{'、'.join(suspects[:15])}",
                                  "规定图层：JS、js、jsx、M、mz、md、DL、dl、pd、ld、Y、y、W、w、T、t"])]

    if len(present) < params.get("min_categories", 5):
        missing = [f"{s['类别']}（{s['图层']}）" for s in spec if s not in present]
        return [_issue(rule, None, None,
                       f"仅找到 {len(present)} 个规定的专业管线图层，分层不完整",
                       "管理要求 三.1 规定各类专业管线应分层绘制",
                       items=[f"已具备：{'、'.join(s['类别'] for s in present)}",
                              f"缺失：{'、'.join(missing[:20])}"])]
    return []


def chk_pipe_layer_color(prof, params):
    rule = params["_rule"]
    spec = _spec_pipes(params)
    lm = _layer_map(prof)
    active = _active_layers(prof)
    bad = []
    for s in spec:
        name = s["图层"].lower()
        if name not in lm or name not in active:
            continue
        actual = lm[name].get("color")
        if actual != s["颜色"]:
            bad.append(f"{s['图层']}（{s['类别']}）应为{s['色名']}索引色{s['颜色']}，"
                       f"实际为索引色{actual}")
    if bad:
        return [_issue(rule, None, None,
                       f"{len(bad)} 个管线图层颜色不符合规定",
                       "管线颜色应按图层表采用对应索引颜色，确保各专业区分清晰",
                       items=bad)]
    return []


LINE_HINT = re.compile(
    r"^(js|jsx|js\d|m|mz|md|dl|pd|ld|y|w|t)$|管线|管道|给水|燃气|电力|供电|雨水|污水|通信|电缆|PIPE", re.IGNORECASE
)


def chk_pipe_layer_lineweight(prof, params):
    rule = params["_rule"]
    spec = _spec_pipes(params)
    want = params.get("_layer_spec", {}).get("线宽", 0.3)
    want_lw = int(round(want * 100))  # DXF 线宽单位 1/100 mm
    lm = _layer_map(prof)
    bad = []
    for s in spec:
        name = s["图层"].lower()
        if name not in lm:
            continue
        lw = lm[name].get("lineweight")
        if lw != want_lw:
            bad.append(f"{s['图层']}（{s['类别']}）应为 {want}mm，"
                       f"实际 {('默认' if lw == -3 else f'{lw/100:.2f}mm')}")
    if bad:
        return [_issue(rule, None, None,
                       f"{len(bad)} 个管线图层线宽不符合规定",
                       f"各类管线线宽统一为 {want}mm", items=bad)]
    return []


def chk_pipe_layer_naming(prof, params):
    rule = params["_rule"]
    spec_names = {s["图层"].lower() for s in _spec_pipes(params)}
    if not spec_names:
        return []
    # 已有规定图层时（即 LAY-01 未报告"未采用规定命名"），本规则只补充混用命名的情况，
    # 避免两条规则重复描述同一个问题
    lm = _layer_map(prof)
    active = _active_layers(prof)
    if not any(n in lm and n in active for n in spec_names):
        return []
    suspect = []
    for l in prof["layers"]:
        n = l["name"]
        nl = n.lower()
        if nl in spec_names or nl in ("0", "defpoints"):
            continue
        if LINE_HINT.search(n) and prof["layer_entity_count"].get(n, 0) > 0:
            suspect.append(f"{n}（{prof['layer_entity_count'].get(n,0)} 个实体）")
    if suspect:
        return [_issue(rule, None, None,
                       f"{len(suspect)} 个管线相关图层未使用规定名称（与规定图层混用）",
                       "建议统一采用规定图层名（JS/js/jsx/M/mz/md/DL/dl/pd/ld/Y/y/W/w/T/t），"
                       "便于图层管理、专业识别与自动审查",
                       items=suspect[:30])]
    return []


def chk_text_style_standard(prof, params):
    rule = params["_rule"]
    want = params.get("_layer_spec", {}).get("文字样式要求", "Standard")
    used = {}
    for t in prof.get("texts", []):
        st = (t.get("style") or "").strip()
        if not st:
            continue
        used[st] = used.get(st, 0) + 1
    if not used:
        return []
    bad = {k: v for k, v in used.items() if k.lower() != want.lower()}
    if bad:
        total = sum(used.values())
        n = sum(bad.values())
        detail = "、".join(f"{k}({v}处)" for k, v in sorted(bad.items(), key=lambda x: -x[1])[:10])
        return [_issue(rule, None, None,
                       f"{n}/{total} 处文字未使用 {want} 样式",
                       f"管理要求 三.2：文字样式应选用 {want}。当前使用：{detail}")]
    return []


# ---------------- 管线内容完整性 ----------------

def chk_text_color_uniform(prof, params):
    """
    管线标注颜色应统一：同一图层上的文字应使用该图层的颜色（随层），
    或全图统一采用一套专业色，不能同层多种颜色混用。
    """
    rule = params["_rule"]
    min_per_layer = params.get("min_texts_per_layer", 8)
    max_colors = params.get("max_colors", 2)

    lm = {l["name"].lower(): l.get("color") for l in prof.get("layers", [])}
    by_layer = {}
    for t in prof.get("texts", []):
        lay = (t.get("layer") or "").strip()
        if not lay or lay.lower() in ("0", "defpoints"):
            continue
        c = t.get("color", 256)
        # 256 = BYLAYER（随层），0 = BYBLOCK，都按所在图层颜色算
        eff = c if c not in (256, 0, None) else lm.get(lay.lower(), 7)
        by_layer.setdefault(lay, {}).setdefault(eff, 0)
        by_layer[lay][eff] += 1

    bad = []
    for lay, colors in by_layer.items():
        total = sum(colors.values())
        if total < min_per_layer:
            continue
        if len(colors) > max_colors:
            desc = "、".join(f"色{c}×{n}处" for c, n in sorted(colors.items(), key=lambda x: -x[1])[:6])
            bad.append(f"图层「{lay}」的标注文字使用 {len(colors)} 种颜色（{desc}）")

    if bad:
        return [_issue(rule, None, None,
                       f"{len(bad)} 个图层上的标注文字颜色不统一",
                       "管线标注颜色应与所属管线一致（按专业索引色区分），同一图层内不宜混用多种颜色",
                       items=bad[:20])]
    return []


def chk_rain_sewage_split(prof, params):
    rule = params["_rule"]
    lm = _layer_map(prof)
    active = _active_layers(prof)
    has_y = any(k in active for k in ("y", "雨水")) or any(
        "雨水" in l["name"] and prof["layer_entity_count"].get(l["name"], 0) > 0
        for l in prof["layers"])
    has_w = any(k in active for k in ("w", "污水")) or any(
        "污水" in l["name"] and prof["layer_entity_count"].get(l["name"], 0) > 0
        for l in prof["layers"])

    if not has_y and not has_w:
        return [_issue(rule, None, None, "未找到雨水、污水管线图层",
                       "排水管线应采用雨污分流排放，分别设置雨水、污水图层")]
    if not has_y:
        return [_issue(rule, None, None, "缺少雨水管线图层",
                       "管理要求 二.4(4)：排水应采用雨污分流排放")]
    if not has_w:
        return [_issue(rule, None, None, "缺少污水管线图层",
                       "管理要求 二.4(4)：排水应采用雨污分流排放")]
    # 雨污是否画在同一图层
    both = []
    for l in prof["layers"]:
        n = l["name"]
        if "雨水" in n and "污水" in n:
            both.append(n)
    if both:
        return [_issue(rule, None, None, "雨水与污水绘制在同一图层",
                       "雨污应分图层表达，便于区分与审查", items=both)]
    return []


def _all_text(prof):
    return "\n".join(t["text"] for t in prof.get("texts", []))


_WS = re.compile(r"[\s\u3000\u00a0]+")


def _norm(s):
    """去掉全部空白（含全角空格）。
    中文标题栏习惯用字间空格做字距，写成「校  对」「图  名」「日  期」，
    不归一化会全部匹配失败，进而误报「标题栏缺失字段」。
    """
    return _WS.sub("", str(s or ""))


def _all_text_norm(prof):
    return _norm("".join(t["text"] for t in prof.get("texts", [])))


def chk_pipe_annotation(prof, params):
    rule = params["_rule"]
    text = _all_text(prof)
    if not text.strip():
        return []
    missing = []
    for key, kws in params.items():
        if key.startswith("_"):
            continue
        if not isinstance(kws, list):
            continue
        if not any(k in text for k in kws):
            label = {"diameter": "管径（φ/DN/De）",
                     "depth": "埋设深度/覆土",
                     "slope": "控制坡度",
                     "flow": "排放流向"}.get(key, key)
            missing.append(label)
    if missing:
        return [_issue(rule, None, None,
                       f"管线标注要素缺失 {len(missing)} 项",
                       "管理要求 二.4 规定各类管线应标注管径大小、埋设深度、控制坡度、排放流向等关键要素",
                       items=missing)]
    return []


def chk_facility_annotation(prof, params):
    rule = params["_rule"]
    hints = params.get("facility_hints", [])
    sizes = params.get("size_hints", [])
    texts_obj = prof.get("texts", [])
    if not texts_obj:
        return []

    def _in_legend(t, span=60):
        """图例/材料表区：多种设施名称密集排在同一小片区域。
        这类名称是图例条目，不代表图面标注，不能据此判「未标规格」。"""
        kinds = set()
        tx, ty = t.get("x") or 0, t.get("y") or 0
        for o in texts_obj:
            if o is t:
                continue
            if abs((o.get("x") or 0) - tx) > span or abs((o.get("y") or 0) - ty) > span:
                continue
            s = o.get("text") or ""
            for h in hints:
                if h in s:
                    kinds.add(h)
                    break
            if len(kinds) >= 3:
                return True
        return False

    # 找到提到设施的条目，检查其是否带规格
    vague = []
    legend_hits = 0
    for t in texts_obj:
        s = t.get("text") or ""
        if not any(h in s for h in hints):
            continue
        stripped = s.strip()
        if len(stripped) <= 6 and not any(sz in stripped for sz in sizes):
            if any(ch.isdigit() for ch in stripped):
                continue
            if _in_legend(t):
                legend_hits += 1
                continue
            vague.append(stripped)
    if len(vague) >= 3:
        uniq = list(dict.fromkeys(vague))[:15]
        return [_issue(rule, None, None,
                       f"{len(vague)} 处附属设施仅标注名称、未标注规格",
                       "管理要求 三.3：附属设施应标明名称、大小，并用对应管线颜色勾勒外轮廓"
                       + (f"（已剔除图例区的 {legend_hits} 条图例名称）" if legend_hits else ""),
                       items=uniq)]
    return []


def chk_required_elements(prof, params):
    rule = params["_rule"]
    text = _all_text_norm(prof)
    elements = params.get("elements", {})
    missing = []
    for name, kws in elements.items():
        if not any(_norm(k) in text for k in kws):
            missing.append(name)
    if missing:
        return [_issue(rule, None, None,
                       f"图面要素缺失 {len(missing)} 项",
                       "管理要求 二.3(2) 规定的必备图面要素应在图中标注或体现",
                       items=missing)]
    return []


def chk_design_note(prof, params):
    rule = params["_rule"]
    text = _all_text_norm(prof)
    min_len = params.get("min_text_len", 200)
    if len(text) < min_len:
        return [_issue(rule, None, None,
                       f"图中文字总量仅 {len(text)} 字，可能缺少设计说明",
                       "管理要求 二.3(3)：设计说明应包含设计依据、项目概况、管线布置说明、场地控制情况")]
    missing = []
    for name, kws in params.get("sections", {}).items():
        if not any(_norm(k) in text for k in kws):
            missing.append(name)
    if missing:
        return [_issue(rule, None, None,
                       f"设计说明中缺少 {len(missing)} 项内容",
                       "管理要求 二.3(3)：设计说明应包含设计依据、项目概况、详细的管线布置说明、场地控制情况",
                       items=missing)]
    return []


def chk_residential_detail(prof, params):
    rule = params["_rule"]
    # 注意：rules.json 里的 project_type 只是「本规则只对住宅类生效」的标记，
    # 当前项目实际类型必须取运行时传入的 _project_type，否则非住宅项目会误报。
    if params.get("_project_type") != "residential":
        return []
    text = _all_text(prof)
    if any(k in text for k in params.get("keywords", ["阳台排水"])):
        return []
    return [_issue(rule, None, None, "住宅项目未见阳台排水节点图",
                   "管理要求 二.4(4)：住宅类项目需增加阳台排水节点图",
                   suggestion="补充阳台排水节点大样图。")]


def chk_huge_coord(prof, params):
    rule = params["_rule"]
    th = params.get("threshold", 1e6)
    ex = prof["header"].get("EXTMIN"), prof["header"].get("EXTMAX")
    if not (ex[0] and ex[1]):
        return []
    mx = max(abs(v) for v in list(ex[0]) + list(ex[1]))
    if mx > th:
        return [_issue(rule, None, None,
                       f"图形坐标量级异常（约 {mx:.3e}）",
                       f"图形范围 {tuple(round(v,1) for v in ex[0])} ~ {tuple(round(v,1) for v in ex[1])}，"
                       f"已超出常规绘图范围，疑似使用大地坐标直接建模")]
    return []


def chk_ltscale(prof, params):
    rule = params["_rule"]
    v = float(prof["header"].get("LTSCALE", 1) or 1)
    if v < params.get("min", 0.05) or v > params.get("max", 500):
        return [_issue(rule, None, None, f"线型比例 LTSCALE = {v} 超出合理区间",
                       f"合理区间 {params.get('min')} ~ {params.get('max')}")]
    return []


def chk_layer_zero_entity(prof, params):
    rule = params["_rule"]
    n = prof["layer_entity_count"].get("0", 0)
    if n > params.get("max_allow", 0):
        return [_issue(rule, None, None, f"0 层上有 {n} 个实体",
                       "0 层不应承载正式图形内容")]
    return []


def chk_defpoints_entity(prof, params):
    rule = params["_rule"]
    n = 0
    for k, v in prof["layer_entity_count"].items():
        if k.lower() == "defpoints":
            n += v
    if n > params.get("max_allow", 0):
        return [_issue(rule, None, None, f"Defpoints 层上有 {n} 个可见实体",
                       "该层不可打印，出图时会丢失内容")]
    return []


def chk_empty_layers(prof, params):
    rule = params["_rule"]
    ignore = {x.lower() for x in params.get("ignore", [])}
    used = {k.lower() for k, v in prof["layer_entity_count"].items() if v > 0}
    empty = [l["name"] for l in prof["layers"]
             if l["name"].lower() not in used and l["name"].lower() not in ignore]
    if len(empty) > params.get("max_allow", 5):
        return [_issue(rule, None, None, f"存在 {len(empty)} 个空图层",
                       "这些图层在图层表中但没有任何实体",
                       items=empty[:50])]
    return []


def chk_layer_naming(prof, params):
    rule = params["_rule"]
    pats = [re.compile(p, re.IGNORECASE) for p in params.get("bad_patterns", [])]
    ignore = {x.lower() for x in params.get("ignore", [])}
    maxlen = params.get("max_name_len", 40)
    bad = []
    for l in prof["layers"]:
        name = l["name"]
        if name.lower() in ignore:
            continue
        if len(name) > maxlen:
            bad.append(f"{name}（名称过长 {len(name)} 字符）")
            continue
        for p in pats:
            if p.search(name):
                bad.append(name)
                break
    if bad:
        return [_issue(rule, None, None, f"{len(bad)} 个图层命名不规范",
                       "图层名应为有实际含义的名称", items=bad[:50])]
    return []


def chk_layer_lineweight(prof, params):
    rule = params["_rule"]
    default_lw = params.get("default_lw", -3)
    cand = [l for l in prof["layers"] if l["name"].lower() not in ("0", "defpoints")]
    if not cand:
        return []
    n = sum(1 for l in cand if l.get("lineweight") == default_lw)
    ratio = n / len(cand)
    if ratio > params.get("max_allow_ratio", 0.8):
        return [_issue(rule, None, None,
                       f"{n}/{len(cand)} 个图层使用默认线宽（{ratio:.0%}）",
                       "图层未设置明确线宽，出图线宽层次不清")]
    return []


def chk_layer_off_frozen(prof, params):
    rule = params["_rule"]
    # 建筑/景观底图图层被关闭是管线综合图的常规做法（避免底图压住管线），
    # 不应算问题；真正要看的是管线图层、图框图层被关闭导致出图缺失
    ignore = params.get("ignore_hints", [])
    bad = []
    for l in prof["layers"]:
        if not (l["off"] or l["frozen"]):
            continue
        name = l["name"]
        if any(h and h in name for h in ignore):
            continue
        bad.append(f"{name}（{'关闭' if l['off'] else ''}{'冻结' if l['frozen'] else ''}）")
    if len(bad) > params.get("max_allow", 0):
        return [_issue(rule, None, None, f"有 {len(bad)} 个图层处于关闭/冻结状态",
                       "关闭或冻结图层的内容不会出图，可能导致图纸内容遗漏",
                       items=bad[:30])]
    return []


# ---- 图框 ----

STD_SIZES = {
    "A0": (1189, 841), "A1": (841, 594), "A2": (594, 420),
    "A3": (420, 297), "A4": (297, 210),
}
# 图框内框（左边装订 25mm，其余 10mm；A4 其余 5mm）
INNER_SIZES = {
    "A0": (1154, 821), "A1": (806, 574), "A2": (559, 400),
    "A3": (385, 277), "A4": (267, 200),
}


def _match_paper(w, h, tol=0.02):
    """返回匹配到的图幅名；layout 里的图框常按出图比例放大插入，需按比例归一"""
    for k in (1, 2, 5, 10, 20, 25, 50, 100, 200, 500, 1000):
        for name, (sw, sh) in STD_SIZES.items():
            for a, b in ((sw, sh), (sh, sw)):
                if abs(w / k - a) / a <= tol and abs(h / k - b) / b <= tol:
                    return f"{name}（标准幅面）" if k == 1 else f"{name}（按 1:{k} 插入）"
        for name, (sw, sh) in INNER_SIZES.items():
            for a, b in ((sw, sh), (sh, sw)):
                if abs(w / k - a) / a <= tol and abs(h / k - b) / b <= tol:
                    return f"{name}（图框内框）" if k == 1 else f"{name}（图框内框，1:{k}）"
    return None


def _pick_frames(prof):
    """图框已在 profile 阶段按覆盖率筛过，这里只做优先级排序"""
    frames = prof.get("frames", [])
    blocks = [f for f in frames if f["kind"] == "block"]
    if blocks:
        return blocks
    if frames:
        return frames
    # 模型空间没有图框时，退回布局空间的图框
    return prof.get("paper_frames", [])


def chk_frame_exists(prof, params):
    rule = params["_rule"]
    if not _pick_frames(prof):
        return [_issue(rule, None, None, "未识别到图框",
                       "模型空间中没有命名图框块，也没有面积达到 A4 以上的闭合矩形")]
    return []


def _match_paper_any(w, h, tol=0.015):
    """连标准幅面都不是，但长宽比与某个标准幅面一致 —— 多半是整体缩放后插入。
    返回 (幅面名, 缩放系数) 或 None。"""
    best = None
    for name, (sw, sh) in STD_SIZES.items():
        for a, b in ((sw, sh), (sh, sw)):
            if a <= 0:
                continue
            k = w / a
            if k <= 0:
                continue
            if abs(h - b * k) / (b * k) <= tol:
                cand = (name, k)
                # 取最接近 1 的一档，便于判断是放大还是缩小
                if best is None or abs(k - 1) < abs(best[1] - 1):
                    best = cand
    return best


def chk_frame_size(prof, params):
    rule = params["_rule"]
    tol = params.get("tolerance", 0.02)
    frames = _pick_frames(prof)
    if not frames:
        return []
    bad = []
    soft = []
    for f in frames:
        # 块名已写明图幅（如 yct-1189-841…），这类块按出图比例缩放插入，
        # 量出来的包围盒本来就不是标准尺寸，不能按尺寸判非标
        if f.get("paper_from_name"):
            continue
        w, h = f["width"], f["height"]
        m = _match_paper(w, h, tol)
        if m is None:
            any_m = _match_paper_any(w, h)
            if any_m:
                soft.append(f"{f['name']}（{w:.0f} × {h:.0f} mm，约 {any_m[1]:.2f} 倍"
                            f"{'放大' if any_m[1] > 1 else '缩小'}的 {any_m[0]}，句柄 {f['handle']}）")
            else:
                bad.append(f"{f['name']}（{w:.0f} × {h:.0f} mm，句柄 {f['handle']}）")
    out = []
    if bad:
        out.append(_issue(rule, None, None, f"{len(bad)} 个图框尺寸不符合标准图幅",
                          "识别到的图框尺寸与 A0~A4 标准幅面及标准内框尺寸均不匹配",
                          items=bad))
    if soft:
        out.append(_issue(rule, "P2", None,
                          f"{len(soft)} 个图框尺寸非标准图幅（疑为缩放插入）",
                          "图框长宽比与 A 系列一致，但尺寸不是标准幅面，"
                          "多由整体缩放插入图框所致；请核查出图幅面与打印比例，"
                          "确认实际出图仍为标准 A 系列图幅",
                          items=soft,
                          suggestion="按标准图幅 1:1 设置图框，或确认出图比例后核对打印幅面。"))
    return out



def chk_entity_outside_frame(prof, params):
    rule = params["_rule"]
    # 布局图框与模型坐标不属同一空间，无法直接比对
    frames = [f for f in _pick_frames(prof) if f.get("space") != "paper"]
    if not frames:
        return []
    tol = params.get("tolerance", 5)

    # 多个图框（多图幅拼接）时，实体只要落在任一图框内即视为合格
    boxes = []
    for f in frames:
        b = f["bbox"]
        boxes.append((b[0] - tol, b[1] - tol, b[2] + tol, b[3] + tol))

    outside = []
    for e in prof.get("ent_index", []):
        b = e["b"]
        cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
        if not any(x0 <= cx <= x1 and y0 <= cy <= y1 for x0, y0, x1, y1 in boxes):
            outside.append(e)

    if outside:
        xmin = min(b[0] for b in boxes)
        ymin = min(b[1] for b in boxes)
        xmax = max(b[2] for b in boxes)
        ymax = max(b[3] for b in boxes)
        items = [f"{e['t']}（图层 {e['l']}，句柄 {e['h']}）" for e in outside[:40]]
        return [_issue(rule, None, None, f"{len(outside)} 个实体位于图框之外",
                       f"共识别 {len(frames)} 个图框，范围 X[{xmin:.0f},{xmax:.0f}] Y[{ymin:.0f},{ymax:.0f}]",
                       items=items)]
    return []


# ---- 文字 ----

def _match_allowed(h, allowed, tol_ratio=0.02):
    return any(abs(h - a) <= max(0.05, a * tol_ratio) for a in allowed)


def _detect_draw_scale(counter, allowed):
    """判断整图字高是否按某个出图比例放大（1:k），返回 k 或 None"""
    total = sum(counter.values()) or 1
    for k in (1, 2, 5, 10, 20, 25, 30, 50, 100, 150, 200, 250, 300, 500, 1000):
        hits = sum(c for h, c in counter.items() if _match_allowed(h / k, allowed))
        if hits / total >= 0.7:
            return k
    return None


def chk_text_height(prof, params):
    rule = params["_rule"]
    from collections import Counter

    allowed = params.get("allowed", [2.5, 3.5, 5, 7, 10, 14, 20])
    limit = params.get("max_report", 30)

    heights = [(round(t["height"], 2), t) for t in prof.get("texts", [])
               if (t.get("height") or 0) > 0]
    if not heights:
        return []

    counter = Counter(h for h, _ in heights)
    total = len(heights)
    scale = _detect_draw_scale(counter, allowed)

    # 按识别出的比例归一化后再判定
    k = scale or 1
    bad = [t for h, t in heights if not _match_allowed(h / k, allowed)]
    bad_ratio = len(bad) / total

    std_desc = ""
    summary = "、".join(f"{h}mm×{c}处" for h, c in counter.most_common(8))

    if not bad:
        return []

    if scale and scale > 1:
        scale_note = f"（已识别图纸按 1:{scale} 比例放大绘制，字高按此归一后判定）"
    else:
        scale_note = ""

    if bad_ratio >= 0.5 and not scale:
        title = f"字高体系不符合标准（{len(bad)}/{total} 处，占 {bad_ratio:.0%}）"
        detail = f"字高分布：{summary}；标准系列为 {allowed} mm。整图未按标准字高系列设置。"
        level = "P1"
    else:
        title = f"{len(bad)} 处文字字高偏离标准系列"
        detail = f"字高分布：{summary}；标准系列为 {allowed} mm{scale_note}"
        level = "P2" if bad_ratio < 0.05 else "P1"

    samples = [f"「{t['text'][:25]}」字高 {t['height']}（图层 {t['layer']}）" for t in bad[:limit]]
    return [_issue(rule, level, None, title, detail, items=samples)]


def chk_text_garbled(prof, params):
    rule = params["_rule"]
    bad = []
    for t in prof.get("texts", []):
        s = t["text"]
        if "\ufffd" in s or s.count("?") >= max(1, len(s) // 2) and len(s.strip()) > 1:
            bad.append(f"「{s[:40]}」（图层 {t['layer']}，句柄 {t['handle']}）")
    if bad:
        return [_issue(rule, None, None, f"{len(bad)} 处文字疑似乱码",
                       "文字包含问号或替换字符，通常为字体缺失或编码错误",
                       items=bad[:40])]
    return []


def chk_font_missing(prof, params):
    rule = params["_rule"]
    allow = [a.lower() for a in params.get("allowed_fonts", [])]
    limit = params.get("max_report", 20)
    bad = []
    for st in prof.get("text_styles", []):
        font = (st.get("font") or "").strip()
        big = (st.get("bigfont") or "").strip()
        for f, kind in ((font, "字体"), (big, "大字体")):
            if not f:
                continue
            base = os.path.basename(f).lower()
            stem = os.path.splitext(base)[0]
            if base not in allow and stem not in allow:
                bad.append(f"样式「{st['name']}」的{kind}为 {f}")
    if bad:
        seen, uniq = set(), []
        for b in bad:
            if b not in seen:
                seen.add(b)
                uniq.append(b)
        return [_issue(rule, None, None, f"{len(uniq)} 处使用非通用字体",
                       "非常用字体在他人电脑上可能缺失，导致显示异常",
                       items=uniq[:limit])]
    return []


TITLE_KEYS = ["工程名称", "项目名称", "图名", "图号", "设计", "制图",
              "校核", "校对", "审核", "审定", "日期", "比例", "专业"]


# 图上直接写图名内容、不写「图名」二字的情况很常见
NAME_CONTENT_HINT = re.compile(
    r"(设计方案|施工图|竣工图|平面图|管线综合|综合管线|大样图|断面图|示意图|总平面)")


SIGN_WORDS = ("设计", "校核", "审核", "制图", "校对", "批准", "审定", "项目负责人")


SIGN_HEADER_WORDS = ("实名", "签名", "姓名", "签字", "盖章", "签章", "日期",
                     "专业", "职务", "职称", "证书", "证号", "编号", "工程编号")


def _looks_like_name(s: str) -> bool:
    """签署栏里填的应当是人名：2~4 个汉字，或 3~8 位拉丁字母。
    纯数字（如旁边标注的 3、135）、图签表头列名（实名/签名）、
    带运算/直径符号的内容一律不算。"""
    if not s:
        return False
    if s in SIGN_HEADER_WORDS:
        return False
    han = re.findall(r"[\u4e00-\u9fa5]", s)
    if 2 <= len(han) <= 4 and len(han) == len(s):
        return True
    if re.fullmatch(r"[A-Za-z]{3,8}", s):
        return True
    return False


def _sign_value_near(texts, lab, others):
    """
    图签里「校  对」标签与右侧姓名是两个独立文字对象，
    只看标签文字本身会误判成「签署栏为空」。
    这里按坐标判断标签右侧同一行有没有姓名。
    """
    lx, ly = lab.get("x") or 0, lab.get("y") or 0
    lh = lab.get("height") or 3
    tol = max(lh * 1.5, 8)
    for t in texts:
        if t is lab or t.get("in_block"):
            continue
        if not (t.get("x") or 0) and not (t.get("y") or 0):
            continue
        dx = (t.get("x") or 0) - lx
        if 10 <= dx <= 400 and abs((t.get("y") or 0) - ly) <= tol:
            s = _norm(t.get("text"))
            if s and s not in others and _looks_like_name(s):
                return s
    return None


def chk_title_block_fields(prof, params):
    rule = params["_rule"]
    required = params.get("required", {})
    texts_obj = prof.get("texts", [])
    texts = [t["text"] for t in texts_obj]
    joined = _all_text_norm(prof)

    missing = []
    noted = []
    for field, aliases in required.items():
        hit = any(_norm(a) in joined for a in aliases)
        if hit:
            continue
        # 图名：图上已写出图名内容（如「××项目室外管线综合设计方案」），
        # 只是没写「图名」这个字段名，不算缺失
        if field == "图名" and NAME_CONTENT_HINT.search(joined):
            noted.append(f"{field}（以图名内容直接标注，未设字段标签）")
            continue
        missing.append(f"{field}（查找关键词：{'/'.join(aliases)}）")

    # 签署栏：标签右侧有姓名即视为已签署
    empty_signed = []
    signed = []
    for kw in SIGN_WORDS:
        labs = [t for t in texts_obj if _norm(t.get("text")) == kw and not t.get("in_block")]
        if not labs:
            continue
        vals = [_sign_value_near(texts_obj, lab, SIGN_WORDS) for lab in labs]
        got = [v for v in vals if v]
        if got:
            signed.append(f"{kw}：{got[0]}")
        else:
            empty_signed.append(kw)

    if not missing and not empty_signed:
        return []

    detail_parts = []
    if missing:
        detail_parts.append(f"缺少字段 {len(missing)} 项")
    if empty_signed:
        detail_parts.append(f"签署栏为空 {len(empty_signed)} 项")
    if noted:
        detail_parts.append("；".join(noted))
    if signed:
        detail_parts.append("已签署：" + "、".join(signed[:6]))

    return [_issue(rule, None, None,
                   "标题栏信息不完整",
                   "；".join(detail_parts),
                   items=missing + [f"{k}（签署栏值为空）" for k in empty_signed])]


# ---- 其他 ----

def chk_xref_present(prof, params):
    rule = params["_rule"]
    xr = prof.get("xrefs", [])
    if xr:
        return [_issue(rule, None, None, f"图纸含 {len(xr)} 个未绑定的外部参照",
                       "外部参照未绑定，交付后接收方打开会缺失内容", items=xr[:20])]
    return []


def chk_block_naming(prof, params):
    rule = params["_rule"]
    pats = [re.compile(p, re.IGNORECASE) for p in params.get("bad_patterns", [])]
    limit = params.get("max_report", 20)
    bad = []
    for b in prof.get("blocks", []):
        for p in pats:
            if p.search(b["name"]):
                bad.append(f"{b['name']}（{b['entity_count']} 个实体）")
                break
    if bad:
        return [_issue(rule, None, None, f"{len(bad)} 个图块命名不规范",
                       "图块命名应表达含义，便于识别与管理", items=bad[:limit])]
    return []


def chk_layout_setup(prof, params):
    rule = params["_rule"]
    papers = [l for l in prof.get("layouts", []) if not l.get("is_modelspace")]
    if not papers:
        return [_issue(rule, None, None, "图纸只有一个模型空间，没有布局",
                       "未配置布局页面，无法直接按标准图幅出图")]
    empty = [l["name"] for l in papers if l.get("entity_count", 0) == 0]
    if len(empty) == len(papers):
        return [_issue(rule, None, None, "所有布局均为空",
                       "布局未布置视图，出图设置无法生效", items=empty)]
    return []


def chk_duplicate_entities(prof, params):
    rule = params["_rule"]
    limit = params.get("max_report", 30)
    dups = prof.get("duplicates", [])
    if not dups:
        return []
    groups = prof.get("duplicate_groups") or len(dups)
    total_extra = sum(d["count"] - 1 for d in dups)
    # 按「实体类型 + 图层」归并，避免同一句「LINE @ 图层X 重复 4 次」刷屏
    agg = {}
    for d in dups:
        t, lay = d["sig"][0], d["sig"][1]
        k = (t, lay)
        a = agg.setdefault(k, {"groups": 0, "extra": 0, "max": 0})
        a["groups"] += 1
        a["extra"] += d["count"] - 1
        a["max"] = max(a["max"], d["count"])
    items = []
    for (t, lay), a in sorted(agg.items(), key=lambda kv: -kv[1]["extra"])[:limit]:
        items.append(f"{t} @ 图层 {lay}：{a['groups']} 组，冗余 {a['extra']} 个（最多一处叠 {a['max']} 层）")
    detail = "完全重合的图元会导致出图线宽加深、工程量统计翻倍"
    detail += (f"；已列出的 {len(dups)} 组中冗余 {total_extra} 个"
               if groups > len(dups) else f"；冗余 {total_extra} 个")
    return [_issue(rule, None, None,
                   f"存在 {groups} 组重复叠加图元", detail, items=items)]


def chk_drawing_empty(prof, params):
    rule = params["_rule"]
    n = prof.get("entity_expanded") or prof.get("entity_total", 0)
    if n < params.get("min_entities", 10):
        return [_issue(rule, None, None, f"图纸实体数量仅 {n} 个，内容可能不完整",
                       "模型空间实体过少，请确认是否为空白图纸或图形被误删")]
    return []


CHECKERS = {
    "insunits": chk_insunits,
    "huge_coord": chk_huge_coord,
    "ltscale": chk_ltscale,
    "layer_zero_entity": chk_layer_zero_entity,
    "defpoints_entity": chk_defpoints_entity,
    "empty_layers": chk_empty_layers,
    "layer_naming": chk_layer_naming,
    "layer_lineweight": chk_layer_lineweight,
    "layer_off_frozen": chk_layer_off_frozen,
    "frame_exists": chk_frame_exists,
    "frame_size": chk_frame_size,
    "entity_outside_frame": chk_entity_outside_frame,
    "text_height": chk_text_height,
    "text_garbled": chk_text_garbled,
    "font_missing": chk_font_missing,
    "title_block_fields": chk_title_block_fields,
    "xref_present": chk_xref_present,
    "block_naming": chk_block_naming,
    "layout_setup": chk_layout_setup,
    "duplicate_entities": chk_duplicate_entities,
    "drawing_empty": chk_drawing_empty,
    # 管线综合专项
    "pipe_layer_exists": chk_pipe_layer_exists,
    "pipe_layer_color": chk_pipe_layer_color,
    "pipe_layer_lineweight": chk_pipe_layer_lineweight,
    "pipe_layer_naming": chk_pipe_layer_naming,
    "text_style_standard": chk_text_style_standard,
    "text_color_uniform": chk_text_color_uniform,
    "rain_sewage_split": chk_rain_sewage_split,
    "pipe_annotation": chk_pipe_annotation,
    "facility_annotation": chk_facility_annotation,
    "required_elements": chk_required_elements,
    "design_note": chk_design_note,
    "residential_detail": chk_residential_detail,
}


def load_rules(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def run_checks(prof: dict, rules: dict, project_type: str = "") -> list:
    issues = []
    layer_spec = rules.get("layer_spec", {})
    for rule in rules.get("rules", []):
        if not rule.get("enabled", True):
            continue
        fn = CHECKERS.get(rule.get("type"))
        if fn is None:
            continue
        params = dict(rule.get("params", {}))
        params["_rule"] = rule
        params["_layer_spec"] = layer_spec
        params["_project_type"] = project_type
        try:
            issues.extend(fn(prof, params) or [])
        except Exception as e:  # noqa: BLE001
            issues.append(_issue(rule, "P2", rule.get("category"),
                                 f"【规则执行异常】{rule.get('title')}", str(e)))
    issues.sort(key=lambda i: (LEVEL_ORDER.get(i["level"], 9),
                               i["category"], i["rule_id"]))
    return issues


def summarize(issues: list) -> dict:
    c = {"P0": 0, "P1": 0, "P2": 0}
    cats = {}
    for i in issues:
        c[i["level"]] = c.get(i["level"], 0) + 1
        cats[i["category"]] = cats.get(i["category"], 0) + 1
    return {"counts": c, "total": len(issues), "categories": cats}


if __name__ == "__main__":
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from profile import extract

    dxf = sys.argv[1] if len(sys.argv) > 1 else r"D:\cad-review\out\_t1.dxf"
    rules = load_rules(os.path.join(os.path.dirname(os.path.abspath(__file__)), "rules.json"))
    prof = extract(dxf)
    issues = run_checks(prof, rules)
    print(json.dumps(summarize(issues), ensure_ascii=False, indent=2))
    for i in issues:
        print(f"\n[{i['level']}] {i['rule_id']} {i['title']}")
        print(f"   {i['detail']}")
        if i["items"]:
            print(f"   示例: {i['items'][:3]}")
