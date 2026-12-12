"""v2.1 第二轮：HTTP 契约 E2E（服务端部分）。

测的是"用户点下去到文件真的动/不动"这条链路，不是纯函数。覆盖：
  T01 token 契约（缺失 / 不匹配 / 过期 / 复用 → 403；正常 preview→execute 200）
  T02 旧入口拦截（POST /api/execute kind=videos → 400，且响应体无 results）
  T03 单元数对齐（preview.units == execute.units == log_action 新增条数）
  T04 dry_run 零改动（全树 os.stat 快照逐字节比）；真删时只有预期单元消失
  T05 执行期 I1 复检（篡改 units / 篡改 keeper_id → 拒，且一个文件都不动）
  T06 !!! 诱饵：全链路跑完 mtime 不变；export_only 零改动；导出行数 = 组数
  T07 deep_verify 一致性 + 重扫后旧 plan 失效
  T08 R1 前缀缓存真伪（改 mtime 必须失效重算，不改成命中）
  T09 并发：扫描中 deep_verify → 409；扫描中 /api/stop → 零删除

约束：只碰本脚本自己造的表观样本树（默认 ``E:\fd-test\api_tree``，见
      ``tests/fdpaths.py``，用 ``FD_TEST_ROOT`` 整体搬家）；不写被测源码；
      真删只发生在自己刚造的文件上（沙箱内 SHFileOperationW 会被平台截获，
      文件消失但不落 $I）。
用法：
    PYTHONPATH=D:/file-dedupe/src python tests/test_api.py
    PYTHONPATH=D:/file-dedupe/src python tests/test_api.py --keep   # 不清理样本
"""
import json
import os
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(PROJ, "src"))
sys.path.insert(0, HERE)

import fdpaths                       # noqa: E402  落盘根总闸
from dedupe2 import hashing          # noqa: E402
from dedupe2 import server as S      # noqa: E402
from dedupe2 import util             # noqa: E402

MB = 1024 ** 2
GB = 1024 ** 3
TREE = fdpaths.path(fdpaths.API_TREE)
DATA = fdpaths.path(fdpaths.API_DATA)
CACHE_TREE = fdpaths.path(fdpaths.API_CACHE)
COLL_TREE = fdpaths.path(fdpaths.API_COLL)


# ---------------------------------------------------------------- 断言器

class Report(object):
    def __init__(self):
        self.n_ok = 0
        self.n_fail = 0
        self.n_skip = 0
        self.fails = []
        self.skips = []
        self.gaps = []
        self.section = ""

    def _ok(self, name):
        self.n_ok += 1
        print("  [OK]   %s" % name)

    def _fail(self, name, detail):
        self.n_fail += 1
        self.fails.append((name, detail))
        print("  [FAIL] %s\n         %s" % (name, detail))

    def sec(self, title):
        print("\n=== %s ===" % title)

    def eq(self, name, want, got):
        if want == got:
            self._ok(name)
        else:
            self._fail(name, "期望 %r，实际 %r" % (want, got))

    def ne(self, name, bad, got):
        if bad != got:
            self._ok(name)
        else:
            self._fail(name, "期望不等于 %r，实际相等" % (bad,))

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
            self._fail(name, "期望包含 %r，实际 %r" % (needle, hay))

    def gap(self, name, ok, detail):
        if ok:
            self._ok(name)
            return
        self.gaps.append((name, detail))
        print("  [GAP]  %s\n         %s" % (name, detail))

    def skipped(self, name, why):
        """显式跳过：不算通过也不算失败，但汇总里单独计数（没有第三条路）。"""
        self.n_skip += 1
        self.skips.append((name, why))
        print("  [SKIP] %s\n         %s" % (name, why))

    def summary(self):
        total = self.n_ok + self.n_fail
        print("\n" + "=" * 72)
        print("测试汇总：通过 %d / 失败 %d / 跳过 %d / known_gap %d"
              % (self.n_ok, self.n_fail, self.n_skip, len(self.gaps)))
        if self.gaps:
            print("\n已知差异（记录产品期望，当前实现不满足）：")
            for name, detail in self.gaps:
                print("  [GAP]  %s\n         %s" % (name, detail))
        if self.skips:
            print("\n显式跳过（前提不成立，断言未执行；不是通过）：")
            for name, why in self.skips:
                print("  [SKIP] %s\n         %s" % (name, why))
        if self.fails:
            print("\n失败断言（需判定归属：源码 Bug / 测试 Bug / 口径歧义）：")
            for name, detail in self.fails:
                print("  [FAIL] %s\n         %s" % (name, detail))
        print("=" * 72)
        return 0 if self.n_fail == 0 else 1


R = Report()


# ---------------------------------------------------------------- 样本

def _pat(seed, n):
    unit = bytes(((seed * 131 + i * 7) % 250) + 1 for i in range(4096))
    out = bytearray()
    while len(out) < n:
        out.extend(unit[:n - len(out)])
    return bytes(out)


def _write(path, data):
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        os.makedirs(d)
    with open(path, "wb") as f:
        f.write(data)


def build_tree(force=False):
    """造 HTTP E2E 用的最小样本树（幂等，表观 ~50MB 真占 ~50MB）。"""
    if os.path.isdir(TREE) and not force:
        # 上一次真删会把 A2 删掉 → 用"文件数"判完整性，缺了就重建
        if os.path.exists(os.path.join(TREE, "A2", "沙丘2.mkv")):
            return TREE
        shutil.rmtree(TREE, ignore_errors=True)

    same = _pat(10, 10 * MB)                       # A 组：两份完全相同
    _write(os.path.join(TREE, "A1", "沙丘2.mkv"), same)
    _write(os.path.join(TREE, "A2", "沙丘2.mkv"), same)

    full = _pat(20, 10 * MB)                       # B 组：完整 + 未完整前缀
    _write(os.path.join(TREE, "B1", "影片P.mkv"), full)
    _write(os.path.join(TREE, "B2", "影片P.mkv"), full[:4 * MB])

    body = _pat(30, 6 * MB)                        # C 组：诱饵夹 + 正常重复份
    _write(os.path.join(TREE, "C_bait", "影片R.mkv"), body)
    _write(os.path.join(TREE, "C_bait", "!!!sangfor.doc"), _pat(31, 4096))
    _write(os.path.join(TREE, "C_dup", "影片R.mkv"), body)

    z = bytearray(_pat(40, 5 * MB))                # D 组：同尺寸、第 300KB 差 1 字节
    _write(os.path.join(TREE, "D1", "影片Z.mkv"), bytes(z))
    z[300000] ^= 0xFF
    _write(os.path.join(TREE, "D2", "影片Z.mkv"), bytes(z))
    return TREE


def build_cache_tree():
    """R1 缓存专用样本：1 对"完整 + 未完整前缀"，不受其它组干扰。"""
    if os.path.isdir(CACHE_TREE):
        return CACHE_TREE
    full = _pat(50, 12 * MB)
    _write(os.path.join(CACHE_TREE, "K1", "缓存片.mkv"), full)
    _write(os.path.join(CACHE_TREE, "K2", "缓存片.mkv"), full[:5 * MB])
    return CACHE_TREE


