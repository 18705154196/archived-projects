# -*- coding: utf-8 -*-
r"""T10 界面契约断言（T04 交付后的 UI 验收，零浏览器依赖）。

覆盖 team-lead 指定的 4 条 + 2 条我自己加的护栏：
  U1 默认零勾选            —— 静态：选中集合初始为空，渲染时 checked 只由集合决定
  U2 默认动作 = export_only —— 静态：下拉第一项；数据：该动作对每个组都必须可用
  U3 deep_verified=False 有显眼提示 —— 静态：必须存在显式"未深度校验"类文案
  U4 sample 组三个删除键禁用 —— 数据：服务端 actions.enabled=false + reason；
                                静态：前端不得自写规则，且必须体现在键位上
  U5 文案禁用词（PRD 8.3 / ARCH 附录 B）：ui.html 与 kind=videos 的 JSON 都不得出现
  U6 动作级 bytes ≤ 组级 reclaim（S1/F4 分层，界面展示的"将释放"不许超过"可回收"）

设计取舍：
  * 不用 CDP/Playwright：本仓是 stdlib-only，引浏览器依赖会污染交付物。UI 的
    "默认值/置灰/提示"这类契约绝大部分可在 **HTML 源 + 服务端数据** 两层验掉；
    真正需要 DOM 的交互（点了之后变成什么样）留给人工/截图验收，脚本里不假装测过。
  * 静态断言用"语义锚点 + 容错匹配"，不逐字钉死措辞（措辞属产品可改项，
    钉死会让文案微调就把测试搞红——这正是上一轮 C1 文案那次的教训）。
"""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(PROJ, "src"))
sys.path.insert(0, HERE)

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import test_api as A                     # noqa: E402  复用起服务/扫描/快照工具
from dedupe2 import server as S          # noqa: E402

UI_PATH = os.path.join(PROJ, "src", "dedupe2", "ui.html")

# 附录 B 禁用词（面向用户的文本里不得出现）
BANNED_CJK = ("哈希", "指纹", "签名", "采样")
BANNED_LATIN = ("hash", "sha", "blake", "merkle")
# ARCH §12.8 明确把 C1 文案里的"抽样"列为白名单例外，但 v2.1 实现已改用
# "内容核对"表述，所以这里把"抽样"也纳入检查，单独记 GAP 而不是判红。


def banned_hits(text):
    """返回命中的禁用词。中文按子串，英文按**词边界**。

    按子串匹配英文会误报：`box-shadow` 里含 "sha"、`full_hash` 里含 "hash"、
    `location.hash` 里含 "hash"。附录 B 禁的是算法名，不是 CSS 属性。
    """
    hits = [w for w in BANNED_CJK if w in text]
    for w in BANNED_LATIN:
        if re.search(r"(?<![a-zA-Z0-9_])%s(?![a-zA-Z0-9_])" % w, text):
            hits.append(w.upper() if w == "sha" else w)
    return hits


# ---------------------------------------------------------------- 断言器

