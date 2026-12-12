# -*- coding: utf-8 -*-
r"""v2.8 回归：程序目录内的重复从「重复文件」栏移到「程序安装」栏。

用户原话（2026-12-12）：
    「这种程序里面的，是不是可以从"重复文件"这一栏去掉。已经能识别出来是
      "程序"并标红了，那么这一类就在"程序安装"这一页处理吧，不要再放在
      "重复文件"这里了。方便分类处理。」

所以本版有三件事必须钉死：
  1. 数据层：每个文件组要带上 prog_all / prog_names，全局要有 inprog 合计；
  2. 展示层：「重复文件」页不再渲染 in_prog 的组；「程序安装」页分成三段
     （程序内+外部副本 / 同程序内重复 / 跨程序各一份）；
  3. 执行层：程序安装页里勾的仍是文件组，必须走 kind=files 通道 ——
     否则会被程序组那套"整包"逻辑当程序组处理，删错东西。
"""
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(PROJ, "src"))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

from dedupe2 import util                              # noqa: E402
from dedupe2.progid import ProgInfo                   # noqa: E402
from dedupe2.scanner import FileRec, Scanner, ScanResult  # noqa: E402

UI_PATH = os.path.join(PROJ, "src", "dedupe2", "ui.html")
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


def ui():
    with open(UI_PATH, encoding="utf-8") as f:
        return f.read()


def srv():
    with open(SRV_PATH, encoding="utf-8") as f:
        return f.read()


# ============================================================ 1. 数据层（真跑）
print("\n=== 1. scanner._mark_in_program：prog_all / prog_names / 合计 ===")

A_DIR = r"H:\ArcGis10.1\Arcgis_Dsektop--10.1\Pre-release_license_manager"
B_DIR = r"H:\软件\Motrix-1.8.19-win"


def rec(path, size=1024, mtime=1700000000.0):
    name = os.path.basename(path)
    ext = os.path.splitext(name)[1].lower()
    return FileRec(path, name, ext, size, mtime, 0, 1, "SN", "H:")


def mk_group(files, size=1024, reclaim=1024):
    return {"key": "%d-%d" % (size, len(files)), "size": size,
            "reclaim": reclaim, "kind": "other", "danger": False,
            "zero": False, "files": files}


def fake_scanner(progs):
    sc = Scanner.__new__(Scanner)          # 只借 _mark_in_program，不碰 IO
    sc.progs = progs
    return sc


progs = {}
for d, prod in ((A_DIR, "ArcGIS"), (B_DIR, "Motrix")):
    pi = ProgInfo(d)
    pi.product = prod
    progs[util.norm_key(d)] = pi

res = ScanResult()
# ① 混合：程序内一份 + 别处副本
g_mixed = mk_group([rec(A_DIR + r"\setup.msi", 6 * 1024 * 1024),
                    rec(r"H:\手机图片、短视频\out\文档其他\013\setup.msi",
                        6 * 1024 * 1024)], 6 * 1024 * 1024, 6 * 1024 * 1024)
# ② 同一程序目录里两份（同一程序的子目录）
g_same = mk_group([rec(A_DIR + r"\data\Country.mmdb", 6 * 1024 * 1024),
                   rec(A_DIR + r"\resources\static\files\default\Country.mmdb",
                       6 * 1024 * 1024)], 6 * 1024 * 1024, 6 * 1024 * 1024)
# ③ 分属两个不同程序各一份
g_diff = mk_group([rec(A_DIR + r"\d3dcompiler_47.dll", 5 * 1024 * 1024),
                   rec(B_DIR + r"\d3dcompiler_47.dll", 5 * 1024 * 1024)],
                  5 * 1024 * 1024, 5 * 1024 * 1024)
# ④ 普通重复（谁都不在程序目录里）
g_plain = mk_group([rec(r"H:\照片\a.jpg", 2048), rec(r"H:\备份\a.jpg", 2048)], 2048)

res.file_groups = [g_mixed, g_same, g_diff, g_plain]
fake_scanner(progs)._mark_in_program(res)

chk(bool(g_mixed.get("in_prog")), "① 混合组被标在「ArcGIS」程序内")
chk(g_mixed.get("prog_all") is False, "① 混合组 prog_all=False（还有份在外面）")
chk(g_mixed.get("prog_names") == ["ArcGIS"], "① prog_names=['ArcGIS']")