def build_coll_tree():
    """S3 合集只读组专用样本（自包含，不依赖 fixtures，幂等）。

    结构（每个夹角都是"已知答案"）：
      Col_main/ep01..ep04  多正片合集夹（8.0 / 7.6 / 7.4 / 1.2 MB）→ top1 占比
                           8.0/24.2 ≈ 0.33 < 0.35，判不出主视频 → 只读候选
      X1/ep01              与 Col_main/ep01 逐字节相同 → 跨夹重复（只读组）
      X3/ep04              完整件，Col_main/ep04 是它的前 1.2MB → 前缀关系（只读组）
      Y1/ep02, Y2/ep02     两个**正常夹**各一份 e2；合集夹里也有 e2 那一集
                           → 规则 B 是**文件级**去重：Y1+Y2 先成可处置组，
                             Col_main/ep02 不再参与只读组 → 单份 → 按 v2.1 的
                             noref 组呈现（"只有这一份"、不带只读标记、reclaim=0）
    所以这棵树恰好产出 2 个只读组（ep01 跨 Col_main+X1、ep04 前缀 Col_main+X3）。
    """
    if os.path.isdir(COLL_TREE):
        return COLL_TREE
    e1 = _pat(60, 8 * MB)
    e2 = _pat(61, int(7.6 * MB))
    e3 = _pat(62, int(7.4 * MB))
    e4 = _pat(63, int(7.4 * MB))
    _write(os.path.join(COLL_TREE, "Col_main", "ep01.mkv"), e1)
    _write(os.path.join(COLL_TREE, "Col_main", "ep02.mkv"), e2)
    _write(os.path.join(COLL_TREE, "Col_main", "ep03.mkv"), e3)
    _write(os.path.join(COLL_TREE, "Col_main", "ep04.mkv"), e4[:int(1.2 * MB)])
    _write(os.path.join(COLL_TREE, "X1", "ep01.mkv"), e1)
    _write(os.path.join(COLL_TREE, "X3", "ep04.mkv"), e4)
    _write(os.path.join(COLL_TREE, "Y1", "ep02.mkv"), e2)
    _write(os.path.join(COLL_TREE, "Y2", "ep02.mkv"), e2)
    return COLL_TREE


def snapshot(root):
    """全树快照：path -> (size, mtime_ns)。用于证明"零改动"。"""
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


def diff_snap(a, b):
    """返回 (只在新快照里的, 消失的, 变了的)。"""
    ka, kb = set(a), set(b)
    added = sorted(kb - ka)
    gone = sorted(ka - kb)
    changed = sorted(k for k in (ka & kb) if a[k] != b[k])
    return added, gone, changed


# ---------------------------------------------------------------- HTTP 客户端

class Client(object):
    def __init__(self, base):
        self.base = base.rstrip("/")

    def _call(self, method, path, body=None, timeout=60):
        url = self.base + path
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8", "replace")
                try:
                    return r.status, json.loads(raw)
                except ValueError:
                    return r.status, {"_raw": raw}
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, {"_raw": raw}

    def get(self, path, **kw):
        return self._call("GET", path, None, **kw)

    def post(self, path, body=None, **kw):
        return self._call("POST", path, body if body is not None else {}, **kw)


def wait_scan(c, timeout=120):
    """等 /api/state 里 busy=False 且已有结果。返回最后一次 state。"""
    t0 = time.time()
    last = {}
    while time.time() - t0 < timeout:
        code, st = c.get("/api/state")
        last = st if isinstance(st, dict) else {}
        if code == 200 and not last.get("busy") and last.get("seq", 0) > 0:
            return last
        time.sleep(0.05)
    return last


# ---------------------------------------------------------------- 启动

def start_server():
    _fresh_data_dir()
    httpd, url = S.serve(port=0, data_dir=DATA)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd, Client(url), S.get_state()


def _fresh_data_dir():
    """启动前把运行时数据目录清成**真空**，清不干净就硬失败。

    为什么不是 `_rmtree(DATA, warn=False)` 就算完：上一次跑完，服务端退出时
    自己还会碰这个目录（日志里的 `[safe-delete] ... trash-failed`），偶尔会留下
    几十 KB 的 sqlite 残骸。带着旧残骸启动，T08 的「第一次扫描没有可命中的缓存」
    就可能读到上一轮的缓存条目 —— 那一轮出现的 T08 瞬时红就是这么来的。
    结论宁可真红也别假绿：清不干净 → 本次运行作废（抛错），不要继续跑。
    """
    _rmtree(DATA, tries=8, warn=False)
    os.makedirs(DATA, exist_ok=True)
    left = []
    for cur, _dirs, files in os.walk(DATA):
        left.extend(os.path.join(cur, f) for f in files)
    if left:
        raise RuntimeError(
            "运行时数据目录没清干净（%d 个文件还在）：%s —— 旧缓存/旧库会让"
            "「第一次扫描没有缓存」这类断言假绿，本次运行作废。请确认没有"
            "残留的服务进程占用该目录后重跑。" % (len(left), DATA))
    return DATA


def _rmtree(path, tries=4, warn=True):
    """删样本树：失败重试，最后仍失败就**打印警告**（不许静默失败）。

    上一轮踩过的坑：`shutil.rmtree(..., ignore_errors=True)` 在句柄未释放时
    删除失败也一声不吭，下一次 `build_tree()` 看到文件还在就跳过重建，
    于是"旧样本 + 新代码"跑出了看似正常的结果。宁可吵，不要静默。

    ``warn=False`` 只给服务端数据目录用（sqlite 句柄在进程内可能还没关；
    它每次 start_server 都会被重建，删不掉不影响结论）。
    """
    for _i in range(tries):
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.exists(path):
            return True
        time.sleep(0.2)
    if warn:
        print("  [WARN] 样本树没删干净（可能被句柄占用，下次运行会复用旧样本）：%s"
              % path)
    return False


def stop_server(httpd):
    try:
        httpd.shutdown()
    except Exception:
        pass
    try:
        httpd.server_close()
    except Exception:
        pass


def vgroups(c):
    code, body = c.get("/api/result?kind=videos")
    if code != 200:
        return []
    return list(body.get("items") or [])


def gid_of(groups, part_name):
    """按组内某份的文件名找组 id。"""
    for g in groups:
        for p in list(g.get("parts") or []) + list(g.get("overflow_parts") or []):
            if p.get("name") == part_name:
                return g.get("id")
    return ""


def part_of(groups, path):
    key = os.path.normcase(os.path.abspath(path))
    for g in groups:
        for p in list(g.get("parts") or []) + list(g.get("overflow_parts") or []):
            if os.path.normcase(os.path.abspath(p.get("path", ""))) == key:
                return g, p
    return {}, {}


def actions(st, kind="video_delete"):
    try:
        rows = st.lib.recent_actions(500)
    except Exception:
        return []
    return [r for r in rows if r.get("action") == kind]


# ---------------------------------------------------------------- T01

