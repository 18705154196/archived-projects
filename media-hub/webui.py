# -*- coding: utf-8 -*-
"""webui.py —— 本地 Web 界面（T12）。

* ``http.server.ThreadingHTTPServer``，**只绑 ``127.0.0.1``**；启动生成随机 token，
  所有请求必须带 ``?t=<token>``（无 token / token 错 → 403）。
* 页面全部内联 CSS/JS，**无 CDN、无外链、无出站请求**。
* 业务全部调 :mod:`core.pipeline`（本文件不写 SQL）；微信 key 只留在内存，不落库。
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

from core import adb as adb_mod
from core import common, pipeline as pipeline_mod, report

TOKEN = secrets.token_urlsafe(24)
DB_PATH = os.path.join(common.project_root(),
                       str((common.load_config().get("app") or {}).get("data_dir", "data")),
                       "taskhub.db")
PIPES: Dict[int, pipeline_mod.Pipeline] = {}
LOCK = threading.Lock()
RO = pipeline_mod.Pipeline(db_path=DB_PATH)


def _cfg_with(overrides: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """把页面提交的覆盖项合进配置（**不含 key 落盘**，key 只进内存 Pipeline）。"""
    cfg = common.load_config()
    ov = overrides or {}
    limits = cfg.setdefault("limits", {})
    for key in ("video", "image", "idcard", "audio", "torrent", "apk", "cred",
                "enc_pending", "archive", "enc_archive", "doc"):
        if key in ov:
            try:
                limits[key] = max(1, int(ov[key]))
            except (TypeError, ValueError):
                pass
    arc = cfg.setdefault("archive", {})
    if "archive_extract" in ov:
        arc["extract"] = bool(ov["archive_extract"])
    if str(ov.get("password_book", "") or "").strip():
        arc["password_book"] = str(ov["password_book"]).strip()
    wx = cfg.setdefault("wechat", {})
    if str(ov.get("wechat_key_hex", "") or "").strip():
        wx["aes_key_hex"] = str(ov["wechat_key_hex"]).strip()
    if str(ov.get("wechat_key_file", "") or "").strip():
        wx["aes_key_file"] = os.path.abspath(str(ov["wechat_key_file"]).strip())
    if "creds_enabled" in ov:
        cfg.setdefault("creds", {})["enabled"] = bool(ov["creds_enabled"])
    if "ocr_enabled" in ov:
        cfg.setdefault("idcard", {}).setdefault("ocr_hook", {})["enabled"] = bool(ov["ocr_enabled"])
    return cfg


def _tasks(limit: int = 100) -> List[Dict[str, Any]]:
    return RO.store.list_tasks(limit)


def _devices() -> List[Dict[str, Any]]:
    try:
        devs = adb_mod.Adb(RO.cfg).devices()
    except Exception:  # noqa: BLE001 - 设备列表失败只是“没有”
        return []
    return [{"serial": d.serial, "state": d.state, "model": d.model} for d in devs]


def _status(tid: int) -> Dict[str, Any]:
    task = RO.store.get_task(tid) or {}
    eq = RO.store.verify_equations(tid) if task else {}
    try:
        counters = json.loads(str(task.get("counters") or "{}"))
    except ValueError:
        counters = {}
    p = PIPES.get(tid)
    return {"task": task, "equations": eq, "counters": counters,
            "busy": bool(p and p._busy.get(tid)),
            "processed": int(p._processed.get(tid, 0)) if p else int(counters.get("processed") or 0)}


def _public_task(t: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: t.get(k) for k in ("id", "mode", "state", "created_at", "started_at",
                                 "finished_at", "out_root", "counters")}
    try:
        out["roots"] = json.loads(str(t.get("roots") or "[]"))
    except ValueError:
        out["roots"] = []
    return out


def _pipe_for(task_id: int) -> Optional[pipeline_mod.Pipeline]:
    with LOCK:
        p = PIPES.get(task_id)
        if p is not None:
            return p
        task = RO.store.get_task(task_id)
        if not task:
            return None
        cfg = common.load_config()
        try:
            saved = json.loads(str(task.get("config_json") or "{}"))
        except ValueError:
            saved = {}
        cfg = _cfg_with(saved)
        p = pipeline_mod.Pipeline(cfg, db_path=DB_PATH)
        PIPES[task_id] = p
        return p


def _scan(req: Dict[str, Any]) -> Dict[str, Any]:
    roots = [str(x).strip() for x in (req.get("roots") or []) if str(x).strip()]
    for serial in req.get("adb_serials") or []:
        if str(serial).strip():
            roots.append({"kind": "adb", "serial": str(serial).strip(), "root": "/sdcard"})
    if not roots:
        raise ValueError("请至少给一个来源目录")
    p = pipeline_mod.Pipeline(_cfg_with(req.get("overrides") or {}), db_path=DB_PATH)
    tid = p.create_task("dry-run", roots, str(req.get("out") or ""))
    info = p.scan(tid)
    with LOCK:
        PIPES[tid] = p
    return {"task_id": tid, "out_root": p.out_root, "counters": info}


def _run(req: Dict[str, Any]) -> Dict[str, Any]:
    tid = int(req.get("task_id") or 0)
    p = _pipe_for(tid)
    if p is None:
        raise ValueError("任务不存在")
    mode = str(req.get("mode") or "copy")
    p.resume()

    def _worker() -> None:
        try:
            p.run(tid, mode=mode)
            p.collect_creds(tid)
        except Exception as exc:  # noqa: BLE001 - 后台线程不能把进程带走
            common.logx("ERROR", "Web 执行线程异常", task_id=tid, err=str(exc)[:120])

    threading.Thread(target=_worker, name=f"run-{tid}", daemon=True).start()
    return {"task_id": tid, "started": True}


PAGE = r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>媒体归集台</title><style>
body{font-family:"Microsoft YaHei",sans-serif;margin:0;background:#f6f8fa;color:#24292f}
header{background:#0969da;color:#fff;padding:12px 20px;font-size:18px;font-weight:700}
main{max-width:1080px;margin:16px auto;padding:0 16px}
section{background:#fff;border:1px solid #d0d7de;border-radius:6px;padding:14px 18px;margin-bottom:14px}
h2{font-size:15px;margin:0 0 10px;border-left:4px solid #0969da;padding-left:8px}
label{display:inline-block;margin:4px 12px 4px 0;font-size:13px}
input,select,textarea{font-size:13px;padding:4px 6px;border:1px solid #d0d7de;border-radius:4px}
textarea{width:100%;min-height:70px;box-sizing:border-box}
button{font-size:13px;padding:6px 14px;margin-right:8px;border:1px solid #1f883d;background:#1f883d;color:#fff;border-radius:5px;cursor:pointer}
button.gray{background:#6e7781;border-color:#6e7781}button.red{background:#cf222e;border-color:#cf222e}
table{border-collapse:collapse;width:100%;font-size:13px}th,td{border:1px solid #d0d7de;padding:5px 8px;text-align:left}
th{background:#f6f8fa}tr:nth-child(even) td{background:#fafbfc}
pre{background:#f6f8fa;padding:10px;font-size:12px;max-height:180px;overflow:auto;white-space:pre-wrap}
.muted{color:#57606a;font-size:12px}.ok{color:#1a7f37;font-weight:700}.bad{color:#cf222e;font-weight:700}
iframe{width:100%;height:640px;border:1px solid #d0d7de;border-radius:6px;background:#fff}
</style></head><body><header>媒体归集台 · 手机文件整理与格式化前检查</header><main>
<section><h2>1. 新建任务</h2>
<div><label>来源目录（每行一个）</label><br><textarea id="roots" placeholder="D:\phone-export&#10;E:\老手机备份"></textarea></div>
<div id="adbBox" class="muted"></div>
<div><label>输出根 <input id="out" size="42" placeholder="留空用 out/"></label></div>
<div><label>视频每卷 <input id="video" type="number" value="300" style="width:80px"></label>
<label>图片每卷 <input id="image" type="number" value="1000" style="width:80px"></label>
<label><input id="arc" type="checkbox" checked> 展开压缩包</label>
<label>密码本路径 <input id="pwbook" size="18" placeholder="passwords"></label></div>
<div><label>微信 key（32 位 hex，仅内存）<input id="wxkey" type="password" size="36"></label></div>
<div><label><input id="creds" type="checkbox"> 解析凭证（默认关）</label>
<label><input id="ocr" type="checkbox"> 启用 OCR（默认关）</label></div>
<p><button onclick="doScan()">预扫描（不落盘）</button>
<button class="gray" onclick="doRun('copy')">执行（复制）</button>
<button class="gray" onclick="doRun('link')">执行（硬链）</button>
<button class="gray" onclick="doPause()">暂停</button>
<button class="red" onclick="doCancel()">取消</button></p>
<div id="scanMsg" class="muted"></div></section>
<section><h2>2. 进度</h2><div id="status">尚未开始</div><pre id="counters"></pre></section>
<section><h2>3. 报告</h2>
<p><button class="gray" onclick="showReport()">打开报告</button>
<button class="gray" onclick="dl('csv')">下载 CSV</button>
<button class="gray" onclick="dl('xlsx')">下载 XLSX</button>
<button class="gray" onclick="dlPlain()">导出凭证明文（需二次确认）</button></p>
<iframe id="reportFrame" style="display:none"></iframe></section>
<section><h2>4. 任务历史</h2><table><thead><tr><th>ID</th><th>模式</th><th>状态</th><th>输出根</th><th>操作</th></tr></thead><tbody id="tasks"></tbody></table></section>
<p class="muted">全程离线：服务只绑 127.0.0.1，页面无任何外链；证件只在本机报告里出现数量与文件名。</p>
</main><script>
const TOKEN=new URLSearchParams(location.search).get('t')||'';
let CUR=Number(new URLSearchParams(location.search).get('task')||0);
function api(path,opt){opt=opt||{};opt.headers=Object.assign({'Content-Type':'application/json'},opt.headers||{});const u=path+(path.includes('?')?'&':'?')+'t='+encodeURIComponent(TOKEN);if(opt.body&&typeof opt.body!=='string')opt.body=JSON.stringify(opt.body);return fetch(u,opt).then(r=>{if(!r.ok)return r.text().then(t=>{throw new Error(r.status+' '+t)});return r.headers.get('content-type')?.includes('json')?r.json():r.text();});}
function setMsg(t,bad){const d=document.getElementById('scanMsg');d.textContent=t;d.className=bad?'bad':'muted';}
function overrides(){return {video:document.getElementById('video').value,image:document.getElementById('image').value,archive_extract:document.getElementById('arc').checked,password_book:document.getElementById('pwbook').value,wechat_key_hex:document.getElementById('wxkey').value,creds_enabled:document.getElementById('creds').checked,ocr_enabled:document.getElementById('ocr').checked};}
function doScan(){setMsg('扫描中…');api('/api/scan',{method:'POST',body:{roots:document.getElementById('roots').value.split('\n').filter(x=>x.trim()),out:document.getElementById('out').value,overrides:overrides()}}).then(r=>{CUR=r.task_id;setMsg('预扫描完成：任务 '+r.task_id+'，'+ (r.counters.scanned||0) +' 条（未落盘）');refresh();}).catch(e=>setMsg('失败：'+e.message,true));}
function doRun(mode){if(!CUR){setMsg('请先预扫描',true);return;}api('/api/run',{method:'POST',body:{task_id:CUR,mode:mode}}).then(()=>{setMsg('已开始执行（'+mode+'）');refresh();}).catch(e=>setMsg('失败：'+e.message,true));}
function doPause(){if(!CUR)return;api('/api/pause',{method:'POST',body:{task_id:CUR}}).then(()=>setMsg('已请求暂停')).catch(e=>setMsg('失败：'+e.message,true));}
function doCancel(){if(!CUR)return;api('/api/cancel',{method:'POST',body:{task_id:CUR}}).then(()=>setMsg('已请求取消')).catch(e=>setMsg('失败：'+e.message,true));}
function showReport(){if(!CUR)return;const f=document.getElementById('reportFrame');f.style.display='block';f.src='/api/report?format=html&task='+CUR+'&t='+encodeURIComponent(TOKEN);}
function dl(fmt){if(!CUR)return;location.href='/api/report?format='+fmt+'&task='+CUR+'&t='+encodeURIComponent(TOKEN);}
function dlPlain(){if(!CUR)return;if(!confirm('凭证将导出为明文 CSV，确认继续？'))return;if(!confirm('再次确认：明文会落盘到本地，任何人拿到文件都能看到密码。仍要继续？'))return;location.href='/api/report?format=creds_plain&confirm=yes&task='+CUR+'&t='+encodeURIComponent(TOKEN);}
function refresh(){api('/api/state?task='+CUR).then(s=>{CUR=s.task_id||CUR;const t=s.task||{};const eq=s.equations||{};const by=eq.by_state||{};document.getElementById('status').innerHTML='任务 <b>'+CUR+'</b> 状态 <b>'+(t.state||'-')+'</b> ｜ 扫描 '+(eq.total||0)+' ｜ 已记账 '+(eq.settled||0)+' ｜ 闭合 '+(eq.closed?'<span class=ok>是</span>':'<span class=bad>否</span>')+' ｜ 未处理 '+(eq.unhandled||0);document.getElementById('counters').textContent=JSON.stringify({by_state:by,by_category:eq.by_category||{},processed:s.processed,busy:s.busy},null,2);const devs=s.devices||[];document.getElementById('adbBox').innerHTML=devs.length?('ADB 设备：'+devs.map(d=>d.serial+' ['+d.state+']').join(' / ')):'ADB：未发现设备（可只用文件夹模式）';const tb=document.getElementById('tasks');tb.innerHTML='';(s.tasks||[]).forEach(x=>{const tr=document.createElement('tr');tr.innerHTML='<td>'+x.id+'</td><td>'+(x.mode||'')+'</td><td>'+(x.state||'')+'</td><td>'+(x.out_root||'')+'</td><td><button class="gray" onclick="pick('+x.id+')">选择</button></td>';tb.appendChild(tr);});}).catch(()=>{});}
function pick(id){CUR=id;refresh();}
refresh();setInterval(refresh,1500);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "MediaHub/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: D401 - 静默访问日志
        return

    # -------------------------------------------------- 基础
    def _authed(self) -> bool:
        q = parse_qs(urlparse(self.path).query)
        tok = (q.get("t") or [""])[0] or self.headers.get("X-Token", "")
        return bool(tok) and secrets.compare_digest(str(tok), TOKEN)

    def _send(self, code: int, body: bytes, ctype: str = "text/plain; charset=utf-8",
              extra: Optional[Dict[str, str]] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def _json(self, obj: Any, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _body(self) -> Dict[str, Any]:
        try:
            n = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(min(n, 4 * 1024 * 1024)) if n > 0 else b"{}"
            data = json.loads(raw.decode("utf-8", "replace") or "{}")
            return data if isinstance(data, dict) else {}
        except (ValueError, OSError):
            return {}

    def _deny(self) -> None:
        self._send(403, "403 Forbidden：缺少或错误的 token（请用启动时打印的网址）".encode("utf-8"))

    # -------------------------------------------------- GET
    def do_GET(self) -> None:  # noqa: N802
        if not self._authed():
            return self._deny()
        path = urlparse(self.path).path
        q = parse_qs(urlparse(self.path).query)
        if path in ("/", "/index.html"):
            return self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        if path == "/api/state":
            return self._state(q)
        if path == "/api/report":
            return self._report(q)
        return self._json({"error": "not found"}, 404)

    def _state(self, q: Dict[str, List[str]]) -> None:
        try:
            tid = int((q.get("task") or ["0"])[0] or 0)
        except ValueError:
            tid = 0
        tasks = _tasks(100)
        if not tid and tasks:
            tid = int(tasks[0]["id"])
        st = _status(tid) if tid else {}
        self._json({"task_id": tid, "tasks": [_public_task(t) for t in tasks],
                    "task": st.get("task"), "equations": st.get("equations"),
                    "counters": st.get("counters"), "busy": st.get("busy"),
                    "processed": st.get("processed"), "devices": _devices()})

    def _report(self, q: Dict[str, List[str]]) -> None:
        try:
            tid = int((q.get("task") or ["0"])[0] or 0)
        except ValueError:
            tid = 0
        if not tid:
            tasks = _tasks(1)
            tid = int(tasks[0]["id"]) if tasks else 0
        if not tid:
            return self._json({"error": "没有任务"}, 404)
        fmt = (q.get("format") or ["html"])[0]
        p = _pipe_for(tid)
        if p is None:
            return self._json({"error": "任务不存在"}, 404)
        if fmt == "html":
            return self._send(200, report.render_html(tid, st=p.store, cfg=p.cfg).encode("utf-8"),
                              "text/html; charset=utf-8")
        if fmt == "creds_plain":
            if (q.get("confirm") or [""])[0] != "yes":
                return self._json({"error": "缺少二次确认"}, 400)
            path = os.path.join(p.out_root, "report", f"task_{tid}", "creds_plain.csv")
            os.makedirs(common.lp(os.path.dirname(path)), exist_ok=True)
            got = report.export_creds_csv(p.store, tid, path, confirm=True)
            if not got:
                return self._json({"error": "导出失败"}, 400)
            return self._download(got, "creds_plain.csv")
        res = report.build_report(tid, st=p.store, cfg=p.cfg)
        if fmt == "csv":
            return self._download(res["csv"], f"report_task{tid}.csv")
        if fmt == "xlsx" and res.get("xlsx"):
            return self._download(res["xlsx"], f"report_task{tid}.xlsx")
        return self._json({"error": "不支持的格式"}, 400)

    def _download(self, path: str, name: str) -> None:
        try:
            body = open(common.lp(path), "rb").read()
        except OSError:
            return self._json({"error": "文件不存在"}, 404)
        ctype = "text/csv; charset=utf-8" if name.endswith(".csv") else \
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        self._send(200, body, ctype, {"Content-Disposition": f'attachment; filename="{name}"'})

    # -------------------------------------------------- POST
    def do_POST(self) -> None:  # noqa: N802
        if not self._authed():
            return self._deny()
        path = urlparse(self.path).path
        body = self._body()
        try:
            if path == "/api/scan":
                return self._json(_scan(body))
            if path == "/api/run":
                return self._json(_run(body))
            if path in ("/api/cancel", "/api/pause"):
                tid = int(body.get("task_id") or 0)
                p = PIPES.get(tid)
                if p:
                    p.cancel() if path.endswith("cancel") else p.pause()
                return self._json({"task_id": tid, path.rsplit("/", 1)[-1]: bool(p)})
        except ValueError as exc:
            return self._json({"error": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001 - 页面要看到错误，不是 500 崩掉
            common.logx("ERROR", "Web API 异常", api=path, err=str(exc)[:120])
            return self._json({"error": f"{exc.__class__.__name__}: {exc}"}, 500)
        return self._json({"error": "not found"}, 404)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="webui.py", description="MediaHub 本地 Web 界面")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    ap.add_argument("--token", default="", help="自定义 token（调试用；默认随机）")
    args = ap.parse_args(argv)
    global TOKEN
    if args.token:
        TOKEN = str(args.token)
    httpd = None
    for port in range(args.port, args.port + 20):
        try:
            httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if httpd is None:
        print("无法绑定 127.0.0.1 端口，请用 --port 指定其它端口")
        return 2
    url = f"http://127.0.0.1:{httpd.server_address[1]}/?t={TOKEN}"
    print("=" * 68)
    print("媒体归集台已启动（只绑 127.0.0.1，无出站请求）")
    print("请在浏览器打开下面这个带 token 的地址：")
    print(url)
    print("=" * 68)
    if args.open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        httpd.server_close()
        for p in list(PIPES.values()):
            try:
                p.close()
            except Exception:  # noqa: BLE001
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