chk(g_same.get("prog_all") is True, "② 同一程序内两份 prog_all=True")
chk(g_same.get("prog_names") == ["ArcGIS"],
    "② prog_names 只有一个程序（=同一程序内部重复）")

chk(g_diff.get("prog_all") is True, "③ 跨程序两份 prog_all=True")
chk(g_diff.get("prog_names") == ["ArcGIS", "Motrix"],
    "③ prog_names 两个程序（=不同程序各一份）")

chk(not g_plain.get("in_prog"), "④ 普通重复不被误标程序内")
chk(g_plain.get("prog_all") is False, "④ 普通组 prog_all=False")
chk(g_plain.get("prog_names") == [], "④ 普通组 prog_names 为空")

chk(res.inprog_groups == 3, "全局合计：3 组在程序目录内（实际 %s）"
    % res.inprog_groups)
chk(res.reclaim_inprog == (6 + 6 + 5) * 1024 * 1024,
    "reclaim_inprog 只算程序内的那 3 组（%s）" % res.reclaim_inprog)

# 没有 progs（老库/纯文件扫描）时不能崩，且合计归零
res2 = ScanResult()
res2.file_groups = [mk_group([rec(r"H:\x\a.bin"), rec(r"H:\y\a.bin")])]
fake_scanner({})._mark_in_program(res2)
chk(res2.inprog_groups == 0 and res2.reclaim_inprog == 0,
    "无程序识别结果时合计为 0、不抛异常")
chk(res2.file_groups[0].get("prog_all") is False,
    "无程序识别结果时 prog_all 仍是 False（不是缺字段）")
chk(res2.file_groups[0].get("prog_names") == [],
    "无程序识别结果时 prog_names 仍是空列表（前端不用判 undefined）")

# 保留规则不受影响：混合组仍留程序内那份（这是 v2.6/v2.7 的承诺）
chk(g_mixed["keeper"] == A_DIR + r"\setup.msi",
    "混合组的智能保留仍是程序内那份（v2.7 规则没被改坏）")


# ============================================================ 2. 服务端透传
print("\n=== 2. server：字段透传与统计 ===")
s = srv()
chk('"prog_names"' in s, "server 把 prog_names 传给前端")
chk('"prog_all"' in s, "server 把 prog_all 传给前端")
chk(s.count('stats["inprog_groups"]') >= 2,
    "执行后/刷新后两处统计都重算 inprog_groups")
chk(s.count('stats["reclaim_inprog"]') >= 2,
    "执行后/刷新后两处统计都重算 reclaim_inprog")
chk('n["prog_files"]' in s, "/api/state counts 增加 prog_files（页签数字用）")

sc = open(os.path.join(PROJ, "src", "dedupe2", "scanner.py"),
          encoding="utf-8").read()
chk(sc.count('"inprog_groups": res.inprog_groups') == 2,
    "扫描与重算两条路径的 stats 都带 inprog_groups")


# ============================================================ 3. 界面契约（静态）
print("\n=== 3. 界面：分栏、三档、执行通道 ===")
h = ui()

chk("psel:new Set()" in h, "S 增加 psel（程序安装页的勾选集合）")
chk("function fileGroupHtml" in h,
    "文件组渲染抽成 fileGroupHtml（两页共用一份，交互不会两边长得不一样）")

# 「重复文件」页必须过滤掉 in_prog
m = re.search(r"function renderFiles\(\).*?\n\}", h, re.S)
body = m.group(0) if m else ""
chk(bool(body), "renderFiles 仍在")
# v2.10：过滤/排序搬进了 filePool()，renderFiles 只消费它 —— 两处都要在位，
# 免得以后有人删了过滤却因为换了函数名而测不出来。
_fp = re.search(r"function filePool\(\)(.*?)\n\}", h, re.S)
_fpbody = _fp.group(1) if _fp else ""
chk("if(!g.in_prog)" in _fpbody, "「重复文件」页只收非程序内的组（filePool 里过滤）")
chk("filePool()" in body, "renderFiles 用的是同一个过滤池（两处口径一致）")
chk("已移到" in body or "已归到" in body,
    "「重复文件」页给出「还有 N 组在程序安装页」的出口")
chk("fileGroupHtml(g, i, S.sel, 'pick'" in body,
    "「重复文件」页的勾选仍进 S.sel、下标是 S.data.files 的原始下标")