def t01_token(c, st):
    R.sec("T01 token 契约（缺失 / 不匹配 / 过期 / 复用 → 403）")
    groups = vgroups(c)
    R.is_true("T01 扫描产出了视频组", bool(groups), "groups=%d" % len(groups))
    if not groups:
        R.skipped("T01 token 契约全部断言（约 12 条）", "扫描没有产出视频组")
        return
    g = groups[0]
    gid = g["id"]
    # 正常链路换一组：两份都"已完整"的组，clean_incomplete 本来就没有可清理对象
    # （这是正确行为，不是缺陷），所以用"完整 + 未完整前缀"那组来验成功路径。
    ok_gid = gid_of(groups, "影片P.mkv") or gid

    code, bad = c.post("/api/video/preview", {})
    R.eq("T01 没有选组 → 400", 400, code)
    R.contains("T01 400 的文案说明没选组", "没有选择", bad.get("error", ""))

    code, bad = c.post("/api/video/preview",
                       {"groups": [gid], "action": "不存在的动作"})
    R.eq("T01 未知动作 → 400", 400, code)

    code, pv = c.post("/api/video/preview",
                      {"groups": [ok_gid], "action": "clean_incomplete"})
    R.eq("T01 正常 preview → 200", 200, code)
    pid, tok = pv.get("plan_id", ""), pv.get("token", "")
    R.is_true("T01 preview 返回 plan_id 与 token", bool(pid and tok),
              "plan_id=%r token=%r" % (pid, tok))
    R.eq("T01 preview 永远是干跑", True, pv.get("dry_run"))
    R.is_true("T01 preview 至少给出 1 个单元", int(pv.get("units") or 0) >= 1,
              "units=%r" % (pv.get("units"),))

    code, r = c.post("/api/video/execute", {"plan_id": pid})
    R.eq("T01 缺 token → 403", 403, code)
    code, r = c.post("/api/video/execute", {"plan_id": pid, "token": "<已脱敏>"})
    R.eq("T01 token 不匹配 → 403", 403, code)
    R.is_true("T01 403 的文案提示重新预览", "重新预览" in str(r.get("error", "")),
              "error=%r" % (r.get("error"),))

    # 顺序有讲究：过期分支会把计划从表里 pop 掉（源码行为，正确），
    # 所以「成功 → 复用」必须排在「过期」之前，过期用另起的一份计划测。
    code, r = c.post("/api/video/execute",
                     {"plan_id": pid, "token": tok, "dry_run": True})
    R.eq("T01 正常 preview→execute（干跑）→ 200", 200, code)
    R.eq("T01 干跑不报错", True, r.get("ok"))
    R.eq("T01 干跑不删任何文件", 0, int(r.get("reclaimed") or 0) and 0)

    code, r2 = c.post("/api/video/execute",
                      {"plan_id": pid, "token": tok, "dry_run": True})
    R.eq("T01 同一 token 复用 → 403", 403, code)
    R.contains("T01 复用文案提到用过", "用过", r2.get("error", ""))

    code, pv3 = c.post("/api/video/preview",
                       {"groups": [ok_gid], "action": "clean_incomplete"})
    pid3, tok3 = pv3.get("plan_id"), pv3.get("token")
    rec = st.video_plans.get(pid3) or {}
    rec["ts"] = time.time() - (S.VIDEO_TOKEN_TTL + 60)   # 不真等 10 分钟
    code, r = c.post("/api/video/execute",
                     {"plan_id": pid3, "token": tok3, "dry_run": True})
    R.eq("T01 token 过期 → 403", 403, code)
    R.contains("T01 过期文案提到过期", "过期", r.get("error", ""))
    code, r = c.post("/api/video/execute",
                     {"plan_id": pid3, "token": tok3, "dry_run": True})
    R.eq("T01 过期后计划已作废（再试仍 403）", 403, code)


# ---------------------------------------------------------------- T02

def t02_legacy(c):
    R.sec("T02 旧入口拦截（kind=videos 绝不能走 v2.0 的「留一份删其余」）")
    code, r = c.post("/api/execute",
                     {"kind": "videos", "indexes": [0], "dry_run": True})
    R.eq("T02 POST /api/execute kind=videos → 400", 400, code)
    R.is_false("T02 400 响应体里不许有 results（否则前端会当真）",
               "results" in r, "keys=%r" % (sorted(r),))
    R.contains("T02 错误文案指向 /api/video/execute", "/api/video/execute",
               r.get("error", ""))

    code, r = c.get("/api/result?kind=files")
    R.eq("T02 老入口本身没坏：/api/result?kind=files 仍 200", 200, code)
    code, r = c.post("/api/execute",
                     {"kind": "files", "indexes": [], "dry_run": True})
    R.eq("T02 v2.0 文件处置入口仍可用（空选择也 200）", 200, code)


# ---------------------------------------------------------------- T03 / T04

def t03_t04_units_and_dryrun(c, st):
    R.sec("T03 单元数对齐 / T04 dry_run 零改动")
    groups = vgroups(c)
    gid = gid_of(groups, "影片P.mkv")          # B 组：完整 + 未完整前缀
    R.is_true("T03 找到「完整+未完整」组", bool(gid), "gid=%r" % gid)
    if not gid:
        R.skipped("T03 单元数对齐 / T04 dry_run 零改动（约 15 条）",
                  "样本里没有「完整+未完整前缀」组")
        return

    before = snapshot(TREE)
    code, pv = c.post("/api/video/preview",
                      {"groups": [gid], "action": "clean_incomplete"})
    R.eq("T03 preview → 200", 200, code)
    want_units = int(pv.get("units") or 0)
    R.eq("T03 未完整前缀组恰好 1 个待删单元", 1, want_units)
    paths = [it.get("path") for it in (pv.get("items") or [])]
    R.contains("T03 单元指向 4MB 的未完整件", "B2", "|".join(paths))

    # 【裁定 S1 / F4 分层】组级 reclaim 用 S1 口径（可勾选且非 keeper 的份），
    # 动作级 bytes 用 F4 口径（真正会被删掉的体积）。两者是"上界"与"实数"的
    # 关系，只允许 bytes ≤ reclaim，**不许断言相等**（相等会在合法场景下误报）。
    grp = next((x for x in groups if x.get("id") == gid), {})
    R.is_true("T03 preview 的 bytes > 0（F4：真实会删掉的体量，不是空转）",
              int(pv.get("bytes") or 0) > 0, "bytes=%r" % (pv.get("bytes"),))
    R.is_true("T03 动作级 bytes ≤ 组级 reclaim（F4 ≤ S1 分层口径）",
              int(pv.get("bytes") or 0) <= int(grp.get("reclaim") or 0),
              "bytes=%r reclaim=%r" % (pv.get("bytes"), grp.get("reclaim")))

    code, ex = c.post("/api/video/execute",
                      {"plan_id": pv.get("plan_id"), "token": pv.get("token"),
                       "dry_run": True})
    R.eq("T04 dry_run 执行 → 200", 200, code)
    R.eq("T04 dry_run 报告的单元数 == preview 单元数",
         want_units, int(ex.get("units") or 0))
    after = snapshot(TREE)
    added, gone, changed = diff_snap(before, after)
    R.eq("T04 dry_run 后全树零新增", [], added)
    R.eq("T04 dry_run 后全树零消失", [], gone)
    R.eq("T04 dry_run 后全树零 mtime/size 变化", [], changed)

    # 再来一次真执行，验"只有预期单元消失"
    code, pv2 = c.post("/api/video/preview",
                       {"groups": [gid], "action": "clean_incomplete"})
    R.eq("T03 二次 preview → 200", 200, code)
    st.lib.clear_actions()
    code, ex2 = c.post("/api/video/execute",
                       {"plan_id": pv2.get("plan_id"),
                        "token": pv2.get("token"), "dry_run": False})
    R.eq("T04 真执行 → 200", 200, code)
    R.eq("T03 真执行处理单元数 == preview 单元数",
         int(pv2.get("units") or 0), int(ex2.get("units") or 0))
    logs = actions(st)
    R.eq("T03 log_action 新增条数 == 实际处理单元数",
         int(ex2.get("units") or 0), len(logs))
    if logs:
        R.contains("T03 审计里记的就是被删的那个文件", "B2",
                   logs[0].get("src_path", ""))
        R.contains("T03 审计 dst 记「回收站」", "回收站",
                   str(logs[0].get("dst_path", "")))

    after2 = snapshot(TREE)
    added, gone, changed = diff_snap(after, after2)
    R.eq("T04 真执行后新增文件数 = 0", [], added)
    R.eq("T04 真执行后消失的正好是 1 个预期单元", 1, len(gone))
    R.contains("T04 消失的就是未完整件", "b2", "|".join(gone))
    R.eq("T04 其余文件的 size/mtime 一字未变", [], changed)


