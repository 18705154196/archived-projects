# -*- coding: utf-8 -*-
r"""v2.10 回归：全选执行后「执行后同步」卡死 —— 真因、证据、以及不许再回退。

用户原话（2026-12-12）：
    「我执行了全选的去重，也已经过去很久了，硬盘已经没有在读，应该是执行
      删除结束了，但是页面好像还卡在这里应该是还有在执行什么操作。」

现场（py-spy 抓的栈，不是猜的）：
    Thread-2892 (active): Library.mark_missing_paths (library.py:231)
        _after_execute (server.py:704)  <- 整段泡在 st.lock 里
        Handler._execute ...
    /api/state 20 秒不返回、/api/result 也不返回，但 /api/drives 0.004 秒 ——
    说明不是"服务器死了"，是**全局锁被一个人抱着**。

两个结构性缺陷：
  1. mark_missing_paths 每条路径一条 UPDATE，WHERE 里 REPLACE(LOWER(path))
     套在列上 → 唯一索引用不上 → 每条全表扫 80 万行。全选 5.9 万个文件
     就是 5.9万×80万 次函数求值（实测卡 40 分钟以上，才标了一半）。
  2. 同步整段在 HTTP 请求线程里、且持 st.lock：界面既看不到进度，也拿不到
     状态，连"点执行去重有没有反应"都判断不了。

本版要钉死的三件事：
  A. 库标记必须单趟（正确性 + 复杂度都不许回退）；
  B. 同步必须后台线程 + 不持 st.lock + 有进度；
  C. 前端：执行失败要说话、执行/同步要有进度、切 Tab 不许丢勾选、
     列表要能按种类排序/筛选。
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(PROJ, "src"))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from dedupe2.library import Library                     # noqa: E402
from dedupe2 import server as SRV                       # noqa: E402

UI_PATH = os.path.join(PROJ, "src", "dedupe2", "ui.html")
LIB_PATH = os.path.join(PROJ, "src", "dedupe2", "library.py")
SRV_PATH = os.path.join(PROJ, "src", "dedupe2", "server.py")

ok, bad = 0, []


def chk(cond, msg):
    global ok
    if cond:
        ok += 1
        print("[OK] " + msg)
    else:
        bad.append(msg)
        print("[FAIL] " + msg)


def rd(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


def grab_fn(src, name):
    """从 ui.html 里取出一个顶层函数的源码（按大括号配平）。"""
    i = src.find("function " + name + "(")
    assert i >= 0, "找不到函数 " + name
    if src[max(0, i - 6):i] == "async ":
        i -= 6
    j = src.index("{", i)
    depth, k = 0, j
    while k < len(src):
        c = src[k]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
        k += 1
    raise AssertionError("函数没闭合: " + name)


h = rd(UI_PATH)
libsrc = rd(LIB_PATH)
srvsrc = rd(SRV_PATH)

# ==================================================== 1. 库标记：正确性
print("\n=== 1. mark_missing_paths / mark_missing_under ===")
TMP = tempfile.mkdtemp(prefix="v210_")
DB = os.path.join(TMP, "t.db")
lib = Library(DB)

N_UNRELATED = 12000
for i in range(N_UNRELATED):
    lib.upsert("X", "H:\\other\\f%05d.bin" % i, "f%05d.bin" % i, ".bin",
               100 + i, 1.0, 0, 1, "", "", "other")

TO_MARK = []
for i in range(3000):
    # 故意制造大小写 / 正斜杠差异：执行层拿到的路径形态不保证和库里一致
    p = "H:\\del\\D%03d\\file%04d.TXT" % (i % 50, i)
    lib.upsert("X", p, "file%04d.TXT" % i, ".TXT", 4096, 1.0, 0, 1,
               "", "", "doc")
    TO_MARK.append(p.lower().replace("\\", "/") if i % 3 == 0 else p)
lib.commit()

t0 = time.time()
n1 = lib.mark_missing_paths(TO_MARK)
dt = time.time() - t0
lib.commit()
chk(n1 == 3000, "3000 条路径全部标到 missing（实际 %d）" % n1)
chk(dt < 10.0, "3000 条路径 × 1.5 万行的标记耗时 %.2fs < 10s（单趟，不是逐条全表扫）" % dt)
n2 = lib.mark_missing_paths(TO_MARK)
chk(n2 == 0, "重复标记幂等（第二次 %d 条）" % n2)

miss = lib.con.execute(
    "SELECT COUNT(*) c FROM files WHERE missing=1").fetchone()["c"]
chk(miss == 3000, "别的记录一个没动（missing 合计 %d）" % miss)
chk(lib.con.execute(
    "SELECT COUNT(*) c FROM files WHERE missing=1 AND path LIKE 'H:\\other%'"
).fetchone()["c"] == 0, "无关目录 0 条被误标")

# 前缀范围：a\b 不能吃掉 a\bc
for p in ("H:\\pf\\pkg\\x.dll", "H:\\pf\\pkg\\sub\\y.dll",
          "H:\\pf\\pkgx\\z.dll", "H:\\pf\\pkgx2\\w.dll"):
    lib.upsert("X", p, os.path.basename(p), ".dll", 10, 1.0, 0, 1,
               "", "", "program")
lib.commit()
n3 = lib.mark_missing_under(["H:\\pf\\pkg"])
chk(n3 == 2, "整夹标记只命中该夹 2 条（实际 %d）" % n3)
chk(lib.con.execute(
    "SELECT COUNT(*) c FROM files WHERE missing=1 AND path LIKE 'H:\\pf\\pkgx%'"
).fetchone()["c"] == 0, "同前缀的兄弟目录 pkgx / pkgx2 不受影响")

# 源码级：不许退回"每条 UPDATE"
chk("IN (SELECT path FROM _gone)" in libsrc,
    "mark_missing_paths 用临时表 + 单条 UPDATE（IN 子查询）")
chk(re.search(r"for p in paths or \[\]:\s*\n\s*key = os\.path\.normcase"
              r"[\s\S]{0,400}UPDATE files", libsrc) is None,
    "不再有\"逐条路径一条 UPDATE\"的老写法")
lib.close()
shutil.rmtree(TMP, ignore_errors=True)

# ==================================================== 2. 后台同步
print("\n=== 2. 同步跑在后台线程、且不占 st.lock ===")


class FakeState(object):
    def __init__(self, lib, result):
        self.lock = threading.Lock()
        self.lib = lib
        self.result = result
        self.result_seq = 0
        self.logs = []
        self.sync_running = False
        self.sync_prog = {"stage": "", "done": 0, "total": 0}
        self.sync_last = None
        self.exec_prog = {"running": False, "done": 0, "total": 0}
        self.thread = None

    def log(self, m):
        self.logs.append(str(m))


TMP2 = tempfile.mkdtemp(prefix="v210_sync_")
lib2 = Library(os.path.join(TMP2, "s.db"))
work = os.path.join(TMP2, "work")
os.makedirs(work)
keep = os.path.join(work, "keep.bin")
gone = os.path.join(work, "gone.bin")
with open(keep, "wb") as f:
    f.write(b"k" * 64)
with open(gone, "wb") as f:
    f.write(b"g" * 64)
lib2.upsert("X", keep, "keep.bin", ".bin", 64, 1.0, 0, 1, "", "", "other")
lib2.upsert("X", gone, "gone.bin", ".bin", 64, 1.0, 0, 1, "", "", "other")
lib2.commit()
os.remove(gone)                       # 模拟已移入回收站

res = {
    "files": [{"key": "K1", "size": 64, "count": 2, "reclaim": 64,
               "reclaim_h": "64 B", "kind": "other", "in_prog": False,
               "files": [{"path": keep, "size": 64, "mtime": 1.0},
                         {"path": gone, "size": 64, "mtime": 1.0}]},
              {"key": "K2", "size": 8, "count": 2, "reclaim": 8,
               "reclaim_h": "8 B", "kind": "doc", "in_prog": False,
               "files": [{"path": keep, "size": 8, "mtime": 1.0},
                         {"path": keep, "size": 8, "mtime": 1.0}]}],
    "dirs": [], "progs": [],
    "stats": {"file_groups": 2, "reclaim_files": 72},
}
st = FakeState(lib2, res)
r = {"results": [{"actions": [{"action": "delete", "src": gone,
                               "result": "ok", "size": 64}]}]}

held = []


def probe():
    """在同步跑的时候尝试拿 st.lock —— 拿得到说明没被长期霸占。"""
    got = st.lock.acquire(timeout=2.0)
    held.append(got)
    if got:
        st.lock.release()


t = threading.Thread(target=probe)
t.start()
SRV._after_execute(st, "files", [0], r)
t.join()
chk(held and held[0], "同步过程中 st.lock 可以被别人拿到（不再整段霸占）")
chk(len(st.result["files"]) == 1 and st.result["files"][0]["key"] == "K2",
    "只剩 1 份的组被剔除，其余组保留（%d 组）" % len(st.result["files"]))
chk(st.result["stats"]["file_groups"] == 1, "stats.file_groups 跟着重算")
chk(lib2.con.execute(
    "SELECT missing FROM files WHERE path=?", (gone,)).fetchone()["missing"] == 1,
    "库内已删路径标了 missing")

# _start_sync 必须秒回 + 后台跑完自己收尾
st2 = FakeState(lib2, {"files": [], "dirs": [], "progs": [], "stats": {}})
t0 = time.time()
started = SRV._start_sync(st2, "files", [0], {"results": []})
chk(started and time.time() - t0 < 0.5, "_start_sync 立刻返回（%.3fs）"
    % (time.time() - t0))
for _ in range(100):
    if not st2.sync_running:
        break
    time.sleep(0.05)
chk(not st2.sync_running, "后台线程跑完把 sync_running 收回")
chk(st2.sync_last is not None and st2.sync_last.get("ok"), "sync_last 记录了结果")
lib2.close()
shutil.rmtree(TMP2, ignore_errors=True)

# ==================================================== 3. 服务端契约
print("\n=== 3. 服务端 ===")
chk('server_version = "FileDedupe/2.10"' in srvsrc, "版本号 2.10")
chk('"exec": dict(st.exec_prog)' in srvsrc, "/api/state 带执行进度")
chk('"sync": {"running": st.sync_running' in srvsrc, "/api/state 带同步进度")
chk('r["syncing"] = True' in srvsrc, "执行接口告诉前端「同步在后台跑」")
chk(srvsrc.count("sync_running") >= 6,
    "扫描/重算/刷新/执行都挡住并发同步（%d 处）" % srvsrc.count("sync_running"))
chk("progress=_prog" in srvsrc, "执行阶段把进度回调传进执行器")
chk("执行完成：%d 组 / 成功 %d 个 / 失败 %d 个" in srvsrc,
    "执行结束打一行汇总（成功/失败/回收）")

# ==================================================== 4. 界面
print("\n=== 4. 界面 ===")
for nm in ("filePool", "fileSortCmp", "selKind", "onListOpt",
           "resetListOpt", "clearSelAll", "syncKindOptions"):
    chk(("function " + nm + "(") in h, "有 %s()" % nm)
chk('id="fsort"' in h and 'id="fkind"' in h, "工具栏有「排序」「种类」两个下拉")
chk("S.selBy" in h, "三个 Tab 各自存勾选（切 Tab 不再清空）")
chk("连不上工具进程" in h, "轮询失败会明说「连不上工具进程」")
chk("执行请求失败" in h, "执行请求抛异常时会弹提示（不再静默）")
chk("执行后同步：" in h, "界面显示执行后同步的进度")

# 4b. Node 真跑：排序 / 筛选 / 只选这类
print("\n--- 4b. Node 真跑 filePool / selKind ---")
bundle = "\n".join(grab_fn(h, n)
                   for n in ("fileSortCmp", "filePool", "selKind"))
driver = r"""
const S = {fsort:'kind', fkind:'', sel:new Set([99]), showAll:false,
  data:{files:[
    {key:'a', kind:'doc',     size:300, count:2, reclaim:300, in_prog:false},
    {key:'b', kind:'archive', size:900, count:2, reclaim:900, in_prog:false},
    {key:'c', kind:'doc',     size:100, count:5, reclaim:400, in_prog:false},
    {key:'d', kind:'archive', size:50,  count:2, reclaim:50,  in_prog:false},
    {key:'e', kind:'image',   size:700, count:2, reclaim:700, in_prog:true}
  ]}};
