# -*- coding: utf-8 -*-
"""
管线综合图纸审查 —— 本地网页窗口

双击「审查工具.cmd」启动，浏览器会打开一个本地页面（127.0.0.1），
把 DWG 拖进去或粘贴文件夹路径，点「开始审查」即可生成 Word 意见书。

不依赖 tkinter / PyQt，只用 Python 标准库 + 本地浏览器。
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
ROOT = os.path.dirname(BASE)
DEFAULT_OUT = os.path.join(ROOT, "out", "reports")
INBOX = os.path.join(ROOT, "inbox")
DXF_CACHE = os.path.join(ROOT, "out", "dxf_cache")
LOG_FILE = os.path.join(ROOT, "logs", "webui.log")

TYPE_MAP = {"": "", "residential": "住宅类", "commercial": "商业 / 公建类"}

# ---------------- 任务状态 ----------------
JOB = {
    "status": "idle",          # idle | running | done | error
    "logs": [],
    "reports": [],
    "current": "",
    "progress": [0, 0],
    "out_dir": DEFAULT_OUT,
    "started": None,
}
JOB_LOCK = threading.Lock()


def log(msg, tag=""):
    line = {"t": datetime.now().strftime("%H:%M:%S"), "m": str(msg), "tag": tag}
    with JOB_LOCK:
        JOB["logs"].append(line)
        if len(JOB["logs"]) > 800:
            del JOB["logs"][:200]
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"{line['t']} {msg}\n")
    except Exception:  # noqa: BLE001
        pass


def find_drawings(path):
    if os.path.isfile(path):
        return [path] if path.lower().endswith((".dwg", ".dxf")) else []
    out = []
    for r, _, fs in os.walk(path):
        for f in fs:
            if f.lower().endswith((".dwg", ".dxf")) and not f.startswith("~$"):
                out.append(os.path.join(r, f))
    return sorted(out)


# ---------------- 审查主流程（后台线程） ----------------
def run_job(files, project, ptype, reviewer, out_dir):
    st = time.time()
    try:
        from checker import load_rules, run_checks, summarize
        from profile import extract
        from report import build_report

        rules = load_rules(os.path.join(BASE, "rules.json"))
        os.makedirs(out_dir, exist_ok=True)
        JOB["out_dir"] = out_dir
        JOB["progress"] = [0, len(files)]
        log(f"待审查图纸 {len(files)} 张", "head")
        log(f"输出目录：{out_dir}", "dim")

        conv = None
        ok, fail = 0, 0
        totals = {"P0": 0, "P1": 0, "P2": 0}

        for i, f in enumerate(files, 1):
            name = os.path.basename(f)
            JOB["current"] = f"({i}/{len(files)}) {name}"
            JOB["progress"] = [i - 1, len(files)]
            log(f"\n[{i}/{len(files)}] {name}", "head")
            try:
                if not os.path.exists(f):
                    raise FileNotFoundError(f"文件不存在：{f}")

                if f.lower().endswith(".dwg"):
                    if conv is None:
                        from dwg2dxf import CadConverter
                        log("  正在调用 CAD 转换 DWG → DXF…", "dim")
                        conv = CadConverter(DXF_CACHE)
                    dxf = conv.to_dxf(f)
                else:
                    dxf = f

                log("  正在解析图形…", "dim")
                prof = extract(dxf)
                prof["file"]["source_name"] = name
                prof["file"]["source_path"] = os.path.abspath(f)

                issues = run_checks(prof, rules, project_type=ptype)
                s = summarize(issues)
                c = s["counts"]
                for k in totals:
                    totals[k] += c[k]

                log(f"  实体 {prof.get('entity_expanded') or prof['entity_total']}｜"
                    f"图层 {len(prof['layers'])}｜文字 {len(prof.get('texts', []))}", "dim")
                log(f"  审查结果：必须修改 {c['P0']} 条，建议修改 {c['P1']} 条，提示 {c['P2']} 条",
                    "bad" if c["P0"] else "ok")

                base = os.path.splitext(name)[0]
                out = os.path.join(out_dir, f"{base}_审查意见.docx")
                build_report(prof, issues, rules, out, reviewer=reviewer,
                             project=project or base, project_type=ptype)
                JOB["reports"].append({
                    "file": out,
                    "name": os.path.basename(out),
                    "source": name,
                    "p0": c["P0"], "p1": c["P1"], "p2": c["P2"],
                    "total": s["total"],
                })
                log(f"  报告已生成：{os.path.basename(out)}", "ok")
                for it in issues[:6]:
                    log(f"    · [{it['level']}] {it['title']}", "dim")
                if len(issues) > 6:
                    log(f"    · …共 {len(issues)} 条，详见报告", "dim")
                ok += 1
            except Exception as e:  # noqa: BLE001
                fail += 1
                log(f"  [失败] {e}", "bad")
                log(traceback.format_exc()[-500:], "dim")
            finally:
                JOB["progress"] = [i, len(files)]

        if conv is not None:
            conv.close()

        log(f"\n完成：成功 {ok} 张，失败 {fail} 张，耗时 {time.time() - st:.0f}s", "ok")
        log(f"问题合计：必须修改 {totals['P0']} 条，建议修改 {totals['P1']} 条，提示 {totals['P2']} 条",
            "bad" if totals["P0"] else "ok")
        JOB["status"] = "done"
    except Exception as e:  # noqa: BLE001
        JOB["status"] = "error"
        log(f"[异常] {e}", "bad")
        log(traceback.format_exc()[-800:], "dim")


# ---------------- 页面 ----------------
PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>管线综合图纸审查</title>
<style>
*{box-sizing:border-box}
body{margin:0;font-family:"Microsoft YaHei UI","Segoe UI",sans-serif;background:#eef1f6;color:#1e2733}
.wrap{max-width:1080px;margin:0 auto;padding:22px 20px 40px}
h1{font-size:20px;margin:0 0 2px;font-weight:700;letter-spacing:.5px}
.sub{color:#7b8798;font-size:12px;margin-bottom:18px}
.card{background:#fff;border-radius:10px;padding:16px 18px;margin-bottom:14px;
      box-shadow:0 1px 3px rgba(20,40,80,.08)}
.card h2{font-size:13px;margin:0 0 12px;color:#41526b;font-weight:600;
         display:flex;align-items:center;gap:8px}
.card h2 span.n{background:#2f6fd0;color:#fff;width:18px;height:18px;border-radius:50%;
                font-size:11px;display:inline-flex;align-items:center;justify-content:center}
#drop{border:2px dashed #b9c6da;border-radius:9px;padding:26px 14px;text-align:center;
      color:#7b8798;font-size:13px;cursor:pointer;transition:.15s;background:#fafcff}
#drop.hot{border-color:#2f6fd0;background:#eef5ff;color:#2f6fd0}
#drop b{color:#2f6fd0}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.row+.row{margin-top:10px}
label{font-size:12.5px;color:#5b6a7f;min-width:66px}
input[type=text],select{font-family:inherit;font-size:13px;padding:7px 10px;border:1px solid #cfd9e6;
      border-radius:6px;outline:none;background:#fff;color:#1e2733}
input[type=text]:focus,select:focus{border-color:#2f6fd0;box-shadow:0 0 0 2px rgba(47,111,208,.12)}
.grow{flex:1;min-width:220px}
button{font-family:inherit;font-size:13px;padding:8px 16px;border-radius:6px;border:1px solid #2f6fd0;
       background:#2f6fd0;color:#fff;cursor:pointer;font-weight:600;transition:.15s}
button:hover{background:#245cb4}
button.ghost{background:#fff;color:#41526b;border-color:#cfd9e6;font-weight:500}
button.ghost:hover{background:#f2f6fc}
button:disabled{opacity:.55;cursor:not-allowed}
#go{padding:11px 30px;font-size:14.5px;letter-spacing:1px}
.files{font-size:12.5px;color:#41526b;margin-top:10px;line-height:1.9}
.files i{color:#8b97a8;font-style:normal}
.pill{display:inline-block;background:#eef3fb;color:#2f6fd0;border-radius:4px;
      padding:1px 7px;margin:2px 4px 2px 0;font-size:12px}
#log{background:#12202f;color:#cfdbe8;font-family:Consolas,"Courier New",monospace;font-size:12.2px;
     border-radius:8px;padding:12px 14px;height:270px;overflow:auto;white-space:pre-wrap;line-height:1.55}
#log .head{color:#7fc4ff}
#log .ok{color:#5fd68a}
#log .bad{color:#ff8b8b}
#log .dim{color:#7b8fa6}
.bar{height:5px;background:#e3eaf4;border-radius:3px;overflow:hidden;margin-top:10px}
.bar>i{display:block;height:100%;width:0;background:linear-gradient(90deg,#2f6fd0,#4f9bff);
       transition:width .3s}
.res{display:flex;justify-content:space-between;align-items:center;padding:9px 0;
     border-bottom:1px solid #eef1f6;font-size:13px}
.res:last-child{border-bottom:0}
.res a{color:#2f6fd0;text-decoration:none;font-size:12.5px;margin-left:10px}
.res .m{color:#7b8798;font-size:12px}
.badge{font-size:11.5px;padding:2px 8px;border-radius:10px;margin-left:8px}
.p0{background:#fdeaea;color:#c00000}
.ok0{background:#e8f7ee;color:#0a7a34}
#state{font-size:12.5px;color:#5b6a7f;margin-top:8px}
</style>
</head>
<body>
<div class="wrap">
  <h1>管线综合设计方案 图纸审查</h1>
  <div class="sub">依据《溧阳市建设项目地下管线建设工程设计方案管理要求（试行）》自动核图，输出 Word 审查意见书</div>

  <div class="card">
    <h2><span class="n">1</span>选择图纸</h2>
    <div id="drop">把 <b>DWG / DXF</b> 文件（或整个文件夹）拖到这里<br>
      <span style="font-size:12px">也可以点击选择，或在下面直接粘贴本地路径</span></div>
    <div class="row" style="margin-top:10px">
      <label>本地路径</label>
      <input type="text" id="path" class="grow" placeholder="例如 D:\项目\管综\ 或 D:\项目\管综\总平面.dwg">
      <button class="ghost" onclick="scanPath()">扫描图纸</button>
    </div>
    <div class="files" id="filelist"><i>尚未选择图纸</i></div>
  </div>

  <div class="card">
    <h2><span class="n">2</span>项目信息</h2>
    <div class="row">
      <label>工程名称</label>
      <input type="text" id="project" class="grow" placeholder="如：溧阳高新区科技新城7#A、B地块项目">
    </div>
    <div class="row">
      <label>项目类型</label>
      <select id="ptype">
        <option value="">不指定</option>
        <option value="residential">住宅类</option>
        <option value="commercial">商业 / 公建类</option>
      </select>
      <label style="min-width:52px">审查人</label>
      <input type="text" id="reviewer" style="width:150px" placeholder="可留空">
      <label style="min-width:52px">输出到</label>
      <input type="text" id="outdir" class="grow" placeholder="默认 D:\cad-review\out\reports">
    </div>
  </div>

  <div class="card">
    <div class="row">
      <button id="go" onclick="startJob()">开 始 审 查</button>
      <button class="ghost" onclick="openFolder()">打开输出文件夹</button>
      <span id="state" style="margin-left:auto">就绪</span>
    </div>
    <div class="bar"><i id="pbar"></i></div>
    <div id="log" style="margin-top:14px"></div>
  </div>

  <div class="card" id="resultCard" style="display:none">
    <h2><span class="n">3</span>审查意见书</h2>
    <div id="results"></div>
  </div>
</div>

<script>
let FILES = [];
const $ = id => document.getElementById(id);

/* ---------- 拖拽上传 ---------- */
const drop = $('drop');
['dragenter','dragover'].forEach(e => drop.addEventListener(e, ev => {
  ev.preventDefault(); drop.classList.add('hot');
}));
['dragleave','drop'].forEach(e => drop.addEventListener(e, ev => {
  ev.preventDefault(); drop.classList.remove('hot');
}));
drop.addEventListener('drop', async ev => {
  const items = ev.dataTransfer.files;
  if (!items || !items.length) return;
  const fd = new FormData();
  for (const f of items) fd.append('files', f, f.name);
  setState('正在接收文件…');
  try {
    const r = await fetch('/api/upload', {method:'POST', body: fd});
    const j = await r.json();
    if (j.error) return setState('上传失败：' + j.error);
    addFiles(j.files);
    setState('已接收 ' + j.files.length + ' 个文件');
  } catch (e) { setState('上传失败：' + e); }
});
drop.addEventListener('click', () => {
  const inp = document.createElement('input');
  inp.type = 'file'; inp.multiple = true; inp.accept = '.dwg,.dxf';
  inp.onchange = async () => {
    const fd = new FormData();
    for (const f of inp.files) fd.append('files', f, f.name);
    const r = await fetch('/api/upload', {method:'POST', body: fd});
    const j = await r.json();
    if (j.error) return setState('上传失败：' + j.error);
    addFiles(j.files);
  };
  inp.click();
});

function addFiles(list) {
  for (const f of list) if (!FILES.includes(f)) FILES.push(f);
  renderFiles();
}

function renderFiles() {
  const el = $('filelist');
  if (!FILES.length) { el.innerHTML = '<i>尚未选择图纸</i>'; return; }
  el.innerHTML = '共 ' + FILES.length + ' 张：<br>' +
    FILES.map(f => '<span class="pill">' + f.split(/[\\/]/).pop() + '</span>').join('');
}

/* ---------- 扫描本地路径 ---------- */
async function scanPath() {
  const p = $('path').value.trim();
  if (!p) return setState('请先填写本地路径');
  setState('正在扫描…');
  const r = await fetch('/api/scan?path=' + encodeURIComponent(p));
  const j = await r.json();
  if (j.error) return setState(j.error);
  FILES = j.files;
  renderFiles();
  setState('找到 ' + j.files.length + ' 张图纸');
  if (j.files.length && !$('project').value) {
    const n = j.files[0].split(/[\\/]/).slice(-2, -1)[0];
    if (n) $('project').value = n;
  }
}

/* ---------- 开始审查 ---------- */
async function startJob() {
  if (!FILES.length) return setState('请先选择图纸');
  $('go').disabled = true;
  $('log').innerHTML = '';
  $('resultCard').style.display = 'none';
  $('results').innerHTML = '';
  const payload = {
    files: FILES,
    project: $('project').value.trim(),
    ptype: $('ptype').value,
    reviewer: $('reviewer').value.trim(),
    out: $('outdir').value.trim()
  };
  const r = await fetch('/api/review', {
    method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(payload)
  });
  const j = await r.json();
  if (j.error) { $('go').disabled = false; return setState(j.error); }
  poll();
}

let cursor = 0, timer = null;
async function poll() {
  const r = await fetch('/api/status?from=' + cursor);
  const j = await r.json();
  for (const l of j.logs) {
    const d = document.createElement('div');
    if (l.tag) d.className = l.tag;
    d.textContent = '[' + l.t + '] ' + l.m;
    $('log').appendChild(d);
  }
  cursor = j.next;
  $('log').scrollTop = $('log').scrollHeight;
  const [a, b] = j.progress;
  $('pbar').style.width = b ? (100 * a / b) + '%' : '0%';
  if (j.status === 'running') {
    setState(j.current || '审查中…');
    timer = setTimeout(poll, 500);
  } else {
    $('go').disabled = false;
    setState(j.status === 'done' ? '审查完成' : '审查中断，请查看日志');
    renderResults(j.reports);
  }
}

function renderResults(list) {
  if (!list || !list.length) return;
  $('resultCard').style.display = 'block';
  $('results').innerHTML = list.map((r, i) => {
    const badge = r.p0 > 0
      ? '<span class="badge p0">必须修改 ' + r.p0 + '</span>'
      : '<span class="badge ok0">无强制项</span>';
    return '<div class="res"><div><b>' + r.name + '</b>' + badge +
      '<div class="m">必须修改 ' + r.p0 + '｜建议修改 ' + r.p1 + '｜提示 ' + r.p2 + '</div></div>' +
      '<div><a href="/api/download?i=' + i + '">下载</a></div></div>';
  }).join('');
}

async function openFolder() {
  const out = $('outdir').value.trim();
  await fetch('/api/openfolder', {
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({out})
  });
}

function setState(s) { $('state').textContent = s; }
</script>
</body>
</html>
"""