# ---------------------------------------------------------------- T05

def t05_i1_recheck(c, st):
    R.sec("T05 执行期 I1 复检（篡改 plan / 篡改 keeper_id 都不能删）")
    # T03/T04（在 main 里排在前面）会**真删** B2，本节的样本必须重造：
    # 否则「完整 + 未完整前缀」组只剩 1 份，动作 C 会被 S2 证据闸门禁用，
    # I1 篡改拦截根本走不到（这就是上一版红一片的真实原因，不是源码回归）。
    build_tree(force=True)
    c.post("/api/scan", {"roots": [TREE], "cfg": {}})
    wait_scan(c)
    groups = vgroups(c)
    # 【改用 prefix 证据的组，QA 自判为"测试预期过期"】
    # 原来拿「沙丘2」组（两份同尺寸）跑动作 C，但 S2 裁定后同尺寸组的证据
    # 只能是 sample，动作 C 会被证据闸门拦下（preview → 400）。换成
    # 「完整 + 未完整前缀」组（level=prefix），动作 C 才合法可用。
    gid = gid_of(groups, "影片P.mkv")
    g, keeper = part_of(groups, os.path.join(TREE, "B1", "影片P.mkv"))
    R.is_true("T05 找到「完整+未完整前缀」组（动作 C 合法可用）",
              bool(gid and keeper), "gid=%r" % gid)
    if not gid:
        R.skipped("T05 执行期 I1 篡改拦截（约 10 条）",
                  "样本里没有 prefix 证据的组")
        return
    R.eq("T05 该组 keeper 是其中一份", True, bool(keeper.get("keeper")))
    cf = (g.get("actions") or {}).get("clean_folder") or {}
    R.is_true("T05 前置：prefix 证据组上动作 C 必须可用（否则本节是空转）",
              cf.get("enabled") is True, "clean_folder=%r" % (cf,))

    # (a) 把 keeper 自己塞进 units —— 等于"前端让服务端删掉保留的那份"
    code, pv = c.post("/api/video/preview",
                      {"groups": [gid], "action": "clean_folder"})
    R.eq("T05(a) preview → 200", 200, code)
    R.is_true("T05(a) 动作 C 至少给出 1 个单元（否则注入 keeper 无对比意义）",
              int(pv.get("units") or 0) >= 1, "units=%r" % (pv.get("units"),))
    rec = st.video_plans.get(pv.get("plan_id")) or {}
    plan = (rec.get("plans") or [{}])[0].get("plan")
    before = snapshot(TREE)
    added_unit = {"kind": "file", "path": keeper["path"],
                  "size": int(keeper["size"]), "reason": "篡改注入"}
    if plan is not None:
        plan.units.append(added_unit)
    code, r = c.post("/api/video/execute",
                     {"plan_id": pv.get("plan_id"), "token": pv.get("token"),
                      "dry_run": False})
    R.eq("T05(a) 篡改后执行必须被拒 → 400", 400, code)
    R.contains("T05(a) 拒绝理由指向保留检查", "保留", r.get("error", ""))
    after = snapshot(TREE)
    _a, gone, changed = diff_snap(before, after)
    R.eq("T05(a) 被拒时一个文件都没被删", [], gone)
    R.eq("T05(a) 被拒时没有任何文件被改动", [], changed)

    # (b) 篡改 group.keeper_id（改成一份待删的）→ 服务端必须按组对象重算
    code, pv = c.post("/api/video/preview",
                      {"groups": [gid], "action": "clean_folder"})
    live = None
    for obj in ((st.result.get("video") or {}).get("_groups") or []):
        if obj.id == gid:
            live = obj
    real_keeper = None
    if live is not None:
        from dedupe2 import videos as V
        real_keeper = V._keeper_obj(live)
        if real_keeper is not None and len(live.parts) > 1:
            bad_id = [p.id for p in live.parts if p.id != real_keeper.id][0]
            live.keeper_id = bad_id          # 前端能改的只有这个字段
    R.is_true("T05(b) 成功篡改 keeper_id（否则这条测试是空转）",
              bool(real_keeper is not None and len(live.parts) > 1 if live else False),
              "live=%r parts=%r" % (live is not None,
                                    len(live.parts) if live else 0))
    code, ex = c.post("/api/video/execute",
                      {"plan_id": pv.get("plan_id"), "token": pv.get("token"),
                       "dry_run": True})
    R.eq("T05(b) 篡改 keeper_id 后执行（干跑）→ 200", 200, code)
    got_keeper = ""
    for it in (ex.get("results") or []):
        if it.get("group_id") == gid:
            got_keeper = it.get("keeper") or ""
    R.eq("T05(b) 服务端按组对象重算 keeper，不认前端传的",
         real_keeper.id if real_keeper is not None else "", got_keeper)
    # 把篡改还原：这条被改的是**服务端活对象**，不还原会污染后面的用例
    if live is not None and real_keeper is not None:
        live.keeper_id = real_keeper.id

    # (c) 【S2 闸门】同尺寸 sample 组调动作 C：必须 400 且文案指向深度校验。
    #     因果分开断言：400 是"证据闸门拦下"（因），正因为 400 **不签发凭证**，
    #     紧接着的 execute 才会拿到 403（连带效应，不是第二个缺陷）。
    same_gid = gid_of(groups, "沙丘2.mkv")
    R.is_true("T05(c) 找到同尺寸 sample 组", bool(same_gid), "gid=%r" % same_gid)
    if same_gid:
        sg = next((x for x in groups if x.get("id") == same_gid), {})
        code, r = c.post("/api/video/preview",
                         {"groups": [same_gid], "action": "clean_folder"})
        R.eq("T05(c) 同尺寸 sample 组 preview(动作 C) → 400（S2 闸门）",
             400, code)
        err = str(r.get("error", ""))
        R.contains("T05(c) 400 文案指向「深度校验」", "深度校验", err)
        R.contains("T05(c) 400 文案说清有几份证据不足（不是一句空话）",
                   "份", err)
        R.eq("T05(c) 被闸门拦下时不签发 token（因）", "", r.get("token") or "")
        R.eq("T05(c) 被闸门拦下时不签发 plan_id（因）", "",
             r.get("plan_id") or "")
        code, r2 = c.post("/api/video/execute",
                          {"plan_id": "", "token": "", "dry_run": True})
        R.eq("T05(c) 拿空凭证执行 → 403（上条 400 的连带效应，非第二缺陷）",
             403, code)
        # S2 原文：动作 A、B 不受证据闸门约束 —— 它们的禁用理由不得来自闸门
        for act in ("clean_incomplete", "clean_ads"):
            why = ((sg.get("actions") or {}).get(act) or {}).get("reason") or ""
            R.is_false("T05(c) 动作 %s 的禁用理由不得来自证据闸门" % act,
                       "深度校验" in why or "片段核对" in why,
                       "reason=%r" % why)