# 「程序安装」页必须有那一段
m = re.search(r"function renderProgs\(\).*?\n\}", h, re.S)
body = m.group(0) if m else ""
chk("progFileList()" in body, "「程序安装」页取程序内重复列表")
chk("fileGroupHtml(g, i, S.psel, 'ppick'" in body,
    "程序内重复用独立勾选集合，勾选回调是 ppick（不撞程序组的下标）")
chk("同一程序装了多份" in body, "程序组那一段仍然保留")

chk("function progFileTier" in h, "三档判定函数 progFileTier 存在")
m = re.search(r"function progFileTier\(g\)\{(.*?)\n\}", h, re.S)
t = m.group(1) if m else ""
chk("prog_all" in t and "prog_names" in t,
    "三档判定只看 prog_all + prog_names（不自己重算程序目录）")
chk("return 1" in t and ("<= 1" in t or "return 2" in t) and ": 3" in t,
    "三档都覆盖（1 / 2 / 3 各有出口）")

chk("function ppick" in h, "ppick：程序内文件组的勾选")
chk("function selProgSafe" in h and "只选①" in h,
    "提供「只选①程序内+外部副本」的按钮（唯一能安全全选的一档）")

# 执行通道
m = re.search(r"async function callExec\(dry\)\{(.*?)\n\}", h, re.S)
b = m.group(1) if m else ""
chk("body.kind='files'" in b,
    "程序安装页勾的文件组走 kind=files（不能落到 kind=progs 的整包逻辑）")
chk("body.indexes=[...S.psel]" in b, "执行时发的是 psel 的下标")
chk("body.kind==='files'" in b,
    "keeps（手选保留份）按 body.kind 判断，progs 页也能带上")

# 提交按钮
chk("S.tab==='progs' && S.psel.size" in h,
    "底部汇总条单独算程序内重复的条数与体积")
chk("删了可能让程序缺文件" in h, "危险档在汇总条上有红字提醒")

# 全选
m = re.search(r"function selAll\(on\)\{(.*?)\n\}\n", h, re.S)
b = m.group(1) if m else ""
chk("selProgSafe()" in b, "程序安装页「全选」= 只选安全档（不选②③）")

# 导出
m = re.search(r"function exportCsv\(\)\{(.*?)\n\}", h, re.S)
b = m.group(1) if m else ""
chk("if(!g.in_prog) pool.push" in b, "导出清单按栏分流：重复文件页不导程序内的组")
chk("pushGroups(progFileList(), S.psel)" in b, "程序安装页把两段一起导出")

# 汇总条数字
m = re.search(r"function summary\(\)\{(.*?)\n\}", h, re.S)
b = m.group(1) if m else ""
chk("st.reclaim_files||0) - ipB" in b.replace("(", "("),
    "「重复文件可回收」扣掉程序内那部分（数字与本页条数同口径）")
chk("p + ipN" in b, "「程序安装」页签数字 = 程序组 + 程序内重复文件组")


# ============================================== 4. 程序安装页「点执行没反应」
# 2026-12-12 用户实测：在「程序安装」页勾了 15 组（底部写着"已选 15 组 /
# 预计可回收 30.8 MB"、按钮是亮的），点「执行去重」毫无反应。
# 根因是 v2.8 只给 updateDock / callExec 加了 S.psel 分支，execNow 的守卫
# 还停在 `const n=S.sel.size; if(!n) return;` —— 第一段勾的是 S.psel，
# S.sel 恒空，函数第一行就返回了，一句提示都没有。连带还有第二个洞：
# callExec 里 keeps 固定遍历 S.sel，程序安装页的手选「保留这份」全被丢掉。
print("\n=== 4. 程序安装页的执行通道（psel / keeps / 静默 return）===")


def grab_fn(src, name):
    """从 ui.html 里取出一个顶层函数的源码（按大括号配平）。"""
    i = src.find("function " + name + "(")
    assert i >= 0, "找不到函数 " + name
    if src[max(0, i - 6):i] == "async ":      # async function 的 async 前缀不能丢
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


for nm in ("selCount", "execNow", "callExec"):
    g_ = grab_fn(h, nm)
    assert g_ and nm in g_
chk("S.psel.size || S.sel.size" in grab_fn(h, "selCount"),
    "selCount 在程序安装页取 S.psel（勾的就是第一段）")
b = grab_fn(h, "execNow")
chk("const n = selCount();" in b or "selCount()" in b,
    "execNow 的守卫走 selCount()，不再只看 S.sel.size")
