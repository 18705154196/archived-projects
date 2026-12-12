# -*- coding: utf-8 -*-
"""v2.0.3 回归：整目录删除后结果同步移除 + 前端折叠/大小筛选。"""
import os, sys, json, io, re, tempfile, shutil, threading
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))
from dedupe.executor import Executor
from dedupe.library import Library

ok = fail = 0
def check(name, cond, extra=None):
    global ok, fail
    if cond:
        ok += 1; print("  PASS", name)
    else:
        fail += 1; print("  FAIL", name, "" if extra is None else extra)

print("=== 1. execute_folders 回传原始 key ===")
d = tempfile.mkdtemp(prefix="v203_")
try:
    lib = Library(os.path.join(d, "t.db"))
    ex = Executor(lib, None, log=lambda m: None)
    groups = [{"key": "d:F://x//a", "drop": "Z://nope//a", "keep": "Z://nope//b"},
              {"key": "d:F://x//c", "drop": "Z://nope//c", "keep": "Z://nope//d"}]
    res = ex.execute_folders(groups, dry_run=True)
    keys = [r.get("key") for r in res["results"]]
    check("每条结果都带回原始 key", keys == [g["key"] for g in groups], keys)
    check("失败结果也带 key", all(keys), keys)
finally:
    shutil.rmtree(d, ignore_errors=True)

print("=== 1b. 服务端删除成功后从结果摘除（源码静态确认）===")
sv = io.open(os.path.join(os.path.dirname(HERE), "src", "dedupe", "server.py"),
             encoding="utf-8").read()
check("execute-folders 有 done_keys 收集", "done_keys" in sv)
check("从 folder_groups 过滤已删 key", "st.folder_groups = [g for g in st.folder_groups" in sv)
check("结果是调用后才摘除", "if not dry:" in sv and "done_keys" in sv)

print("=== 2. 前端折叠/筛选函数与结构 ===")
s = io.open(os.path.join(os.path.dirname(HERE), "src", "dedupe", "ui.html"),
            encoding="utf-8").read()
check("有大小筛选输入框 fmin", 'id="fmin"' in s)
check("有 setFolderMin / quickFMin", "function setFolderMin" in s and "function quickFMin" in s)
check("有全部展开/收起", "foldAllFolders(true)" in s and "foldAllFolders(false)" in s)
check("文件夹组头可展开", "function toggleFolderOpen" in s and 'class="fgh"' in s)
check("可见列表避免索引错位", "STATE.fvis" in s)
check("删除用回传 key 过滤", "filter(r=>r.ok).map(r=>r.key)" in s)
code_only = "\n".join(ln for ln in s.split("\n") if not ln.strip().startswith("//"))
check("不再用 d:+r.drop 拼 key", '"d:"+r.drop' not in code_only)
check("请求头 CSRF 标记保留", "X-Requested-With" in s)

print("=== 3. 停止按钮反馈（v2.0.4）===")
check("stopScan 有即时反馈", "正在停止" in s and "btnstop" in s[s.index("async function stopScan"):s.index("async function stopScan")+600])
check("poll 在 !busy 时恢复按钮", "else if(!p.busy)" in s)
check("poll 识别 stopped", 's.phase==="stopped"' in s)
check("停止后恢复 btnstop 文案", 'bs.textContent="停止"' in s)
sv = io.open(os.path.join(os.path.dirname(HERE), "src", "dedupe", "server.py"),
             encoding="utf-8").read()
check("服务端置 phase=stopped", 'phase="stopped"' in sv)

print("=== 4. 文件夹展开逐行排版（v2.0.5）===")
check("fgrp 改为块级布局(非横向flex)",
      ".fgrp{border:1px solid var(--border);border-radius:10px" in s
      and "display:flex" not in s[s.index(".fgrp{"):s.index(".fgrp{")+160])
check("frow 用 grid 逐行", ".frow{display:grid;grid-template-columns:" in s)
check("圆点标记 fradio", ".fradio" in s and "frow.kep .fradio" in s)
check("保留行整行绿底", ".frow.kep{background:var(--ok-soft)}" in s)
check("保留 pill 与多N个 pill", ".pill.keep" in s and ".pill.more" in s)
check("每行有位置/复制按钮", 'onclick="openLoc(' in s and 'onclick="copyPath(' in s)
check("driveOf 取盘符", "function driveOf" in s and "[A-Za-z]:)" in s)
check("删红留绿大小", 'style="color:var(--danger)"' in s and 'style="color:var(--ok)"' in s)
check("圆点不可切换(无 setKeeper 于 frow)", "fradio" in s and "setKeeper(decodeURIComponent('${encodeURIComponent(g.key)}'),${i})" not in s[s.index("function folderRow"):s.index("function driveOf")])
import re
_m = re.search(r'VERSION = "([\d.]+)"', sv)
_ver = _m.group(1) if _m else "?"
check("版本号一致(%s)" % _ver,
      ('VERSION = "%s"' % _ver) in sv
      # v2.0.18 起 server_version 直接由 VERSION 拼出来（结构上不可能不一致），
      # 所以两种写法都算通过
      and (('"DedupeTool/%s"' % _ver) in sv
           or '"DedupeTool/" + VERSION' in sv))

print("\n结果: %d PASS / %d FAIL" % (ok, fail))
sys.exit(1 if fail else 0)
