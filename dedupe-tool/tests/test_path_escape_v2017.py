# -*- coding: utf-8 -*-
"""v2.0.17 回归：文件名带单引号时，「位置/复制/预览」拿到被改坏的路径。

背景：`enc()` 原实现是
    encodeURIComponent(String(s).replace(/'/g, "%27"))
先替换再编码，% 被 encodeURIComponent 二次编码成 %25，于是
    "F:\\Bob's\\a.mp4" -> "F:\\Bob%27s\\a.mp4"（' 变成字面量 %27）
按钮传下去的就是这个错路径：openLoc 报"找不到文件"、copyPath 复制出错串。
用户库里 786 条记录带单引号（You're Under Arrest、Guys' Cum 之类）。

正确顺序是「先 encodeURIComponent，再把 ' 换成 %27」：
编码保证 " & < > # % 等全部转义，替换保证内联单引号字符串不被闭合。

本测试用 Node 真实执行 ui.html 里的 enc/esc/groupHtml/folderRow，
把渲染出来的 onclick 里那段编码串解回来，必须与原路径逐字节相等。
"""
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UI = os.environ.get("DEDUPE_UI") or os.path.join(ROOT, "src", "dedupe", "ui.html")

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


def extract_const(js, name):
    """抽 `const name=...;` 单行定义。"""
    m = re.search(r'^const\s+' + re.escape(name) + r'\s*=.*?;\s*$', js, re.M)
    return m.group(0) if m else None


def run_node(harness):
    fd, path = tempfile.mkstemp(suffix=".js")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(harness)
        r = subprocess.run(["node", path], capture_output=True, text=True,
                           timeout=40, encoding="utf-8", errors="replace")
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    finally:
        os.remove(path)


CASES = [
    "F:\\media\\Bob's videos\\a.mp4",
    "F:\\media\\O'Brien\\x y.jpg",
    "F:\\media\\plain\\a.mp4",
    "F:\\media\\100%\\a&b#c.mp4",
    "F:\\media\\中文 目录\\名字'引号.jpg",
    'F:\\media\\a\\"double"\\b\'s.mp4',
    "F:\\media\\back\\\\slash's.mp4",
    "F:\\media\\tab\\there's.mp4",
]

HARNESS = r"""
%(enc_def)s
%(esc_def)s
%(domid_def)s
%(grouphtml_def)s
%(folderrow_def)s

// ---- mock ----
global.STATE = {fsel:new Set(), fopen:new Set()};
global.hs = b => String(b) + "B";
global.esc = esc;
global.enc = enc;
global.domId = domId;
global.selectedKeys = () => new Set();
global.openSet = () => new Set();
global.pickKeeper = g => g.files[0].path;
global.driveOf = p => "F:";
global.groupIntegChip = g => "";
global.integHtml = p => "";

const cases = %(cases)s;
let bad = 0;

function grab(html, fn, idx) {
  // 取 onclick/onchange 里 fn(decodeURIComponent('XXX')...) 的 XXX
  const re = new RegExp(fn + "\\(decodeURIComponent\\('([^']*)'\\)");
  const m = re.exec(html);
  return m ? m[1] : null;
}

for (const p of cases) {
  // 1) enc 往返必须逐字节相等
  const rt = decodeURIComponent(enc(p));
  if (rt !== p) { console.log("ROUNDTRIP FAIL", JSON.stringify(p), "->", JSON.stringify(rt)); bad++; }

  // 2) enc 结果里不能出现裸单引号（否则会闭合内联 JS 字符串）
  const e = enc(p);
  if (e.indexOf("'") >= 0) { console.log("QUOTE LEAK", JSON.stringify(p)); bad++; }

  // 3) groupHtml 渲染出的按钮，解回来必须等于原路径
  const g = {key:"100|abc", size:100, size_h:"100B", count:2, alive_count:2,
             reclaimable_h:"100B", kind:"video", files:[
               {path:p, mtime_h:"2026-01-01", drive:"F:", from_history:false},
               {path:p+"x", mtime_h:"2026-01-01", drive:"F:", from_history:false}]};
  const html = groupHtml(g);
  for (const fn of ["previewFile","openLoc","copyPath"]) {
    const got = grab(html, fn);
    if (got === null) { console.log("NO ATTR", fn, JSON.stringify(p)); bad++; continue; }
    const dec = decodeURIComponent(got);
    if (dec !== p) { console.log("GROUP FAIL", fn, JSON.stringify(p), "->", JSON.stringify(dec)); bad++; }
  }

  // 4) folderRow 的 drop / keep 两条路径
  const fg = {key:"d:"+p, drop:p, keep:p+"k", drop_files:3, keep_files:1,
              drop_bytes:300, keep_bytes:100, extra_files:0};
  const fhtml = folderRow(fg, 0);
  for (const fn of ["openLoc","copyPath"]) {
    const got = grab(fhtml, fn);
    if (got === null) { console.log("NO FOLDER ATTR", fn, JSON.stringify(p)); bad++; continue; }
    const dec = decodeURIComponent(got);
    if (dec !== p) { console.log("FOLDER FAIL", fn, JSON.stringify(p), "->", JSON.stringify(dec)); bad++; }
  }
}

console.log(bad === 0 ? "ALL_OK" : ("BAD=" + bad));
"""


def main():
    with open(UI, encoding="utf-8-sig") as f:
        js = f.read()

    parts = {
        "enc_def": extract_const(js, "enc"),
        "esc_def": extract_const(js, "esc"),
        "domid_def": extract_function(js, "domId"),
        "grouphtml_def": extract_function(js, "groupHtml"),
        "folderrow_def": extract_function(js, "folderRow"),
    }
    for k, v in parts.items():
        check("抽取到 " + k, v is not None)
    if any(v is None for v in parts.values()):
        print("\nRESULT: FAIL(%d)" % (fail + 1))
        sys.exit(1)

    # 静态检查：顺序不能反
    check("enc 先 encodeURIComponent 再替换单引号",
          re.search(r'const\s+enc\s*=\s*s\s*=>\s*encodeURIComponent\([^;]*?\)\.replace\(/\'/g,\s*"%27"\)',
                    js) is not None,
          "当前实现: " + parts["enc_def"])

    import json
    harness = HARNESS % dict(parts, cases=json.dumps(CASES, ensure_ascii=False))
    code, out, err = run_node(harness)
    check("node 执行成功", code == 0, err[:400])
    check("全部路径往返正确", "ALL_OK" in out,
          "\n".join([l for l in out.splitlines() if "FAIL" in l or "LEAK" in l][:8]))

    print("\nRESULT:", "PASS" if fail == 0 else "FAIL(%d)" % fail)
    sys.exit(0 if fail == 0 else 1)


if __name__ == "__main__":
    main()
