# -*- coding: utf-8 -*-
"""v2.0.11 回归：跨盘重复「删了还显示 / 点位置说文件不存在」+「只看跨盘」过滤。

两个用户报的现场：
  1) 勾选跨盘组执行去重后，卡片还在，点后面的「位置」提示文件不存在
     —— 删除确实生效了（文件进了回收站），但
        a. 指纹库里那条记录还是 missing=0：下次扫另一块盘时它又作为
           "仍然存在的历史副本"被列出来，份数、可回收空间全是虚的；
        b. 同一个文件可能同时挂在同盘组（key=哈希）和跨盘组（key=x:哈希）
           下，服务端只按 key 摘，另一组还指着已删文件。
  2) 点「只看跨盘」的期望是**只显示跨盘项、其它先隐藏**，
     以前实现成"把跨盘组全勾上"，语义完全不对。

    python tests/test_cross_display_v2011.py
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from dedupe import executor as EX          # noqa: E402
from dedupe import server as S             # noqa: E402
from dedupe.library import Library         # noqa: E402

ok = 0
fail = 0


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print("  PASS", name)
    else:
        fail += 1
        print("  FAIL", name, (":: " + str(detail)) if detail else "")


def mkfile(path, data=b"x" * 10):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


UI = os.path.join(ROOT, "src", "dedupe", "ui.html")
SV = os.path.join(ROOT, "src", "dedupe", "server.py")


# ---------------------------------------------------------------- 1. 后端
print("=== 1. 删除成功后立刻把库里记录标成 missing ===")
d = tempfile.mkdtemp(prefix="_dedupe_v2011_")
try:
    lib = Library(os.path.join(d, "t.db"))
    keep = mkfile(os.path.join(d, "keep.mp4"), b"K" * 100)
    drop = mkfile(os.path.join(d, "drop.mp4"), b"K" * 100)
    rows = []
    for p, m in ((keep, 2.0), (drop, 1.0)):
        rows.append(("S1", p, os.path.basename(p), ".mp4", 100, m, 1, 1,
                     "s", "H", "video"))
    lib.upsert_many(rows)

    ex = EX.Executor(lib, os.path.join(d, "_q"))
    # 不真删（避免污染回收站），只让它"报成功"，然后手动删掉文件模拟结果
    EX.send_to_recycle = lambda paths, log=None: (len(paths), [])
    group = {"key": "x:H", "size": 100, "kind": "video", "files": [
        {"path": keep, "size": 100, "mtime": 2.0, "drive": keep[:2],
         "vol": "S1", "kind": "video"},
        {"path": drop, "size": 100, "mtime": 1.0, "drive": drop[:2],
         "vol": "S1", "kind": "video"},
    ]}
    res = ex.execute([group], mode="keep_newest", clean_empty=False,
                     roots=[d])
    check("执行成功", res["results"][0].get("ok") is True, res["results"])
    check("保留的是 mtime 最新的那份", res["results"][0].get("keeper") == keep)
    check("回传 gone 列表（服务端据此裁剪结果集）",
          res.get("gone") == [drop], res.get("gone"))
    row = lib.con.execute("SELECT missing FROM files WHERE path=?",
                          (drop,)).fetchone()
    check("被删文件的库记录已标 missing", row and row[0] == 1,
          row[0] if row else None)
    row = lib.con.execute("SELECT missing FROM files WHERE path=?",
                          (keep,)).fetchone()
    check("保留的那份仍是 missing=0", row and row[0] == 0,
          row[0] if row else None)

    print("=== 2. 删完立刻从同盘组/跨盘组里都摘掉 ===")
    drop2 = mkfile(os.path.join(d, "drop2.mp4"), b"K" * 100)
    same = {"key": "H", "size": 100, "files": [
        {"path": keep, "size": 100}, {"path": drop2, "size": 100}]}
    keep2 = mkfile(os.path.join(d, "keep2.mp4"), b"K" * 100)
    cross = {"key": "x:H", "size": 100, "cross_volume": True, "files": [
        {"path": keep, "size": 100}, {"path": "/".join(drop2.split("\\")),
                                      "size": 100}]}
    cross_other = {"key": "x:H", "size": 100, "cross_volume": True, "files": [
        {"path": keep, "size": 100}, {"path": keep2, "size": 100}]}
    g = S._prune_groups_by_files([same], [drop2])
    check("同盘组按路径裁剪后只剩 1 份 → 整组丢弃", g == [], g)
    g2 = S._prune_groups_by_files([cross], [drop2])
    check("跨盘组同样按路径裁剪（斜杠写法也能匹配）", g2 == [], g2)
    both = [dict(same, key="H"), dict(cross, key="x:H")]
    pruned = S._prune_groups_by_files(both, [drop2])
    check("两组都摘干净", pruned == [], pruned)
    check("跨盘组与同盘组文件集合相同时只留一份",
          len(S._drop_twins([same], [dict(cross, files=list(same["files"]))])) == 0)
    check("文件集合不同则都保留",
          len(S._drop_twins([same], [cross_other])) == 1)
finally:
    shutil.rmtree(d, ignore_errors=True)

print("=== 3. 手动同步磁盘状态的接口已注册（且要求自定义头）===")
sv = open(SV, encoding="utf-8").read()
check("有 /api/resync 接口", 'if path == "/api/resync":' in sv)
check("/api/resync 在 GUARDED 里", '"/api/resync"' in sv.split("GUARDED = (")[1]
      .split(")")[0])
check("同步时会 mark_missing_paths", "mark_missing_paths(gone)" in sv)

# ---------------------------------------------------------------- 4. 前端
print("=== 4. 「只看跨盘」是过滤，不是勾选 ===")
ui = open(UI, encoding="utf-8-sig").read()
check("工具栏绑的是 toggleOnlyCross", 'onclick="toggleOnlyCross()"' in ui)
check("旧的 onlyCross 勾选实现已移除", "function onlyCross(" not in ui)
fn = None
m = re.search(r"function\s+toggleOnlyCross\s*\(", ui)
if m:
    i = ui.index("{", m.end())
    depth = 0
    while i < len(ui):
        if ui[i] == "{":
            depth += 1
        elif ui[i] == "}":
            depth -= 1
            if depth == 0:
                fn = ui[m.start():i + 1]
                break
        i += 1
check("抽到 toggleOnlyCross", fn is not None)
check("toggle 只切状态、不碰复选框", fn is not None
      and "checked" not in fn and ".onlyCross" in fn)
check("渲染走 visibleGroups（按 cross_volume 过滤）",
      "function visibleGroups" in ui and
      "if(STATE.onlyCross)all=all.filter(g=>!!g.cross_volume)" in ui)
check("渲染用的是 visibleGroups()", "const all=visibleGroups();" in ui)
check("过滤时给出「显示全部」出口", 'onclick="toggleOnlyCross()">显示全部' in ui)

# 真跑一段：过滤逻辑 + 删完本地裁剪
harness = r"""
let STATE={groups:[],cross:[],onlyCross:false,minSize:0,page:200};
const hs=n=>n+"B";
%s
%s
// 4 个组：2 个跨盘、2 个同盘
const G=(k,size,paths,cross)=>({key:k,size,cross_volume:!!cross,count:paths.length,
  reclaimable:size*(paths.length-1),files:paths.map(p=>({path:p,size}))});