class Report(object):
    def __init__(self):
        self.n_ok = 0
        self.n_fail = 0
        self.n_skip = 0
        self.fails = []
        self.skips = []
        self.gaps = []

    def sec(self, title):
        print("\n=== %s ===" % title)

    def _ok(self, name):
        self.n_ok += 1
        print("  [OK]   %s" % name)

    def _fail(self, name, detail):
        self.n_fail += 1
        self.fails.append((name, detail))
        print("  [FAIL] %s\n         %s" % (name, detail))

    def eq(self, name, want, got):
        if want == got:
            self._ok(name)
        else:
            self._fail(name, "期望 %r，实际 %r" % (want, got))

    def is_true(self, name, cond, detail=""):
        if cond:
            self._ok(name)
        else:
            self._fail(name, "期望 True，实际 False"
                       + ("；" + detail if detail else ""))

    def is_false(self, name, cond, detail=""):
        if not cond:
            self._ok(name)
        else:
            self._fail(name, "期望 False，实际 True"
                       + ("；" + detail if detail else ""))

    def contains(self, name, needle, hay):
        hay = hay if isinstance(hay, str) else ("%s" % (hay,))
        if needle in hay:
            self._ok(name)
        else:
            self._fail(name, "期望包含 %r，实际不包含" % (needle,))

    def skipped(self, name, why):
        self.n_skip += 1
        self.skips.append((name, why))
        print("  [SKIP] %s\n         %s" % (name, why))

    def gap(self, name, ok, detail):
        if ok:
            self._ok(name)
        else:
            self.gaps.append((name, detail))
            print("  [GAP]  %s\n         %s" % (name, detail))

    def summary(self):
        print("\n" + "=" * 72)
        print("测试汇总：通过 %d / 失败 %d / 跳过 %d / known_gap %d"
              % (self.n_ok, self.n_fail, self.n_skip, len(self.gaps)))
        if self.gaps:
            print("\n已知问题（记录产品期望，当前不满足；不阻塞功能安全）：")
            for name, detail in self.gaps:
                print("  [GAP]  %s\n         %s" % (name, detail))
        if self.skips:
            print("\n显式跳过（前提不成立，断言未执行；不是通过）：")
            for name, why in self.skips:
                print("  [SKIP] %s\n         %s" % (name, why))
        if self.fails:
            print("\n失败断言（需判定归属：UI 缺陷 / 测试 Bug / 口径歧义）：")
            for name, detail in self.fails:
                print("  [FAIL] %s\n         %s" % (name, detail))
        print("=" * 72)
        return 0 if self.n_fail == 0 else 1


R = Report()