const $ = id => ({value:'', style:{}, textContent:'', innerHTML:''});
const confirm = m => { globalThis.__msg = m; return true; };
const render = () => {}; const updateDock = () => {};
const esc = s => String(s);
%s
const out = {};
S.fsort='kind'; S.fkind='';
out.byKind = filePool().pool.map(x=>x[0].key);
S.fsort='size'; out.bySize = filePool().pool.map(x=>x[0].key);
S.fsort='reclaim'; out.byReclaim = filePool().pool.map(x=>x[0].key);
S.fsort='count'; out.byCount = filePool().pool.map(x=>x[0].key);
S.fsort='size'; S.fkind='doc';
out.filtered = filePool().pool.map(x=>x[0].key);
out.ipN = filePool().ipN;
selKind();
out.sel = [...S.sel].sort((a,b)=>a-b);
out.msg = globalThis.__msg;
console.log(JSON.stringify(out));
""" % bundle
tmp = os.path.join(os.environ.get("TEMP", r"C:/tmp"), "_v210_ui.js")
os.makedirs(os.path.dirname(tmp), exist_ok=True)
with open(tmp, "w", encoding="utf-8") as f:
    f.write(driver)
rr = subprocess.run(["node", tmp], capture_output=True, text=True,
                    encoding="utf-8", errors="replace")
if rr.returncode != 0:
    chk(False, "Node 跑 filePool 失败：" + (rr.stderr or "")[:300])
else:
    d = json.loads(rr.stdout.strip().splitlines()[-1])
    chk(d["byKind"] == ["b", "d", "a", "c"],
        "按种类：archive 两组在前、doc 两组在后，同类内仍按大小降序（%s）"
        % d["byKind"])
    chk(d["bySize"] == ["b", "a", "c", "d"], "按大小降序不变（%s）" % d["bySize"])
    chk(d["byReclaim"] == ["b", "c", "a", "d"],
        "按可回收降序：900/400/300/50（%s）" % d["byReclaim"])
    chk(d["byCount"] == ["c", "b", "a", "d"],
        "按份数：5 份的排最前（%s）" % d["byCount"])
    chk(d["filtered"] == ["a", "c"], "筛选 doc 只剩 doc 两组（%s）" % d["filtered"])
    chk(d["ipN"] == 1, "程序目录内的组不算进「重复文件」池（ipN=%s）" % d["ipN"])
    chk(d["sel"] == [0, 2],
        "「全选这一种类」勾的是 doc 两组的**原始下标** 0、2（%s）" % d["sel"])
    chk("doc" in (d["msg"] or ""), "确认框写清了是哪一类")

# 4c. switchTab 保留各 Tab 勾选
print("\n--- 4c. Node 真跑 switchTab（切走再切回不许丢勾选）---")
bundle2 = grab_fn(h, "switchTab") + "\n" + grab_fn(h, "clearSelAll")
driver2 = r"""
function $(id){return {classList:{toggle(){}}, style:{}, textContent:''};}
const history = {replaceState(){}};
const location = {hash:''};
const render = () => {};
const S = {tab:'files', sel:new Set([3,5]), psel:new Set([7]),
           selBy:{files:null,dirs:new Set([1]),progs:new Set([2])},
           showAll:true};
