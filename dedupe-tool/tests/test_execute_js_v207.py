# -*- coding: utf-8 -*-
"""v2.0.7 回归：doExecute() 的 Set/Array 误用导致"执行去重"点击无反应。

背景：doExecute 把 selectedKeys()(Set) 经 Array.from 转成数组 keys 后，
仍用 keys.has()/keys.size —— 数组没有这些成员，在 confirm() 之前抛
TypeError，用户点"执行去重"完全没反应，而且没有任何界面反馈。

现有测试只覆盖后端 API 和 JS 语法(node --check)，抓不到运行时类型错误。
本测试用 Node + mock DOM 真实执行 ui.html 里的 doExecute 函数体：
  * 新版(修复后)：confirm 被调用、消息含正确组数、fetch body 含 keys/mode。
  * 旧版(注入 bug)：确认测试确实能在 confirm 前捕获异常（证明测试有效）。
"""
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UI = os.path.join(ROOT, "src", "dedupe", "ui.html")

ok = 0
fail = 0


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print("  PASS", name)
    else:
        fail += 1
        print("  FAIL", name, (":: " + detail) if detail else "")


def extract_function(js, name):
    """抽取 `async function name(){...}` 或 `function name(){...}` 的完整源码。"""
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
        r = subprocess.run(["node", path], capture_output=True, text=True,
                           timeout=30, encoding="utf-8", errors="replace")
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    finally:
        os.remove(path)


def main():
    with open(UI, encoding="utf-8-sig") as f:
        js = f.read()
    fn = extract_function(js, "doExecute")
    check("抽取到 doExecute 函数", fn is not None)
    if not fn:
        print("\n结果: %d PASS / %d FAIL" % (ok, fail))
        sys.exit(1)

    # 新版应保留 keySet.has / keySet.size，不再对数组用 keys.has/keys.size
    check("用 keySet.has 判选中", "keySet.has(g.key)" in fn)
    check("用 keySet.size 报组数", "keySet.size" in fn)
    check("不再对数组调用 keys.has", "keys.has(" not in fn)
    check("不再对数组读取 keys.size", "keys.size" not in fn)

    harness = """
%s

// ---- mock 环境 ----
const calls = {confirm: [], fetch: [], alert: []};
const KEY = "s:abc";
const group = {key: KEY, reclaimable: 1234, files: [
  {path: "E:\\\\a.mp4", mtime: 200},
  {path: "F:\\\\a.mp4", mtime: 100},
]};
global.STATE = {groups: [group], cross: [], folders: []};
global.MODE = "keep_newest";
global.JSONH = {"Content-Type":"application/json", "X-Requested-With":"dedupe"};
global.hs = b => (b + "B");
global.selectedKeys = () => new Set([KEY]);
global.keeperMapOf = keys => ({[KEY]: "E:\\\\a.mp4"});
global.confirm = msg => { calls.confirm.push(msg); return true; };
global.alert = msg => { calls.alert.push(msg); };
global.fetch = async (url, opt) => {
  calls.fetch.push({url, body: JSON.parse(opt.body)});
  return {json: async () => ({results: [], reclaimed: 0})};
};
global.loadResults = async () => {};
global.refreshState = async () => {};
global.clearGroupSel = () => { calls.clearSel = (calls.clearSel || 0) + 1; };
// v2.0.11：doExecute 删完会先用实际删除路径裁剪本地结果再重画
global.applyGonePaths = g => { calls.gone = (g || []).length; };
global.render = () => {};
global.toast = m => { calls.toast = m; };
global.$ = id => ({
  value: "",
  checked: id === "cleanempty",
  set textContent(v){},
  get textContent(){return "";},
});

(async () => {
  try {
    await doExecute();
    console.log("RESULT=OK");
    console.log("CONFIRM=" + JSON.stringify(calls.confirm));
    console.log("FETCH=" + JSON.stringify(calls.fetch));
    console.log("CLEARSEL=" + (calls.clearSel || 0));
  } catch (e) {
    console.log("RESULT=THREW");
    console.log("ERR=" + e.name + ": " + e.message);
  }
})();
""" % fn

    rc, out, err = run_node(harness)
    check("doExecute 正常执行(不抛异常)", "RESULT=OK" in out, out + " | " + err)
    check("弹出确认框", "CONFIRM=" in out and "将处理 1 组" in out, out)
    check("fetch 提交到 /api/execute", '"/api/execute"' in out or '\\"/api/execute\\"' in out, out)
    check("执行成功后清空勾选", "CLEARSEL=1" in out, out)
    # keys 必须是数组而不是 {} (Set 直接 JSON 序列化会变 {})
    m = re.search(r'FETCH=(.*)', out)
    if m:
        check("body.keys 序列化为数组", '"keys":["' in m.group(1), m.group(1)[:200])
        check("body 含 mode", '"mode":"keep_newest"' in m.group(1), m.group(1)[:200])

    # 反向验证：把修复代码退化成 bug 版，测试应能捕获 TypeError
    buggy = fn.replace("keySet.has(g.key)", "keys.has(g.key)") \
              .replace("keySet.size", "keys.size")
    buggy_harness = harness.replace(fn, buggy)
    rc2, out2, err2 = run_node(buggy_harness)
    check("旧版(bug)确实在 confirm 前抛异常",
          "RESULT=THREW" in out2 and ("has is not a function" in out2 or "TypeError" in out2),
          out2 + " | " + err2)

    print("\n结果: %d PASS / %d FAIL" % (ok, fail))
    sys.exit(1 if fail else 0)


if __name__ == "__main__":
    main()