def read_ui():
    with open(UI_PATH, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


# ---------------------------------------------------------------- U1 / U2

def u1_u2_defaults(ui):
    R.sec("U1 默认零勾选 / U2 默认动作 = export_only（静态契约）")

    # U1 勾选集合初始为空
    R.contains("U1 组勾选集合初始为空（vsel:new Set()）", "vsel:new Set()", ui)
    R.contains("U1 份勾选集合初始为空（vparts:new Set()）", "vparts:new Set()", ui)
    R.contains("U1 广告勾选集合初始为空（vadpick:new Set()）",
               "vadpick:new Set()", ui)
    # 渲染时 checked 只由集合决定 —— 不许有硬编码 checked
    R.contains("U1 组复选框的 checked 只由勾选集合决定", "${sel?'checked':''}", ui)
    seg = ui.split('id="vg_', 1)
    tail = seg[1] if len(seg) > 1 else ""
    hard = re.findall(r"<input type=\"checkbox\"\s+checked", tail)
    R.eq("U1 视频卡片渲染里没有硬编码 checked", [], hard)

    # U2 下拉第一项 = export_only，且没有 selected
    m = re.search(r'<select id="vaction".*?</select>', ui, re.S)
    R.is_true("U2 找得到视频动作下拉 #vaction", m is not None)
    if m:
        opts = re.findall(r'<option value="([^"]+)"([^>]*)>', m.group(0))
        R.eq("U2 视频动作下拉的默认值 = export_only", "export_only",
             (opts[0][0] if opts else None))
        R.eq("U2 下拉里没有 selected（默认取第一项）", [],
             [o[0] for o in opts if "selected" in o[1]])
    # v2.6 契约变更：新增 keep_one（只读组里各份完全一致的组可「保留一份」），
    # 位置固定在 export_only 之后 —— 默认动作仍是 export_only，顺序必须稳定。
    R.eq("U2 五个动作齐全且顺序稳定",
         ["export_only", "keep_one", "clean_incomplete", "clean_ads",
          "clean_folder"],
         [o[0] for o in opts])
    R.is_true("U2 export_only 的界面文案说明是零改动路径",
              bool(re.search(r"仅导出清单|只导出|导出清单", ui)))


# ---------------------------------------------------------------- U3

def u3_deep_verified_hint(ui):
    R.sec("U3 deep_verified=False 的组必须有显眼提示（静态契约）")
    # 只认"组级否定态提示"：组头必须有"这组还没深度校验"这类徽标或 hint。
    # 只给核对过的组挂绿标、没核对时什么都不显示，等于让用户把"没核对"当默认 ——
    # 这正是 S2 要求"先点深度校验"、而用户不会主动去点的根因。
    neg = re.search(r"!\s*g\.deep_verified|g\.deep_verified\s*===\s*false"
                    r"|g\.deep_verified\s*\?\s*''\s*:", ui)
    R.is_true("U3 组头必须有「未深度校验」类否定态提示（徽标或 hint）",
              neg is not None,
              "vGroupHtml 只有 if(g.deep_verified) 的正向绿标，没有否定分支："
              "未深度校验的组在列表里与已校验的组长得一样（只少一个绿标），"
              "用户不会主动去点深度校验")
    # 正向徽标本身要有（证明取值链路是对的）
    R.is_true("U3 deep_verified 为真时挂「已深度校验」徽标",
              bool(re.search(r"if\(g\.deep_verified\)", ui)))
    # sample 组的份级文案必须说清"只核了片段"
    R.contains("U3 份级证据文案有「只核了片段」这一档", "只核了片段", ui)
    # 动作被闸门拦下时必须给"去点深度校验"的出口
    R.contains("U3 动作被拦时给出「先点深度校验」的可操作提示",
               "先点「深度校验」", ui)


# ---------------------------------------------------------------- U4

def u4_actions_disabled(ui, groups):
    R.sec("U4 sample 组三个删除键禁用（服务端数据 + 前端不得自写规则）")

    # 数据层：同尺寸 sample 组，三个删除动作必须全禁用且给理由
    sg = next((g for g in groups
               if any(p.get("name") == "沙丘2.mkv"
                      for p in (g.get("parts") or []))), None)
    R.is_true("U4 找到同尺寸 sample 组", sg is not None)
    if sg:
        acts = sg.get("actions") or {}
        for act in ("clean_incomplete", "clean_ads", "clean_folder"):
            st = acts.get(act) or {}
            R.is_false("U4 sample 组动作 %s 必须禁用" % act, st.get("enabled"),
                       "enabled=%r reason=%r" % (st.get("enabled"),
                                                 st.get("reason")))
        cf = acts.get("clean_folder") or {}
        R.is_true("U4 动作 C 禁用时理由必须指向深度校验",
                  "深度校验" in (cf.get("reason") or ""),
                  "reason=%r" % (cf.get("reason"),))
        R.is_true("U4 sample 组的 export_only 必须可用（零改动出口不能也锁死）",
                  (acts.get("export_only") or {}).get("enabled") is True)

    # 静态层：前端只准读服务端给的 enabled/reason，不许另写一套判定
    R.contains("U4 前端按 actions[当前动作].enabled 逐组拦截",
               "x.st.enabled === false", ui)
    R.contains("U4 拦截文案直接透传服务端 reason", "blocked[0].st.reason", ui)

    # 键位层：要求"选中 sample 组后执行键直接置灰"，而不是点了才弹错
    dock = ui.split("function updateDock()", 1)[-1].split("const n=S.sel.size", 1)[0]
    R.is_true("U4 视频 Tab 的按键置灰必须参考 actions[].enabled（不是只看有没有勾选）",
              "actions" in dock,
              "updateDock 的视频分支只用 `any`/`busy` 两个条件：按钮看起来可用，"
              "点了才弹「当前不可用」。服务端会拦，安全性没问题，但用户得多点一次"
              "才知道为什么不能删 —— 这是 UX 缺口，不是安全漏洞。")


# ---------------------------------------------------------------- U5

def u5_copy_ban(ui, body):
    R.sec("U5 文案禁用词（PRD 8.3 / ARCH 附录 B）")
    # 白名单只剔除**技术标识**：location.hash 是浏览器 API，full_hash/head_fp/
    # tail_fp 是协议字段名（附录 B 原文明确豁免字段名，只管面向用户的 text）。
    # 「哈希并发线程」这种界面上的标签不在豁免范围。
    probe = ui
    for tok in ("location.hash", "full_hash", "head_fp", "tail_fp"):
        probe = probe.replace(tok, "")
    hit = banned_hits(probe)
    R.eq("U5 ui.html 面向用户的文本不含附录 B 禁用词（哈希/hash/指纹/采样…）",
         [], hit)
    R.is_true("U5 「哈希并发线程」这类给用户看的标签必须改成「并发核对线程」",
              "哈希并发线程" not in ui,
              "第 258 行仍写着「哈希并发线程」——这是 v2.0 遗留标签，"
              "PRD 8.3 / 附录 B 明令界面文案不得出现「哈希」")
    R.gap("U5 ui.html 里不再出现「抽样」（ARCH §12.8 的例外可收口）",
          "抽样" not in ui,
          "ui.html 仍有「抽样核对」字样（预算耗尽提示）。ARCH §12.8 把它列为"
          "白名单例外，但同一份文档也说可改用「内容核对」；建议一并收口成"
          "「片段核对」，这样 PRD 8.3 就彻底没有例外了。不影响安全，记 GAP。")

    text = json.dumps(body, ensure_ascii=False)
    text = text.replace("head_fp", "").replace("tail_fp", "")
    hit2 = banned_hits(text)
    R.eq("U5 /api/result?kind=videos 的 JSON 不含附录 B 禁用词", [], hit2)
    R.is_false("U5 视频结果里不得出现 checked 字段（勾选是前端状态）",
               '"checked"' in text)


# ---------------------------------------------------------------- U6

def u6_bytes_le_reclaim(groups):
    R.sec("U6 动作级 bytes ≤ 组级 reclaim（S1 / F4 分层在界面上不打架）")
    for g in groups:
        acts = g.get("actions") or {}
        rec = int(g.get("reclaim") or 0)
        bad = []
        for act in ("clean_incomplete", "clean_ads", "clean_folder"):
            b = int((acts.get(act) or {}).get("bytes") or 0)
            if b > rec:
                bad.append((act, b))
        R.eq("U6 组 %s 三个动作的 bytes 都不超过 reclaim(%d)" % (g.get("id"), rec),
             [], bad)


# ---------------------------------------------------------------- U7~U11（S3）

RO_ACTS = ("clean_incomplete", "clean_ads", "clean_folder")


def _fn_body(ui, name):
    """取一个 JS 函数体（从 `function name` 到下一个顶层 `function`），容错用。"""
    if ("function %s" % name) not in ui:
        return ""
    return ui.split("function %s" % name, 1)[1].split("\nfunction ", 1)[0]


def u7_readonly_badge(ui, groups):
    R.sec("U7 只读组：灰蓝徽标 / 标题 / 「可回收 —」（S3）")
    ro = [g for g in groups if g.get("readonly")]
    R.is_true("U7 前提：合集样本产出了只读组（否则下面全是空转）",
              bool(ro), "只读组=%d / 总组=%d" % (len(ro), len(groups)))
    if not ro:
        R.is_true("U7 前提成立：至少 1 个只读组", False, "没有只读组")
        return

    # 静态①：独立徽标样式，且不用「危险红 / 可回收绿」—— 颜色是承诺
    m = re.search(r"\.tag\.ro\s*\{([^}]*)\}", ui)
    R.is_true("U7 必须有独立的只读徽标样式 .tag.ro（灰蓝）", m is not None)
    if m:
        css = m.group(1)
        R.is_false("U7 只读徽标不得使用危险色（--danger）", "--danger" in css, css)
        R.is_false("U7 只读徽标不得使用可回收绿（--ok）", "--ok" in css, css)
        R.is_true("U7 只读徽标必须是灰蓝色系（#4c6484 一类中性蓝）",
                  bool(re.search(r"#(4|5|6|7)[0-9a-f]{5}", css.lower())), css)

    grp = _fn_body(ui, "vGroupHtml")
    R.is_true("U7 找得到 vGroupHtml（组卡片渲染）", bool(grp))
    # 静态②：徽标由服务端 g.readonly 决定，前端不自判「是不是合集夹」
    R.is_true("U7 徽标由服务端 g.readonly 决定（前端不自判合集夹）",
              "g.readonly" in grp, "vGroupHtml 里没有 g.readonly")
    # 静态③：只读徽标固定最左（排在其它状态标签之前）
    i_ro = grp.find("只读")
    i_inc = grp.find("incomplete")
    R.is_true("U7 只读徽标排在最左状态位（其它状态标签之前）",
              i_ro != -1 and (i_inc == -1 or i_ro < i_inc),
              "只读@%d、未完整@%d" % (i_ro, i_inc))
    # 静态④：只读组的「可回收」显示 —
    R.is_true("U7 只读组的「可回收」必须显示 —（不许显示数字）",
              "—" in grp and "只读" in grp,
              "vGroupHtml 里没看到「—」与只读的搭配")

    # 数据层：title / reclaim / readonly_reason 都必须由服务端给，界面原样展示
    for g in ro[:3]:
        gid = g.get("id")
        R.is_true("U7 组 %s：readonly 标记为 True" % gid,
                  g.get("readonly") is True)
        R.is_true("U7 组 %s：标题以「[只读]」开头（界面直接显示该标题）" % gid,
                  (g.get("title") or "").startswith("[只读]"),
                  "title=%r" % (g.get("title"),))
        # v2.6 契约变更：只读组的可回收分两档 ——
        #   各份完全一致（actions.keep_one.enabled）→ 有可回收数字，可「保留一份」；
        #   否则 → 必须为 0（界面上只能显示 —）。
        _ko = bool(((g.get("actions") or {}).get("keep_one") or {})
                   .get("enabled"))
        if _ko:
            R.is_true("U7 组 %s：可保留一份 → 可回收必须 > 0" % gid,
                      int(g.get("reclaim") or 0) > 0,
                      "reclaim=%r" % (g.get("reclaim"),))
            R.is_true("U7 组 %s：reclaim_unique 与 reclaim 同向" % gid,
                      int(g.get("reclaim_unique") or 0) >= 0)
        else:
            R.eq("U7 组 %s：不可处置 → reclaim 为 0（界面上只能是 —）" % gid,
                 0, g.get("reclaim"))
            R.eq("U7 组 %s：reclaim_unique 为 0" % gid, 0,
                 g.get("reclaim_unique"))
        R.is_true("U7 组 %s：readonly_reason 非空（展开区提示的唯一来源）" % gid,
                  bool((g.get("readonly_reason") or "").strip()),
                  "readonly_reason=%r" % (g.get("readonly_reason"),))


def u8_summary_readonly(ui, body):
    R.sec("U8 汇总条：「只读提示」独立一位、中性灰、不并入视频可回收")
    st = (body or {}).get("stats") or {}
    R.contains("U8 汇总条有独立的「只读提示」一位", "['只读提示'", ui)
    R.contains("U8 该位取 video_readonly_groups", "video_readonly_groups", ui)
    R.contains("U8 该位取 video_readonly_bytes", "video_readonly_bytes", ui)
    R.is_true("U8 只读提示用中性灰样式 .stat.ro（不用可回收绿）",
              ".stat.ro" in ui, "没找到 .stat.ro")
    # 绝不并入：不允许出现 reclaim_video + 只读字节 之类的加法
    merged = re.findall(r"reclaim_video[^;,\n]{0,40}\+[^;,\n]{0,40}"
                        r"(?:roB|video_readonly_bytes)", ui)
    R.eq("U8 「视频可回收」不得与只读字节相加（只读一个字节都删不了）",
         [], merged)
    # 定位「视频可回收」那一项，断言取值只来自 reclaim_video
    rows = [l for l in ui.splitlines() if "视频可回收" in l and "[" in l]
    R.is_true("U8 找得到「视频可回收」这一项", bool(rows), "rows=%r" % (rows,))
    if rows:
        R.is_true("U8 「视频可回收」的取值只看 reclaim_video，不含只读体积",
                  "reclaim_video" in rows[0] and "readonly" not in rows[0],
                  "该行=%r" % (rows[0].strip(),))
    # 数据层：两个指标必须同时存在且各有来源
    R.is_true("U8 结果里同时给出只读组数与只读字节（界面两位有用）",
              int(st.get("video_readonly_groups") or 0) >= 1
              and int(st.get("video_readonly_bytes") or 0) > 0,
              "groups=%r bytes=%r" % (st.get("video_readonly_groups"),
                                      st.get("video_readonly_bytes")))


def u9_preset_skip_readonly(ui, groups):
    R.sec("U9 预设 / 全选 / 勾选框 一律跳过只读组")
    for fn in ("presetIncomplete", "presetAds", "selAll"):
        body = _fn_body(ui, fn)
        R.is_true("U9 %s 必须显式跳过只读组（看 g.readonly）" % fn,
                  "readonly" in body,
                  "%s 里没有 readonly 判断，只读组会被批量选中" % fn)
    grp = _fn_body(ui, "vGroupHtml")
    R.is_true("U9 只读组不渲染「勾这一组」复选框",
              "只读组：不提供批量处置" in grp or "只读组不提供批量处置" in grp,
              "只读组的复选框没被去掉")

    ro = [g for g in groups if g.get("readonly")]
    bad = [(g.get("id"), a) for g in ro for a in RO_ACTS
           if ((g.get("actions") or {}).get(a) or {}).get("enabled")]
    R.eq("U9 只读组没有任何删除动作 enabled（预设即便漏判也勾不中）", [], bad)
    R.eq("U9 只读组的份全部 selectable=False（份级也勾不了）", [],
         [p.get("name") for g in ro for p in (g.get("parts") or [])
          if p.get("selectable")])
    R.eq("U9 服务端给出的只读组 export_only 必须可用（勾不中不等于不能导出）", [],
         [g.get("id") for g in ro
          if not ((g.get("actions") or {}).get("export_only") or {})
          .get("enabled")])


def u10_no_fifth_tab(ui):
    R.sec("U10 不新增第五个 Tab（只读组留在「视频归集」里，靠徽标+筛选区分）")
    R.is_false("U10 不存在「只读」专属 Tab（tab==='readonly'）",
               bool(re.search(r"tab\s*===\s*['\"]readonly['\"]", ui)))
    R.is_false("U10 不存在 data-tab=\"readonly\" 之类的第五个页签",
               bool(re.search(r"data-tab\s*=\s*['\"]readonly", ui)))
    R.is_true("U10 视频页用「只读」筛选器区分（['readonly','只读']）",
              "['readonly','只读']" in ui)
    R.contains("U10 筛选器取值用服务端字段 g.readonly", "f==='readonly'", ui)


def u12_no_stale_copy(ui, body):
    R.sec("U12 「未纳入归集」这类错误陈述必须消失（只读组是列出但不提供删除）")
    for bad in ("未纳入归集", "未纳入", "不纳入"):
        R.is_false("U12 ui.html 不得出现「%s」" % bad, bad in ui,
                   "v2.2 之后合集夹的视频**是**纳入结果的，只是不给删除动作")
    blob = json.dumps(body, ensure_ascii=False)
    for bad in ("未纳入归集", "未纳入"):
        R.is_false("U12 接口返回不得出现「%s」" % bad, bad in blob,
                   "kind=videos 的返回体里仍在说旧口径")
    # 新口径必须把"这批视频怎么了"说清楚（只读提示 / 已列为候选）
    R.is_true("U12 界面必须说明合集夹视频「已列为候选 / 作只读提示」",
              ("只读提示" in ui) or ("候选" in ui),
              "界面里找不到新口径说明")


def u13_summary_order(ui):
    R.sec("U13 汇总卡顺序（PRD 6.1）：视频可回收 → 只读提示 → 未完整 → 受保护跳过")
    keys = ("['视频可回收'", "['只读提示'", "['未完整", "['受保护跳过'")
    pos = [ui.find(k) for k in keys]
    R.is_true("U13 汇总卡四项都找得到", all(p >= 0 for p in pos),
              "位置=%r" % (pos,))
    if all(p >= 0 for p in pos):
        R.is_true("U13 四项顺序必须是「视频可回收 → 只读提示 → 未完整 → 受保护跳过」"
                  "（只读提示紧跟可回收，不塞到别处）",
                  pos == sorted(pos), "位置=%r" % (pos,))


# 只读组的"来源"字段名不钉死（服务端实现可自选），但必须能被界面渲染出来。
# 现状：服务端已给 `readonly_source`（形如「合集夹 E:\...」），界面还没渲染它。
RO_SRC_KEYS = ("readonly_src", "readonly_source", "readonly_folders",
               "readonly_dirs", "ro_src", "ro_folders",
               "source_folders", "multi_main_folders")
_DRIVE_PATH = re.compile(r"[A-Za-z]:[\\/][^；;，,`]+")


def _ro_src(g):
    """取只读组的来源。返回 (字段名, [路径...], 原始文案)。

    服务端可能给"展示串"（`合集夹 E:\\...`）也可能给"目录数组"，两种都接受 ——
    这里只负责把路径抠出来核对真伪，不规定字段形态。
    """
    for k in RO_SRC_KEYS:
        v = g.get(k)
        if not v:
            continue
        if isinstance(v, str):
            raw = v
        elif isinstance(v, (list, tuple)):
            raw = "；".join(str(x) for x in v if isinstance(x, str) and x)
        elif isinstance(v, dict):
            raw = "；".join(str(x) for x in v.values()
                            if isinstance(x, str) and x)
        else:
            raw = str(v)
        dirs = [m.strip().rstrip("。;；") for m in _DRIVE_PATH.findall(raw)]
        return k, dirs, raw
    return None, [], ""


def _ro_cross_branch_exists(ui):
    """「跨 M 个合集夹」这个分支是否真的写在交付物里（界面或服务端文案都算）。"""
    src_py = os.path.join(PROJ, "src", "dedupe2", "videos.py")
    try:
        with open(src_py, "r", encoding="utf-8", errors="replace") as f:
            py = f.read()
    except OSError:
        py = ""
    pat = re.compile(r"跨[^`\n]{0,24}个合集夹")
    return bool(pat.search(ui)) or bool(pat.search(py))


def u14_readonly_source(ui, groups):
    R.sec("U14 只读组必须给出来源（PRD 6.3.1：合集夹 <路径> / 跨 N 个合集夹）")
    ro = [g for g in groups if g.get("readonly")]
    R.is_true("U14 前提：合集样本产出了只读组（否则下面全是空转）",
              bool(ro), "只读组=%d / 总组=%d" % (len(ro), len(groups)))
    if not ro:
        R.is_true("U14 前提成立：至少 1 个只读组", False, "没有只读组")
        return

    # 静态①：跨夹分支必须存在（样本里每组只涉及 1 个多正片夹，数据走不到跨夹，
    #        所以只做"代码里有这个分支"的静态断言 —— 不假装数据测过）
    R.is_true("U14 必须有「跨 N 个合集夹」的分支（多夹命中时不糊一串路径）",
              _ro_cross_branch_exists(ui),
              "ui.html 与 videos.py 里都没有「跨 … 个合集夹」的写法")

    # 数据层①：每个只读组都必须带来源（字段名可自选）
    R.eq("U14 每个只读组都必须带来源字段（服务端给，界面才有得显示）", [],
         [g.get("id") for g in ro if not _ro_src(g)[0]])

    for g in ro:
        gid = g.get("id")
        k, dirs, raw = _ro_src(g)
        if not k:
            continue          # 缺失已在上面记红，这里不重复刷屏
        # 静态②：这个字段界面真的用了（服务端给了字段、前端不渲染等于没给）
        R.contains("U14 组 %s：界面确实读取来源字段 %s" % (gid, k), k, ui)
        # 数据层②：文案要说明"这是合集夹"，别只丢一个裸路径
        R.is_true("U14 组 %s：来源里必须出现「合集夹」字样（不是多正片夹这类内部词）"
                  % gid, ("合集夹" in raw) or ("合集夹" in ui),
                  "来源=%r" % (raw,))
        # 数据层③：路径必须是组内某一份的父目录 —— 不许是编的/别的夹
        real = set(os.path.normcase(str((p or {}).get("dir") or ""))
                   for p in (g.get("parts") or []))
        R.is_true("U14 组 %s：来源必须带可核对的路径（否则用户没法找回去）"
                  % gid, bool(dirs), "来源=%r" % (raw,))
        bad = [d for d in dirs if os.path.normcase(d) not in real]
        R.eq("U14 组 %s：来源目录必须等于组内某一份的父目录（不许是编的）" % gid,
             [], bad)



def u11_copy_ban_readonly(ui, body):
    R.sec("U11 S3 新增文案的禁用词扫描（只读组相关）")
    bad = []
    for line in ui.splitlines():
        if "只读" in line:
            hit = banned_hits(line)
            if hit:
                bad.append((line.strip()[:70], hit))
    R.eq("U11 含「只读」的界面文案不得出现附录 B 禁用词", [], bad)
    text = json.dumps(body, ensure_ascii=False)
    text = text.replace("head_fp", "").replace("tail_fp", "")
    R.eq("U11 含只读组的 kind=videos JSON 不得出现附录 B 禁用词",
         [], banned_hits(text))
    # v2.6 契约变更：只读组说明分两档 ——
    #   各份完全一致 → 可「保留一份」（仍不提供"整组一键清理"合集夹）；
    #   不一致 → 明确"不提供一键清理 / 不能一键清理"。
    # 两档都必须给出可操作结论，不能只说"参考"。
    R.is_true("U11 只读组的说明必须给出可操作结论（保留一份 或 不能一键清理）",
              ("保留一份" in ui)
              and ("不提供一键清理" in ui or "不能一键清理" in ui),
              "keep_one 文案/只读说明缺失")
    for g in (body or {}).get("items") or []:
        if not g.get("readonly"):
            continue
        R.eq("U11 组 %s 的只读理由不得含禁用词" % g.get("id"), [],
             banned_hits(str(g.get("readonly_reason") or "")))
        R.eq("U11 组 %s 的标题不得含禁用词" % g.get("id"), [],
             banned_hits(str(g.get("title") or "")))


# ---------------------------------------------------------------- main

def main(argv):
    ui = read_ui()
    print("v2.1 T10 界面契约断言（T04 交付验收，零浏览器依赖）")
    print("被测界面：%s（%d 行）" % (UI_PATH, ui.count("\n") + 1))

    u1_u2_defaults(ui)
    u3_deep_verified_hint(ui)

    A.build_tree()
    httpd, c, st = A.start_server()
    try:
        c.post("/api/scan", {"roots": [A.TREE], "cfg": {}})
        A.wait_scan(c)
        code, body = c.get("/api/result?kind=videos")
        groups = list((body or {}).get("items") or [])
        R.eq("准备：/api/result?kind=videos → 200", 200, code)
        R.is_true("准备：视频组数 > 0（否则下面全是空转）", bool(groups),
                  "groups=%d" % len(groups))
        u4_actions_disabled(ui, groups)
        u5_copy_ban(ui, body)
        u6_bytes_le_reclaim(groups)

        # ---- S3：合集只读组（独立样本树，不干扰上面的组）
        A.build_coll_tree()
        c.post("/api/scan", {"roots": [A.COLL_TREE], "cfg": {}})
        A.wait_scan(c)
        code, body_ro = c.get("/api/result?kind=videos")
        ro_groups = list((body_ro or {}).get("items") or [])
        R.eq("准备：合集样本 /api/result?kind=videos → 200", 200, code)
        u7_readonly_badge(ui, ro_groups)
        u8_summary_readonly(ui, body_ro)
        u9_preset_skip_readonly(ui, ro_groups)
        u10_no_fifth_tab(ui)
        u11_copy_ban_readonly(ui, body_ro)
        u12_no_stale_copy(ui, body_ro)
        u13_summary_order(ui)
        u14_readonly_source(ui, ro_groups)
    finally:
        A.stop_server(httpd)
        # 三棵树都要清：TREE 是本脚本 build_tree() 造的（上一轮漏清，留下 57MB
        # 旧样本，下次运行会"复用旧样本"跑出看似正常的结果 —— 静默失败，不可接受）
        A._rmtree(A.DATA, warn=False)      # 运行时数据目录，删不掉不必吵
        for p in (A.TREE, A.COLL_TREE):
            A._rmtree(p)
    return R.summary()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