%s
switchTab('videos');
const lostInVideos = S.sel.size;
switchTab('files');
const back = [...S.sel].sort((a,b)=>a-b);
clearSelAll();
const afterClear = {f:[...S.sel].length, d:S.selBy.dirs.size,
                    p:S.psel.size, g:S.selBy.progs.size};
console.log(JSON.stringify({lostInVideos, back, afterClear}));
""" % bundle2
tmp2 = os.path.join(os.environ.get("TEMP", r"C:/tmp"), "_v210_tab.js")
with open(tmp2, "w", encoding="utf-8") as f:
    f.write(driver2)
rr2 = subprocess.run(["node", tmp2], capture_output=True, text=True,
                     encoding="utf-8", errors="replace")
if rr2.returncode != 0:
    chk(False, "Node 跑 switchTab 失败：" + (rr2.stderr or "")[:300])
else:
    d = json.loads(rr2.stdout.strip().splitlines()[-1])
    chk(d["lostInVideos"] == 0, "切到视频页时文件页的勾选集合是空的（互不干扰）")
    chk(d["back"] == [3, 5], "切回重复文件页，原来的 3、5 两个勾选还在（%s）"
        % d["back"])
    chk(d["afterClear"]["f"] == 0 and d["afterClear"]["d"] == 0
        and d["afterClear"]["g"] == 0 and d["afterClear"]["p"] == 0,
        "clearSelAll 才真的清空所有 Tab 的勾选 + psel（%s）" % d["afterClear"])

# ==================================================== 5. JS 语法
print("\n=== 5. 界面脚本语法 ===")
blocks = re.findall(r"<script>(.*?)</script>", h, re.S)
js = "\n".join(blocks)
tmp3 = os.path.join(os.environ.get("TEMP", r"C:/tmp"), "_v210_syntax.js")
with open(tmp3, "w", encoding="utf-8") as f:
    f.write(js)
r3 = subprocess.run(["node", "--check", tmp3], capture_output=True, text=True)
chk(r3.returncode == 0, "node --check 通过" + ("" if r3.returncode == 0
                                              else "：" + r3.stderr[:300]))

print("\n========================================")
print("PASS %d / FAIL %d" % (ok, len(bad)))
for m in bad:
    print("  FAIL:", m)
sys.exit(1 if bad else 0)