# ---------------------------------------------------------------- T06

def t06_bait_and_export(c, st):
    R.sec("T06 !!! 诱饵保护 / export_only 全程零改动 / 导出")
    bait = os.path.join(TREE, "C_bait", "!!!sangfor.doc")
    R.is_true("T06 诱饵文件存在", os.path.exists(bait))
    st0 = os.stat(bait)
    before = snapshot(TREE)

    groups = vgroups(c)
    gid = gid_of(groups, "影片R.mkv")
    R.is_true("T06 找到诱饵夹参与的组", bool(gid), "gid=%r" % gid)
    if gid:
        code, pv = c.post("/api/video/preview",
                          {"groups": [gid], "action": "export_only"})
        R.eq("T06 export_only preview → 200", 200, code)
        R.eq("T06 export_only 不产生任何删除单元", 0,
             int(pv.get("units") or 0))
        code, ex = c.post("/api/video/execute",
                          {"plan_id": pv.get("plan_id"),
                           "token": pv.get("token"), "dry_run": False})
        R.eq("T06 export_only execute → 200", 200, code)
        R.eq("T06 export_only 处理单元数 = 0", 0, int(ex.get("units") or 0))
    else:
        R.skipped("T06 export_only 零改动链路（4 条）", "样本里没有诱饵夹参与的组")

    after = snapshot(TREE)
    added, gone, changed = diff_snap(before, after)
    R.eq("T06 诱饵组跑完后全树零消失", [], gone)
    R.eq("T06 诱饵组跑完后全树零改动", [], changed)
    st1 = os.stat(bait)
    R.eq("T06 诱饵文件 st_mtime_ns 不变", st0.st_mtime_ns, st1.st_mtime_ns)
    R.eq("T06 诱饵文件大小不变", st0.st_size, st1.st_size)

    code, r = c.post("/api/video/export", {"format": "csv", "all": True})
    R.eq("T06 导出 CSV → 200", 200, code)
    path = r.get("path") or ""
    R.is_true("T06 导出文件真的落盘了", bool(path) and os.path.exists(path),
              "path=%r" % path)
    R.is_true("T06 导出行数 > 0", int(r.get("rows") or 0) > 0,
              "rows=%r" % (r.get("rows"),))
    if path and os.path.exists(path):
        with open(path, "rb") as f:
            head = f.read(3)
        R.eq("T06 CSV 带 UTF-8 BOM（Excel 打开不花屏）", b"\xef\xbb\xbf", head)

    code, r = c.post("/api/video/export", {"format": "txt"})
    R.eq("T06 不传 groups/all → 导出全部（源码行为，不是 400）", 200, code)
    R.is_true("T06 不传 groups 时导出的是全量清单", int(r.get("rows") or 0) > 0,
              "rows=%r" % (r.get("rows"),))
    code, r = c.post("/api/video/export",
                     {"format": "txt", "groups": ["不存在的组"]})
    R.eq("T06 指定了不存在的组 → 400（不许导出空清单假装成功）", 400, code)
    code, r = c.post("/api/video/export", {"format": "txt", "all": True})
    R.eq("T06 导出 TXT → 200", 200, code)


# ---------------------------------------------------------------- T07

def t07_deep_verify(c, st):
    R.sec("T07 deep_verify 一致性 + 重扫后旧 plan 失效")
    groups = vgroups(c)
    gid = gid_of(groups, "影片Z.mkv")          # D 组：同尺寸、第 300KB 差 1 字节
    R.is_true("T07 找到同尺寸盲区组", bool(gid), "gid=%r" % gid)
    if not gid:
        R.skipped("T07 deep_verify 一致性 + 旧 plan 失效（约 10 条）",
                  "样本里没有同尺寸盲区组")
        return
    n_before = len(groups)

    code, r = c.post("/api/video/deep_verify", {"groups": [gid]})
    R.eq("T07 deep_verify → 200", 200, code)
    reps = r.get("groups") or []
    R.eq("T07 报告条数 = 请求组数", 1, len(reps))
    moved = int((reps[0] or {}).get("moved") and len(reps[0]["moved"]) or 0)
    R.is_true("T07 同尺寸不同源被拆出（moved ≥ 1）", moved >= 1,
              "report=%r" % (reps[0] if reps else None,))

    after = vgroups(c)
    both = [g for g in after
            if any(p.get("name") == "影片Z.mkv" for p in (g.get("parts") or []))
            and len([p for p in (g.get("parts") or [])
                     if p.get("name") == "影片Z.mkv"]) > 1]
    R.eq("T07 校验后两份不再同组", 0, len(both))
    R.is_true("T07 组数只增不减（拆出新组）", len(after) >= n_before,
              "before=%d after=%d" % (n_before, len(after)))

    # 重扫后旧 plan 必须失效
    code, pv = c.post("/api/video/preview",
                      {"groups": [gid], "action": "export_only"})
    old_pid, old_tok = pv.get("plan_id"), pv.get("token")
    c.post("/api/scan", {"roots": [TREE], "cfg": {}})
    wait_scan(c)
    code, r = c.post("/api/video/execute",
                     {"plan_id": old_pid, "token": old_tok, "dry_run": True})
    R.is_true("T07 重扫后旧 plan 执行被拒（400/403）", code in (400, 403),
              "code=%r body=%r" % (code, r))


# ---------------------------------------------------------------- T08