STATE.groups=[G("s1",100,["E:\\a","F:\\a"]),G("s2",200,["E:\\b","E:\\b2"])];
STATE.cross=[G("x1",300,["E:\\c","F:\\c"],1),G("x2",400,["E:\\d","F:\\d"],1)];
console.log("ALL="+visibleGroups().length);
STATE.onlyCross=true;
console.log("CROSS="+visibleGroups().map(g=>g.key).join(","));
// 删掉 F:\c 之后，跨盘组 x1 只剩 1 份 → 应当整组消失
applyGonePaths(["F:\\c"]);
console.log("LEFT="+STATE.cross.map(g=>g.key).join(","));
console.log("KEYS="+STATE.cross.map(g=>g.key+":"+g.count+":"+g.reclaimable).join(","));
"""
fn_v = re.search(r"function\s+visibleGroups\s*\(\s*\)\s*\{.*?\n\}", ui, re.S)
fn_a = re.search(r"function\s+applyGonePaths\s*\([^)]*\)\s*\{.*?\n\}", ui, re.S)
check("抽到 visibleGroups / applyGonePaths", fn_v and fn_a)
if fn_v and fn_a:
    code = harness % (fn_v.group(0), fn_a.group(0))
    fd, p = tempfile.mkstemp(suffix=".js")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(code)
        r = subprocess.run(["node", p], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=30)
        out = (r.stdout or "") + (r.stderr or "")
    finally:
        os.remove(p)
    check("默认显示全部 4 组", "ALL=4" in out, out)
    check("只看跨盘只剩 2 个跨盘组", "CROSS=x1,x2" in out, out)
    check("删掉的那份从本地结果里即时剔除（组剩 1 份就整组消失）",
          "LEFT=x2" in out, out)
    check("剩下的可回收空间同步收敛", "KEYS=x2:2:400" in out, out)

print()
print("结果: %d PASS / %d FAIL" % (ok, fail))
sys.exit(1 if fail else 0)