chk("isProgFile" in b and "程序目录内的重复文件" in b,
    "execNow 的确认弹窗区分为程序内重复组（说清保留哪份按什么算）")
b = grab_fn(h, "callExec")
chk("const idx = (S.tab==='progs' && S.psel.size) ? [...S.psel] : [...S.sel];" in b,
    "callExec 的 keeps 与 indexes 用同一个下标集合（否则手选保留被丢掉）")
chk(b.count("[...S.psel]") >= 2, "indexes 与 keeps 两处都认 psel")
chk("S.keep = {}" in h, "loadAll 清掉上一轮手选，避免结果集重排后串组")
chk("删了程序内那份" in h,
    "手选保留了程序外那份时，行内红字警告「程序内那份会被移走」")

# 真跑：把 ui.html 里这三个函数抽出来，在 Node 里 mock DOM/fetch，
# 断言「勾了 psel 点执行」确实发出了 kind=files 且带 keeps 的请求。
print("\n--- 4b. Node 真跑 execNow（勾 S.psel，S.sel 为空）---")
bundle = "\n".join(grab_fn(h, n) for n in ("selCount", "execNow", "callExec"))
driver = r"""
const S = {tab:'progs', sel:new Set(), psel:new Set([1,3]), keep:{},   /* 下标 1、3 是真存在的组 */
           data:{files:[
             {key:'k0', keeper:'', files:[]},
             {key:'k3', keeper:'H:/prog/a.dll', files:[{path:'H:/prog/a.dll'}]},
             {key:'k2', keeper:'', files:[]},
             {key:'k7', keeper:'H:/out/b.dll', files:[{path:'H:/out/b.dll'}]}
           ]}};
let confirmed = 0, sent = null;
const $ = id => ({value:'keep_smart', disabled:false, innerHTML:'', textContent:''});
const confirm = m => { confirmed++; return true; };
const fetch = async (u, o) => { sent = JSON.parse(o.body); return {json: async () => ({ok:true, results:[]})}; };
const keeperOf = g => g.keeper || '';
const loadAll = async () => {};
const hs = n => String(n);
const vtoast = () => {};
const updateDock = () => {};   /* v2.10：execNow 的 finally 会调它 */
const vErr = m => { throw new Error('vErr: ' + m); };
const showResult = () => {};
%s
(async () => {
  await execNow();
  console.log(JSON.stringify({confirmed, sent}));
})();
""" % bundle
tmp2 = os.path.join(os.environ.get("TEMP", r"C:/tmp"), "_v28_exec.js")
with open(tmp2, "w", encoding="utf-8") as f:
    f.write(driver)
r2 = subprocess.run(["node", tmp2], capture_output=True, text=True,
                    encoding="utf-8", errors="replace")
if r2.returncode != 0:
    chk(False, "Node 跑 execNow 失败：" + (r2.stderr or "")[:300])
else:
    d = json.loads(r2.stdout.strip().splitlines()[-1])
    chk(d["confirmed"] == 1, "勾了 psel 点执行会弹确认框（不再静默 return）")
    body = d["sent"] or {}
    chk(body.get("kind") == "files", "提交走 kind=files（不被当程序组走整包逻辑）")
    chk(body.get("indexes") == [1, 3], "提交的下标就是 psel 里的 1、3（%s）" % body.get("indexes"))
    chk((body.get("keeps") or {}).get("k3") == "H:/prog/a.dll",
        "keeps 带上了程序安装页的保留选择 k3")
    chk((body.get("keeps") or {}).get("k7") == "H:/out/b.dll",
        "用户手选/策略给的保留份全部随请求下发（之前这里恒为空）")

# ============================================================ 5. JS 语法
print("\n=== 5. 界面脚本语法 ===")
blocks = re.findall(r"<script>(.*?)</script>", h, re.S)
js = "\n".join(blocks)
tmp = os.path.join(os.environ.get("TEMP", r"C:\tmp"), "_v28_ui.js")
os.makedirs(os.path.dirname(tmp), exist_ok=True)
with open(tmp, "w", encoding="utf-8") as f:
    f.write(js)
r = subprocess.run(["node", "--check", tmp], capture_output=True, text=True)
chk(r.returncode == 0, "node --check 通过" + ("" if r.returncode == 0
                                             else "：" + r.stderr[:200]))

print("\n========================================")
print("PASS %d / FAIL %d" % (ok, len(bad)))
for m in bad:
    print("  FAIL:", m)
sys.exit(1 if bad else 0)