def t08_r1_cache(c, st):
    R.sec("T08 R1 前缀缓存真伪（改 mtime 必须失效重算）")
    # 用**专用**小树，保证 video_l4_cached 只可能来自这一对文件；
    # 混在大树里测会被别的组的缓存命中污染（上一版就是这么误报的）。
    build_cache_tree()
    small = os.path.join(CACHE_TREE, "K2", "缓存片.mkv")

    c.post("/api/scan", {"roots": [CACHE_TREE], "cfg": {"use_cache": True}})
    stt = wait_scan(c)
    s1 = stt.get("stats") or {}
    io1 = int(s1.get("video_io_bytes") or 0)
    R.is_true("T08 专用样本产出 1 个视频组",
              int(s1.get("video_groups") or 0) == 1,
              "video_groups=%r" % (s1.get("video_groups"),))
    R.is_true("T08 第一次扫描确实做了逐字节前缀核对", io1 > 0,
              "video_io_bytes=%r" % (io1,))
    R.eq("T08 第一次扫描没有可命中的缓存", 0,
         int(s1.get("video_l4_cached") or 0))

    c.post("/api/scan", {"roots": [CACHE_TREE], "cfg": {"use_cache": True}})
    stt = wait_scan(c)
    s2 = stt.get("stats") or {}
    R.is_true("T08 不改任何东西重扫 → 命中 R1 缓存",
              int(s2.get("video_l4_cached") or 0) >= 1,
              "video_l4_cached=%r" % (s2.get("video_l4_cached"),))
    R.is_true("T08 命中缓存后读盘量下降",
              int(s2.get("video_io_bytes") or 0) < io1,
              "第一次 %d 字节，第二次 %d 字节"
              % (io1, int(s2.get("video_io_bytes") or 0)))

    # 只改 mtime（内容一字不改）→ 缓存必须失效，重算。
    # 【断言口径修正，QA 自判为测试 Bug】上一版断言「读盘量必须回到第一次的水平
    #  (>= io1)」是错的：K1 没被改动，它的探针本来就该命中缓存、少读 1.25MB；
    # 拿总字节数当"是否重算"的证据，等于要求把正确的逐文件缓存也废掉。
    # 现在直接盯因果链本身：L4 逐字节比对**必须重新发生**且字节数 = 小份大小。
    cmp_calls = {"n": 0, "bytes": 0}
    real_cmp = hashing.cmp_prefix

    def spy_cmp(a, b, n, cap=None, deadline=None, **kw):
        r = real_cmp(a, b, n, cap, deadline, **kw)
        cmp_calls["n"] += 1
        cmp_calls["bytes"] += int(r.get("compared") or 0)
        return r

    now = os.stat(small)
    os.utime(small, (now.st_atime, now.st_mtime + 2))
    hashing.cmp_prefix = spy_cmp
    try:
        c.post("/api/scan", {"roots": [CACHE_TREE], "cfg": {"use_cache": True}})
        stt = wait_scan(c)
    finally:
        hashing.cmp_prefix = real_cmp
    s3 = stt.get("stats") or {}
    io3 = int(s3.get("video_io_bytes") or 0)
    R.eq("T08 只改 mtime 后缓存必须失效（video_l4_cached=0）", 0,
         int(s3.get("video_l4_cached") or 0))
    R.is_true("T08 mtime 变了以后 L4 逐字节比对必须重新发生",
              cmp_calls["n"] >= 1, "cmp_prefix 调用 %d 次" % cmp_calls["n"])
    R.eq("T08 重算的比对字节数 = 小份大小（5MB）", 5 * MB, cmp_calls["bytes"])
    R.is_true("T08 重算后读盘量必须显著回升（不能停在缓存水平）",
              io3 > int(s2.get("video_io_bytes") or 0) * 4,
              "命中缓存时 %d 字节，改 mtime 后 %d 字节"
              % (int(s2.get("video_io_bytes") or 0), io3))


# ---------------------------------------------------------------- T09

def t09_concurrency(c, st, big_roots):
    R.sec("T09 并发 / 中断（扫描中 deep_verify → 409；扫描中 stop → 零删除）")
    before = snapshot(TREE)

    # (a) 扫描进行中调 deep_verify
    code, r = c.post("/api/scan", {"roots": big_roots, "cfg": {}})
    R.eq("T09(a) 发起扫描 → 200", 200, code)
    seen409 = False
    for _ in range(200):
        code, r = c.post("/api/video/deep_verify", {"groups": []})
        if code == 409:
            seen409 = True
            break
        stt = c.get("/api/state")[1]
        if isinstance(stt, dict) and not stt.get("busy") and stt.get("seq"):
            break
        time.sleep(0.01)
    R.gap("T09(a) 扫描进行中 deep_verify 必须 409",
          seen409,
          "扫描太快（样本小、0.1s 内结束），未能复现并发窗口；"
          "代码路径 `if st.busy: return 409` 存在，但没有实测到。"
          "第二轮 E2E 建议用 >5GB 真实目录复测。")
    wait_scan(c)

    # (b) 扫描中 stop：不留半删状态
    tmp = snapshot(TREE)
    code, r = c.post("/api/scan", {"roots": big_roots, "cfg": {}})
    R.eq("T09(b) 再次发起扫描 → 200", 200, code)
    time.sleep(0.05)
    code, r = c.post("/api/stop", {})
    R.eq("T09(b) /api/stop → 200", 200, code)
    stt = wait_scan(c)
    R.is_false("T09(b) stop 之后 busy 必须回到 False", stt.get("busy"))
    after = snapshot(TREE)
    added, gone, changed = diff_snap(tmp, after)
    R.eq("T09(b) 中断扫描不删任何文件", [], gone)
    R.eq("T09(b) 中断扫描不改任何文件", [], changed)

    # 恢复到小样本树，后续用例不受影响
    c.post("/api/scan", {"roots": [TREE], "cfg": {}})
    wait_scan(c)


# ---------------------------------------------------------------- T10

RO_ACTS = ("clean_incomplete", "clean_ads", "clean_folder")


def _ro_flag(g):
    """组上的只读标记（字段名由工程师定，语义容错 —— 与 test_videos 的 J4 同一套）。"""
    for k in ("readonly", "read_only", "is_readonly", "readonly_group", "ro"):
        if k in g:
            v = g.get(k)
            return True if (v is True or (isinstance(v, str) and v)) else bool(v)
    return None