# ---------------- HTTP 服务 ----------------
def _parse_multipart(body: bytes, boundary: bytes):
    out = []
    if not boundary:
        return out
    parts = body.split(b"--" + boundary)
    for part in parts:
        if b"Content-Disposition" not in part:
            continue
        head, sep, data = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        if data.endswith(b"\r\n"):
            data = data[:-2]
        m = re.search(rb'filename="([^"]*)"', head)
        if not m:
            continue
        fname = m.group(1).decode("utf-8", "replace")
        if fname:
            out.append((os.path.basename(fname), data))
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "CadReview/1.0"

    def log_message(self, *a):  # 静音访问日志
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:  # noqa: BLE001
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    # ---------- GET ----------
    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)

        if u.path in ("/", "/index.html"):
            return self._send(200, PAGE, "text/html; charset=utf-8")

        if u.path == "/api/status":
            try:
                start = int((q.get("from") or ["0"])[0])
            except ValueError:
                start = 0
            with JOB_LOCK:
                logs = JOB["logs"][start:]
                nxt = len(JOB["logs"])
            return self._json({
                "status": JOB["status"], "logs": logs, "next": nxt,
                "reports": JOB["reports"], "current": JOB["current"],
                "progress": JOB["progress"],
            })

        if u.path == "/api/scan":
            p = (q.get("path") or [""])[0].strip().strip('"')
            if not p:
                return self._json({"error": "路径为空"})
            if not os.path.exists(p):
                return self._json({"error": f"路径不存在：{p}"})
            fs = find_drawings(p)
            return self._json({"files": fs})

        if u.path == "/api/download":
            try:
                i = int((q.get("i") or ["0"])[0])
                path = JOB["reports"][i]["file"]
            except Exception:  # noqa: BLE001
                return self._json({"error": "报告不存在"}, 404)
            if not os.path.isfile(path):
                return self._json({"error": "文件已移动或删除"}, 404)
            with open(path, "rb") as f:
                data = f.read()
            fn = os.path.basename(path)
            quoted = fn.encode("utf-8").hex()
            return self._send(
                200, data,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                {"Content-Disposition": f"attachment; filename*=UTF-8''{quoted}"})

        return self._json({"error": "not found"}, 404)

    # ---------- POST ----------
    def do_POST(self):
        u = urlparse(self.path)

        if u.path == "/api/upload":
            ctype = self.headers.get("Content-Type", "")
            m = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', ctype)
            boundary = (m.group(1) or m.group(2)).encode() if m else b""
            body = self._body()
            if len(body) > 300 * 1024 * 1024:
                return self._json({"error": "文件过大"})
            os.makedirs(INBOX, exist_ok=True)
            saved = []
            for fname, data in _parse_multipart(body, boundary):
                if not fname.lower().endswith((".dwg", ".dxf")):
                    continue
                dst = os.path.join(INBOX, fname)
                stem, ext = os.path.splitext(dst)
                k = 1
                while os.path.exists(dst):
                    dst = f"{stem}_{k}{ext}"
                    k += 1
                with open(dst, "wb") as f:
                    f.write(data)
                saved.append(dst)
            return self._json({"files": saved})

        if u.path == "/api/review":
            if JOB["status"] == "running":
                return self._json({"error": "已有审查任务在运行，请等待完成"})
            try:
                payload = json.loads(self._body() or b"{}")
            except ValueError:
                return self._json({"error": "请求格式错误"})
            files = [f for f in (payload.get("files") or []) if os.path.isfile(f)]
            if not files:
                return self._json({"error": "没有可审查的图纸"})
            out = (payload.get("out") or "").strip() or DEFAULT_OUT

            JOB.update({"status": "running", "logs": [], "reports": [],
                        "current": "", "progress": [0, len(files)],
                        "started": time.time()})
            t = threading.Thread(
                target=run_job,
                args=(files, payload.get("project", ""), payload.get("ptype", ""),
                      payload.get("reviewer", ""), out),
                daemon=True)
            t.start()
            return self._json({"ok": True, "count": len(files)})

        if u.path == "/api/openfolder":
            try:
                payload = json.loads(self._body() or b"{}")
            except ValueError:
                payload = {}
            d = (payload.get("out") or "").strip() or JOB["out_dir"]
            os.makedirs(d, exist_ok=True)
            try:
                os.startfile(d)  # noqa: S606
                return self._json({"ok": True})
            except Exception as e:  # noqa: BLE001
                return self._json({"error": str(e)})

        return self._json({"error": "not found"}, 404)


def _make_server(prefer=(8765, 0)):
    """
    优先用固定端口（方便收藏），端口被系统保留时退回随机端口。
    Windows 的 WinNAT/Hyper-V 会预留若干端口段，绑定会报 10013，所以必须能回退。
    """
    last = None
    for p in prefer:
        for _ in range(3 if p == 0 else 1):
            try:
                return ThreadingHTTPServer(("127.0.0.1", p), Handler)
            except OSError as e:
                last = e
                break
    raise last or RuntimeError("无法监听本地端口")


def main():
    srv = _make_server()
    port = srv.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"\n=== {datetime.now():%Y-%m-%d %H:%M:%S} 启动 {url} ===\n")

    if "--no-browser" not in sys.argv:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    print(f"审查工具已启动：{url}")
    print("关闭这个窗口即可退出（审查过程中请勿关闭）。")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
