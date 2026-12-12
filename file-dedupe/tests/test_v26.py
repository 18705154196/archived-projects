# -*- coding: utf-8 -*-
"""v2.6 回归：智能/手选保留 + 视频只读组「保留一份」。"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))

from dedupe2 import util
from dedupe2 import executor as EXE
from dedupe2 import videos as V

MB = 1024 * 1024
TDIR = r"C:\存储测试区\_t\v26"

ok, bad = 0, []


def chk(cond, msg):
    global ok
    if cond:
        ok += 1
        print("[OK] " + msg)
    else:
        bad.append(msg)
        print("[FAIL] " + msg)


def fresh_dir():
    subprocess.run(["cmd", "/c", "rd", "/s", "/q", TDIR],
                   capture_output=True)
    os.makedirs(TDIR, exist_ok=True)


def w(p, data):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data)


# ================================================================ 1. 智能保留
print("\n=== 1. util.pick_keeper 智能规则 ===")

# 用户实测场景：一份在程序包里（路径更长但在程序目录内），
# 一份是别的工具整理出的 out\压缩包 副本（路径更短）
prog_copy = r"H:\软件\Adobe Acrobat XI Pro 11\Adobe Acrobat XI Pro\Data1.cab"
junk_copy = r"H:\手机图片、短视频\out\压缩包\001\Data1.cab"
files = [
    {"path": junk_copy, "mtime": 1700000000.0, "size": 500 * MB, "prog": ""},
    {"path": prog_copy, "mtime": 1300000000.0, "size": 500 * MB,
     "prog": "Adobe Acrobat XI Pro"},
]
i = util.pick_keeper(files, "keep_smart")
chk(files[i]["path"] == prog_copy, "程序包内那份优先（哪怕路径更长、时间更旧）")

# 最短路径模式仍然是老口径（对照，防止改坏）
i2 = util.pick_keeper(files, "keep_shortest")
chk(files[i2]["path"] == junk_copy, "keep_shortest 仍然按路径长度（对照）")

# 两边都不在程序内时，避开整理/输出目录
a = r"D:\音乐\album\01.mp3"
b = r"D:\整理输出\out\album\01.mp3"
i3 = util.pick_keeper([{"path": b, "mtime": 1.0, "size": 9},
                       {"path": a, "mtime": 1.0, "size": 9}], "keep_smart")
chk(i3 == 1, "规避 out/整理目录（留原位置那份）")

# 临时目录 / 下载目录降权；xx(1).rar 这类重复下载降权
t = [{"path": r"C:\Users\x\AppData\Local\Temp\a.rar", "mtime": 1.0, "size": 1},
     {"path": r"D:\备份\a.rar", "mtime": 1.0, "size": 1}]
chk(util.pick_keeper(t, "keep_smart") == 1, "临时目录副本排后")

d = [{"path": r"D:\dl\abc(1).rar", "mtime": 1.0, "size": 1},
     {"path": r"D:\dl\abc.rar", "mtime": 1.0, "size": 1}]
chk(util.pick_keeper(d, "keep_smart") == 1, "xx(1).rar 重复下载命名排后")

# ================================================================ 2. 手选保留
print("\n=== 2. 执行层按用户手选的保留份 ===")
fresh_dir()
p1 = os.path.join(TDIR, "a", "same.bin")
p2 = os.path.join(TDIR, "b", "same.bin")
p3 = os.path.join(TDIR, "c", "same.bin")
for p in (p1, p2, p3):
    w(p, b"Z" * (2 * MB))

from dedupe2.library import Library
db = os.path.join(TDIR, "t.db")
lib = Library(db)
ex = EXE.Executor(lib, os.path.join(TDIR, "_q"), log=lambda *a: None)

# 用户指定保留 b（默认智能会留路径最短的 a）
grp = {"key": "k1", "keep_path": p2,
       "files": [{"path": p1, "size": 2 * MB, "mtime": 1.0},
                 {"path": p2, "size": 2 * MB, "mtime": 2.0},
                 {"path": p3, "size": 2 * MB, "mtime": 3.0}]}
r = ex.execute_file_group(grp, mode="keep_smart", dry_run=True,
                          roots=[TDIR])
chk(r.get("keeper") == p2, "干跑：保留的是用户手选那份（得 %s）"
    % os.path.basename(os.path.dirname(r.get("keeper") or "")))
deleted = [a["src"] for a in r.get("actions") or []]
chk(p2 not in deleted and len(deleted) == 2, "手选那份不在删除列表里，其余 2 份要删")

# 前端传一个组外路径 → 必须忽略，回落到规则选
grp2 = {"key": "k1", "keep_path": r"C:\不存在\x.bin",
        "files": [{"path": p1, "size": 2 * MB, "mtime": 1.0},
                  {"path": p2, "size": 2 * MB, "mtime": 2.0},
                  {"path": p3, "size": 2 * MB, "mtime": 3.0}]}
r2 = ex.execute_file_group(grp2, mode="keep_shortest", dry_run=True,
                           roots=[TDIR])
chk(r2.get("keeper") == p1, "组外路径被忽略，按策略重选（得 a）")

# 智能模式：三份都不在程序内、都不在整理目录 → 留路径最短
r3 = ex.execute_file_group({"key": "k1", "files": [
    {"path": p1, "size": 2 * MB, "mtime": 1.0},
    {"path": p2, "size": 2 * MB, "mtime": 2.0},
    {"path": p3, "size": 2 * MB, "mtime": 3.0}]},
    mode="keep_smart", dry_run=True, roots=[TDIR])
chk(r3.get("keeper") == p1, "keep_smart 模式可用且按规则选")

# ================================================================ 3. 视频只读组
print("\n=== 3. 视频只读组「保留一份」 ===")


class FakeMain(object):
    def __init__(self, path, size):
        self.path = path
        self.size = size
        self.remote = False
        self.name = os.path.basename(path)


class FakePart(object):
    def __init__(self, pid, path, size=2 * MB):
        self.id = pid
        self.main = FakeMain(path, size)
        self.protected = False
        self.readonly = False
        self.read_err = False
        self.blocked = False
        self.overflowed = False
        self.capped = False
        self.status = "complete"
        self.status_text = "已完整"
        self.occupied = size
        self.ads = []
        self.same_as = []
        self.contains = []
        self.is_prefix_of = []
        self.folder = None
        self.evidence = []
        self.evidence_level = "full"
        self.selectable = True
        self.keeper = False

    def name(self):
        return self.main.name


class FakeGroup(object):
    def __init__(self, parts, readonly=True):
        self.id = "v1"
        self.parts = parts
        self.overflow = []
        self.readonly = readonly
        self.readonly_reason = "测试合集夹"
        self.readonly_source = ""
        self.keeper_id = None
        self.max_size = max(p.main.size for p in parts) if parts else 0
        self.protected = False
        self.evidence_level = "full"     # 已整份核对（keep_one 的硬门槛）


# 三份完全一致（same_as 互连）—— 用真实文件，保留不变量要 stat 保留份是否还在
va = os.path.join(TDIR, "合集1", "ep01.mp4")
vb = os.path.join(TDIR, "合集2", "ep01.mp4")
vc = os.path.join(TDIR, "合集3", "ep01.mp4")
for p in (va, vb, vc):
    w(p, b"V" * (2 * MB))
pa, pb, pc = (FakePart("a", va), FakePart("b", vb), FakePart("c", vc))
pa.same_as = [pb, pc]
pb.same_as = [pa, pc]
pc.same_as = [pa, pb]
g = FakeGroup([pa, pb, pc])
chk(V.all_parts_identical(g), "三份完全一致 → all_parts_identical 为真")

st_ = V._action_state(g, V.KEEP_ONE_ACTION, [])
chk(bool(st_.get("enabled")), "只读组：keep_one 可用（%s）" % st_.get("reason"))
st_old = V._action_state(g, "clean_incomplete", [])
chk(not st_old.get("enabled"), "只读组：老的三个删除动作仍然禁用")

plan = V.build_plan(g, V.KEEP_ONE_ACTION, None, [TDIR], "p1", "tk")
chk(bool(plan.ok), "keep_one 计划通过保留不变量")
chk(len(plan.units) == 2, "3 份 → 2 个删除单元（得 %d）" % len(plan.units))
paths_ = [u["path"] for u in plan.units]
keeper_path = None
for p in g.parts:
    if p.id == g.keeper_id:
        keeper_path = p.main.path
chk(keeper_path is not None and keeper_path not in paths_,
    "保留份不在删除单元里（keeper=%s）" % (keeper_path or ""))
chk(len(set(paths_)) == 2, "删除单元不重复")

# 内容不完全一致（有一份状态不是 complete）→ keep_one 必须禁用
vd = os.path.join(TDIR, "合集4", "ep01.mp4")
ve = os.path.join(TDIR, "合集5", "ep01.mp4")
for p in (vd, ve):
    w(p, b"V" * (2 * MB))
pd = FakePart("d", vd)
pd.status = "suspect"
pd.evidence_level = "sample"
pd.same_as = [pa]
pd2 = FakePart("e", ve)
pd2.same_as = [pa]
g2 = FakeGroup([pa, pd, pd2])
chk(not V.all_parts_identical(g2), "含疑似未完整份 → 不算完全一致")
st2 = V._action_state(g2, V.KEEP_ONE_ACTION, [])
chk(not st2.get("enabled"), "只读组里不一致的组：keep_one 仍禁用")

# 只差证据级别（都 complete、都连边，但只核了头尾）→ 禁用但给"先深度核对"出口
gs = FakeGroup([FakePart("s1", va), FakePart("s2", vb)])
gs.parts[0].same_as = [gs.parts[1]]
gs.parts[1].same_as = [gs.parts[0]]
gs.evidence_level = "sample"
for p in gs.parts:
    p.evidence_level = "sample"
chk(not V.all_parts_identical(gs), "只核头尾 → 不算完全一致（防止漏掉中段差异）")
chk(V.identical_except_evidence(gs), "只差证据：identical_except_evidence 为真")
sts = V._action_state(gs, V.KEEP_ONE_ACTION, [])
chk(not sts.get("enabled") and sts.get("need_verify") is True,
    "界面能区分：给出「先深度核对」的可操作出口")
# 核完之后（证据升级为 full）就应该放行
for p in gs.parts:
    p.evidence_level = "full"
gs.evidence_level = "full"
chk(bool(V._action_state(gs, V.KEEP_ONE_ACTION, []).get("enabled")),
    "深度核对后：keep_one 解锁")

# 非只读组的 keep_one 也能用（便于文件/视频口径统一）
gx = os.path.join(TDIR, "x", "a.mp4")
gy = os.path.join(TDIR, "y", "a.mp4")
for p in (gx, gy):
    w(p, b"W" * (2 * MB))
g3 = FakeGroup([FakePart("f", gx), FakePart("h", gy)], readonly=False)
g3.parts[0].same_as = [g3.parts[1]]
g3.parts[1].same_as = [g3.parts[0]]
st3 = V._action_state(g3, V.KEEP_ONE_ACTION, [])
chk(bool(st3.get("enabled")), "普通组 keep_one 可用")

# 执行层：只读组不再整组拒绝（dry_run 走通）
lib2 = EXE.Executor(lib, os.path.join(TDIR, "_q2"), log=lambda *a: None)
plan2 = V.build_plan(g, V.KEEP_ONE_ACTION, None, [TDIR], "p2", "tk2")
out = lib2.execute_video_plan(plan2, dry_run=True, roots=[TDIR], group=g)
chk(out.get("ok") is True and out.get("units") == 2,
    "执行层（只读组 keep_one，干跑）放行并计划处理 2 份（得 ok=%s units=%s）"
    % (out.get("ok"), out.get("units")))

# 旧的删除动作在只读组上仍然被拦（防止顺带放行）
plan3 = V.build_plan(g, "clean_incomplete", None, [TDIR], "p3", "tk3")
chk(not plan3.units, "clean_incomplete 对只读组仍产不出单元")

lib.con.close()

print("\n========================================")
print("PASS %d / FAIL %d" % (ok, len(bad)))
if bad:
    for m in bad:
        print("  FAIL: " + m)
    sys.exit(1)