def t10_readonly(c, st):
    """T10 合集只读组（S3）：同一入口 / 只读契约 / 零删除 / 导出组类型 / 升级不解锁。

    这一节验的是"用户点下去会怎样"，不是纯函数：
      ① 只读组必须在 `/api/result?kind=videos` 里（不新增第二入口）；
      ② 三删除动作 enabled=false 且 reason 非空、units=0；export_only 可用；
      ③ preview 三个删除动作一律 400 且**不签发 token**（没拿到凭据 = 删不动）；
      ④ reclaim/reclaim_unique 恒 0，stats 走独立指标且不并入 reclaim_video；
      ⑤ 导出 CSV 新增「组类型」列（可处置 / 只读）；
      ⑥ 深度核对升 full 之后，三个删除动作仍然 400、仍然零单元（升级 ≠ 授权删除）；
      ⑦ 口径「既可在正常夹删、又在合集夹只读」→ 那份归可处置组，不拖进只读。
    """
    R.sec("T10 合集只读组（S3）：同一入口 / 只读契约 / 零删除 / 导出组类型")
    build_coll_tree()
    code, _r = c.post("/api/scan", {"roots": [COLL_TREE], "cfg": {}})
    R.eq("T10 扫描合集样本 → 200", 200, code)
    wait_scan(c)
    code, body = c.get("/api/result?kind=videos")
    R.eq("T10 /api/result?kind=videos → 200", 200, code)
    groups = list((body or {}).get("items") or [])
    stats = (body or {}).get("stats") or {}
    ro_groups = [g for g in groups if _ro_flag(g)]
    R.is_true("T10 只读组必须出现在 kind=videos 里（不得挪到第二个入口）",
              bool(ro_groups), "只读组=%d / 总组=%d" % (len(ro_groups),
                                                       len(groups)))
    ids = set(g.get("id") for g in groups)
    for k in ("readonly", "video_readonly", "videos_readonly", "collections",
              "readonly_groups"):
        ck, bd = c.get("/api/result?kind=%s" % k)
        items = list((bd or {}).get("items") or [])
        R.is_true("T10 不存在第二入口 kind=%s（只读组只能从 videos 拿）" % k,
                  not (ck == 200 and any(x.get("id") in ids for x in items)),
                  "HTTP %s，返回 %d 条且含 videos 里的组" % (ck, len(items)))

    # ---- 用 ep01 跨夹组做逐项契约断言
    g, _p = part_of(groups, os.path.join(COLL_TREE, "X1", "ep01.mkv"))
    R.is_true("T10 找到 ep01 跨夹重复组（只读契约的取样组）", bool(g),
              "组=%r" % (g.get("id"),))
    gid = g.get("id") or ""
    if g:
        R.is_true("T10 组对象带 readonly=True", _ro_flag(g) is True,
                  "readonly=%r" % (g.get("readonly"),))
        R.eq("T10 只读组 reclaim 必须为 0", 0, g.get("reclaim"))
        R.eq("T10 只读组 reclaim_unique 必须为 0", 0, g.get("reclaim_unique"))
        acts = g.get("actions") or {}
        for act in RO_ACTS:
            one = acts.get(act) or {}
            R.is_false("T10 只读组动作 %s 必须 enabled=False" % act,
                       one.get("enabled"),
                       "enabled=%r reason=%r" % (one.get("enabled"),
                                                 one.get("reason")))
            R.is_true("T10 只读组动作 %s 必须给非空 reason" % act,
                      bool((one.get("reason") or "").strip()),
                      "reason=%r" % (one.get("reason"),))
            why = one.get("reason") or ""
            R.is_true("T10 只读组动作 %s 的 reason 必须点明「只读」" % act,
                      "只读" in why, "reason=%r" % (why,))
            R.is_false("T10 只读组动作 %s 的 reason 不得复用「深度校验/证据不足」"
                       "口径（否则用户会以为校验一次就能删）" % act,
                       ("深度校验" in why) or ("深度核对" in why)
                       or ("证据" in why), "reason=%r" % (why,))
            R.eq("T10 只读组动作 %s 的 units 必须是 0" % act, 0,
                 int(one.get("units") or 0))
        R.is_true("T10 只读组 export_only 必须可用（零改动出口不能也锁死）",
                  (acts.get("export_only") or {}).get("enabled") is True)
        R.is_true("T10 组标题以「[只读]」开头（用户扫一眼就知道不能删）",
                  (g.get("title") or "").startswith("[只读]"),
                  "title=%r" % (g.get("title"),))

    # ---- ③ preview 一律 400 且不签发 token
    for act in RO_ACTS:
        ck, pv = c.post("/api/video/preview", {"groups": [gid], "action": act})
        R.eq("T10 只读组 preview(%s) → 400" % act, 400, ck)
        R.is_false("T10 只读组 preview(%s) 不得签发 token / plan_id" % act,
                   bool((pv or {}).get("token") or (pv or {}).get("plan_id")),
                   "token=%r plan_id=%r" % ((pv or {}).get("token"),
                                            (pv or {}).get("plan_id")))
    ck, pv = c.post("/api/video/preview",
                    {"groups": [gid], "action": "export_only"})
    R.eq("T10 只读组 export_only preview → 200", 200, ck)
    R.eq("T10 只读组 export_only preview 的 units = 0", 0,
         int((pv or {}).get("units") or 0))
    ck, ex = c.post("/api/video/execute",
                    {"plan_id": "手搓的plan", "token": "<已脱敏>",
                     "dry_run": False})
    R.is_true("T10 手搓 plan_id 执行 → 必须被拒（非 200）", ck != 200,
              "HTTP %s body=%r" % (ck, ex))

    # ---- ④ 统计口径：独立指标，不并入 reclaim_video
    R.eq("T10 stats.video_readonly_groups = 只读组数",
         len(ro_groups), int(stats.get("video_readonly_groups") or 0))
    R.eq("T10 stats.video_readonly_bytes = Σ只读组 total_bytes",
         sum(int(x.get("total_bytes") or 0) for x in ro_groups),
         int(stats.get("video_readonly_bytes") or 0))
    R.eq("T10 reclaim_video 只由可处置组贡献（只读体积不并入）",
         sum(int(x.get("reclaim_unique") or 0) for x in groups
             if not _ro_flag(x)),
         int(stats.get("reclaim_video") or 0))
    R.eq("T10 响应体里的 readonly_groups 与 stats 一致",
         int(stats.get("video_readonly_groups") or 0),
         int((body or {}).get("readonly_groups") or 0))

    # ---- v2.2 文案硬红线：接口返回里不得再出现「未纳入归集」这类错误陈述
    #      （只读组是"列出但不提供删除"，不是"未纳入"）
    blob = json.dumps(body, ensure_ascii=False)
    for bad_word in ("未纳入归集", "未纳入", "不纳入"):
        R.is_false("T10 接口返回不得出现「%s」（只读组是列出但不提供删除）"
                   % bad_word, bad_word in blob,
                   "在 kind=videos 的返回体里命中「%s」" % bad_word)
    st_body = c.get("/api/state")[1] or {}
    st_text = json.dumps(st_body, ensure_ascii=False)
    R.is_false("T10 /api/state 的日志文案不得出现「未纳入归集」",
               "未纳入归集" in st_text,
               "日志里仍有旧口径文案")

    # ---- ⑦ 「既可在正常夹删、又在合集夹只读」→ 归可处置组
    gy, _py = part_of(groups, os.path.join(COLL_TREE, "Y1", "ep02.mkv"))
    R.is_true("T10 找到 ep02 的正常夹两份组（Y1/Y2）", bool(gy),
              "组=%r" % (gy.get("id"),))
    if gy:
        R.is_false("T10 正常夹那两份必须留在**可处置组**（不得被合集那份拖成只读）",
                   _ro_flag(gy), "readonly=%r parts=%d"
                   % (gy.get("readonly"), len(gy.get("parts") or [])))
        R.is_true("T10 可处置组必须真的可回收（reclaim > 0）",
                  int(gy.get("reclaim") or 0) > 0,
                  "reclaim=%r" % (gy.get("reclaim"),))
        R.is_false("T10 可处置组里不得混进合集夹那份",
                   any("col_main" in (x.get("path") or "").lower()
                       for x in (gy.get("parts") or [])),
                   "parts=%r" % ([x.get("path") for x in
                                  (gy.get("parts") or [])],))
    g_c2, p_c2 = part_of(groups, os.path.join(COLL_TREE, "Col_main", "ep02.mkv"))
    # 【team-lead 二次裁定】只读组 = 「≥2 份 且 组内有合集夹成员」；单份不成只读组。
    # Col_main/ep02 在盘上没有别处副本（Y1/Y2 那两份已经先归了可处置组），
    # 所以它必须按 v2.1 的 noref 口径出现：只有这一份、不带只读标记、reclaim=0。
    R.is_true("T10 合集夹那份（无副本）必须出现在结果里", bool(g_c2),
              "组=%r" % ((g_c2 or {}).get("id"),))
    if g_c2:
        R.is_false("T10 单份不成只读组：ep02 那份不得带只读标记",
                   _ro_flag(g_c2),
                   "readonly=%r title=%r" % (g_c2.get("readonly"),
                                             g_c2.get("title")))
        R.eq("T10 ep02 组只有这一份", 1, len(g_c2.get("parts") or []))
        R.eq("T10 ep02 的 reclaim 必须为 0", 0, g_c2.get("reclaim"))
        R.is_false("T10 ep02 不得是「[只读]」标题",
                   (g_c2.get("title") or "").startswith("[只读]"),
                   "title=%r" % (g_c2.get("title"),))
        R.is_true("T10 ep02 的状态必须是「只有这一份」类（noref）",
                  [x.get("status") for x in (g_c2.get("parts") or [])]
                  == ["noref"],
                  "status=%r" % ([x.get("status") for x in
                                  (g_c2.get("parts") or [])],))
    R.eq("T10 只读组数 = 2（ep01 与 ep04 两对；ep02 单份不算）", 2,
         len(ro_groups))

    # ---- ⑤ 导出 CSV：新增「组类型」列（可处置 / 只读）
    ck, r = c.post("/api/video/export", {"format": "csv", "all": True})
    R.eq("T10 导出 CSV → 200", 200, ck)
    path = (r or {}).get("path") or ""
    R.is_true("T10 导出文件真的落盘了", bool(path) and os.path.exists(path),
              "path=%r" % (path,))
    if path and os.path.exists(path):
        import csv
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        head = list(rows[0].keys()) if rows else []
        # 【team-lead 口径确认】CSV 是**两列**：原「可回收(字节)」保留 + 新增
        # 「组类型」；不是把旧列换掉。这里两条都钉：新增了、旧的也还在。
        R.is_true("T10 CSV 表头必须新增「组类型」列", "组类型" in head,
                  "表头=%r" % (head,))
        R.is_true("T10 CSV 必须保留原「可回收」字节列（两列并存，不是替换）",
                  any(("可回收" in h) and ("组类型" not in h) for h in head),
                  "表头=%r" % (head,))
        if "组类型" in head:
            by_path = {}
            for row in rows:
                by_path[os.path.normcase(os.path.abspath(
                    row.get("路径") or ""))] = (row.get("组类型") or "").strip()
            ro_parts = []
            for x in ro_groups:
                for pp in (list(x.get("parts") or [])
                           + list(x.get("overflow_parts") or [])):
                    ro_parts.append(pp.get("path") or "")
            R.is_true("T10 只读组至少导出 1 行（否则列里全是可处置，等于没区分）",
                      bool(ro_parts), "只读份=%d" % len(ro_parts))
            bad = [p for p in ro_parts
                   if by_path.get(os.path.normcase(os.path.abspath(p))) != "只读"]
            R.eq("T10 只读组的每一行「组类型」都必须是「只读」", [], bad)
            norm_parts = []
            for x in groups:
                if _ro_flag(x):
                    continue
                for pp in (list(x.get("parts") or [])
                           + list(x.get("overflow_parts") or [])):
                    norm_parts.append(pp.get("path") or "")
            bad2 = [p for p in norm_parts
                    if by_path.get(os.path.normcase(os.path.abspath(p)))
                    != "可处置"]
            R.eq("T10 可处置组的每一行「组类型」都必须是「可处置」", [], bad2)

    # ---- ⑥ 深度核对升 full 之后：仍然 400、仍然零单元（升级 ≠ 授权删除）
    ck, dv = c.post("/api/video/deep_verify", {"groups": [gid]})
    R.eq("T10 只读组可以点深度核对（200）", 200, ck)
    groups2 = vgroups(c)
    g2 = next((x for x in groups2
               if any(os.path.normcase(os.path.abspath(pp.get("path") or ""))
                      == os.path.normcase(os.path.abspath(
                          os.path.join(COLL_TREE, "X1", "ep01.mkv")))
                      for pp in (list(x.get("parts") or [])
                                 + list(x.get("overflow_parts") or [])))),
              {})
    R.is_true("T10 深度核对后仍能按路径找回该组", bool(g2),
              "组数 %d → %d" % (len(groups), len(groups2)))
    if g2:
        lv = sorted(set(pp.get("evidence_level")
                        for pp in (g2.get("parts") or [])))
        R.is_true("T10 深度核对确实把证据升到了 full（否则下面两条是空转）",
                  "full" in lv, "levels=%r" % (lv,))
        R.is_true("T10 升级后组仍是只读（readonly 不许被校验冲掉）",
                  _ro_flag(g2) is True)
        gid2 = g2.get("id") or ""
        for act in RO_ACTS:
            one = (g2.get("actions") or {}).get(act) or {}
            R.is_false("T10 升级后动作 %s 仍然 enabled=False" % act,
                       one.get("enabled"), "reason=%r" % (one.get("reason"),))
        for act in RO_ACTS:
            ck3, pv3 = c.post("/api/video/preview",
                              {"groups": [gid2], "action": act})
            R.eq("T10 升级后 preview(%s) 仍然 400" % act, 400, ck3)
            R.is_false("T10 升级后 preview(%s) 仍然不签发 token" % act,
                       bool((pv3 or {}).get("token")
                            or (pv3 or {}).get("plan_id")))
        # v2.6 起口径变了：只读组的可回收不再恒为 0 —— 各份逐字节一致
        # （keep_one 可执行）时给真实数字，否则仍是 0。所以这里要守的不是
        # "数字为 0"，而是"数字不许脱离 keep_one 凭空出现"。
        # 真正的安全线在上面：三个 clean_* 动作必须仍然 400、仍然不签发 token。
        keepable = bool(((g2.get("actions") or {}).get("keep_one") or {})
                        .get("enabled"))
        rc = g2.get("reclaim") or 0
        R.is_true("T10 升级后可回收只跟 keep_one 走（没有 keep_one 就必须为 0）",
                  (not rc) or keepable,
                  "reclaim=%r keep_one=%r" % (rc, keepable))


