# -*- coding: utf-8 -*-
"""v2.0.8 回归（一）：文件视图删完仍显示 / 勾选残留。

两个真实 bug：
  1) /api/execute 成功后没把已处理组从 st.groups/st.cross_groups 摘掉，
     loadResults() 再拉 /api/results 时它们"复活"，界面上继续显示；
  2) 前端 selectedKeys() 从 DOM 复选框读勾选，render() 重建前会用旧 DOM
     算 sel，旧勾选被带回新 DOM。整目录视图在 v2.0.4 已修，文件视图漏了。

本测试：
  * 真实调用 Executor.execute(dry_run=True) 验证每条结果带回原始 key；
  * 静态确认服务端按 key 摘除、前端执行后清勾选；
  * node vm 真实执行 clearGroupSel()，验证复选框被取消勾选 + updSel 触发。
"""
import os
import re
import sys
import shutil
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))
from dedupe.executor import Executor
from dedupe.library import Library

ok = fail = 0


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print("  PASS", name)
    else:
        fail += 1
        print("  FAIL", name, (":: " + str(detail)) if detail else "")


def extract_function(js, name):
    m = re.search(r'(?:async\s+)?function\s+' + re.escape(name) + r'\s*\(', js)
    if not m:
        return None
    start = m.start()
    i = js.index('{', m.end() - 1)
    depth = 0
    in_str = None
    esc = False
    while i < len(js):
        c = js[i]
        if in_str:
            if esc:
                esc = False
            elif c == '\\':
                esc = True
            elif c == in_str:
                in_str = None
        else:
            if c in ('"', "'", '`'):
                in_str = c
            elif c == '{':
                depth += 1
            elif c == '}':
                depth -= 1
                if depth == 0:
                    return js[start:i + 1]
        i += 1
    return None


def run_node(harness):
    fd, path = tempfile.mkstemp(suffix=".js")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(harness)
        import subprocess
        r = subprocess.run(["node", path], capture_output=True, text=True,
                           timeout=30, encoding="utf-8", errors="replace")
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    finally:
        os.remove(path)


print("=== 1. Executor.execute 每条结果带回原始 key ===")
d = tempfile.mkdtemp(prefix="v208_")
try:
    lib = Library(os.path.join(d, "t.db"))
    ex = Executor(lib, None, log=lambda m: None)
    groups = [
        {"key": "s:aaa", "size": 100, "files": [
            {"path": os.path.join(d, "a1.mp4"), "size": 100, "mtime": 2, "full": "h1"},
            {"path": os.path.join(d, "a2.mp4"), "size": 100, "mtime": 1, "full": "h1"},
        ]},
        {"key": "x:bbb", "size": 200, "files": [
            {"path": os.path.join(d, "b1.mp4"), "size": 200, "mtime": 2, "full": "h2"},
            {"path": os.path.join(d, "b2.mp4"), "size": 200, "mtime": 1, "full": "h2"},
        ]},
    ]
    res = ex.execute(groups, dry_run=True)
    keys = [r.get("key") for r in res["results"]]
    check("每条结果都带回原始 key", keys == ["s:aaa", "x:bbb"], keys)
    check("结果条数与组数一致", len(res["results"]) == 2)
finally:
    shutil.rmtree(d, ignore_errors=True)

print("=== 2. 服务端删除成功后按 key + 路径摘除已处理组 ===")
sv = open(os.path.join(ROOT, "src", "dedupe", "server.py"),
          encoding="utf-8").read()
seg = sv[sv.index('if path == "/api/execute":'):sv.index('if path == "/api/folder-check":')]
check("execute 中有 done_keys 收集", "done_keys" in seg)
check("从 st.groups 摘除（按 key 过滤）", "for g in st.groups" in seg
      and "g.get(\"key\") not in done_keys" in seg)
check("从 st.cross_groups 摘除（按 key 过滤）", "for g in st.cross_groups" in seg
      and "g.get(\"key\") not in done_keys" in seg)
check("只在非 dry_run 时摘除", "if not dry:" in seg and seg.index("if not dry:") < seg.index("done_keys"))
# v2.0.11：只按 key 摘不够，必须按"实际删掉的路径"再裁一遍
check("按已删路径裁剪结果集", "_prune_groups_by_files(" in seg)
check("同一批文件不会在跨盘组里留残影",
      "_dedup_overlap(" in seg or "_drop_twins(" in seg)

print("=== 3. 前端执行后清勾选（node 实跑 clearGroupSel）===")
ui = open(os.path.join(ROOT, "src", "dedupe", "ui.html"), encoding="utf-8-sig").read()
fn = extract_function(ui, "clearGroupSel")
check("抽取到 clearGroupSel 函数", fn is not None)
exe = extract_function(ui, "doExecute")
check("doExecute 调用 clearGroupSel", exe is not None and "clearGroupSel()" in exe)
check("清勾选发生在刷结果之前",
      exe is not None and exe.index("clearGroupSel()") < exe.index("loadResults()"))
if fn:
    harness = """
%s

let upsel = 0;
function updSel(){ upsel++; }
const cbs = [{checked:true},{checked:true},{checked:false}];
global.document = {querySelectorAll: () => cbs};
global.window = {__sel: new Set(["a","b"])};

clearGroupSel();
console.log("CHECKED=" + JSON.stringify(cbs.map(c=>c.checked)));
console.log("SEL=" + window.__sel.size);
console.log("UPSEL=" + upsel);
""" % fn
    rc, out, err = run_node(harness)
    check("clearGroupSel 正常执行", "CHECKED=" in out, out + " | " + err)
    check("全部复选框取消勾选", '"false","false","false"' in out
          or "[false,false,false]" in out, out)
    check("__sel 集合清空", "SEL=0" in out, out)
    check("updSel 被触发刷新按钮区", "UPSEL=1" in out, out)

print("\n结果: %d PASS / %d FAIL" % (ok, fail))
sys.exit(1 if fail else 0)
