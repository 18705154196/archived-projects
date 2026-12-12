# -*- coding: utf-8 -*-
r"""v2.1 视频归集层 —— 第一轮测试（样本构造 + 纯函数单测 + v2.0 回归对照）。

范围（team-lead 任务书 28 条必测清单）：
  A 状态机 9 条 / B 角色分类 4 条 / C 指纹与比对 4 条 / D 归组与命名 3 条
  E 空间统计 3 条 / F 保留不变量 1 条 / G 性能与降级 2 条 / H v2.0 回归 2 条

**本轮不做 HTTP E2E**（executor / server 正在并行开发），只测：
  * 纯函数（无文件系统依赖，构造已知答案）；
  * 指纹原语（hashing 的 4 个新函数）；
  * Scanner + VideoAnalyzer 端到端（直接调 scan()，不走 HTTP）；
  * 与 v2.0 旧代码（_backup\v2.0-src.zip）的三层结果对照。

约定：
  * 只读被测文件；所有样本都造在 ``E:\fd-test\fixtures``（见 ``tests/fdpaths.py``，
    用 ``FD_TEST_ROOT`` 可整体搬家）；不修改 src 下任何文件。
  * 断言文案全中文，失败时打印「期望 vs 实际」，可直接定位。
  * ``[GAP]`` = 已知缺陷/已知盲区：断言记录的是**产品期望**，当前实现不满足，
    归入 known_gap 而不是失败（不为了让测试变绿而改期望值）。

用法：
    PYTHONPATH=D:/file-dedupe/src python tests/test_videos.py
    PYTHONPATH=D:/file-dedupe/src python tests/test_videos.py --no-v20   # 跳过旧代码对照
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(PROJ, "src"))
sys.path.insert(0, HERE)

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

import fdpaths                                              # noqa: E402
from dedupe2 import hashing, videos as V                    # noqa: E402
from dedupe2.library import Library                        # noqa: E402
from dedupe2.scanner import FileRec, Scanner               # noqa: E402
from make_video_fixtures import CASES, DEFAULT_ROOT, ensure, apparent_bytes  # noqa: E402

FIX = DEFAULT_ROOT
DBDIR = fdpaths.path(fdpaths.DB)
V20_SRC = fdpaths.path(fdpaths.V20_SRC, "src")
V20_ZIP = os.path.join(PROJ, "_backup", "v2.0-src.zip")
CORE_TEST = os.path.join(HERE, "test_core.py")

MB = 1024 ** 2
GB = 1024 ** 3

VIDEO_EXTS = (".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".m4v", ".ts",
              ".webm", ".m2ts", ".rmvb", ".mpg", ".vob")


# ================================================================ 断言框架

class Report(object):
    """极简断言运行器：统计 通过 / 失败 / known_gap，失败必带期望 vs 实际。"""

    def __init__(self):
        self.n_pass = 0
        self.n_fail = 0
        self.n_skip = 0
        self.n_gap = 0
        self.fails = []          # [(name, detail)]
        self.skips = []          # [(name, why)]   前提不成立而未执行的断言
        self.gaps = []           # [(name, detail)]
        self.t0 = time.time()

    def sec(self, title):
        print("\n=== %s ===" % title)

    def _ok(self, name):
        self.n_pass += 1
        print("  [OK]   %s" % name)

    def eq(self, name, expected, actual):
        if expected == actual:
            self._ok(name)
        else:
            detail = "期望 %r，实际 %r" % (expected, actual)
            self.n_fail += 1
            self.fails.append((name, detail))
            print("  [FAIL] %s\n         %s" % (name, detail))

    def ne(self, name, a, b, note=""):
        if a != b:
            self._ok(name)
        else:
            detail = "期望两者不同，实际都是 %r%s" % (a, ("；" + note) if note else "")
            self.n_fail += 1
            self.fails.append((name, detail))
            print("  [FAIL] %s\n         %s" % (name, detail))

    def is_true(self, name, cond, detail=""):
        if cond:
            self._ok(name)
        else:
            d = "期望 True，实际 False" + ("；" + detail if detail else "")
            self.n_fail += 1
            self.fails.append((name, d))
            print("  [FAIL] %s\n         %s" % (name, d))

    def is_false(self, name, cond, detail=""):
        if not cond:
            self._ok(name)
        else:
            d = "期望 False，实际 True" + ("；" + detail if detail else "")
            self.n_fail += 1
            self.fails.append((name, d))
            print("  [FAIL] %s\n         %s" % (name, d))

    def contains(self, name, needle, hay):
        hay = hay if isinstance(hay, str) else ("%s" % (hay,))
        if needle in hay:
            self._ok(name)
        else:
            detail = "期望包含 %r，实际 %r" % (needle, hay)
            self.n_fail += 1
            self.fails.append((name, detail))
            print("  [FAIL] %s\n         %s" % (name, detail))

    def not_contains(self, name, needle, hay):
        hay = hay if isinstance(hay, str) else ("%s" % (hay,))
        if needle not in hay:
            self._ok(name)
        else:
            detail = "期望不包含 %r，实际 %r" % (needle, hay)
            self.n_fail += 1
            self.fails.append((name, detail))
            print("  [FAIL] %s\n         %s" % (name, detail))

    def gap(self, name, desired, detail):
        """known_gap：desired 是「产品期望是否成立」。成立→记为通过；不成立→记 GAP。"""
        if desired:
            self._ok(name + "（已修复，不再是盲区）")
        else:
            self.n_gap += 1
            self.gaps.append((name, detail))
            print("  [GAP]  %s\n         %s" % (name, detail))

    def skipped(self, name, why):
        """显式跳过：既不算通过也不算失败，但**必须在汇总里单独计数**。

        存在的理由：断言"因为前提不成立所以没执行"是测试里最常见的自欺——
        看上去是绿的，其实什么都没验证。凡是无法执行的断言一律走这里，
        并在 summary 里单列，不允许悄悄消失（没有第三条路）。
        """
        self.n_skip += 1
        self.skips.append((name, why))
        print("  [SKIP] %s\n         %s" % (name, why))

    def summary(self):
        used = time.time() - self.t0
        print("\n" + "=" * 72)
        print("测试汇总：通过 %d / 失败 %d / 跳过 %d / known_gap %d（用时 %.1fs）"
              % (self.n_pass, self.n_fail, self.n_skip, self.n_gap, used))
        if self.gaps:
            print("\n已知缺陷 / 已知盲区（记录产品期望，当前实现不满足）：")
            for name, detail in self.gaps:
                print("  [GAP]  %s\n         %s" % (name, detail))
        if self.skips:
            print("\n显式跳过（前提不成立，断言未执行；不是通过）:")
            for name, why in self.skips:
                print("  [SKIP] %s\n         %s" % (name, why))
        if self.fails:
            print("\n失败断言（需判定归属：源码 Bug / 测试 Bug / 口径歧义）：")
            for name, detail in self.fails:
                print("  [FAIL] %s\n         %s" % (name, detail))
        print("=" * 72)
        return 0 if self.n_fail == 0 else 1


R = Report()


# ================================================================ 工具

_seq = [0]


def _db_path(tag):
    os.makedirs(DBDIR, exist_ok=True)
    _seq[0] += 1
    return os.path.join(DBDIR, "%s_%d_%d.db" % (tag, os.getpid(), _seq[0]))


def scan_case(name, video=True, cmp_cap=None, io_budget=None,
              group_limit=8, use_cache=False, roots=None):
    """扫某个用例目录（或给定 roots），返回 ScanResult。"""
    sub = CASES.get(name, name)
    root = os.path.join(FIX, sub)
    return scan_roots(roots or [root], video=video, cmp_cap=cmp_cap,
                      io_budget=io_budget, group_limit=group_limit,
                      use_cache=use_cache, tag=sub)


def scan_roots(roots, video=True, cmp_cap=None, io_budget=None,
               group_limit=8, use_cache=False, tag="root"):
    lib = Library(_db_path(tag))
    sc = Scanner(lib)
    opts = None
    if video:
        # 默认预算取产品默认值 24GiB（= 3 组满载）。旧值 6GiB 会命中 F4 自愈
        # 被抬到 16GiB，专门有 G25b 那组断言在测这条路径，不要在这里复用。
        opts = {"enable": True,
                "group_limit": group_limit,
                "cmp_cap": cmp_cap if cmp_cap is not None else 8 * GB,
                "io_budget": io_budget if io_budget is not None else 24 * GB,
                "use_cache": use_cache}
    try:
        res = sc.scan(roots, min_size=1024, workers=2, do_dirs=True,
                      dir_min_files=2, dir_min_bytes=1, video_opts=opts)
    finally:
        try:
            lib.close()
        except Exception:
            pass
    return res


def groups_of(res):
    return res.video.get("groups") or []


def i_groups(res):
    """活动对象（T03 用），纯函数断言需要它。"""
    return res.video.get("_groups") or []


def find_part(groups, path):
    """在组里按路径找 part（同时查 parts 与 overflow_parts）。"""
    key = os.path.normcase(os.path.abspath(path))
    for g in groups:
        for p in (g["parts"] + g["overflow_parts"]):
            if os.path.normcase(os.path.abspath(p["path"])) == key:
                return g, p
    return None, None


def case_path(name, *parts):
    return os.path.join(FIX, CASES[name], *parts)


def make_rec(path, size, ext=None):
    base = os.path.basename(path)
    i = base.rfind(".")
    e = ext if ext is not None else (base[i:].lower() if i > 0 else "")
    return FileRec(path=path, name=base, ext=e, size=size, mtime=0.0,
                   inode=1, nlink=1, serial="qa01", vol="QA")


def make_part(path, size, residue=None, head_fp=True):
    rec = make_rec(path, size)
    folder = os.path.dirname(path)
    vf = V.VideoFolder(folder)
    main = V.VideoFile(rec, role="main", folder=folder)
    if head_fp:
        main.head_fp = "fp%x" % size
    return V.VideoPart(main, vf, residue=residue or [])


def make_group(parts):
    g = V.VideoGroup(parts=parts)
    g.max_size = max(p.main.size for p in parts) if parts else 0
    for i, p in enumerate(parts):
        p.id = "p%d" % (i + 1)
    return g


def status_index(g):
    return dict(g.get("status_count") or {})


def actions_of(g):
    return g.get("actions") or {}


def ev_text(p):
    return " / ".join(e.get("text", "") for e in (p.get("evidence") or []))


def ev_codes(p):
    return [e.get("code", "") for e in (p.get("evidence") or [])]


def sig_of(res, root):
    """三层结果的"签名"：组内路径排序后的集合（用于与 v2.0 对照）。"""
    def rel(p):
        return os.path.relpath(p, root)
    return {
        "files": sorted(sorted(rel(f.path) for f in g["files"])
                        for g in res.file_groups),
        "dirs": sorted(sorted(rel(d["path"]) for d in g["dirs"])
                       for g in res.dir_groups),
        "progs": sorted(sorted(rel(it["dir"]) for it in g["items"])
                        for g in res.prog_groups),
    }


def video_only(rows):
    out = []
    for row in rows:
        hit = [f for f in row if f.lower().endswith(VIDEO_EXTS)]
        if hit:
            out.append(hit)
    return out


# ================================================================ A. 状态机

def test_state_machine():
    R.sec("A. 状态机（P0-4 / ARCH §4.6，最容易出错）")
    single = scan_case("single")
    gs = groups_of(single)

    # A1 单份无残留 → noref（绝不能是 complete：空真陷阱 ARCH 坑 1）
    g, p = find_part(gs, case_path("single", "S_one", "影片V.mkv"))
    R.is_true("A1 单份无残留的份能找到", p is not None)
    if p:
        R.eq("A1 单份无残留 → 状态 noref", "noref", p["status"])
        R.ne("A1 单份无残留 绝不能判 complete（空真陷阱）",
             "complete", p["status"])
        R.contains("A1 状态文案说明「只有这一份」", "只有这一份",
                   p["status_text"] + ev_text(p))

    # A2 单份 + 同名 .td → incomplete，证据 U1
    g, p = find_part(gs, case_path("single", "S_res", "影片W.mkv"))
    R.is_true("A2 单份+残留的份能找到", p is not None)
    if p:
        R.eq("A2 同目录有 .td 残留 → 状态 incomplete", "incomplete", p["status"])
        R.eq("A2 证据码 = U1", "U1", (ev_codes(p) or [""])[0])
        R.contains("A2 证据文案带残留文件名", "影片W.mkv.td", ev_text(p))

    # A3 A(2.6G)/B(0.4G) 严格前缀 → complete / incomplete，keeper=A
    pre = scan_case("prefix")
    gs = groups_of(pre)
    ga, pa = find_part(gs, case_path("prefix", "A_big", "沙丘2.mkv"))
    gb, pb = find_part(gs, case_path("prefix", "B_pre", "沙丘2.mkv"))
    R.is_true("A3 前缀对两份都能找到", pa is not None and pb is not None)
    if pa and pb:
        R.eq("A3 前缀对归为同一组", ga["id"], gb["id"])
        R.eq("A3 大份 A(2.6G) → 已完整", "complete", pa["status"])
        R.eq("A3 小份 B(0.4G) → 未完整", "incomplete", pb["status"])
        R.eq("A3 小份证据码 = U2", "U2", (ev_codes(pb) or [""])[0])
        R.eq("A3 小份证据级别 = prefix（逐字节已证）", "prefix",
             pb["evidence_level"])
        R.eq("A3 大份证据级别 = prefix", "prefix", pa["evidence_level"])
        R.eq("A3 keeper = 大份 A", pa["id"], ga["keeper_id"])
        R.is_true("A3 小份可勾选（组内另有完整份）", pb["selectable"] is True)

    # A4 尾部 1.5MB 全零 → suspect，证据 S1
    zero = scan_case("zero")
    g, p = find_part(groups_of(zero), case_path("zero", "Z_tail", "影片Y.mkv"))
    R.is_true("A4 尾部全零的份能找到", p is not None)
    if p:
        R.eq("A4 尾部 1.5MB 全零 → 状态 suspect", "suspect", p["status"])
        R.eq("A4 证据码 = S1", "S1", (ev_codes(p) or [""])[0])
        R.contains("A4 证据文案说明尾部空白", "空白", ev_text(p))
        R.contains("A4 证据里的空白体积精确到 1.5 MB", "1.5 MB", ev_text(p))

    # A5 0.94×最大体积 → suspect；恰好 0.95× → 不判（阈值严格小于）
    big = make_part(r"D:\qa\big.mkv", 100 * MB)
    small94 = make_part(r"D:\qa\s94.mkv", int(94 * MB))
    small95 = make_part(r"D:\qa\s95.mkv", int(95 * MB))
    g = make_group([big, small94])
    st, ev = V.decide_status(small94, g)
    R.eq("A5 0.94×最大体积 → suspect", "suspect", st)
    R.eq("A5 0.94× 的证据码 = S2", "S2", (ev[0]["code"] if ev else ""))
    g2 = make_group([make_part(r"D:\qa\big2.mkv", 100 * MB), small95])
    st95, _ = V.decide_status(small95, g2)
    R.ne("A5 恰好 0.95× 不判 suspect（阈值取严格小于）", "suspect", st95)

    # A6 读失败 → unknown，且不得进入任何可处置动作
    r = make_part(r"D:\qa\locked.mkv", 50 * MB)
    r.read_err = True
    r.main.read_why = "locked"
    st, ev = V.decide_status(r, make_group([r]))
    R.eq("A6 读失败 → 状态 unknown", "unknown", st)
    R.eq("A6 读失败的证据码 = R1", "R1", (ev[0]["code"] if ev else ""))
    R.is_false("A6 读失败的份无复选框（selectable=False）",
               V._selectable(r, make_group([r])))

    # A6 端到端：真的不存在的路径（模拟"已被移走"）
    ghost_dir = os.path.join(FIX, "ghost_case")
    ghost = os.path.join(ghost_dir, "不存在的片.mkv")
    lib = Library(_db_path("ghost"))
    try:
        va = V.VideoAnalyzer(lib, cfg={"use_cache": False})
        rec = make_rec(ghost, 20 * MB)
        out = va.run([rec], roots=[FIX])
    finally:
        try:
            lib.close()
        except Exception:
            pass
    gg = (out.get("groups") or [{}])[0]
    gp = (gg.get("parts") or [{}])[0]
    R.eq("A6 端到端：文件读不了 → 状态 unknown", "unknown", gp.get("status"))
    R.eq("A6 端到端：证据码 = R1", "R1", (ev_codes(gp) or [""])[0])
    R.is_true("A6 端到端：文案用人话说清「读不了」（四种原因之一）",
              ev_text(gp) in list(V.READ_TEXT.values()),
              "实际 %r，允许值 %r" % (ev_text(gp), list(V.READ_TEXT.values())))
    R.contains("A6 端到端：文件已不存在时说明「已不在」", "不在", ev_text(gp))
    acts = actions_of(gg)
    R.is_false("A6 读失败时「只清理未完整副本」禁用",
               (acts.get("clean_incomplete") or {}).get("enabled"))
    R.is_false("A6 读失败时「清理整个多余文件夹」禁用",
               (acts.get("clean_folder") or {}).get("enabled"))
    ghost_groups = out.get("_groups") or []
    plan = (V.build_plan(ghost_groups[0], "clean_incomplete", None, [FIX])
            if ghost_groups else None)
    R.eq("A6 读失败的份不产生任何删除单元", 0,
         len(plan.units) if plan else 0)

    # A7 含 !!! 的夹 → 该文件 protected，所有处置动作 disabled，不计 reclaim
    prot = scan_case("protect")
    g, p = find_part(groups_of(prot), case_path("protect", "J_bait", "影片U.mkv"))
    R.is_true("A7 诱饵夹的主视频能找到", p is not None)
    if p:
        R.eq("A7 夹内含 !!! → 主视频 status=protected", "protected", p["status"])
        R.is_true("A7 受保护份 protected=True", p["protected"] is True)
        R.is_false("A7 受保护份无复选框", p["selectable"])
        R.eq("A7 受保护组的可回收空间 = 0", 0, g["reclaim"])
        acts = actions_of(g)
        for k in ("clean_incomplete", "clean_ads", "clean_folder"):
            R.is_false("A7 受保护组动作 %s 禁用" % k,
                       (acts.get(k) or {}).get("enabled"), )
        # 口径说明：export_only 不删任何文件，仍应可用（保留"零改动"路径）
        R.is_true("A7 受保护组「仅导出清单」仍可用（零改动路径）",
                  (acts.get("export_only") or {}).get("enabled") is True)
        R.is_true("A7 受保护跳过计数 ≥ 2（1 份主视频 + 1 个诱饵）",
                  prot.stats.get("video_protected_skip", 0) >= 2,
                  "实际 %r" % prot.stats.get("video_protected_skip"))
        R.eq("A7 受保护组不进可回收统计", 0, prot.stats.get("reclaim_video"))

    # A8 多正片夹（v2.2 S3 口径，team-lead 二次裁定后修订）：
    #   ① 不选代表：合集夹里**每一集**都要成为候选，不再整夹丢弃（v2.1 是 0 组）；
    #   ② **单份不成只读组**：只读组的定义是「≥2 份 且 组内有合集夹成员」。
    #      `multi` 这个样本里 3 集各自在盘上都没有副本 → 按 v2.1 的 noref 组处理
    #      （状态"只有这一份"、**不带只读标记**、reclaim=0、本来就无可删动作）。
    #   ③ `stats.video_multi_main_folders` 与 `video_readonly_groups` 是两个维度：
    #      前者=判为多正片夹的文件夹数（必须还在、≥1），后者=实际产出几个只读组
    #      （这里应当是 0）。
    #   本条期望值是"口径同步"（v2.1 的「0 组」→ S3 的「3 个候选/noref 组」），
    #   不是源码 Bug；但「单份被标成只读」是**实现与裁定的偏差**，须报工程师。
    multi = scan_case("multi")
    mg = groups_of(multi)
    R.eq("A8 多正片夹的 3 集各成一个组（不选代表，不再整夹丢弃）",
         3, len(mg))
    R.is_true("A8 stats.video_multi_main_folders 必须保留且 ≥ 1（两个维度不许合并）",
              multi.stats.get("video_multi_main_folders", 0) >= 1,
              "实际 %r" % multi.stats.get("video_multi_main_folders"))
    mm = multi.video.get("multi_main") or []
    R.is_true("A8 多正片夹的路径被回报（供界面提示）",
              any("M_multi" in (it or {}).get("dir", "") for it in mm),
              "实际 %r" % (mm,))
    # 不选代表：3 个 ep 逐一按路径核在候选里（只看组数会被巧合凑出来）
    cand = set()
    for _g in mg:
        for _p in (list(_g.get("parts") or [])
                   + list(_g.get("overflow_parts") or [])):
            cand.add(os.path.normcase(os.path.abspath(_p.get("path", ""))))
    miss = [p for p in ("ep01.mkv", "ep02.mkv", "ep03.mkv")
            if os.path.normcase(os.path.abspath(
                case_path("multi", "M_multi", p))) not in cand]
    R.eq("A8 多正片夹里每个视频都进了候选（谁也不许被代表掉）", [], miss)
    R.eq("A8 单份不成只读组：这 3 组一律不得带只读标记（按 v2.1 noref 口径）",
         [], [g.get("id") for g in mg if g.get("readonly")])
    R.eq("A8 这 3 组必须是 noref 口径（只有这一份）",
         [], [g.get("id") for g in mg
              if [p.get("status") for p in (g.get("parts") or [])] != ["noref"]])
    R.eq("A8 这 3 组本来就没有可删动作（三动作禁用）",
         [], [(g.get("id"), a) for g in mg
              for a in ("clean_incomplete", "clean_ads", "clean_folder")
              if ((g.get("actions") or {}).get(a) or {}).get("enabled")])
    R.eq("A8 单份不贡献只读组数（video_readonly_groups 必须是 0）",
         0, int(multi.stats.get("video_readonly_groups") or 0))
    R.eq("A8 单份也不贡献只读字节", 0,
         int(multi.stats.get("video_readonly_bytes") or 0))

    # A9 单份组的 part 一律 selectable=False
    _, p1 = find_part(groups_of(scan_case("single")),
                      case_path("single", "S_one", "影片V.mkv"))
    _, p2 = find_part(groups_of(scan_case("single")),
                      case_path("single", "S_res", "影片W.mkv"))
    R.is_false("A9 单份组（无参照）selectable=False", (p1 or {}).get("selectable"))
    R.is_false("A9 单份组（有残留）selectable=False", (p2 or {}).get("selectable"))
    _, p3 = find_part(groups_of(prot), case_path("protect", "J_bait", "影片U.mkv"))
    R.is_false("A9 单份组（受保护）selectable=False", (p3 or {}).get("selectable"))

    # A10 【裁定 ③1】3.1GB 级前缀对（**真文件**，非打桩）：
    #     全局读盘预算不得把"上限之内本可以证完"的份降级成 capped。
    #     旧版 VIDEO_IO_BUDGET=6GiB < 2×8GiB 时，这一组会停在
    #     「疑似未完整 + 抽样一致但未全量核对」，PRD 主场景 1 直接失效。
    bud = scan_case("budget")
    gbud = groups_of(bud)
    _, pb = find_part(gbud, case_path("budget", "Bs_pre", "影片Q.mkv"))
    _, pB = find_part(gbud, case_path("budget", "Bg_big", "影片Q.mkv"))
    R.is_true("A10 3.1GB 级前缀对产出了 1 组", len(gbud) == 1,
              "实际 %d 组" % (len(gbud),))
    R.eq("A10 小份(0.35G)判「没下完」", "incomplete", (pb or {}).get("status"))
    R.eq("A10 大份(3.1G)判「已完整」", "complete", (pB or {}).get("status"))
    R.eq("A10 小份证据级别必须是 prefix（逐字节已证），不许是 sample",
         "prefix", (pb or {}).get("evidence_level"))
    R.is_false("A10 小份不许被标 capped（预算不得架空单组上限）",
               (pb or {}).get("capped"))
    R.eq("A10 统计里 video_io_budget_hit 必须为 0（预算没被撞到）", 0,
         bud.stats.get("video_io_budget_hit"))
    R.eq("A10 可回收 = 未完整那份的体积（已证是完整大份的前缀，删之无损）",
         int(0.35 * GB), (gbud[0] or {}).get("reclaim") if gbud else None)


# ================================================================ B. 角色分类

def _roles(files, folder):
    roles, main, multi, reason = V.classify_folder(
        files, {"folder": folder, "roots": []})
    return roles, main, multi, reason


def test_roles():
    R.sec("B. 角色分类（P0-2，判定链顺序是重点）")

    # B10 顺序断言：字幕优先于广告（名字带"更多资源/关注/www."的 .srt 仍是字幕）
    folder = r"D:\qa\role1"
    main = make_rec(os.path.join(folder, "影片名.mkv"), 10 * GB)
    sub = make_rec(os.path.join(folder, "影片名-更多资源请关注www.xxx.com.srt"),
                   int(0.1 * MB))
    roles, m, multi, reason = _roles([main, sub], folder)
    R.eq("B10 名字含推广词的字幕 → 角色 sub（字幕优先于广告）",
         "sub", roles.get(sub.path))
    R.eq("B10 字幕不产生广告原因", "", V.ad_reason(sub, main))
    R.eq("B10 夹内主视频判定不受影响", main.path, m.path if m else None)

    # B11 反向边界（产品经理专门给的）：1.2MB 的推广视频 → 广告，不得判字幕
    folder = r"D:\qa\role2"
    big = make_rec(os.path.join(folder, "沙丘2.mkv"), 22 * GB)
    ad = make_rec(os.path.join(folder, "解压密码www.abc.com.mp4"), int(1.2 * MB))
    roles, m, multi, reason = _roles([big, ad], folder)
    R.eq("B11 「解压密码www.abc.com.mp4」→ 角色 ad（不得判字幕）",
         "ad", roles.get(ad.path))
    R.ne("B11 该文件不得被判字幕", "sub", roles.get(ad.path))
    R.eq("B11 广告原因 = video_small（体积占比 <10%）",
         "video_small", V.ad_reason(ad, big))
    R.eq("B11 主视频 = 22GB 那份", big.path, m.path if m else None)

    # 端到端复核：同一个夹在真实扫描里也是 ad / subtitles 的关系
    roles_res = scan_case("roles")
    g, p = find_part(groups_of(roles_res),
                     case_path("roles", "R_main", "沙丘2 4K.mkv"))
    R.is_true("B11 端到端：22GB 主视频的份能找到", p is not None)
    if p:
        ad_names = [a["name"] for a in p["ads"]]
        sub_names = [s["name"] for s in p["subtitles"]]
        R.contains("B11 端到端：1.2MB 推广视频进广告列表",
                   "解压密码www.abc.com.mp4", " / ".join(ad_names))
        R.not_contains("B11 端到端：1.2MB 推广视频不进字幕列表",
                       "解压密码www.abc.com.mp4", " / ".join(sub_names))
        R.contains("B10 端到端：带推广词的字幕进字幕列表",
                   "影片名-更多资源请关注www.xxx.com.srt", " / ".join(sub_names))
        R.not_contains("B10 端到端：该字幕不进广告列表",
                       "影片名-更多资源请关注www.xxx.com.srt",
                       " / ".join(ad_names))
        R.eq("B12 端到端：>=20MB 的图片不算广告（其他无关）", 0,
             len([n for n in ad_names if n == "自己的素材.png"]))

    # B12 广告阈值取等号
    m100 = make_rec(r"D:\qa\t100\m.mkv", 100 * MB)
    v10 = make_rec(r"D:\qa\t100\v10.mp4", 10 * MB)              # 恰好 10%
    v999 = make_rec(r"D:\qa\t100\v999.mp4", 9990 * 1024)        # 9.99%
    R.eq("B12 视频占比恰好 10% → 不判广告", "", V.ad_reason(v10, m100))
    R.eq("B12 视频占比 9.99% → 判广告", "video_small", V.ad_reason(v999, m100))
    img199 = make_rec(r"D:\qa\t100\i199.jpg", int(19.9 * MB))
    img20 = make_rec(r"D:\qa\t100\i20.jpg", 20 * MB)
    R.eq("B12 图片 19.9MB → 判广告", "image", V.ad_reason(img199, m100))
    R.eq("B12 图片恰好 20MB → 不判广告（严格小于）", "",
         V.ad_reason(img20, m100))
    txt099 = make_rec(r"D:\qa\t100\t099.txt", MB - 1)
    txt1 = make_rec(r"D:\qa\t100\t1.txt", MB)
    R.eq("B12 文本 0.99MB → 判广告", "text", V.ad_reason(txt099, m100))
    R.eq("B12 文本恰好 1MB → 不判广告（严格小于）", "",
         V.ad_reason(txt1, m100))
    url = make_rec(r"D:\qa\t100\x.url", 5 * MB)
    R.eq("B12 .url 快捷方式不论大小 → 判广告", "link", V.ad_reason(url, m100))
    kw = make_rec(r"D:\qa\t100\扫码关注公众号.txt", 5 * MB)
    R.contains("B12 名字命中推广词 → 判广告", "keyword:",
               V.ad_reason(kw, m100) or "")

    # B13 7 种字幕扩展名全覆盖，且永不进任何预设
    folder = r"D:\qa\role3"
    main = make_rec(os.path.join(folder, "正片.mkv"), 2 * GB)
    subs = [make_rec(os.path.join(folder, "字幕%s" % e), 4096)
            for e in sorted(V.SUB_EXTS)]
    R.eq("B13 字幕扩展名共 7 种", 7, len(V.SUB_EXTS))
    ok_all = True
    for f in subs:
        if not V.is_subtitle(f.ext):
            ok_all = False
    R.is_true("B13 srt/ass/ssa/sub/idx/vtt/sup 全部被识别为字幕", ok_all,
              "未识别：%r" % [f.ext for f in subs if not V.is_subtitle(f.ext)])
    roles, m, multi, reason = _roles([main] + subs, folder)
    bad = [f.name for f in subs if roles.get(f.path) != "sub"]
    R.eq("B13 7 种字幕的角色全部为 sub", [], bad)
    R.eq("B13 字幕永远不是广告", [],
         [f.name for f in subs if V.ad_reason(f, main)])
    # 端到端：预设（clean_ads）的删除单元里不得出现字幕
    g, p = find_part(groups_of(roles_res),
                     case_path("roles", "R_main", "沙丘2 4K.mkv"))
    if p and i_groups(roles_res):
        ig = i_groups(roles_res)[0]
        plan = V.build_plan(ig, "clean_ads", None, [FIX])
        unit_paths = [u["path"] for u in plan.units]
        sub_paths = [s["path"] for s in p["subtitles"]]
        leaked = [x for x in sub_paths if x in unit_paths]
        R.eq("B13 「选中所有广告文件」的单元里一个字幕都没有", [], leaked)
        for e in (".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt", ".sup"):
            R.eq("B13 预设不含 %s 文件" % e, [],
                 [x for x in unit_paths if x.lower().endswith(e)])
    else:
        R.is_true("B13 前提：roles 用例必须找到主视频份且有活动组对象", False,
                  "p=%r groups=%d" % (p is not None, len(i_groups(roles_res))))
        R.skipped("B13 预设删除单元不含字幕（8 条断言）",
                  "前提不成立，断言未执行")


# ================================================================ C. 指纹与比对

def test_fingerprints(scratch):
    R.sec("C. 指纹与比对（P0-6 / ARCH §4.2 F2、§10.1）")

    # C14 head_fp 与 size 无关（同一文件用不同 size 入参 → 同指纹）
    p = case_path("two", "T1", "影片T.mkv")
    f2 = hashing.head_fp(p, 2 * MB)
    f5 = hashing.head_fp(p, 5 * MB)
    f9 = hashing.head_fp(p, 9 * MB)
    R.is_true("C14 head_fp 与 size 入参无关（2MB/5MB/9MB 同指纹）",
              f2 is not None and f2 == f5 == f9,
              "2MB=%r 5MB=%r 9MB=%r" % (f2, f5, f9))
    R.eq("C14 head_fp 长度 = 32 hex（blake2b-16）", 32, len(f2 or ""))

    # C15 第 1000 字节差 1 → 不同；256KB 之外差 1 → 相同（F1 的直接推论）
    base = os.path.join(scratch, "head_base.bin")
    with open(base, "wb") as f:
        f.write(hashing_head_data())
    alt1000 = os.path.join(scratch, "head_1000.bin")
    with open(alt1000, "wb") as f:
        f.write(hashing_head_data(1000))
    alt300k = os.path.join(scratch, "head_300k.bin")
    with open(alt300k, "wb") as f:
        f.write(hashing_head_data(300000))
    size = os.path.getsize(base)
    hb, h1000, h300k = (hashing.head_fp(base, size), hashing.head_fp(alt1000, size),
                        hashing.head_fp(alt300k, size))
    R.ne("C15 第 1000 字节差 1 → head_fp 不同", hb, h1000)
    R.eq("C15 256KB 之外差 1 字节 → head_fp 相同（符合 F1）", hb, h300k)
    R.is_true("C15 HEAD_FP_LEN(256KB) < PREFIX_MIN(1MB)（F1 不变式）",
              hashing.HEAD_FP_LEN < V.PREFIX_MIN,
              "HEAD_FP_LEN=%d PREFIX_MIN=%d" % (hashing.HEAD_FP_LEN,
                                                V.PREFIX_MIN))

    # C16 cmp_prefix 四态：same / diff / cap / deadline
    small = os.path.join(scratch, "cmp_small.bin")
    big = os.path.join(scratch, "cmp_big.bin")
    data = hashing_head_data(size=4 * MB)
    with open(small, "wb") as f:
        f.write(data[:1 * MB])
    with open(big, "wb") as f:
        f.write(data)
    r = hashing.cmp_prefix(small, big, 1 * MB, 8 * GB, None)
    R.eq("C16 完全相同 → verdict=same", "same", r["verdict"])
    R.eq("C16 same 时比较字节数 = 1MB", 1 * MB, r["compared"])
    bad = os.path.join(scratch, "cmp_bad.bin")
    d2 = bytearray(data[:1 * MB])
    d2[0] = (d2[0] + 1) % 256
    with open(bad, "wb") as f:
        f.write(bytes(d2))
    r = hashing.cmp_prefix(bad, big, 1 * MB, 8 * GB, None)
    R.eq("C16 第 1 字节不同 → verdict=diff", "diff", r["verdict"])
    R.eq("C16 diff 的位置 = 0", 0, r["at"])
    r = hashing.cmp_prefix(small, big, 4 * MB, 1 * MB, None)
    R.eq("C16 待比 4MB 但 cap=1MB → verdict=cap", "cap", r["verdict"])
    R.is_true("C16 cap 时比较字节数 ≤ cap", r["compared"] <= 1 * MB,
              "compared=%d cap=%d" % (r["compared"], 1 * MB))
    r = hashing.cmp_prefix(small, big, 1 * MB, 8 * GB, time.time() - 1)
    R.eq("C16 deadline 已过 → verdict=cap（保守降级）", "cap", r["verdict"])

    # C17 同尺寸同片头不同正片（第 300KB 差 1 字节）→ 已知盲区，记录当前行为
    sh = scan_case("samehead")
    gs = groups_of(sh)
    ga, pa = find_part(gs, case_path("samehead", "H1", "影片Z.mkv"))
    gb, pb = find_part(gs, case_path("samehead", "H2", "影片Z.mkv"))
    R.is_true("C17 两份同尺寸样本都能找到", pa is not None and pb is not None)
    grouped = bool(ga and gb and ga["id"] == gb["id"])
    R.eq("C17 两份尺寸完全相同", pa["size"] if pa else None,
         pb["size"] if pb else None)
    R.gap("C17 同尺寸同片头、第 300KB 差 1 字节 → 快扫期望**不归组**",
          not grouped,
          "当前实现把它们归为同一组（id=%s），两份都判 complete。"
          "原因：同尺寸特例只比头 256KB + 尾 128KB（PRD 5.3③ 的口径），"
          "300KB 处的差异落在两块之间 → 快扫看不见。这是**已裁定的口径**，"
          "不是实现缺陷；但必须保证「点深度校验一定能纠正」（见 C17b/C17c），"
          "否则同尺寸不同源会被误判为同一份而误删。"
          % (ga["id"] if ga else "?"))
    if grouped:
        R.eq("C17 该组证据级别只能是 sample（不得声称已逐字节核对）",
             "sample", ga["evidence_level"])
        R.is_false("C17 该组 deep_verified 必须为 False（快扫没做深度校验）",
                   ga["deep_verified"])
        R.eq("C17 该组发出 CAP/盲区提示以外的风险提示不影响结论", "sample",
             pb["evidence_level"])
    else:
        R.skipped("C17 盲区组内的证据级别/deep_verified 断言",
                  "两份未被归为一组（盲区已修复或样本变化），组内断言无从执行")

    # C17b 深度校验（深度校验 = 用户手动补全量核对）能否纠正这个盲区
    roots = [case_path("samehead")]
    if i_groups(sh):
        lib = Library(_db_path("deep"))
        try:
            ig = i_groups(sh)[0]
            report, new_groups = V.deep_verify_group(
                ig, lib=lib, roots=roots, full_hash=True)
            moved = report.get("moved") or []
            R.is_true("C17b 深度校验（full_hash=True）能把不同源的份拆出本组",
                      len(moved) >= 1,
                      "moved=%r report=%r" % (moved, report))
            R.is_true("C17b 深度校验报告了读盘字节数", report.get("bytes_read", 0) > 0,
                      "bytes_read=%r" % report.get("bytes_read"))
        finally:
            try:
                lib.close()
            except Exception:
                pass
    else:
        R.is_true("C17b 深度校验需要活动组对象", False, "拿不到 _groups")

    # C17c 比 C17b 狠一点：默认参数（full_hash=False）也必须能纠正。
    # 若只有 full_hash=True 才纠得动，那就等于"默认配置下同尺寸不同源会被误删"，
    # 调用方一旦忘了传参就是生产事故 —— 这条断言专门盯住这个入口。
    sh2 = scan_case("samehead")
    if i_groups(sh2):
        lib2 = Library(_db_path("deep2"))
        try:
            ig2 = i_groups(sh2)[0]
            before_parts = len(ig2.parts)
            rep2, _ng2 = V.deep_verify_group(ig2, lib=lib2, roots=roots)
            moved2 = rep2.get("moved") or []
            R.is_true("C17c 默认参数（full_hash=False）的深度校验也能拆出不同源的份",
                      len(moved2) >= 1, "moved=%r report=%r" % (moved2, rep2))
            R.is_true("C17c 拆组后原组至少还剩 1 份（不得把组清空）",
                      len(ig2.parts) >= 1,
                      "拆前 %d 份，拆后 %d 份" % (before_parts, len(ig2.parts)))
            R.is_true("C17c 深度校验报告了新组（被拆出的份要独立成 noref）",
                      len(_ng2) >= 1, "new_groups=%d" % (len(_ng2),))
            # 【裁定 ③2】被拆出来的那份必须降级成「只有这一份」，
            # 否则界面上它仍是"已完整"的成员，用户会以为还能跟别人比。
            moved_id = moved2[0].get("part_id") if moved2 else ""
            cut = None
            for g2 in _ng2:
                for p in g2.parts:
                    if p.id == moved_id:
                        cut = p
            R.is_true("C17c 被拆出的份能找到", cut is not None,
                      "moved_id=%r new_groups=%r" % (moved_id, _ng2))
            if cut is not None:
                # deep_verify 只改关系，不改 status（status 由 _decide 统一算）；
                # server 的 _vrefresh 会紧跟一次 _decide，这里显式模拟它，
                # 断言"刷新后"对用户可见的结果 —— 否则就是在验内部脏状态。
                home = [g2 for g2 in _ng2 if cut in g2.parts]
                V.VideoAnalyzer(None)._decide(home)
                R.eq("C17c 被拆出的份刷新后转成 noref（无参照）", "noref",
                     cut.status)
                R.is_false("C17c 被拆出的份不再可勾选（单份组）", cut.selectable)
        finally:
            try:
                lib2.close()
            except Exception:
                pass
    else:
        R.is_true("C17c 需要活动组对象做深度校验", False, "拿不到 _groups")

    # C17d 反面：同尺寸**真一致**的两份，深度校验后必须升级成"已整份核对"，
    #      而且重算（recompute）不许把它打回 sample —— 这是裁定 ③2 的配套：
    #      只改 evidence_level 而不留 full_verified 标记，_decide 每轮都会重算，
    #      升级会被静默回退，界面上的"已整份核对"就永远是假的。
    tw = scan_case("two")
    if i_groups(tw):
        lib3 = Library(_db_path("deep3"))
        try:
            ig3 = i_groups(tw)[0]
            rep3, ng3 = V.deep_verify_group(ig3, lib=lib3,
                                            roots=[case_path("two")])
            R.eq("C17d 同尺寸真一致的组不许被拆开", 0,
                 len(rep3.get("moved") or []))
            lv = sorted(set(p.evidence_level for p in ig3.parts))
            R.eq("C17d 逐字节核过后证据级别升到 full", ["full"], lv)
            R.is_true("C17d 两份都打了 full_verified 标记",
                      all(getattr(p, "full_verified", False) for p in ig3.parts),
                      "flags=%r" % ([getattr(p, "full_verified", None)
                                     for p in ig3.parts],))
            R.eq("C17d _part_level 认 full_verified → 重算也不会打回 sample",
                 "full", V._part_level(ig3.parts[0]))
            va2 = V.VideoAnalyzer(None)
            try:
                va2.recompute([ig3], roots=[case_path("two")])
                lv2 = sorted(set(p.evidence_level for p in ig3.parts))
                R.eq("C17d recompute 之后仍是 full（升级不被静默回退）",
                     ["full"], lv2)
            except Exception as exc:
                R.is_true("C17d recompute 复算可用", False, "%r" % (exc,))
        finally:
            try:
                lib3.close()
            except Exception:
                pass
    else:
        R.is_true("C17d 需要活动组对象", False, "拿不到 _groups")


def hashing_head_data(flip_at=None, size=512 * 1024):
    """确定性数据：前半段非零、后半段非零，方便定位差异字节。"""
    data = bytearray()
    for i in range(size):
        data.append(((i * 37 + 11) % 250) + 1)
    if flip_at is not None:
        data[flip_at] = (data[flip_at] % 250) + 1
    return bytes(data)


# ================================================================ D. 归组与命名

def test_naming():
    R.sec("D. 归组与命名（P0-3 / ARCH §6.7、§10.1）")
    n = V.norm_title

    # D18：40 组正反例（正例=归一化后必须相等；反例=不得相等）
    pos = [
        ("沙丘2.mkv", "沙丘2 (1).mkv", "去 (1) 重复标记"),
        ("沙丘2.mkv", "沙丘2（2）.mkv", "去全角 (2) 重复标记"),
        ("沙丘2.mkv", "沙丘2 - 副本.mkv", "去「- 副本」"),
        ("沙丘2.mkv", "沙丘2 - 复件.mkv", "去「- 复件」"),
        ("沙丘2.mkv", "沙丘2 copy.mkv", "去 copy"),
        ("片名.mkv", "片名(1)(2).mkv", "循环去多重重复标记"),
        ("The.Wandering.Earth.3.2027.2160p.BluRay.x265.mkv",
         "The Wandering Earth 3 2027 4K HDR DV x264 DTS.mkv",
         "去分辨率/编码/音轨标签 + 去标点"),
        ("电影[www.abc.com].mkv", "电影.mkv", "去方括号站名"),
        ("电影【更多资源】.mkv", "电影.mkv", "去【】推广词"),
        ("Movie (2024) [1080p][x265][www.abc.com].mp4", "Movie.mkv",
         "去圆括号年份 + 方括号标签 + 站名"),
        ("Movie_Name.mkv", "movie name.mkv", "去下划线/空格 + 大小写"),
        ("Movie-Name.mkv", "Movie.Name.mkv", "去分隔符差异"),
        ("片名 hq.mkv", "片名.mkv", "去 hq 标签"),
        ("片名 1080p.mkv", "片名.mkv", "去 1080p 标签"),
        ("片名 2160p.mkv", "片名.mkv", "去 2160p 标签"),
        ("片名 4k.mkv", "片名.mkv", "去 4k 标签"),
        ("片名 bluray.mkv", "片名.mkv", "去 bluray 标签"),
        ("片名 web-dl.mkv", "片名.mkv", "去 web-dl 标签"),
        ("片名 x264.mkv", "片名.mkv", "去 x264 标签"),
        ("片名 x265.mkv", "片名.mkv", "去 x265 标签"),
        ("片名 h264.mkv", "片名.mkv", "去 h264 标签"),
        ("片名 hevc.mkv", "片名.mkv", "去 hevc 标签"),
        ("片名 aac.mkv", "片名.mkv", "去 aac 标签"),
        ("片名 dts.mkv", "片名.mkv", "去 dts 标签"),
        ("片名 hdr.mkv", "片名.mkv", "去 hdr 标签"),
        ("片名 720p.mkv", "片名 1080p.mkv", "不同分辨率的同一片 → 归一成同一串"),
        ("片名 (1).mkv", "片名 (2).mkv", "两份重复下载标记 → 归一成同一串"),
    ]
    neg = [
        ("沙丘2.mkv", "沙丘3.mkv", "不同集数不得归一成同一串"),
        ("流浪地球2.mkv", "流浪地球3.mkv", "不同集数不得归一成同一串"),
        ("MovieA.mkv", "MovieB.mkv", "不同片名不得归一成同一串"),
        ("电影A.mkv", "电影B.mkv", "不同中文名不得归一成同一串"),
        ("片名1.mkv", "片名2.mkv", "不同序号不得归一成同一串"),
        ("The.Matrix.1999.mkv", "The.Matrix.Reloaded.2003.mkv",
         "同一系列不同部不得归一成同一串"),
        ("Season1.mkv", "Season2.mkv", "不同季不得归一成同一串"),
        ("Abc.Def.mkv", "Abc.Ghi.mkv", "不同后缀段不得归一成同一串"),
        ("片名-上.mkv", "片名-下.mkv", "上下集不得归一成同一串"),
        ("123.mkv", "456.mkv", "纯数字名不得归一成同一串"),
        ("电影 S01E01.mkv", "电影 S01E02.mkv", "不同集不得归一成同一串"),
        ("Dune.2021.mkv", "Dune.2024.mkv", "不同年份版本不得归一成同一串"),
        ("影片甲.mkv", "影片乙.mkv", "不同中文单字不得归一成同一串"),
    ]
    idx = 0
    for a, b, why in pos:
        idx += 1
        R.eq("D18-%02d 正例：%s（%s）" % (idx, a, why), n(a), n(b))
    for a, b, why in neg:
        idx += 1
        R.ne("D18-%02d 反例：%s vs %s（%s）" % (idx, a, b, why), n(a), n(b))

    # 标签必须真的从结果里消失（不是碰巧相等）
    t = n("The.Wandering.Earth.3.2027.2160p.BluRay.x265.mkv")
    for tag in ("2160p", "x265", "bluray", "1080p", "hevc", "dts"):
        R.not_contains("D18-标签剔除：结果不含 %s" % tag, tag, t)
    R.eq("D18-纯符号名回退为非空串", True, bool(n("★☆纯符号★☆.mkv")))
    R.eq("D18-只有扩展名的怪名字回退为非空串", True, bool(n("....mkv")))
    R.is_true("D18-空输入返回空串", n("") == "")
    # PRD 5.3 明写「去 (1)(2)_final copy 等重复标记」→ `_final copy` 必须整段去掉
    R.eq("D18-19 去「_final copy」重复标记（PRD 5.3 明写）",
         "沙丘2", n("沙丘2_final copy.mkv"))

    # D19 相似度阈值 0.85：0.84 不达标、0.86 达标
    base = _sim_base()
    a86 = _sim_mutate(base, 7)
    a84 = _sim_mutate(base, 8)
    s86 = V.name_similarity(base, a86)
    s84 = V.name_similarity(base, a84)
    R.is_true("D19 相似度 0.86 ≥ 0.85 → 归组", s86 >= V.SIM_THRESHOLD,
              "实际 sim=%r 阈值=%r" % (s86, V.SIM_THRESHOLD))
    R.is_true("D19 相似度 0.84 < 0.85 → 不归组", s84 < V.SIM_THRESHOLD,
              "实际 sim=%r 阈值=%r" % (s84, V.SIM_THRESHOLD))
    R.eq("D19 阈值常量 = 0.85", 0.85, V.SIM_THRESHOLD)
    # 口径记录：ARCH §10.1 的示例「流浪地球3 vs 流浪地球3-高清 ≥ 0.85」在
    # SequenceMatcher.ratio 下数学上不可能成立（上界 2*5/13≈0.769），
    # 这里断言"剪枝没有错"，并把冲突写入报告。
    up = 2.0 * min(5, 7) / (5 + 7)
    R.is_true("D19 口径记录：短名相似度上界 0.769 < 0.85（ARCH §10.1 示例不可达）",
              up < V.SIM_THRESHOLD, "上界=%r" % up)
    R.eq("D19 短名相似度按上界剪枝归零（剪枝本身等价，不是 Bug）", 0.0,
         V.name_similarity("流浪地球3", "流浪地球3-高清"))

    # D20 单组份数上限 8：9 份 → 8 份进组 + 1 份 overflow，overflow 不参与处置
    eq = scan_case("equal")
    gs = groups_of(eq)
    R.eq("D20 9 份完全相同只产生 1 组", 1, len(gs))
    if gs:
        g = gs[0]
        R.eq("D20 组内份数 = 8（上限）", 8, g["count"])
        R.eq("D20 overflow 份数 = 1", 1, g["overflow"])
        R.eq("D20 overflow 体积 = 2MB", 2 * MB, g["overflow_bytes"])
        R.eq("D20 整组占用含 overflow = 18MB", 18 * MB, g["total_bytes"])
        R.eq("D20 可回收不含 overflow = 14MB", 14 * MB, g["reclaim"])
        of = g["overflow_parts"][0]
        R.is_false("D20 overflow 份 selectable=False", of["selectable"])
        R.eq("D20 overflow 份状态 = unknown", "unknown", of["status"])
        R.eq("D20 overflow 份证据码 = L1", "L1", (ev_codes(of) or [""])[0])
        if i_groups(eq):
            ig = i_groups(eq)[0]
            paths = set()
            for act in ("clean_incomplete", "clean_ads", "clean_folder"):
                plan = V.build_plan(ig, act, None, [FIX])
                for u in plan.units:
                    paths.add(os.path.normcase(u["path"]))
            R.is_false("D20 overflow 份不参与任何处置（不在删除单元里）",
                       os.path.normcase(of["path"]) in paths)
        else:
            R.skipped("D20 overflow 份不在删除单元里", "拿不到活动组对象")
    else:
        R.skipped("D20 组内份数/overflow/占用 等 9 条断言",
                  "equal 用例没有产出组，组内断言无从执行（已由上面那条红色定位）")


_SIM_RND = "kxqvbnwmstdfghpzrlcj"


def _sim_base(n=50):
    """确定性伪随机串（非周期，保证 SequenceMatcher 的匹配块就是"逐位相同"）。"""
    out = []
    seed = 20261027
    for _ in range(n):
        seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
        out.append(_SIM_RND[seed % len(_SIM_RND)])
    return "".join(out)


def _sim_mutate(s, k):
    b = list(s)
    for j in range(k):
        pos = 1 + j * 6
        b[pos] = "y" if s[pos] != "y" else "z"
    return "".join(b)


# ================================================================ E. 空间统计

def test_space():
    R.sec("E. 空间统计（P0-9 / PRD 5.4、ARCH §4.7）")

    # E21 可回收基准 = 体积最大的已完整份；多完整份共存时 reclaim 不随勾选变化
    two = scan_case("two")
    gs = groups_of(two)
    R.eq("E21 2 份完全相同的样本产生 1 组", 1, len(gs))
    if gs:
        g = gs[0]
        R.eq("E21 两份都判「已完整」", 2, status_index(g).get("complete"))
        R.eq("E21 整组占用 = 10MB", 10 * MB, g["total_bytes"])
        R.eq("E21 可回收 = 全组占用 − 保留份占用 = 5MB", 5 * MB, g["reclaim"])
        keeper = [p for p in g["parts"] if p["id"] == g["keeper_id"]]
        R.eq("E21 keeper 指向组内一份", 1, len(keeper))
        if keeper:
            R.eq("E21 可回收 = total − keeper.occupied", g["total_bytes"] -
                 keeper[0]["occupied"], g["reclaim"])
        R.is_true("E21 keeper 是「已完整」的那份", bool(keeper and
                                                        keeper[0]["status"] == "complete"))
        # 裁定 2：多份完整时只有 keeper 带"建议留"，其余带 also_complete 副标记
        also = [p for p in g["parts"] if p.get("also_complete")]
        R.eq("E21 非 keeper 的完整份带 also_complete 副标记", 1, len(also))
        # 勾选变化不影响 reclaim（reclaim 是组级派生值，不随 selections 变）
        if i_groups(two):
            ig = i_groups(two)[0]
            before = ig.reclaim_raw
            other = [p.id for p in ig.parts if p.id != ig.keeper_id]
            V.build_plan(ig, "clean_incomplete", other or None, [FIX])
            R.eq("E21 勾选非 keeper 的那份后 reclaim 不变（不随勾选浮动）",
                 before, ig.reclaim_raw)
        else:
            R.skipped("E21 reclaim 不随勾选浮动", "拿不到活动组对象")
    else:
        R.skipped("E21 组内占用/keeper/also_complete 等 6 条断言",
                  "two 用例没有产出组，组内断言无从执行（已由上面那条红色定位）")

    # E22 受保护份从 reclaim 中扣除
    bg = scan_case("baitgrp")
    gs = groups_of(bg)
    R.eq("E22 受保护份 + 完整份同组的样本产生 1 组", 1, len(gs))
    if gs:
        g = gs[0]
        R.eq("E22 组内 2 份", 2, g["count"])
        R.eq("E22 整组占用 = 12MB", 12 * MB, g["total_bytes"])
        R.eq("E22 受保护份的 6MB 从可回收中扣除 → reclaim=0", 0, g["reclaim"])
        R.eq("E22 受保护份不计入 reclaim_unique", 0, g["reclaim_unique"])
        R.eq("E22 stats.video_reclaim 不包含受保护份", 0,
             bg.stats.get("reclaim_video"))
    else:
        R.skipped("E22 组内占用/reclaim 共 5 条断言",
                  "baitgrp 用例没有产出组（已由上面那条红色定位）")

    # E24 【裁定 S1】可回收 = 可选中且非 keeper 的份的占用之和
    sus = scan_case("suspect")
    gs = groups_of(sus)
    R.is_true("E24 两份「尾部全零」的同内容文件产出 1 组", len(gs) == 1,
              "实际 %d 组" % (len(gs),))
    if gs:
        g = gs[0]
        cnt = status_index(g)
        R.eq("E24 两份都判「可能没下完」(suspect)", 2, cnt.get("suspect"))
        # 裁定 S1：suspect 的份用户可手动勾选 → 它的占用算可回收；
        # 只有"受保护 / 超上限 / 无法处置"才是 0。
        R.eq("E24 suspect 组的 reclaim = 非 keeper 那份的占用（40MB）",
             40 * MB, g["reclaim"])
        R.eq("E24 suspect 组的 reclaim_unique 同口径", 40 * MB,
             g["reclaim_unique"])
        R.is_true("E24 suspect 组的份仍保留复选框（可手动勾选）",
                  any(p.get("selectable") for p in (g["parts"] or [])),
                  "parts=%r" % ([p.get("selectable") for p in
                                 (g["parts"] or [])],))
    else:
        R.skipped("E24 suspect 状态与 reclaim 共 4 条断言",
                  "suspect 用例没有产出组（已由上面那条红色定位）")

    # E23 含 !!! 目录的组 reclaim=0、处置动作 disabled
    prot = scan_case("protect")
    gs = groups_of(prot)
    R.is_true("E23 含 !!! 的用例必须产出 1 组（否则本节全部空转）",
              len(gs) == 1, "实际 %d 组" % (len(gs),))
    if gs:
        g = gs[0]
        R.eq("E23 含 !!! 的组的 reclaim = 0", 0, g["reclaim"])
        R.eq("E23 含 !!! 的组的 reclaim_unique = 0", 0, g["reclaim_unique"])
        acts = actions_of(g)
        n_disabled = sum(1 for k in ("clean_incomplete", "clean_ads",
                                     "clean_folder")
                         if not (acts.get(k) or {}).get("enabled"))
        R.eq("E23 三个删除类动作全部禁用", 3, n_disabled)
        if i_groups(prot):
            ig = i_groups(prot)[0]
            for act in ("clean_incomplete", "clean_ads", "clean_folder"):
                plan = V.build_plan(ig, act, None, [FIX])
                R.eq("E23 含 !!! 的组动作 %s 不产生删除单元" % act, 0,
                     len(plan.units))
        else:
            R.skipped("E23 三个动作不产生删除单元", "拿不到活动组对象")
    else:
        R.skipped("E23 reclaim=0 / 三动作禁用 共 6 条断言",
                  "protect 用例没有产出组（已由上面那条红色定位）")


# ================================================================ F. 保留不变量

def test_keep_invariant(scratch):
    R.sec("F. 保留不变量（P0-10 / ARCH §1.3 I1，硬性）")

    d = os.path.join(scratch, "keep")
    os.makedirs(os.path.join(d, "f1"), exist_ok=True)
    os.makedirs(os.path.join(d, "f2"), exist_ok=True)
    f1 = os.path.join(d, "f1", "a.mkv")
    f2 = os.path.join(d, "f2", "b.mkv")
    for p in (f1, f2):
        with open(p, "wb") as f:
            f.write(b"x" * 16)

    pa = make_part(f1, 10 * MB)
    pb = make_part(f2, 10 * MB)
    g = make_group([pa, pb])
    g.keeper_id = pa.id

    ok, why = V.assert_keep_invariant(g, [{"kind": "file", "path": f1}])
    R.is_false("F24-① 删 keeper 文件 → 拒绝", ok)
    R.contains("F24-① 拒绝原因写明「唯一保留的正片」", "保留的正片", why)

    ok, why = V.assert_keep_invariant(g, [{"kind": "dir", "path": os.path.dirname(f1)}])
    R.is_false("F24-② 删 keeper 所在文件夹 → 拒绝", ok)
    R.contains("F24-② 拒绝原因写明「保留正片所在文件夹」", "保留正片所在文件夹", why)

    # ③ 删光全部（keeper 文件已不存在 → remaining 里没有活着的正片）
    ghost = make_part(os.path.join(d, "f1", "gone.mkv"), 10 * MB)
    g3 = make_group([ghost, pb])
    g3.keeper_id = ghost.id
    ok, why = V.assert_keep_invariant(g3, [{"kind": "file", "path": f2}])
    R.is_false("F24-③ 删完不剩任何主视频 → 拒绝", ok)
    R.contains("F24-③ 拒绝原因写明「不剩任何主视频」", "不剩任何主视频", why)

    # ④ 单份组
    g4 = make_group([make_part(f1, 10 * MB)])
    g4.keeper_id = g4.parts[0].id
    ok, why = V.assert_keep_invariant(
        g4, [{"kind": "file", "path": os.path.join(d, "f2", "zzz.mkv")}])
    R.is_false("F24-④ 单份组的任何删除 → 拒绝", ok)
    R.contains("F24-④ 拒绝原因写明「组内只有一份」", "组内只有一份", why)

    R.is_true("F24 空 units 不触发拒绝（零改动永远合法）",
              V.assert_keep_invariant(g4, [])[0] is True)

    # 构造"只剩 1 份且被标记删除"的 plan → 必须拒绝且写明原因，不能静默通过
    only = make_part(f1, 10 * MB)
    only.status = "incomplete"
    only.evidence_level = "prefix"
    only.evidence = [{"code": "U1", "text": "同目录有下载残留 a.mkv.td"}]
    g5 = make_group([only])
    g5.keeper_id = only.id
    plan = V.build_plan(g5, "clean_incomplete", None, [])
    R.eq("F24-⑤ 只剩 1 份的组：删除单元为空（拒绝执行）", 0, len(plan.units))
    R.is_true("F24-⑤ 拒绝不是静默的：skipped 里必须有原因",
              len(plan.skipped) >= 1, "skipped=%r" % (plan.skipped,))
    if plan.skipped:
        R.is_true("F24-⑤ 拒绝原因可读（非空中文）",
                  bool(plan.skipped[0].get("reason")),
                  "reason=%r" % plan.skipped[0].get("reason"))

    # 反向：把 keeper 从 units 里拿掉之后必须放行
    ok, _ = V.assert_keep_invariant(g, [{"kind": "file", "path": f2}])
    R.is_true("F24 只删非 keeper 的那份 → 放行", ok)


# ================================================================ G. 性能与降级

def test_perf():
    R.sec("G. 性能与降级（P0-14① / §8.1）")

    # G25 用 cmp_cap=1MB 模拟"触达单组比对上限"，不真造 8GB 文件
    cap = scan_case("cap", cmp_cap=1 * MB)
    gs = groups_of(cap)
    R.eq("G25 cap 用例产生 1 组", 1, len(gs))
    if gs:
        g = gs[0]
        small = [p for p in g["parts"] if p["size"] == 4 * MB][0]
        R.eq("G25 触达上限的份 → 状态 suspect（不得升级为未完整）",
             "suspect", small["status"])
        R.eq("G25 触达上限的证据码 = C1", "C1", (ev_codes(small) or [""])[0])
        # 【文案断言口径修正，QA 自判为测试 Bug】
        # 上一版把「抽样一致但未全量核对」当成固定串逐字比对，但 PRD 8.3 / ARCH 附录 B
        # 明令面向用户的 text 不得出现"采样/抽样"，ARCH §12.8 也写了可以"改用内容核对
        # 表述"。逐字钉死一个被文案规范要求改掉的词，等于用测试锁死了违规写法。
        # 所以改成钉**语义四要素**：①说清"一致但没整份核对" ②给出原因（超出上限）
        # ③指出出口（深度校验）④不含附录 B 禁用词。
        _t = ev_text(small)
        R.is_true("G25 证据文案说明「内容一致但没做整份核对」",
                  ("整份核对" in _t or "全量核对" in _t) and "一致" in _t,
                  "text=%r" % _t)
        R.contains("G25 证据文案给出原因（超出比对上限）", "超出", _t)
        R.contains("G25 证据文案指出出口（深度校验）", "深度校验", _t)
        R.eq("G25 证据文案不含附录 B 禁用词（哈希/指纹/采样…）",
             [], [w for w in ("哈希", "hash", "SHA", "blake", "指纹",
                              "Merkle", "签名", "采样", "抽样")
                  if w.lower() in _t.lower()])
        R.is_false("G25 触达上限的份 selectable=False", small["selectable"])
        acts = actions_of(g)
        R.is_false("G25 触达上限时「只清理未完整副本」禁用",
                   (acts.get("clean_incomplete") or {}).get("enabled"))
        if i_groups(cap):
            ig = i_groups(cap)[0]
            for act in ("clean_incomplete", "clean_ads", "clean_folder"):
                plan = V.build_plan(ig, act, None, [FIX])
                hit = [u for u in plan.units
                       if os.path.normcase(u["path"]) ==
                       os.path.normcase(small["path"])]
                R.eq("G25 触达上限的份不在动作 %s 的删除单元里" % act, 0,
                     len(hit))
        else:
            R.skipped("G25 触达上限的份不在任何删除单元里", "拿不到活动组对象")
        R.is_true("G25 该组给出 CAP 风险提示",
                  any(w.get("code") == "CAP" for w in (g["warnings"] or [])),
                  "warnings=%r" % (g["warnings"],))
        # 【裁定 ③6】超限组不许把"没核过的体积"算成可回收
        R.eq("G25 超限组的 reclaim 必须为 0（否则顶部「视频可回收」虚高）",
             0, g["reclaim"])
        R.eq("G25 超限组的 reclaim_unique 必须为 0", 0, g["reclaim_unique"])
        R.eq("G25 超限组不得给顶部汇总贡献可回收", 0,
             cap.stats.get("reclaim_video"))
        # 该组的 4 个动作一个都不许可用（除 export_only 零改动路径）
        n_on = sum(1 for k in ("clean_incomplete", "clean_ads", "clean_folder")
                   if (acts.get(k) or {}).get("enabled"))
        R.eq("G25 超限组三个删除类动作全禁用", 0, n_on)
    else:
        R.skipped("G25 状态/C1 证据/文案/可勾选/reclaim=0 等 12 条断言",
                  "cap 用例没有产出组（已由上面那条红色定位）")

    # G25b-0 预算命中计数：正常预算下必须为 0（避免统计口径把"上限"当"预算"）
    R.eq("G25b 正常样本 video_io_budget_hit = 0", 0,
         scan_case("two").stats.get("video_io_budget_hit"))

    # G25b ⑩ Q-A1「单组 8 GiB 上限」与全局读盘预算的关系（ARCH 附录 A / F4）
    # 曾经的口径缺陷：io_budget=6 GiB < 2×8 GiB，3.1GB 的未完整件被全局预算
    # 提前拦下，PRD 主场景 1 拿不到「逐字节已证」（F4 被违反）。现在源码已把
    # 预算抬到 24 GiB 并在构造期自愈，所以这里换成三条互补断言：
    #   ① 常量必须满足 F4，否则「8 GiB 上限」形同虚设；
    #   ② 给定一个违反 F4 的配置，构造期必须抬到 2×上限，且不许静默改（要有日志）；
    #   ③ 上限之内（3.1GiB）必须证完，上限之外（8.5GiB）必须止步 —— 双向都测，
    #      防止「为了修 ② 把上限整个删掉」这种假修复。
    # 全程 monkeypatch 掉真实读盘，不真读 GB 级数据。
    real_cmp = hashing.cmp_prefix
    logs = []

    def new_va(io_budget=None):
        a = V.VideoAnalyzer(
            None, log=logs.append,
            cfg={"cmp_cap": V.CMP_CAP_BYTES, "cmp_seconds": 90,
                 "io_budget": (V.VIDEO_IO_BUDGET if io_budget is None
                               else io_budget)})
        a._block = lambda path, off, ln: b"same-block"   # L2/L3 恒等，不读盘
        return a

    def fake_cmp(small_path, big_path, nbytes, cap_bytes, deadline, chunk=None):
        """忠实模拟 hashing.cmp_prefix 的 cap 语义（含 verdict='cap'）。"""
        if nbytes > cap_bytes:
            return {"verdict": "cap", "compared": cap_bytes, "at": None,
                    "reason": "触达单次比对上限"}
        return {"verdict": "same", "compared": nbytes, "at": None, "reason": ""}

    hashing.cmp_prefix = fake_cmp
    try:
        # ① 常量不变式 F4：io_budget ≥ 2×cmp_cap
        R.is_true("G25b F4：VIDEO_IO_BUDGET ≥ 2×CMP_CAP_BYTES"
                  "（否则单组上限永远走不到）",
                  V.VIDEO_IO_BUDGET >= 2 * V.CMP_CAP_BYTES,
                  "io_budget=%r、cmp_cap=%r"
                  % (V.VIDEO_IO_BUDGET, V.CMP_CAP_BYTES))
        # ② 构造期自愈：传入违反 F4 的 6GiB，必须抬到 16GiB 且留下日志
        low = new_va(io_budget=6 * GB)
        R.is_true("G25b 传入 6GiB 预算时构造期自动抬到 ≥ 2×单组上限",
                  int(low.cfg["io_budget"]) >= 2 * V.CMP_CAP_BYTES,
                  "cfg['io_budget']=%r、2×cmp_cap=%r"
                  % (low.cfg["io_budget"], 2 * V.CMP_CAP_BYTES))
        R.is_true("G25b 抬高预算必须写日志（不许静默改用户配置）",
                  any("预算" in str(m) for m in logs), "logs=%r" % (logs,))
        logs[:] = []

        # ③ 2.5 GiB 的份：2×2.5=5 GiB ≤ 8 GiB → 逐字节已证
        va = new_va()
        b39 = make_part(r"D:\qa\b39.mkv", int(3.9 * GB))
        s25 = make_part(r"D:\qa\b25.mkv", int(2.5 * GB))
        R.eq("G25b 2.5GiB 的未完整件（2×2.5=5GiB ≤ 上限）→ 判 prefix",
             "prefix", va._pair(b39, s25, time.time() + 90))
        R.is_false("G25b 2.5GiB 的份不该被标 capped", s25.capped)

        # ④ PRD 主场景 1：3.1GB 的未完整件，2×3.1=6.2 GiB ≤ 8 GiB → 必须证完
        va = new_va()
        s31 = make_part(r"D:\qa\b31.mkv", int(3.1 * GB))
        k31 = va._pair(b39, s31, time.time() + 90)
        R.eq("G25b 3.1GiB 的未完整件（2×3.1=6.2GiB ≤ 上限）→ 逐字节已证 prefix",
             "prefix", k31)
        R.is_false("G25b 3.1GiB 的份不该被标 capped", s31.capped)

        # ⑤ 反向：8.5GiB > 单组 8GiB 上限 → 必须止步于抽样，不许判 complete
        va = new_va()
        s85 = make_part(r"D:\qa\b85.mkv", int(8.5 * GB))
        b12 = make_part(r"D:\qa\b12.mkv", int(12 * GB))
        k85 = va._pair(b12, s85, time.time() + 90)
        R.eq("G25b 8.5GiB 的份（超过单组 8GiB 上限）→ 降级为 sample",
             "sample", k85)
        R.is_true("G25b 超上限的份必须被标 capped（不许当已证）",
                  s85.capped is True, "capped=%r" % (s85.capped,))
    finally:
        hashing.cmp_prefix = real_cmp

    # G25c 【裁定 ③1 第二条】预算耗尽时，谁先被服务？
    #   源码口径（ARCH §4.2 F1）：组按「预计可省体积 = 总和 − 最大一份」降序处理，
    #   预算优先给省空间最多的组。这里造两个组，总需求超过预算，只有一组能证完：
    #     Y: 0.9MB + 0.8MB → 预计可省 0.8MB，需 1.6MB
    #     X: 1.0MB + 0.3MB → 预计可省 0.3MB，需 0.6MB
    #   预算 2MB（cmp_cap=1MB → F4 抬到 2×1=2MB）。
    #   若真的按预计可省降序：Y 先拿 1.6MB → X 再要 0.6MB 就超了 → X 被 capped。
    #   若没有排序（按传入顺序 X,Y）：X 先拿 0.6MB → Y 要 1.6MB 超了 → Y 被 capped。
    #   两种结果完全相反，所以这条断言能真正区分"有没有排序"，不是空转。
    real_cmp = hashing.cmp_prefix
    va = V.VideoAnalyzer(None, cfg={"cmp_cap": 1 * MB, "cmp_seconds": 90,
                                    "io_budget": 1 * MB})   # 会被 F4 抬到 2MB
    va._block = lambda path, off, ln: b"same-block"

    def fake_cmp(small_path, big_path, nbytes, cap_bytes, deadline, chunk=None):
        if nbytes > cap_bytes:
            return {"verdict": "cap", "compared": cap_bytes, "at": None,
                    "reason": ""}
        return {"verdict": "same", "compared": nbytes, "at": None, "reason": ""}

    hashing.cmp_prefix = fake_cmp
    try:
        R.eq("G25c F4 把 1MB 预算抬到 2×cmp_cap=2MB", 2 * MB,
             int(va.cfg["io_budget"]))
        y_big = make_part(r"D:\qa\y_big.mkv", int(0.9 * MB))
        y_small = make_part(r"D:\qa\y_small.mkv", int(0.8 * MB))
        x_big = make_part(r"D:\qa\x_big.mkv", int(1.0 * MB))
        x_small = make_part(r"D:\qa\x_small.mkv", int(0.3 * MB))
        # 故意把"预估可省更少"的 X 放前面，检验排序是否真的生效
        buckets = [{"parts": [x_big, x_small], "overflow": []},
                   {"parts": [y_big, y_small], "overflow": []}]
        va._verify(buckets)
        R.is_false("G25c 预计可省最多的组（Y）拿到逐字节已证，不 capped",
                   y_small.capped, "Y.capped=%r" % (y_small.capped,))
        R.is_true("G25c Y 建立了已证前缀关系", bool(y_small.is_prefix_of),
                  "Y.is_prefix_of=%r" % (y_small.is_prefix_of,))
        R.is_true("G25c 预算耗尽后的组（X，预计可省更少）必须 capped",
                  x_small.capped is True, "X.capped=%r" % (x_small.capped,))
        R.is_true("G25c stats.video_io_budget_hit ≥ 1（命中预算的组要报数）",
                  va.stats.get("video_io_budget_hit", 0) >= 1,
                  "实际 %r" % (va.stats.get("video_io_budget_hit"),))
    finally:
        hashing.cmp_prefix = real_cmp

    # G25d 【裁定 S2】动作 C（整夹清理）的证据闸门：
    #   组内只要有一份 evidence_level ∈ {sample, name_only}，动作 C 必须禁用；
    #   只有每份都是 full / prefix 才允许"整夹删"。这是防"未校验就整夹删"的最后一道。
    sh3 = scan_case("samehead")
    gsh = groups_of(sh3)
    R.is_true("G25d 同尺寸盲区样本产出 1 组", len(gsh) == 1,
              "实际 %d 组" % (len(gsh),))
    if gsh:
        acts = actions_of(gsh[0])
        cf = acts.get("clean_folder") or {}
        lv = sorted(set(p.get("evidence_level") for p in
                        (gsh[0].get("parts") or [])))
        R.eq("G25d 该组证据级别只有 sample（快扫没做逐字节）", ["sample"], lv)
        R.is_false("G25d 有 sample 证据的组必须禁用动作 C（整夹清理）",
                   cf.get("enabled"),
                   "enabled=%r reason=%r" % (cf.get("enabled"),
                                             cf.get("reason")))
        R.is_true("G25d 禁用动作 C 时必须给出理由（不能静默变灰）",
                  bool((cf.get("reason") or "").strip()),
                  "reason=%r" % (cf.get("reason"),))
        R.is_false("G25d 禁用动作 C 时整夹清理不得产生任何删除单元",
                   bool(V.build_plan(i_groups(sh3)[0], "clean_folder",
                                     None, [FIX]).units)
                   if i_groups(sh3) else False,
                   "拿不到活动组对象时按 False 记（会掩盖缺陷，见下条）")
        R.is_true("G25d 前提：samehead 用例必须拿得到活动组对象",
                  bool(i_groups(sh3)), "i_groups=%r" % (len(i_groups(sh3)),))
    else:
        R.skipped("G25d 证据级别/动作C 闸门/理由/零单元 共 4 条断言",
                  "samehead 用例没有产出组（已由上面那条红色定位）")

    # G26 小样本（<100MB）扫描：读盘 < 总大小 40%，且快扫期间零次全量摘要
    from dedupe2 import scanner as scanner_mod
    calls = {"n": 0}
    real_scanner_full = scanner_mod.full_hash
    real_hashing_full = hashing.full_hash

    def spy_scanner(*a, **kw):
        calls["n"] += 1
        return real_scanner_full(*a, **kw)

    def spy_hashing(*a, **kw):
        calls["n"] += 1
        return real_hashing_full(*a, **kw)

    scanner_mod.full_hash = spy_scanner
    hashing.full_hash = spy_hashing
    try:
        small = scan_case("small")
    finally:
        scanner_mod.full_hash = real_scanner_full
        hashing.full_hash = real_hashing_full
    app = apparent_bytes(os.path.join(FIX, CASES["small"]))
    io = small.stats.get("video_io_bytes", 0)
    R.is_true("G26 小样本(46MB) 视频层读盘 < 样本总大小的 40%",
              app > 0 and io < app * 0.40,
              "读盘 %d 字节 / 样本 %d 字节 = %.1f%%"
              % (io, app, 100.0 * io / max(1, app)))
    R.eq("G26 快扫期间 hashing.full_hash 调用次数 = 0（P0-14① 硬指标）",
         0, calls["n"])
    leaked = [f for g in small.file_groups for f in g["files"]
              if f.lower().endswith(VIDEO_EXTS)]
    R.eq("G26 小样本集里没有视频进入「重复文件」漏斗", [], leaked)


# ================================================================ H. v2.0 回归

V20_SCRIPT = r'''
import json, os, sys
src, root, db = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path.insert(0, src)
from dedupe2.library import Library
from dedupe2.scanner import Scanner
lib = Library(db)
sc = Scanner(lib)
res = sc.scan([root], min_size=1024, workers=2, do_dirs=True,
              dir_min_files=2, dir_min_bytes=1)
def rel(p):
    return os.path.relpath(p, root)
out = {"files": sorted(sorted(rel(f.path) for f in g["files"])
                       for g in res.file_groups),
       "dirs": sorted(sorted(rel(d["path"]) for d in g["dirs"])
                      for g in res.dir_groups),
       "progs": sorted(sorted(rel(it["dir"]) for it in g["items"])
                       for g in res.prog_groups)}
lib.close()
sys.stdout.write("@@JSON@@" + json.dumps(out))
'''


def _run_v20(scratch):
    """用 _backup/v2.0-src.zip 里的旧代码跑同一样本，作为回归基线。"""
    if not os.path.isdir(V20_SRC):
        if not os.path.exists(V20_ZIP):
            return None, "v2.0 备份不存在：%s" % V20_ZIP
        import zipfile
        os.makedirs(V20_SRC, exist_ok=True)
        zipfile.ZipFile(V20_ZIP).extractall(os.path.dirname(V20_SRC))
    script = os.path.join(scratch, "v20_baseline.py")
    with open(script, "w", encoding="utf-8") as f:
        f.write(V20_SCRIPT)
    p = subprocess.run([sys.executable, script, V20_SRC, FIX, _db_path("v20")],
                       capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if p.returncode != 0 or "@@JSON@@" not in (p.stdout or ""):
        return None, "v2.0 基线运行失败：rc=%s\n%s\n%s" % (
            p.returncode, (p.stdout or "")[-1500:], (p.stderr or "")[-1500:])
    return json.loads(p.stdout.split("@@JSON@@", 1)[1]), ""


def test_regression(scratch, do_v20=True):
    R.sec("H. v2.0 回归（SOP G4，最关键）")

    on = scan_roots([FIX], video=True, tag="reg_on")
    off = scan_roots([FIX], video=False, tag="reg_off")
    s_on = sig_of(on, FIX)
    s_off = sig_of(off, FIX)

    # H27-a 视频层开启时，file_groups 里不得出现任何视频文件
    leaked = [row for row in s_on["files"] if any(
        f.lower().endswith(VIDEO_EXTS) for f in row)]
    R.eq("H27 默认（视频层开启）时 file_groups 里没有任何视频文件", [], leaked)
    R.is_true("H27 默认模式下视频归集确实产出了组",
              len(groups_of(on)) > 0, "组数=%d" % len(groups_of(on)))

    # H27-b --no-video 时视频回到「重复文件」（v2.0 行为）
    back = video_only(s_off["files"])
    R.is_true("H27 --no-video 时视频重新进入「重复文件」", len(back) > 0,
              "命中的组=%r" % (back,))

    # H27-c 两种模式下 dirs / progs 必须完全一致（视频层不得影响目录签名与程序聚类）
    R.eq("H27 两种模式下「重复文件夹」结果完全一致", s_off["dirs"], s_on["dirs"])
    R.eq("H27 两种模式下「程序安装」结果完全一致", s_off["progs"], s_on["progs"])
    R.is_true("H27 回归样本确实产出了目录重复组（断言不是空转）",
              len(s_off["dirs"]) > 0, "dir_groups=%r" % (s_off["dirs"],))
    R.is_true("H27 回归样本确实产出了程序组（断言不是空转）",
              len(s_off["progs"]) > 0, "prog_groups=%r" % (s_off["progs"],))

    # H27-d 与改动前的 v2.0 代码逐组对照
    if not do_v20:
        R.skipped("H27-d 与 v2.0 旧代码逐组对照",
                  "--no-v20 参数指定跳过（发布门禁必须带 v2.0 跑，见复验脚本）")
    else:
        base, err = _run_v20(scratch)
        if base is None:
            R.is_true("H27 能取到 v2.0 基线", False, err)
        else:
            R.eq("H27 `--no-video` 的「重复文件」结果与 v2.0 完全一致",
                 base["files"], s_off["files"])
            R.eq("H27 `--no-video` 的「重复文件夹」结果与 v2.0 完全一致",
                 base["dirs"], s_off["dirs"])
            R.eq("H27 `--no-video` 的「程序安装」结果与 v2.0 完全一致",
                 base["progs"], s_off["progs"])
            R.eq("H27 视频层开启时「重复文件夹」结果仍与 v2.0 完全一致",
                 base["dirs"], s_on["dirs"])
            R.eq("H27 视频层开启时「程序安装」结果仍与 v2.0 完全一致",
                 base["progs"], s_on["progs"])
            R.ne("H27（预期变更，不是回归缺陷）「重复文件」因视频退出而减少",
                 base["files"], s_on["files"])

    # H28 tests/test_core.py 原断言集全绿
    if not os.path.exists(CORE_TEST):
        R.is_true("H28 找到 tests/test_core.py", False, CORE_TEST)
    else:
        p = subprocess.run([sys.executable, CORE_TEST], capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           cwd=PROJ)
        out = (p.stdout or "") + (p.stderr or "")
        R.eq("H28 tests/test_core.py 退出码 = 0", 0, p.returncode)
        R.contains("H28 tests/test_core.py 输出「全部通过」", "全部通过", out)
        R.not_contains("H28 tests/test_core.py 没有失败项", "[FAIL]", out)


# ================================================================ main

def cleanup_dbs():
    if not os.path.isdir(DBDIR):
        return
    for fn in os.listdir(DBDIR):
        if fn.endswith(".db"):
            try:
                os.remove(os.path.join(DBDIR, fn))
            except OSError:
                pass


def test_executor_guard(scratch):
    """I. 执行层安全闸（删除路径）—— 本轮只做不落盘的最小冒烟。

    全量 HTTP E2E 留给第二轮；这里先钉死三条"能不能真删"的红线：
      ① video_guard 的四类拒绝（keeper/keeper 夹/诱饵路径/系统目录）；
      ② dry_run 必须零改动（用 os.stat 前后快照证明，不是看返回值自证）；
      ③ 执行前必须按组对象重算 keeper，不许信前端传的 keeper_id。
    用例文件全部建在本轮自己的临时目录里，dry_run 也只走"不改动磁盘"分支。
    """
    print("\n=== I. 执行层安全闸（视频删除路径，不落盘） ===")
    from dedupe2 import executor as E
    from dedupe2 import library as LIB

    # 不能放 %TEMP%：VIDEO_SYS_HINTS 会命中 appdata，正常单元也会被拒，
    # 断言就变成空转（这一条曾经把"放行"断言验证成了假失败）。
    d = fdpaths.path(fdpaths.EXEC_SANDBOX)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    kp = os.path.join(d, "沙丘2.mkv")            # 保留者：完整、尺寸大
    dp = os.path.join(d, "沙丘2_副本.mkv")        # 待处置：未完整、尺寸小
    for p, n in ((kp, 8192), (dp, 4096)):
        with open(p, "wb") as f:
            f.write(b"\0" * n)

    big = make_part(kp, os.path.getsize(kp))
    small = make_part(dp, os.path.getsize(dp))
    big.status = small.status = "complete"
    group = make_group([big, small])
    group.keeper_id = small.id            # 故意传错，看执行层认不认

    # ---- ① video_guard 的四类拒绝 ----
    ok, why = E.video_guard({"kind": "file", "path": kp}, (), [kp], kp)
    R.is_false("I1 拒绝删除「将被保留的那一份主视频」", ok)
    R.contains("I1 拒绝理由说明是保留者", "保留", why)
    ok, why = E.video_guard({"kind": "dir", "path": d}, (), [kp], kp)
    R.is_false("I2 拒绝删除「保留正片所在文件夹」", ok)
    ok, why = E.video_guard({"kind": "file",
                             "path": r"D:\qa\!!!xxx\a.mkv"}, (), [], "")
    R.is_false("I3 拒绝处置 !!! 诱饵路径下的文件", ok)
    R.contains("I3 拒绝理由提到诱饵", "诱饵", why)
    ok, why = E.video_guard({"kind": "file",
                             "path": r"C:\Windows\System32\a.mkv"}, (), [], "")
    R.is_false("I4 拒绝处置系统目录里的文件", ok)
    ok, why = E.video_guard({"kind": "file", "path": dp}, (), [kp], kp)
    R.is_true("I5 普通待删单元必须放行（否则动作永远删不动）", ok,
              "reason=%r" % (why,))

    # ---- ② dry_run 零改动 + ③ keeper 重算 ----
    lib = LIB.Library(os.path.join(scratch, "exec.db"))
    try:
        ex = E.Executor(lib)
        units = [{"kind": "file", "path": dp, "size": os.path.getsize(dp)}]
        before = {p: (os.stat(p).st_size, os.stat(p).st_mtime_ns)
                  for p in (kp, dp)}
        out = ex.execute_video_plan({"action": "clean_incomplete",
                                     "group_id": "vg1", "units": units},
                                    dry_run=True, group=group)
        R.eq("I6 dry_run 结果条数", 1, len(out.get("results") or []))
        R.eq("I6 dry_run 每条结果都是 dry（不落盘）", "dry",
             (out.get("results") or [{}])[0].get("result"))
        R.is_true("I6 dry_run 不得报告失败", out.get("ok") is True,
                  "ok=%r、failed=%r" % (out.get("ok"), out.get("failed")))
        after = {p: (os.stat(p).st_size, os.stat(p).st_mtime_ns)
                 for p in (kp, dp)}
        R.eq("I7 dry_run 后两个文件的 size+mtime 一字未变", before, after)
        R.is_true("I7 dry_run 后待处置文件仍存在", os.path.exists(dp))
        R.eq("I8 执行前必须按组对象重算 keeper（不信前端传的 keeper_id）",
             big.id, group.keeper_id)

        # 缺组上下文：宁可不删，也不能瞎删
        out2 = ex.execute_video_plan({"action": "clean_incomplete",
                                      "group_id": "vg1", "units": units},
                                     dry_run=False, group=None)
        R.is_false("I9 缺 group 上下文时必须拒绝执行", out2.get("ok"))
        R.eq("I9 缺 group 时一个单元都不许动", 0, out2.get("units") or 0)
        R.is_true("I9 缺 group 时待删文件必须还在", os.path.exists(dp))

        # 把 keeper 自己塞进 units：必须被 video_guard 挡下，计数为 0
        out3 = ex.execute_video_plan(
            {"action": "clean_folder", "group_id": "vg1",
             "units": [{"kind": "file", "path": kp,
                        "size": os.path.getsize(kp)}]},
            dry_run=True, group=group)
        R.eq("I10 试图删 keeper 时处置计数必须为 0", 0, out3.get("units") or 0)
        R.is_true("I10 试图删 keeper 时 keeper 仍在",
                  os.path.exists(kp))
    finally:
        lib.close()
        shutil.rmtree(d, ignore_errors=True)


# ================================================================ J. 只读合集组

READONLY_KEYS = ("readonly", "read_only", "is_readonly", "readonly_group",
                 "ro", "readonly_reason")


def readonly_flag(g):
    """组上的「只读组」标记。字段名由工程师定，这里按语义容错匹配。"""
    for k in READONLY_KEYS:
        if k in g:
            v = g.get(k)
            return True if (v is True or (isinstance(v, str) and v)) else bool(v)
    return None


def group_has_path(g, path):
    key = os.path.normcase(os.path.abspath(path))
    for p in list(g.get("parts") or []) + list(g.get("overflow_parts") or []):
        if os.path.normcase(os.path.abspath(p.get("path", ""))) == key:
            return True
    return False


def find_group(groups, *paths):
    for g in groups:
        if any(group_has_path(g, p) for p in paths):
            return g
    return {}


def test_collection(scratch):
    """J. 裁定 S3「只读合集组」——工程师实现前本段预期为红（v2.2 目标）。

    口径（team-lead 裁定 S3 + 后续两条补充裁定）：
      * (a) 多正片夹**每份候选全上交，不选代表** —— 合集夹里每一个视频文件都
        成为候选（J1 = 4 + 3 = 7）。理由：只读组的语义是"这个视频在盘上有几份"，
        不是"这个夹跟那个夹像不像"；选代表会让 4 集里 3 集永远看不见。
      * (b) **不新增第五个 Tab** —— 只读组留在「视频归集」里，用徽标「只读」+
        筛选器「只读」区分，动作区三个删除键置灰。所以本段只断言"组上带只读
        标记"(J4) + "三动作禁用"(J3)，不假定任何新 Tab / 新 kind。
      * 成组后只报告、只导出；证据默认 `sample`（同尺寸+头指纹命中即可成组），
        用户点「深度核对」才升 `full`。
    """
    print("\n=== J. 只读合集组（裁定 S3；实现前本段预期为红） ===")
    res = scan_case("collection")
    gs = groups_of(res)
    st = res.stats or {}

    # J1 候选集：Col_main 的 4 个视频 + X1/X2/X3 的 3 个 = 7 个
    R.eq("J1 合集夹里的 4 个视频也必须成为候选（现在只上交夹外 3 个）",
         7, int(st.get("video_parts") or 0))

    # J1b 【口径 (a)：不选代表】7 个候选必须逐一按路径出现在候选集里。
    #      只断言总数会被"4 个里挑 1 个 + 3 个夹外"凑出 4≠7 之外的巧合，
    #      所以这里按路径逐个核对：合集夹的每一集都得自己进候选。
    cand = set()
    for _g in gs:
        for _p in (list(_g.get("parts") or [])
                   + list(_g.get("overflow_parts") or [])):
            cand.add(os.path.normcase(os.path.abspath(_p.get("path", ""))))
    want = [case_path("collection", "Col_main", "ep0%d.mkv" % i)
            for i in (1, 2, 3, 4)]
    want += [case_path("collection", "X1", "ep01.mkv"),
             case_path("collection", "X2", "ep03.mkv"),
             case_path("collection", "X3", "ep04.mkv")]
    miss = ["%s/%s" % (os.path.basename(os.path.dirname(w)),
                       os.path.basename(w))
            for w in want
            if os.path.normcase(os.path.abspath(w)) not in cand]
    R.eq("J1b 合集夹 4 集必须逐一成为候选（不许只挑一个代表）", [], miss)

    # J2 三对跨夹重复都必须成组
    pairs = [
        ("ep01 跨夹逐字节相同",
         case_path("collection", "Col_main", "ep01.mkv"),
         case_path("collection", "X1", "ep01.mkv")),
        ("ep03 同尺寸同头尾、中段差 1 字节",
         case_path("collection", "Col_main", "ep03.mkv"),
         case_path("collection", "X2", "ep03.mkv")),
        ("ep04 未完整件在合集夹里（前缀关系）",
         case_path("collection", "Col_main", "ep04.mkv"),
         case_path("collection", "X3", "ep04.mkv")),
    ]
    found = []
    for name, a, b in pairs:
        g = find_group(gs, a, b)
        ok = bool(g) and group_has_path(g, a) and group_has_path(g, b)
        R.is_true("J2 %s 必须成组" % name, ok,
                  "找到组=%r，组内份数=%r"
                  % (g.get("id"), (g.get("count") if g else 0)))
        if ok:
            found.append((name, g))

    # 说明：未成组时后续断言不能静默跳过（跳过＝假装通过），必须显式记红。
    # 未成组时每项只出一条汇总红（3 对逐条展开会淹没真正待修的 5 条缺陷）；
    # 一旦成组，下面的循环会自动切成逐对细粒度断言。
    missing = [name for name, _a, _b in pairs
               if name not in [x[0] for x in found]]
    tail = "（%d/3 对未成组，实现缺失）" % len(missing)

    # J3 只读组：三个删除动作全禁用，只有 export_only 可用
    if missing:
        R.is_true("J3 只读组的三个删除动作全部禁用（clean_incomplete/ads/folder）"
                  + tail, False, "未成组，无从校验")
        R.is_true("J3 只读组的 export_only 必须可用（零改动路径）" + tail,
                  False, "未成组，无从校验")
    for name, g in found:
        acts = actions_of(g)
        for act in ("clean_incomplete", "clean_ads", "clean_folder"):
            one = acts.get(act) or {}
            R.is_false("J3 %s：动作 %s 必须禁用（只读组）" % (name, act),
                       one.get("enabled"),
                       "enabled=%r reason=%r"
                       % (one.get("enabled"), one.get("reason")))
            # 理由必须是"只读"本身，不能复用"证据不足，请先深度校验"那一套 ——
            # 否则用户会以为做一次深度校验就能删了（最危险的误导）。
            why = one.get("reason") or ""
            R.is_true("J3 %s：动作 %s 的禁用理由必须点明「只读」"
                      % (name, act), "只读" in why, "reason=%r" % (why,))
            R.is_false("J3 %s：动作 %s 的禁用理由不得复用「深度校验/证据不足」口径"
                       % (name, act),
                       ("深度校验" in why) or ("深度核对" in why)
                       or ("证据" in why), "reason=%r" % (why,))
        R.is_true("J3 %s：export_only 必须可用（零改动路径）" % name,
                  (acts.get("export_only") or {}).get("enabled"))

    # J4 组必须能被界面识别成只读组
    if missing:
        R.is_true("J4 只读组必须在结果里带只读标记（reclaim 也按只读口径算）"
                  + tail, False, "未成组，无从校验")
    for name, g in found:
        flag = readonly_flag(g)
        R.eq("J4 %s：组上必须带只读标记且为 True（字段名不限）" % name,
             True, flag)

    # J5 可回收：只读组不进顶部数字
    ro_groups = [g for g in gs if g.get("readonly")]
    if missing:
        R.is_true("J5 只读组的 reclaim / reclaim_unique 必须为 0" + tail,
                  False, "未成组，无从校验")
    for name, g in found:
        R.eq("J5 %s：只读组的 reclaim 必须为 0（不能让人以为能省）" % name,
             0, g.get("reclaim"))
        R.eq("J5 %s：reclaim_unique 也必须为 0" % name, 0,
             g.get("reclaim_unique"))
    R.eq("J5 只读组不贡献顶部「视频可回收」", 0,
         int(st.get("reclaim_video") or 0))
    # 反空转：只断 ≥1 的话"只做了一对"也能绿 —— 必须 ≥3（ep01/ep03/ep04 三对），
    # ep02 那份在盘上没有副本，按裁定是 noref 组，不算只读组。
    R.is_true("J5 前提：合集用例至少产出 3 个只读组（三对跨夹重复，一对都不许漏）"
              + (tail if missing else ""),
              len(ro_groups) >= 3,
              "实际只读组=%d（期望 ≥3）" % len(ro_groups))

    # J6 默认证据级别 = sample（只核了片段，不默认全量逐字节）
    if missing:
        R.is_true("J6 只读组默认证据级别必须是 sample（不默认全量逐字节）"
                  + tail, False, "未成组，无从校验")
    for name, g in found:
        lv = sorted(set(p.get("evidence_level")
                        for p in (g.get("parts") or [])))
        R.eq("J6 %s：默认证据级别为 sample（不默认全量核对）" % name,
             ["sample"], lv)

    # J8 组标题格式 + 独立统计口径（PRD P0-16）
    #   标题必须是「[只读] <代表性文件名> 等 N 个视频」—— 用户扫一眼就知道这组
    #   不能删；统计必须是**独立指标**，不进 reclaim_video（颜色是承诺）。
    if missing:
        R.is_true("J8 只读组标题与只读统计口径" + tail, False, "未成组，无从校验")
    for name, g in found:
        t = g.get("title") or ""
        R.is_true("J8 %s：组标题必须以「[只读]」开头" % name,
                  t.startswith("[只读]"), "title=%r" % t)
        R.is_true("J8 %s：组标题形如「[只读] <文件名> 等 N 个视频」" % name,
                  bool(re.search(r"^\[只读\] .+ 等 \d+ 个视频$", t)),
                  "title=%r" % t)
        R.is_true("J8 %s：只读理由必须是一句非空中文说明（界面要原样透传）" % name,
                  len(str(g.get("readonly_reason") or "")) >= 8,
                  "readonly_reason=%r" % (g.get("readonly_reason"),))
    R.is_true("J8 前提：合集用例至少产出 1 个只读组（否则下面的统计是空转）",
              bool(ro_groups), "只读组=%d、总组=%d" % (len(ro_groups), len(gs)))
    R.eq("J8 stats.video_readonly_groups = 只读组数",
         len(ro_groups), int(st.get("video_readonly_groups") or 0))
    R.eq("J8 stats.video_readonly_bytes = Σ只读组 total_bytes",
         sum(int(g.get("total_bytes") or 0) for g in ro_groups),
         int(st.get("video_readonly_bytes") or 0))
    R.eq("J8 reclaim_video 只由可处置组贡献（只读体积一分都不许进来）",
         sum(int(g.get("reclaim_unique") or 0) for g in gs
             if not g.get("readonly")),
         int(st.get("reclaim_video") or 0))

    # J9 只读组的份一律不出复选框 —— 勾选是"我能处置"的承诺，只读组只能导出
    for name, g in found:
        R.eq("J9 %s：只读组内每一份都不得 selectable" % name,
             [], [p.get("name") for p in (g.get("parts") or [])
                  if p.get("selectable")])

    # J10 【team-lead 二次裁定】只读组的定义是「≥2 份 且 组内有合集夹成员」；
    #     单份不成只读组 —— 合集夹里那集若在盘上没有别处副本（Col_main/ep02），
    #     按 v2.1 的 noref 组处理：状态"只有这一份"、**不带只读标记**、reclaim=0。
    #     期望：4 组（ep01 只读 / ep02 noref / ep03 只读 / ep04 只读）。
    R.eq("J10 合集用例的组数 = 4（三对只读 + 一集 noref）", 4, len(gs))
    g_ep2, p_ep2 = find_part(gs, case_path("collection", "Col_main",
                                          "ep02.mkv"))
    R.is_true("J10 找到 Col_main/ep02 那一组（单份，判据的取样点）",
              bool(g_ep2), "找到=%r" % ((g_ep2 or {}).get("id"),))
    if g_ep2:
        R.eq("J10 单份不成只读组：ep02 那份不得带只读标记", False,
             bool(g_ep2.get("readonly")))
        R.eq("J10 ep02 组只有这一份", 1, len(g_ep2.get("parts") or []))
        R.eq("J10 ep02 的状态必须是「只有这一份」（noref）", ["noref"],
             [x.get("status") for x in (g_ep2.get("parts") or [])])
        R.eq("J10 ep02 的 reclaim 必须为 0", 0, g_ep2.get("reclaim"))
        R.is_false("J10 ep02 组不得出现「[只读]」标题前缀",
                   (g_ep2.get("title") or "").startswith("[只读]"),
                   "title=%r" % (g_ep2.get("title"),))
    R.eq("J10 只读组数必须是 3（不多不少：ep01/ep03/ep04）", 3,
         len(ro_groups))
    R.eq("J10 stats.video_readonly_groups 也必须恰好是 3（指标不许自己加戏）",
         3, int(st.get("video_readonly_groups") or 0))
    R.is_true("J10 noref 单份仍然要出现在候选里（不许因为不成只读组就丢掉）",
              bool(p_ep2), "ep02 的 part=%r" % (p_ep2,))

    # J10b 【team-lead 三次补强】单份组不得混进只读字节，也不许被"顺手丢掉"。
    #   两个方向都钉住：
    #     ① 分子：video_readonly_bytes 只能累计**多份**只读组的 total_bytes；
    #     ② 分母：单份组必须仍然作为一个组出现在结果里（组数 4 不变、noref 文案
    #        「只有这一份」），只是不带只读标记 —— 防"为改指标把这几集删掉"。
    ro_multi = [g for g in gs
                if g.get("readonly") and len(g.get("parts") or []) >= 2]
    only_one = [g for g in gs if len(g.get("parts") or []) == 1]
    want_ro = sum(int(g.get("total_bytes") or 0) for g in ro_multi)
    want_single = sum(int(g.get("total_bytes") or 0) for g in only_one)
    R.eq("J10b 只读字节只来自多份只读组（Σ 这 3 组的 total_bytes）",
         want_ro, int(st.get("video_readonly_bytes") or 0))
    # 样本是"已知答案"：ep01 8+8MB、ep03 7.4+7.4MB、ep04 1.2+7.4MB ≈ 39.4MiB。
    # 用一个区间兜住（而不是写死字节数）：既能抓住"混进单份"（会多 7.6MiB），
    # 也不会因为以后微调样本尺寸就误报。
    R.is_true("J10b 只读字节 ≈ 39.4MiB（三对合计，未混入单份的 7.6MiB）",
              38 * MB <= want_ro <= 41 * MB,
              "实际 %d 字节（%.1f MiB）" % (want_ro, want_ro / float(MB)))
    R.is_true("J10b 单份组的字节没有被算进只读字节",
              int(st.get("video_readonly_bytes") or 0) < want_ro + want_single,
              "只读字节=%r，多份合计=%d，单份合计=%d"
              % (st.get("video_readonly_bytes"), want_ro, want_single))
    R.is_true("J10b 前提：样本里确实存在单份组（否则上面一条是空转）",
              bool(only_one), "单份组=%d" % len(only_one))
    R.eq("J10b 单份组仍作为独立组出现（组数 4 里必须还给单份留一格）",
         1, len(only_one))
    R.is_true("J10b 单份组仍按「只有这一份」呈现给用户（不是悄悄消失）",
              bool(only_one) and all(
                  any("只有这一份" in str(p.get("status_text") or "")
                      for p in (g.get("parts") or [])) for g in only_one),
              "status_text=%r" % ([p.get("status_text") for g in only_one
                                   for p in (g.get("parts") or [])],))

    # J7 深度核对：真一致的升 full；中段差 1 字节的被拆出来
    if found:
        name, g = found[0]
        live = [x for x in i_groups(res) if x.id == g.get("id")]
        if live:
            lib = Library(_db_path("deepj1"))
            try:
                rep, _ng = V.deep_verify_group(
                    live[0], lib=lib, roots=[case_path("collection")])
                R.eq("J7a %s：内容真一致 → 深度核对后升为 full" % name,
                     "full", live[0].parts[0].evidence_level)
                R.eq("J7a %s：不许把真一致的组拆开" % name, 0,
                     len(rep.get("moved") or []))
                # J7c 【防回退】升级证据 ≠ 授权删除：深度核对后仍是只读组，
                #      三个删除动作依然产出 0 个单元（不是"按钮灰了但计划里有"）。
                R.is_true("J7c %s：深度核对后组仍是只读（证据升级不解锁删除）"
                          % name, bool(getattr(live[0], "readonly", False)),
                          "readonly=%r" % (getattr(live[0], "readonly", None),))
                left = {}
                for a in ("clean_incomplete", "clean_ads", "clean_folder"):
                    pl = V.build_plan(live[0], a,
                                      roots=[case_path("collection")])
                    if pl.units:
                        left[a] = len(pl.units)
                R.eq("J7c %s：深度核对后三个删除动作仍是零删除单元" % name,
                     {}, left)
            finally:
                try:
                    lib.close()
                except Exception:
                    pass
        else:
            R.is_true("J7a %s：真一致的组深度核对后升 full" % name, False,
                      "组对象不存在（实现缺失）")
        name3, g3 = found[1] if len(found) > 1 else ("", {})
        live3 = [x for x in i_groups(res) if x.id == g3.get("id")]
        if live3:
            lib = Library(_db_path("deepj3"))
            try:
                rep, _ng = V.deep_verify_group(
                    live3[0], lib=lib, roots=[case_path("collection")])
                R.is_true("J7b %s：中段差 1 字节必须被深度核对拆出来" % name3,
                          len(rep.get("moved") or []) >= 1,
                          "moved=%r" % (rep.get("moved"),))
            finally:
                try:
                    lib.close()
                except Exception:
                    pass
        else:
            R.is_true("J7b %s：中段差 1 字节必须被深度核对拆出来" % name3,
                      False, "组对象不存在（实现缺失）")
    else:
        R.is_true("J7a ep01 跨夹逐字节相同：深度核对后升 full 且不拆组", False,
                  "一对都没成组（实现缺失）")
        R.is_true("J7b ep03 中段差 1 字节：深度核对必须拆组", False,
                  "一对都没成组（实现缺失）")


def _snap_tree(root):
    """全树快照：normcase(path) -> (size, mtime_ns)。用于证明"一个字节都没动"。"""
    out = {}
    for cur, _dirs, files in os.walk(root):
        for nm in files:
            p = os.path.join(cur, nm)
            try:
                st = os.stat(p)
            except OSError:
                continue
            out[os.path.normcase(p)] = (st.st_size, st.st_mtime_ns)
    return out


def test_readonly_guard(scratch):
    """V. 只读组的执行防线（防回退：证据升级 ≠ 授权删除）。

    三层一起验，缺一层就能被"旧客户端/手搓请求"绕过去：
      ① 计划层：`build_plan` 三个删除动作一律 0 单元（不是"按钮灰了但计划里有"）；
      ② 执行层：手搓一个带 units 的 plan 塞给 `execute_video_plan` 必须拒，
                且全树 size+mtime 一字未变（真删路径的对抗用例）；
      ③ 深度核对之后：证据升 full，但 ①② 的结论一律不许变。
    """
    print("\n=== V. 只读组的执行防线（计划层 / 执行层 / 深度核对后） ===")
    from dedupe2 import executor as E
    from dedupe2 import library as LIB

    res = scan_case("collection")
    live = [g for g in i_groups(res) if getattr(g, "readonly", False)]
    R.is_true("V1 前提：合集用例产出只读组对象（否则本段全是空转）",
              bool(live), "只读组=%d" % len(live))
    if not live:
        R.is_true("V1 前提成立：至少 1 个只读组（实现缺失）", False,
                  "没有只读组对象，V2~V6 无从执行")
        return
    g = max(live, key=lambda x: (len(x.parts), x.total_bytes or 0))
    root = case_path("collection")

    # ---- ① 计划层：三个删除动作必须 0 单元、0 字节
    for act in ("clean_incomplete", "clean_ads", "clean_folder"):
        pl = V.build_plan(g, act, roots=[root])
        R.eq("V2 计划层：只读组动作 %s 必须 0 个删除单元" % act,
             0, len(pl.units))
        R.eq("V2 计划层：只读组动作 %s 的可回收字节必须为 0" % act, 0, pl.bytes)
    pl = V.build_plan(g, "export_only", roots=[root])
    R.eq("V2 计划层：只读组的 export_only 能跑，但仍 0 个删除单元",
         0, len(pl.units))

    # I1 保留不变量不能被只读组误伤（keeper 恒 None，套旧判定会假违规）
    ok_i1, why_i1 = V.assert_keep_invariant(g, [])
    R.is_true("V3 只读组过 I1 保留不变量不误报", ok_i1, "reason=%r" % (why_i1,))

    # ---- ② 执行层：手搓 plan 必须被拒，且全树零改动
    target = g.parts[0].main.path
    R.is_true("V4 只读组里挑一个真实文件当「待删」对抗用例",
              os.path.exists(target), target)
    if not os.path.exists(target):
        R.is_true("V4 前提成立：待删对抗文件存在", False, target)
        return
    forged = {"action": "clean_folder", "group_id": g.id,
              "units": [{"kind": "file", "path": target,
                         "size": os.path.getsize(target)}]}
    before = _snap_tree(root)
    lib = LIB.Library(os.path.join(scratch, "ro_exec.db"))
    try:
        ex = E.Executor(lib)
        out = ex.execute_video_plan(forged, dry_run=False, group=g)
        R.is_false("V4 执行层必须拒绝只读组的手搓删除 plan", out.get("ok"),
                   "ok=%r units=%r" % (out.get("ok"), out.get("units")))
        R.eq("V4 执行层对只读组的处置单元数必须为 0",
             0, int(out.get("units") or 0))
        R.is_true("V4 被拒理由必须点明是只读组（不许沉默拒绝）",
                  any("只读" in (s.get("reason") or "")
                      for s in (out.get("skipped") or [])),
                  "skipped=%r" % (out.get("skipped"),))
        R.is_true("V4 被拒之后待删文件必须还在", os.path.exists(target))
        after = _snap_tree(root)
        R.eq("V4 全树零消失（只读组一次真删都不许发生）", [],
             sorted(set(before) - set(after)))
        R.eq("V4 全树零改动（size+mtime 一字未变）", [],
             sorted(k for k in (set(before) & set(after))
                    if before[k] != after[k]))

        out2 = ex.execute_video_plan(forged, dry_run=True, group=g)
        R.is_false("V5 dry_run 也必须拒绝只读组（不许「反正不删」就放行）",
                   out2.get("ok"), "ok=%r" % (out2.get("ok"),))
        R.eq("V5 dry_run 拒绝时处置单元数同样为 0",
             0, int(out2.get("units") or 0))
    finally:
        try:
            lib.close()
        except Exception:
            pass

    # ---- ③ 深度核对之后：证据升级不解锁删除
    lib2 = LIB.Library(_db_path("ro_deep"))
    try:
        rep, ng = V.deep_verify_group(g, lib=lib2, roots=[root])
        g2 = next((x for x in (ng or []) if x.id == g.id), None) or g
        R.is_true("V6 深度核对后组仍是只读（readonly 不许被升级冲掉）",
                  bool(getattr(g2, "readonly", False)),
                  "readonly=%r" % (getattr(g2, "readonly", None),))
        for act in ("clean_incomplete", "clean_ads", "clean_folder"):
            pl = V.build_plan(g2, act, roots=[root])
            R.eq("V6 深度核对后动作 %s 仍是 0 个删除单元" % act,
                 0, len(pl.units))
        R.is_true("V6 深度核对确实读到了盘、证据真的升上去了"
                  "（否则上面「0 单元」可能只是空转）",
                  int((rep or {}).get("bytes_read") or 0) > 0
                  or (rep or {}).get("evidence_level") == "full",
                  "rep=%r" % (rep,))
        lib3 = LIB.Library(os.path.join(scratch, "ro_exec2.db"))
        try:
            ex2 = E.Executor(lib3)
            out3 = ex2.execute_video_plan(forged, dry_run=False, group=g2)
            R.is_false("V6 深度核对后执行层仍然拒绝手搓删除", out3.get("ok"))
            R.eq("V6 深度核对后处置单元数仍为 0", 0, int(out3.get("units") or 0))
            R.is_true("V6 深度核对后待删文件还在", os.path.exists(target))
        finally:
            try:
                lib3.close()
            except Exception:
                pass
    finally:
        try:
            lib2.close()
        except Exception:
            pass


def _action_map(g):
    """{动作: enabled} —— 只取取值，便于跟金标准表逐格比。"""
    acts = g.get("actions") or {}
    return dict((a, bool((acts.get(a) or {}).get("enabled")))
                for a in ("clean_incomplete", "clean_ads", "clean_folder",
                          "export_only"))


# 单正片夹的**金标准表**（一级红线：S3 的候选池改造一个字都不许改到这里）。
# 每一格都取自 fixtures 的已知答案 + v2.1 交付口径，逐条说明见下面的断言文案：
#   组数 / keeper 是否有 / 四个动作的 enabled / reclaim 是否 >0 / 不许带只读标记
SINGLE_MAIN_GOLD = {
    # 用例      组数  动作(clean_incomplete, clean_ads, clean_folder, export_only)
    "two":     (1, (False, False, False, True)),
    "prefix":  (1, (True, False, True, True)),
    "baitgrp": (1, (False, False, False, True)),
    "small":   (3, None),          # 组内动作不同，单独逐组断（见下）
}


def test_single_main_guard():
    """W. 单正片夹防回退（一级红线）。

    为什么这条比 S3 本身还重要：S3 改的是"候选怎么收集"。如果候选池改造把
    **单正片夹**也带歪了（组数变、keeper 丢了、动作可用性变了），v2.1 的全部
    价值（能安全地对普通重复视频做处置）就一起废了 —— 那比 S3 没做严重得多。

    断言口径（与 v2.1 交付一致，金标准表写死在 SINGLE_MAIN_GOLD）：
      * 组数不许变；
      * 每个可处置组必须有 keeper（判不出保留哪一份，就不该给删除动作）；
      * 四个动作的 enabled 取值逐格比对，一格都不许动；
      * 单正片夹的组一律不得带只读标记（只读只属于合集夹）。
    """
    print("\n=== W. 单正片夹防回退（一级红线：与 v2.1 逐格一致） ===")
    for case, (want_groups, want_acts) in sorted(SINGLE_MAIN_GOLD.items()):
        res = scan_case(case)
        gs = groups_of(res)
        R.eq("W %s：组数必须与 v2.1 一致" % case, want_groups, len(gs))
        R.eq("W %s：单正片夹的组一律不得带只读标记" % case,
             [], [g.get("id") for g in gs if g.get("readonly")])
        if want_acts is not None:
            for g in gs:
                R.is_true("W %s：可处置组必须有 keeper（否则不该给删除动作）"
                          % case, bool(g.get("keeper_id")),
                          "组=%r keeper=%r" % (g.get("id"), g.get("keeper_id")))
                R.eq("W %s 组 %s：四个动作的 enabled 必须与 v2.1 一致"
                     % (case, g.get("id")), dict(zip(
                         ("clean_incomplete", "clean_ads", "clean_folder",
                          "export_only"), want_acts)), _action_map(g))
        R.eq("W %s：单正片夹不产出只读组（stats 维度也不许动）" % case, 0,
             int(res.stats.get("video_readonly_groups") or 0))

    # small：3 组逐组比（片A 完整+前缀可删；片B/片C 各一份 noref）
    small = scan_case("small")
    sg = groups_of(small)
    got = [_action_map(g) for g in sg]
    want = [{"clean_incomplete": True, "clean_ads": False,
             "clean_folder": True, "export_only": True},
            {"clean_incomplete": False, "clean_ads": False,
             "clean_folder": False, "export_only": True},
            {"clean_incomplete": False, "clean_ads": False,
             "clean_folder": False, "export_only": True}]
    R.eq("W small：三组动作 enabled 必须与 v2.1 一致（逐组逐格）", want, got)
    R.eq("W small：可删的那组 reclaim 必须 > 0（2MB 前缀那份）", 2 * MB,
         int(sg[0].get("reclaim_unique") or 0) if sg else -1)
    # H27 一级红线：视频层开启后视频组数必须 > 0（0 组 = v2.1 价值归零）
    fx = scan_case("two")
    R.is_true("W H27 一级红线：默认（视频层开启）模式下视频归集必须产出组",
              len(groups_of(fx)) > 0, "组数=%d" % len(groups_of(fx)))


def main(argv):
    do_v20 = "--no-v20" not in argv
    print("v2.1 视频归集层 第一轮测试")
    print("被测源码：%s" % os.path.join(PROJ, "src", "dedupe2"))
    print("测试样本：%s" % FIX)
    print("落盘根：%s" % fdpaths.describe())

    fx = ensure(FIX)
    print("样本就绪：%d 个用例目录，表观总大小 %.1f MB"
          % (len(fx), apparent_bytes(FIX) / float(MB)))
    cleanup_dbs()
    scratch = fdpaths.mkdtemp(prefix="vid_")
    try:
        test_state_machine()
        test_roles()
        test_fingerprints(scratch)
        test_naming()
        test_space()
        test_keep_invariant(scratch)
        test_perf()
        test_regression(scratch, do_v20=do_v20)
        test_executor_guard(scratch)
        test_collection(scratch)
        test_readonly_guard(scratch)
        test_single_main_guard()
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        cleanup_dbs()
    return R.summary()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