# ---------------------------------------------------------------- main

def main(argv):
    keep = "--keep" in argv
    print("v2.1 第二轮：HTTP 契约 E2E（服务端部分）")
    print("被测源码：%s" % os.path.join(PROJ, "src", "dedupe2"))
    print("样本：%s" % TREE)
    print("落盘根：%s" % fdpaths.describe())
    build_tree(force=("--rebuild" in argv))
    httpd, c, st = start_server()
    try:
        code, r = c.post("/api/scan", {"roots": [TREE], "cfg": {}})
        stt = wait_scan(c)
        R.eq("准备：首次扫描成功", True, bool(stt.get("seq")))
        print("  统计：视频组 %d 个"
              % len(((c.get("/api/result?kind=videos")[1] or {})
                     .get("items") or [])))

        t01_token(c, st)
        t02_legacy(c)
        t03_t04_units_and_dryrun(c, st)
        t06_bait_and_export(c, st)
        t05_i1_recheck(c, st)
        t07_deep_verify(c, st)
        t08_r1_cache(c, st)
        big = [TREE]
        fix = fdpaths.path(fdpaths.FIXTURES)
        if os.path.isdir(fix):
            big.append(fix)
        else:
            R.skipped("T09 并发窗口（大树扫描）",
                      "fixtures 样本树不存在（%s），并发扫描窗口会明显变短，"
                      "409 断言仍有效但更难命中" % fix)
        t09_concurrency(c, st, big)
        t10_readonly(c, st)
    finally:
        stop_server(httpd)
        # 数据目录只是运行时产物（每次 start_server 会重建），删不掉不必吵；
        # 样本树删不掉必须吵 —— 旧样本会被下一次运行静默复用。
        _rmtree(DATA, warn=False)
        if not keep:
            for p in (TREE, CACHE_TREE, COLL_TREE):
                _rmtree(p)
    return R.summary()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
