# -*- coding: utf-8 -*-
"""webui.py —— 本地 Web 界面（T12）。

* ``http.server.ThreadingHTTPServer``，**只绑 ``127.0.0.1``**；启动生成随机 token，
  所有请求必须带 ``?t=<token>``（无 token / token 错 → 403）。
* 页面全部内联 CSS/JS，**无 CDN、无外链、无出站请求**。
* 业务全部调 :mod:`core.pipeline`（本文件不写 SQL）；微信 key 只留在内存，不落库。
"""

from __future__ import annotations

import argparse
import html as html_mod
import json
import os
import re
import secrets
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse, quote as _quote

from core import adb as adb_mod
from core import common, pipeline as pipeline_mod, report

TOKEN = secrets.token_urlsafe(24)
DB_PATH = os.path.join(common.project_root(),
                       str((common.load_config().get("app") or {}).get("data_dir", "data")),
                       "taskhub.db")
PIPES: Dict[int, pipeline_mod.Pipeline] = {}
LOCK = threading.Lock()
#: 等式核对结果缓存：{task_id: (时间戳, eq)}，避免每 1.5 秒一次整表 GROUP BY 抢库锁
_EQ_CACHE: Dict[int, Any] = {}
RO = pipeline_mod.Pipeline(db_path=DB_PATH)

# ---------------------------------------------------------------- 空闲自退
# 浏览器界面关掉以后（页面不再轮询 /api/state），进程不该一直挂着。
# LAST_SEEN 每次带 token 的请求都刷新；ACTIVE 记着还在跑的 Web 执行线程
# （含跑完后的聊天增强/凭证收集），有任务在跑就永不退出。
LAST_SEEN = time.time()
ACTIVE: set = set()
SEEN_LOCK = threading.Lock()


def touch() -> None:
    """记一次“界面还活着”。"""
    global LAST_SEEN
    with SEEN_LOCK:
        LAST_SEEN = time.time()


def _busy_any() -> bool:
    """有没有正在跑的任务（内存里的 busy 标记 + 库里 running 状态双保险）。"""
    if ACTIVE:
        return True
    for tid, p in list(PIPES.items()):
        try:
            if p._busy.get(tid):
                return True
        except Exception:  # noqa: BLE001 - 只是探测，不抛
            pass
    try:
        for t in RO.store.list_tasks(50):
            if str(t.get("state") or "") == "running":
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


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
        # 前端给的是 JSON 布尔；但历史任务/手工构造的请求里可能是字符串，
        # bool("false") 是 True，会把「不展开」错当成「展开」，这里显式兜住。
        _v = ov["archive_extract"]
        if isinstance(_v, str):
            _v = _v.strip().lower() not in ("", "0", "false", "no", "off")
        arc["extract"] = bool(_v)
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
        # 界面上的「启用 OCR」直接切证件判定模式：勾上=逐张读字（准），不勾=只看文件名（快）
        idn = cfg.setdefault("idcard", {})
        idn["mode"] = "ocr" if ov["ocr_enabled"] else "fast"
    vid = cfg.setdefault("video", {})
    if "tsfix_enabled" in ov:
        # 跑完自动整理 .ts：合并 HLS 分片、解密 AES-128 分片、给伪装成 .ts 的图片改名
        vid["tsfix_auto"] = bool(ov["tsfix_enabled"])
    # ---- 聊天数据（QQ/微信）：识别开关、缩略图分离、消息库密钥、并发数
    chat = cfg.setdefault("chat", {})
    if "chat_enabled" in ov:
        chat["enabled"] = bool(ov["chat_enabled"])
    if "chat_split_thumb" in ov:
        chat["split_thumb"] = bool(ov["chat_split_thumb"])
    for page_key, cfg_key in (("chat_imei", "imei"), ("chat_uin", "uin"),
                              ("chat_db_key", "db_key")):
        val = str(ov.get(page_key, "") or "").strip()
        if val:
            chat[cfg_key] = val
    app = cfg.setdefault("app", {})
    if "workers" in ov:
        try:
            app["workers"] = max(1, min(16, int(ov["workers"])))
        except (TypeError, ValueError):
            pass
    return cfg


def _tasks(limit: int = 100) -> List[Dict[str, Any]]:
    return RO.store.list_tasks(limit)


def _norm_roots(raw) -> List[str]:
    """把用户/前端给的来源目录规范化 + 去重。

    v2.14 起除了手输，还支持「浏览选择」和「从资源管理器粘贴」。粘贴来的常见形态：
    ``"K:\\文档\\h\\2024-08" "K:\\文档\\h\\2024-09"``（右击「复制为路径」）、
    分号/制表符分隔、行尾多一个反斜杠。这里统一收口，避免同一目录写两种样子被当成两个。
    """
    out: List[str] = []
    seen = set()
    for item in raw or []:
        s = str(item or "").strip()
        if not s:
            continue
        # 只会被引号/空白包着，路径内部的空格要保留
        s = s.strip('"\u201c\u201d\u2018\u2019\'').strip()
        if not s:
            continue
        if len(s) > 3:                      # 别把 "C:\" 削成 "C:"
            s = s.rstrip("\\/") or s
        key = s.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
    return out


def _split_pasted(text: str) -> List[str]:
    """把一整段粘贴文本拆成路径。

    资源管理器「复制为路径」有两种形态：多选时**每行一个带引号**的路径，或者
    一行里并排几个 ``"a" "b"``（Win11 偶发）。所以先按引号对整体抓，引号外的
    残留再按换行/制表符/分号切，两种写法都不会漏。
    """
    s = str(text or "").replace("\r", "\n")
    items: List[str] = []
    pairs = re.findall(r'"([^"\n]+)"|\u201c([^\u201d\n]+)\u201d', s)
    if pairs:
        for a, b in pairs:
            p = (a or b or "").strip()
            if p:
                items.append(p)
        rest = re.sub(r'"[^"\n]*"|\u201c[^\u201d\n]*\u201d', " ", s)
    else:
        rest = s
    for line in rest.split("\n"):
        for tok in re.split(r"[;\uff1b\t]", line):
            if tok.strip():
                items.append(tok)
    return items


def _ls_dirs(raw: str, limit: int = 2000) -> Dict[str, Any]:
    """列目录（只读），给「批量选择文件夹」用。

    ``raw`` 为空 → 返回盘符列表；否则返回该目录下的**子目录**（一层，不递归，
    免得在几十万个文件的盘上一进目录就卡死）。每项带直接子项数，便于判断是不是空壳。
    """
    raw = str(raw or "").strip()
    if not raw:
        drives = []
        for ch in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            d = f"{ch}:\\"
            try:
                if os.path.exists(common.lp(d)):
                    drives.append({"name": d, "path": d, "n": None})
            except OSError:
                continue
        return {"path": "", "parent": "", "items": drives, "files": 0, "drives": True}
    try:
        p = os.path.abspath(common.unlp(raw))
    except Exception as exc:  # noqa: BLE001 - 用户输入随便写，报错要能看
        return {"error": f"路径不合法：{exc}", "path": raw, "items": []}
    if not os.path.isdir(common.lp(p)):
        return {"error": "不是文件夹或不存在", "path": p, "items": []}
    dirs: List[Dict[str, Any]] = []
    files_n = 0
    try:
        with os.scandir(common.lp(p)) as it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        n: Optional[int]
                        try:
                            c = 0
                            with os.scandir(common.lp(e.path)) as it2:
                                for _ in it2:
                                    c += 1
                                    if c >= 5000:      # 上万个文件的目录不必数到底
                                        break
                            n = c
                        except OSError:
                            n = None
                        dirs.append({"name": e.name, "path": e.path, "n": n})
                    else:
                        files_n += 1
                except OSError:
                    continue
    except OSError as exc:
        return {"error": f"读不了这个目录：{exc}", "path": p, "items": []}
    dirs.sort(key=lambda x: str(x["name"]).lower())
    truncated = len(dirs) > limit
    parent = os.path.dirname(p.rstrip("\\/"))
    if parent and os.path.normcase(parent) == os.path.normcase(p):
        parent = ""
    return {"path": p, "parent": parent, "items": dirs[:limit],
            "files": files_n, "truncated": truncated, "total": len(dirs)}


def _devices() -> List[Dict[str, Any]]:
    try:
        devs = adb_mod.Adb(RO.cfg).devices()
    except Exception:  # noqa: BLE001 - 设备列表失败只是“没有”
        return []
    return [{"serial": d.serial, "state": d.state, "model": d.model} for d in devs]


def _status(tid: int) -> Dict[str, Any]:
    task = RO.store.get_task(tid) or {}
    # 等式核对是整表 GROUP BY，页面每 1.5 秒轮询一次会一直抢库锁；这里缓存 2 秒足够新
    eq: Dict[str, Any] = {}
    if task:
        now = time.time()
        hit = _EQ_CACHE.get(tid)
        if hit and (now - hit[0]) < 2.0:
            eq = hit[1]
        else:
            eq = RO.store.verify_equations(tid)
            _EQ_CACHE[tid] = (now, eq)
    try:
        counters = json.loads(str(task.get("counters") or "{}"))
    except ValueError:
        counters = {}
    p = PIPES.get(tid)
    state = str(task.get("state") or "")
    scan_seen = int(p.scan_seen.get(tid, 0)) if p else 0
    scan_total = int(p.scan_total.get(tid, 0)) if p else 0
    exec_total = int(p.exec_total.get(tid, 0)) if p else 0
    processed = int(p._processed.get(tid, 0)) if p else int(counters.get("processed") or 0)
    if state == "executing" and exec_total > 0:
        phase, done, total = "exec", processed, exec_total
    elif state == "scanning" and (p.scan_phase.get(tid) if p else "") == "count":
        phase, done, total = "count", scan_seen, 0
    elif state == "scanning":
        phase, done, total = "scan", scan_seen, scan_total
    else:
        phase, done, total = "", processed, exec_total
    pct = round(done * 100.0 / total, 1) if total > 0 else None
    if pct is not None and state != "done":
        pct = min(pct, 99.0)        # 分母可能是估算/历史数，没跑完就别显示 100%
    pct_is_est = bool(p and p.scan_total_est.get(tid))
    return {"task": task, "equations": eq, "counters": counters,
            "busy": bool(p and p._busy.get(tid)),
            "phase": phase, "done": done, "total": total, "pct": pct, "pct_est": pct_is_est,
            "scan_seen": scan_seen, "scan_total": scan_total, "exec_total": exec_total,
            "processed": processed}


def _public_task(t: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: t.get(k) for k in ("id", "mode", "state", "created_at", "started_at",
                                 "finished_at", "out_root", "counters")}
    try:
        out["roots"] = json.loads(str(t.get("roots") or "[]"))
    except ValueError:
        out["roots"] = []
    return out


def _prune_pipes(keep: int = 6) -> None:
    """只保留最近几个 Pipeline，防止跑几十次任务后每份都攥着一条库连接和尺寸表。

    正在跑的（ACTIVE）一律不动。
    """
    with LOCK:
        if len(PIPES) <= keep:
            return
        acts = set(ACTIVE)
        victims = [k for k in list(PIPES.keys()) if k not in acts]
        for k in victims[:max(0, len(PIPES) - keep)]:
            p = PIPES.pop(k, None)
            if p is not None:
                try:
                    p.close()
                except Exception:  # noqa: BLE001
                    pass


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
    """建任务并**在后台线程里扫描**，立刻返回 task_id。

    以前这里是同步扫完才返回，界面在扫描期间拿不到任务号、没法轮询，只能干挂一句
    「扫描中…」；改成立刻返回后，页面每 1.5 秒就能读到「已扫 N 个 / ≈X%」。
    """
    # 来源目录：既可能是一行一个的列表，也可能是整段粘贴（v2.14 起前端会先拆一次，
    # 这里再兜一道，保证直接打 API 也吃"带引号/分号分隔"的写法，并顺手去重）
    _raw_roots = req.get("roots") or []
    if isinstance(_raw_roots, str):
        _raw_roots = _split_pasted(_raw_roots)
    roots = _norm_roots(_raw_roots)
    for serial in req.get("adb_serials") or []:
        if str(serial).strip():
            roots.append({"kind": "adb", "serial": str(serial).strip(), "root": "/sdcard"})
    if not roots:
        raise ValueError("请至少给一个来源目录")
    with LOCK:
        for t in PIPES:
            if t in ACTIVE:
                raise ValueError("已有任务正在运行，等它跑完再开新扫描（避免两个任务抢同一个库）")
    p = pipeline_mod.Pipeline(_cfg_with(req.get("overrides") or {}), db_path=DB_PATH)
    out_req = str(req.get("out") or "").strip()
    out_abs = (os.path.abspath(common.unlp(out_req)) if out_req else p.paths["out"])
    # 同一个输出根 + 同一批源目录：复用上次任务，做增量续扫（没变过的文件直接沿用）
    prev_tid = RO.store.find_reusable_task(
        [str(x) for x in roots if not isinstance(x, dict)], out_abs)
    if prev_tid:
        tid = int(prev_tid)
        common.logx("INFO", "增量续扫：复用任务", task_id=tid, out=out_abs)
    else:
        tid = p.create_task("dry-run", roots, out_abs)
    with LOCK:
        PIPES[tid] = p

    def _worker() -> None:
        ACTIVE.add(tid)
        try:
            p.scan(tid)
        except Exception as exc:  # noqa: BLE001 - 后台线程不能把进程带走
            common.logx("ERROR", "Web 扫描线程异常", task_id=tid, err=str(exc)[:160])
            try:
                p.store.update_task(tid, state="failed")
            except Exception:  # noqa: BLE001
                pass
        finally:
            ACTIVE.discard(tid)
            touch()

    threading.Thread(target=_worker, name=f"scan-{tid}", daemon=True).start()
    _prune_pipes()
    return {"task_id": tid, "out_root": p.out_root, "started": True}


def _run(req: Dict[str, Any]) -> Dict[str, Any]:
    tid = int(req.get("task_id") or 0)
    p = _pipe_for(tid)
    if p is None:
        raise ValueError("任务不存在")
    mode = str(req.get("mode") or "copy")
    p.resume()

    def _worker() -> None:
        ACTIVE.add(tid)          # 跑任务期间不允许空闲自退
        try:
            p.run(tid, mode=mode)
            # 落盘之后再做「聊天」两件事：消息库解密（缺组件/密钥就只标注）
            # 与索引页生成（谁、哪个平台、多少东西，人一眼能看）
            if getattr(p, "chat_enabled", True):
                try:
                    p.collect_chatdb(tid)
                    p.build_chat_index(tid)
                except Exception as exc:  # noqa: BLE001 - 聊天增强失败不影响主归档
                    common.logx("WARN", "聊天记录增强处理失败", task_id=tid,
                                err=str(exc)[:120])
            p.collect_creds(tid)
        except Exception as exc:  # noqa: BLE001 - 后台线程不能把进程带走
            common.logx("ERROR", "Web 执行线程异常", task_id=tid, err=str(exc)[:120])
        finally:
            ACTIVE.discard(tid)
            touch()              # 任务刚结束，重新计时，别立刻自退

    threading.Thread(target=_worker, name=f"run-{tid}", daemon=True).start()
    _prune_pipes()
    return {"task_id": tid, "started": True}

PAGE = r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>重要信息提取器</title><style>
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
</style></head><body><header>重要信息提取器 · 手机文件整理与格式化前检查 <span class="muted">__VER__</span></header><main>
<section><h2>1. 新建任务</h2>
<div><label>来源目录（每行一个）</label><br>
<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:4px 0">
 <button class="gray" onclick="openPicker()">📁 浏览选择文件夹…</button>
 <button class="gray" onclick="pasteClean()">整理 / 去重</button>
 <span class="muted" id="rootsCount"></span>
</div>
<textarea id="roots" oninput="updRootsCount()" placeholder="D:\phone-export&#10;E:\老手机备份"></textarea>
<div class="muted" style="margin-top:4px">提示：几十个文件夹不用一个个敲——点「浏览选择文件夹」进入父目录，勾选要的即可（可跨目录累计）。
也能在资源管理器里选中多个文件夹 → 右键「复制为路径」→ 直接粘进来，再点「整理 / 去重」。
<b>如果这些文件夹都在同一个父目录下、而且父目录里没有要排除的，直接填父目录一个就够</b>——程序会递归扫描它的子目录。</div>
</div>
<div id="adbBox" class="muted"></div>
<div><label>输出根 <input id="out" size="42" placeholder="留空用 out/"></label></div>
<div><label>视频每卷 <input id="video" type="number" value="300" style="width:80px"></label>
<label>图片每卷 <input id="image" type="number" value="1000" style="width:80px"></label>
<label><input id="arc" type="checkbox"__ARCEXT__> 展开压缩包内层</label><span class="muted">（默认关＝只收原件；勾上才展开并试密码本）</span>
<label>密码本路径 <input id="pwbook" size="18" placeholder="passwords"></label></div>
<div><label>微信 key（32 位 hex，仅内存）<input id="wxkey" type="password" size="36"></label></div>
<div style="background:#fff8e6;border:1px solid #f0d38c;border-radius:5px;padding:8px 10px;margin:8px 0">
<b>聊天数据（QQ / 微信）</b>
<div class="muted">tencent/MobileQQ、tencent/MicroMsg、WeChat Files、Tencent Files 这类目录会被自动识别成「账号 → 媒体类型」，缩略图和表情单列，不跟重要照片混在一起。</div>
<label><input id="chaten" type="checkbox" checked> 识别聊天目录</label>
<label><input id="chatthumb" type="checkbox" checked> 缩略图/表情单列</label>
<label>并发线程 <input id="workers" type="number" value="4" min="1" max="16" style="width:64px"></label>
</div>
<div><label>旧手机 IMEI（可选）<input id="imei" size="18"></label>
<label>账号 UIN / QQ 号（可选）<input id="uin" size="14"></label>
<label>聊天库密钥（可选）<input id="dbkey" type="password" size="18"></label></div>
<div class="muted">注意：手机消息库（EnMicroMsg.db、&lt;QQ号&gt;.db）是 SQLCipher 加密，<b>密钥不是登录密码</b>，而是 md5(IMEI+uin) 的前 7 位；未 root 的手机一般也拷不到这两个库。图片/视频/语音本身不加密，照常归档。</div>
<div><label><input id="creds" type="checkbox"> 解析凭证（默认关）</label>
<label><input id="ocr" type="checkbox" checked> 证件读字 OCR（勾着更准）</label>
<label><input id="tsfix" type="checkbox" checked> 跑完自动整理 .ts（合并/解密）</label></div>
<div class="muted">勾上「证件读字」：每张图片用 Windows 自带的 OCR 读一遍字，认出身份证/驾驶证/营业执照等才归到「证件」。
读字约 0.06 秒一张，但复制本身在等硬盘，CPU 空着，所以几乎不加时间；源是本地硬盘且图特别多时，4 万张大约多花 10 分钟。
不勾就只按文件名认（不会误判，但改过名的证件照认不出）。</div>
<p><button onclick="doScan()">预扫描（不落盘）</button>
<button class="gray" onclick="doRun('copy')">执行（复制）</button>
<button class="gray" onclick="doRun('link')">执行（硬链）</button>
<button class="gray" onclick="doPause()">暂停</button>
<button class="gray" onclick="doResume()">继续</button>
<button class="red" onclick="doCancel()">取消</button></p>
<div id="scanMsg" class="muted"></div></section>
<section><h2>2. 进度</h2><div id="status">尚未开始</div>
<div style="background:#eaeef2;border-radius:6px;height:16px;margin:8px 0;overflow:hidden"><i id="bar" style="display:block;height:100%;width:0;background:#1f883d;transition:width .4s"></i></div>
<div id="pct" class="muted"></div><pre id="counters"></pre></section>
<section><h2>3. 报告</h2>
<p><button class="gray" onclick="showReport()">打开报告</button> <button class="gray" id="reportToggle" onclick="toggleRefresh()">自动刷新：开</button>
<button class="gray" onclick="dl('csv')">下载 CSV</button>
<button class="gray" onclick="dl('xlsx')">下载 XLSX</button>
<button class="gray" onclick="dlPlain()">导出凭证明文（需二次确认）</button>
<button class="gray" onclick="openFix()">人工纠错（改类别/拆包）</button></p>
<iframe id="reportFrame" style="display:none"></iframe></section>
<section><h2>4. 任务历史</h2><table><thead><tr><th>ID</th><th>模式</th><th>状态</th><th>输出根</th><th>操作</th></tr></thead><tbody id="tasks"></tbody></table></section>
<p class="muted">全程离线：服务只绑 127.0.0.1，页面无任何外链；证件只在本机报告里出现数量与文件名。</p>
<div id="picker" style="display:none;position:fixed;left:0;top:0;right:0;bottom:0;background:rgba(0,0,0,.35);z-index:50">
 <div style="background:#fff;max-width:880px;margin:5vh auto;border-radius:8px;padding:14px 16px;box-shadow:0 8px 30px rgba(0,0,0,.25)">
  <div style="display:flex;align-items:center;gap:8px;margin-bottom:6px;flex-wrap:wrap">
   <b>批量选择文件夹</b>
   <button class="gray" onclick="pkGo('')">磁盘</button>
   <button class="gray" onclick="pkUp()">↑ 上级</button>
   <span class="muted" id="pkPath"></span>
  </div>
  <div class="muted" style="margin-bottom:6px">勾选要的文件夹（可跨目录累计，勾了不会丢）；点名字进入下一层。<span id="pkInfo"></span></div>
  <input id="pkFilter" placeholder="按名称过滤，如 2025 或 副本" style="width:280px" oninput="pkRender()">
  <div id="pkList" style="max-height:46vh;overflow:auto;border:1px solid #d0d7de;border-radius:6px;margin:8px 0"></div>
  <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <button class="gray" onclick="pkAll()">全选当前视图</button>
   <button class="gray" onclick="pkNone()">清空勾选</button>
   <button class="gray" onclick="pkAddCurrent()">＋ 当前目录本身</button>
   <span class="muted" id="pkSel"></span>
   <span style="flex:1"></span>
   <button onclick="pkAdd()">加入来源目录</button>
   <button class="gray" onclick="closePicker()">关闭</button>
  </div>
 </div>
</div>
</main><script>
const TOKEN=new URLSearchParams(location.search).get('t')||'';
let CUR=Number(new URLSearchParams(location.search).get('task')||0);
// ---------- v2.14 来源目录：批量选择 / 粘贴整理 ----------
function parseRoots(){
  const v=document.getElementById('roots').value||'';
  const out=[],seen={};
  function push(s){
    s=String(s==null?'':s).trim();
    if(!s)return;
    s=s.replace(/^["'“”‘’]+|["'“”‘’]+$/g,'').trim();
    if(!s)return;
    if(s.length>3)s=s.replace(/[\\\/]+$/,'');
    const k=s.toLowerCase();
    if(seen[k])return;
    seen[k]=1;out.push(s);
  }
  const txt=v.replace(/\r/g,'\n');
  const qre=/["“]([^"”\n]+)["”]/g;
  let m,any=false;
  while((m=qre.exec(txt))!==null){any=true;push(m[1]);}
  const rest=any?txt.replace(/["“][^"”\n]*["”]/g,' '):txt;
  rest.split('\n').forEach(function(line){
    line.split(/[\t;；]+/).forEach(function(tok){push(tok);});
  });
  return out;
}
function updRootsCount(){
  const n=parseRoots().length;
  const el=document.getElementById('rootsCount');
  if(el)el.textContent=n?('已填 '+n+' 个来源目录'):'';
}
function pasteClean(){
  const ta=document.getElementById('roots');
  const a=parseRoots();
  ta.value=a.join('\n');
  updRootsCount();
  if(a.length)setMsg('已整理为 '+a.length+' 个目录（去引号、去重）');
  else setMsg('没识别到路径',true);
}
let PK={path:'',parent:'',sel:new Set(),items:[],files:0,drives:false};
function openPicker(){document.getElementById('picker').style.display='block';pkGo(PK.path||'');}
function closePicker(){document.getElementById('picker').style.display='none';}
function pkGo(p){
  api('/api/ls?path='+encodeURIComponent(p||'')).then(function(r){
    if(r.error){setMsg('列目录失败：'+r.error,true);return;}
    PK.path=r.path||'';PK.parent=r.parent||'';PK.items=r.items||[];
    PK.files=r.files||0;PK.drives=!!r.drives;
    document.getElementById('pkPath').textContent=PK.path||'（磁盘）';
    document.getElementById('pkInfo').textContent=PK.drives?('　请选一个磁盘'):('　本层另有 '+PK.files+' 个文件'+(r.truncated?('；子文件夹太多，只显示前 '+PK.items.length+' 个'):''));
    document.getElementById('pkFilter').value='';
    pkRender();
  }).catch(function(e){setMsg('列目录失败：'+e.message,true);});
}
function pkRender(){
  const kw=(document.getElementById('pkFilter').value||'').toLowerCase();
  const box=document.getElementById('pkList');
  box.innerHTML='';
  const vis=PK.items.filter(function(x){return !kw||String(x.name).toLowerCase().indexOf(kw)>=0;});
  if(!vis.length){
    box.innerHTML='<div class="muted" style="padding:10px">'+(PK.items.length?'没有匹配的文件夹':'这个目录下没有子文件夹')+'</div>';
    pkCount();return;
  }
  vis.forEach(function(x){
    const row=document.createElement('div');
    row.style.cssText='padding:4px 8px;border-bottom:1px solid #eee;display:flex;align-items:center;gap:8px';
    const cb=document.createElement('input');cb.type='checkbox';cb.checked=PK.sel.has(x.path);
    cb.onchange=function(){cb.checked?PK.sel.add(x.path):PK.sel.delete(x.path);pkCount();};
    const nm=document.createElement('span');nm.textContent=x.name;nm.style.cssText='flex:1;cursor:pointer';
    nm.onclick=function(){pkGo(x.path);};
    const cnt=document.createElement('span');cnt.className='muted';
    cnt.textContent=(x.n===null||x.n===undefined)?'':('· '+x.n+' 项');
    row.appendChild(cb);row.appendChild(nm);row.appendChild(cnt);
    if(!PK.drives){
      const go=document.createElement('button');go.className='gray';go.textContent='进入';
      go.onclick=function(){pkGo(x.path);};row.appendChild(go);
    }
    box.appendChild(row);
  });
  pkCount();
}
function pkCount(){
  const el=document.getElementById('pkSel');
  if(el)el.textContent=PK.sel.size?('已勾选 '+PK.sel.size+' 个'):'未勾选';
}
function pkAll(){
  const kw=(document.getElementById('pkFilter').value||'').toLowerCase();
  PK.items.forEach(function(x){if(!kw||String(x.name).toLowerCase().indexOf(kw)>=0)PK.sel.add(x.path);});
  pkRender();
}
function pkNone(){PK.sel.clear();pkRender();}
function pkAddCurrent(){
  if(!PK.path){setMsg('当前是磁盘列表，先进入某个文件夹',true);return;}
  PK.sel.add(PK.path);pkCount();setMsg('已把当前目录本身放进待加入列表');
}
function pkUp(){
  if(!PK.path){pkGo('');return;}
  pkGo(PK.parent);
}
function pkAdd(){
  if(!PK.sel.size){setMsg('还没勾选任何文件夹',true);return;}
  const ta=document.getElementById('roots');
  const cur=parseRoots();
  const have={};cur.forEach(function(s){have[s.toLowerCase()]=1;});
  let add=0,skip=0;
  PK.sel.forEach(function(p){
    if(have[p.toLowerCase()]){skip++;return;}
    have[p.toLowerCase()]=1;cur.push(p);add++;
  });
  ta.value=cur.join('\n');
  updRootsCount();
  setMsg('已加入 '+add+' 个文件夹'+(skip?('，'+skip+' 个本来就有'):''));
  PK.sel.clear();pkRender();
}
updRootsCount();
function api(path,opt){opt=opt||{};opt.headers=Object.assign({'Content-Type':'application/json'},opt.headers||{});const u=path+(path.includes('?')?'&':'?')+'t='+encodeURIComponent(TOKEN);if(opt.body&&typeof opt.body!=='string')opt.body=JSON.stringify(opt.body);return fetch(u,opt).then(r=>{if(!r.ok)return r.text().then(t=>{throw new Error(r.status+' '+t)});return r.headers.get('content-type')?.includes('json')?r.json():r.text();});}
function setMsg(t,bad){const d=document.getElementById('scanMsg');d.textContent=t;d.className=bad?'bad':'muted';}
function overrides(){return {video:document.getElementById('video').value,image:document.getElementById('image').value,archive_extract:document.getElementById('arc').checked,password_book:document.getElementById('pwbook').value,wechat_key_hex:document.getElementById('wxkey').value,creds_enabled:document.getElementById('creds').checked,ocr_enabled:document.getElementById('ocr').checked,tsfix_enabled:document.getElementById('tsfix').checked,chat_enabled:document.getElementById('chaten').checked,chat_split_thumb:document.getElementById('chatthumb').checked,chat_imei:document.getElementById('imei').value,chat_uin:document.getElementById('uin').value,chat_db_key:document.getElementById('dbkey').value,workers:document.getElementById('workers').value};}
function doScan(){const R=parseRoots();if(!R.length){setMsg('请至少填一个来源目录（可用「浏览选择文件夹」批量加）',true);return;}document.getElementById('roots').value=R.join('\n');updRootsCount();setMsg('已开始扫描，进度见下方（共 '+R.length+' 个来源目录）');api('/api/scan',{method:'POST',body:{roots:R,out:document.getElementById('out').value,overrides:overrides()}}).then(r=>{CUR=r.task_id;setMsg('任务 '+r.task_id+' 正在后台扫描，进度见下方进度条');refresh();}).catch(e=>setMsg('失败：'+e.message,true));}
function doRun(mode){if(!CUR){setMsg('请先预扫描',true);return;}api('/api/run',{method:'POST',body:{task_id:CUR,mode:mode}}).then(()=>{setMsg('已开始执行（'+mode+'）');refresh();}).catch(e=>setMsg('失败：'+e.message,true));}
function doPause(){if(!CUR)return;api('/api/pause',{method:'POST',body:{task_id:CUR}}).then(()=>setMsg('已请求暂停')).catch(e=>setMsg('失败：'+e.message,true));}
function doResume(){if(!CUR)return;api('/api/resume',{method:'POST',body:{task_id:CUR}}).then(()=>setMsg('已恢复，可再点「执行」继续跑剩下的')).catch(e=>setMsg('失败：'+e.message,true));}
function doCancel(){if(!CUR)return;api('/api/cancel',{method:'POST',body:{task_id:CUR}}).then(()=>setMsg('已请求取消')).catch(e=>setMsg('失败：'+e.message,true));}
function showReport(){if(!CUR)return;const f=document.getElementById('reportFrame');f.style.display='block';loadReport(false);if(!reportTimer)startRefresh();}
       let reportTimer=null;
       function loadReport(live){const f=document.getElementById('reportFrame');if(!f||!CUR)return;f.src='/api/report?format=html&task='+CUR+'&t='+encodeURIComponent(TOKEN)+(live?'&live=1':'')+'&_='+Date.now();}
       function startRefresh(){if(reportTimer)clearInterval(reportTimer);reportTimer=setInterval(()=>{const g=document.getElementById('reportFrame');if(g&&g.style.display!=='none')loadReport(true);},5000);const b=document.getElementById('reportToggle');if(b)b.textContent='自动刷新：开';}
       function toggleRefresh(){const b=document.getElementById('reportToggle');if(reportTimer){clearInterval(reportTimer);reportTimer=null;if(b)b.textContent='自动刷新：关';setMsg('报告自动刷新已关');}else{startRefresh();setMsg('报告每 5 秒自动刷新');}}
function dl(fmt){if(!CUR)return;location.href='/api/report?format='+fmt+'&task='+CUR+'&t='+encodeURIComponent(TOKEN);}
function dlPlain(){if(!CUR)return;if(!confirm('凭证将导出为明文 CSV，确认继续？'))return;if(!confirm('再次确认：明文会落盘到本地，任何人拿到文件都能看到密码。仍要继续？'))return;location.href='/api/report?format=creds_plain&confirm=yes&task='+CUR+'&t='+encodeURIComponent(TOKEN);}
function refresh(){api('/api/state?task='+CUR).then(s=>{CUR=s.task_id||CUR;const t=s.task||{};const eq=s.equations||{};const by=eq.by_state||{};var ph=s.phase==='scan'?'扫描':(s.phase==='count'?'清点目录':(s.phase==='exec'?'执行':''));var pctxt=(s.pct===null||s.pct===undefined)?'':('（'+(s.pct_est?'≈':'')+s.pct+'%）');document.getElementById('status').innerHTML='任务 <b>'+CUR+'</b> 状态 <b>'+(t.state||'-')+'</b> ｜ '+(ph?(ph+' '+s.done+' / '+s.total+' '+pctxt+' ｜ '):'')+((s.counters&&s.counters.incremental)?('增量续扫（未变 '+(s.counters.unchanged||0)+'） ｜ '):'')+'扫描 '+(eq.total||0)+' ｜ 已记账 '+(eq.settled||0)+' ｜ 闭合 '+(eq.closed?'<span class=ok>是</span>':'<span class=bad>否</span>')+' ｜ 未处理 '+(eq.unhandled||0);document.getElementById('bar').style.width=((s.pct===null||s.pct===undefined)?0:s.pct)+'%';document.getElementById('pct').textContent=ph?(ph+'：'+s.done+(s.total>0?(' / '+s.total):'')+(pctxt?(' · '+pctxt):(s.phase==='count'?'（先数一遍总量，随后显示百分比）':''))):'';document.getElementById('counters').textContent=JSON.stringify({by_state:by,by_category:eq.by_category||{},processed:s.processed,busy:s.busy},null,2);const devs=s.devices||[];document.getElementById('adbBox').innerHTML=devs.length?('ADB 设备：'+devs.map(d=>d.serial+' ['+d.state+']').join(' / ')):'ADB：未发现设备（可只用文件夹模式）';const tb=document.getElementById('tasks');tb.innerHTML='';(s.tasks||[]).forEach(x=>{const tr=document.createElement('tr');tr.innerHTML='<td>'+x.id+'</td><td>'+(x.mode||'')+'</td><td>'+(x.state||'')+'</td><td>'+(x.out_root||'')+'</td><td><button class="gray" onclick="pick('+x.id+')">选择</button> <button class="red" onclick="delTask('+x.id+')">删记录</button></td>';tb.appendChild(tr);});}).catch(()=>{});}
function pick(id){CUR=id;refresh();}
function openFix(){if(!CUR){setMsg('请先选一个任务',true);return;}window.open('/fix?task='+CUR+'&t='+encodeURIComponent(TOKEN),'_blank');}
function delTask(id){if(!confirm('删除任务 '+id+' 的台账记录？\n只删数据库里的清单，磁盘上已提取的文件一个都不动。'))return;api('/api/task/delete',{method:'POST',body:{task_id:id,confirm:'yes'}}).then(()=>{setMsg('任务 '+id+' 的台账已删除（文件没动）');refresh();}).catch(e=>setMsg('删除失败：'+e.message,true));}
refresh();setInterval(refresh,1500);startRefresh();
</script></body></html>"""


def _page_html() -> str:
    """首页 HTML：版本号与「展开压缩包」勾选状态都从 config 现读。

    勾选框以前写死 ``checked``，与 config.yaml 的 ``archive.extract: false``
    正好相反——界面一点「执行」就把配置盖回 true，两处口径分叉。
    现在界面状态只有一个来源：config.yaml。
    """
    try:
        extract = bool((common.load_config().get("archive") or {}).get("extract", False))
    except Exception:  # noqa: BLE001
        extract = False
    return (PAGE.replace("__VER__", "v" + common.APP_VERSION)
                .replace("__ARCEXT__", " checked" if extract else ""))


FIX_PAGE = r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>人工纠错 · 重要信息提取器</title><style>
body{font-family:"Microsoft YaHei",sans-serif;margin:0;background:#f6f8fa;color:#24292f}
header{background:#0969da;color:#fff;padding:12px 20px;font-size:17px;font-weight:700}
header a{color:#dbeafe;font-size:13px;margin-left:14px;text-decoration:none}
main{max-width:1280px;margin:16px auto;padding:0 16px}
section{background:#fff;border:1px solid #d0d7de;border-radius:6px;padding:14px 18px;margin-bottom:14px}
input,select,button{font-size:13px;padding:4px 6px;border:1px solid #d0d7de;border-radius:4px}
button{background:#0969da;color:#fff;border-color:#0969da;cursor:pointer;margin-right:4px}
button.g{background:#6e7781;border-color:#6e7781}button.r{background:#cf222e;border-color:#cf222e}
table{border-collapse:collapse;width:100%;font-size:12.5px}th,td{border:1px solid #d0d7de;padding:4px 6px;text-align:left;vertical-align:top}
th{background:#f6f8fa}tr:nth-child(even) td{background:#fafbfc}
.muted{color:#57606a;font-size:12px}.ok{color:#1a7f37;font-weight:700}.bad{color:#cf222e;font-weight:700}
code{background:#f6f8fa;padding:1px 4px;border-radius:3px}
</style></head><body>
<header>人工纠错 · 重要信息提取器 <a href="/?t=__TOK__">返回主界面</a><a href="/api/report?format=html&task=__TID__&t=__TOK__" target="_blank">看报告</a></header>
<main>
<section>
<b>任务 __TID__</b> <span class="muted">__TASKINFO__</span>
<form method="get" action="/fix" style="margin-top:10px">
<input type="hidden" name="t" value="__TOK__"><input type="hidden" name="task" value="__TID__">
查找：<input name="q" value="__Q__" size="46" placeholder="文件名 / 路径片段，例如 .docx、溧阳、IMG_2023">
<select name="state"><option value="">全部状态</option>__STATES__</select>
<button type="submit">搜索</button>
</form>
<div class="muted">只列前 200 行。找到那一行后：改类别＝把文件真移到新类别目录；整包保留/强制拆开＝给压缩包打标记，下次「执行」生效（已落盘的会复位成待处理，需要再点一次执行）。</div>
</section>
__NOTE__
<section><table><thead><tr><th>ID</th><th>状态</th><th>当前类别</th><th>文件</th><th>大小</th><th>操作</th></tr></thead>
<tbody>__ROWS__</tbody></table></section>
</main></body></html>"""


def _render_fix(tid: int, kw: str, state: str, rows: List[Dict[str, Any]],
                task: Dict[str, Any], tok: str, note: str = "") -> str:
    """把「人工纠错」页渲染成纯 HTML（无 JS，表单都是普通 GET）。"""
    cats = "".join(f'<option value="{html_mod.escape(c.value)}">{html_mod.escape(c.value)}</option>'
                   for c in common.Category)
    states = "".join(f'<option value="{s}"{" selected" if s == state else ""}>{s}</option>'
                     for s in ("pending", "placed", "dup_merged", "skipped", "failed", "enc_pending"))
    body = []
    for r in rows:
        fid = int(r["id"])
        cur = str(r.get("category") or "")
        size = int(r.get("size") or 0)
        name = str(r.get("dst_path") or r.get("src_path") or "")
        base = html_mod.escape(os.path.basename(name.replace("/", "\\")))
        full = html_mod.escape(name)
        acts = (f'<form method="get" action="/api/do" style="display:inline">'
                f'<input type="hidden" name="t" value="{tok}">'
                f'<input type="hidden" name="task" value="{tid}">'
                f'<input type="hidden" name="fid" value="{fid}">'
                f'<input type="hidden" name="q" value="{html_mod.escape(kw)}">'
                f'<select name="category">{cats}</select> '
                f'<button name="action" value="set_category">改类别</button> '
                f'<button class="g" name="action" value="keep_pack">整包保留</button> '
                f'<button class="g" name="action" value="force_expand">强制拆开</button>'
                f'</form>')
        body.append(
            f'<tr><td>{fid}</td><td>{html_mod.escape(str(r.get("state") or ""))}</td>'
            f'<td>{html_mod.escape(cur)}</td>'
            f'<td><b>{base}</b><br><span class="muted">{full}</span></td>'
            f'<td>{size / 1024:.0f}K</td><td>{acts}</td></tr>')
    info = f'{html_mod.escape(str(task.get("mode") or ""))} · {html_mod.escape(str(task.get("state") or ""))} · {html_mod.escape(str(task.get("out_root") or ""))}'
    out = (FIX_PAGE.replace("__TOK__", tok).replace("__TID__", str(tid))
           .replace("__TASKINFO__", info).replace("__Q__", html_mod.escape(kw))
           .replace("__STATES__", states)
           .replace("__NOTE__", note)
           .replace("__ROWS__", "".join(body) or '<tr><td colspan="6" class="muted">没有匹配的行</td></tr>'))
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "MediaHub/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: D401 - 静默访问日志
        return

    # -------------------------------------------------- 基础
    def _authed(self) -> bool:
        q = parse_qs(urlparse(self.path).query)
        tok = (q.get("t") or [""])[0] or self.headers.get("X-Token", "")
        ok = bool(tok) and secrets.compare_digest(str(tok), TOKEN)
        if ok:
            touch()          # 只要有带 token 的请求进来，就说明界面还在用
        return ok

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

    # -------------------------------------------------- 目录浏览（v2.14）
    def _ls(self, q: Dict[str, List[str]]) -> None:
        """``GET /api/ls?path=`` —— 给「批量选择文件夹」用，只读、只列子目录。"""
        raw = (q.get("path") or [""])[0]
        return self._json(_ls_dirs(raw))

    # -------------------------------------------------- GET
    def do_GET(self) -> None:  # noqa: N802
        if not self._authed():
            return self._deny()
        path = urlparse(self.path).path
        q = parse_qs(urlparse(self.path).query)
        if path in ("/", "/index.html"):
            return self._send(200, _page_html().encode("utf-8"),
                              "text/html; charset=utf-8")
        if path == "/api/state":
            return self._state(q)
        if path == "/api/ls":
            return self._ls(q)
        if path == "/api/report":
            return self._report(q)
        if path == "/fix":
            return self._fix(q)
        if path == "/api/do":
            return self._do_action(q)
        return self._json({"error": "not found"}, 404)

    # -------------------------------------------------- 人工纠错（v2.9）
    def _fix(self, q: Dict[str, List[str]]) -> None:
        """人工纠错页：按关键字搜出几行，就地改类别 / 给压缩包打标记。"""
        try:
            tid = int((q.get("task") or ["0"])[0] or 0)
        except ValueError:
            tid = 0
        if not tid:
            tasks = _tasks(1)
            tid = int(tasks[0]["id"]) if tasks else 0
        if not tid:
            return self._send(404, "没有任务".encode("utf-8"), "text/plain; charset=utf-8")
        p = _pipe_for(tid)
        if p is None:
            return self._send(404, "任务不存在".encode("utf-8"), "text/plain; charset=utf-8")
        kw = (q.get("q") or [""])[0]
        state = (q.get("state") or [""])[0]
        rows = p.store.find_files(tid, kw, states=(state,) if state else (), limit=200)
        note = ""
        done = (q.get("done") or [""])[0]
        if done:
            note = f'<section class="ok">已处理：{html_mod.escape(done)}</section>'
        elif (q.get("err") or [""])[0]:
            note = f'<section class="bad">没改成：{html_mod.escape((q.get("err") or [""])[0])}</section>'
        page = _render_fix(tid, kw, state, rows, (p.store.get_task(tid) or {}), TOKEN, note)
        self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")

    def _do_action(self, q: Dict[str, List[str]]) -> None:
        """执行一条人工判定，然后 302 回纠错页（不留在 API 上，避免刷新重复提交）。"""
        def one(k: str) -> str:
            return (q.get(k) or [""])[0]

        try:
            tid = int(one("task") or 0)
            fid = int(one("fid") or 0)
        except ValueError:
            return self._json({"error": "参数不对"}, 400)
        p = _pipe_for(tid)
        if p is None:
            return self._json({"error": "任务不存在"}, 404)
        action = one("action")
        back = f"/fix?t={TOKEN}&task={tid}&q={one('q')}"
        try:
            if action == "set_category":
                res = p.move_category(fid, one("category"))
                msg = f"文件 {fid} 已改到「{res['category']}」"
            elif action in ("keep_pack", "force_expand", "clear_pack"):
                res = p.mark_pack(fid, keep=action == "keep_pack",
                                  expand=action == "force_expand")
                msg = f"文件 {fid} 已标记：{res.get('reason', action)}"
            else:
                msg = "未知操作"
            return self._redirect(back + "&done=" + _quote(msg))
        except ValueError as exc:
            return self._redirect(back + "&err=" + _quote(str(exc)))
        except Exception as exc:  # noqa: BLE001 - 页面要看到原因
            common.logx("ERROR", "人工纠错异常", task_id=tid, file_id=fid, err=str(exc)[:120])
            return self._redirect(back + "&err=" + _quote(f"{exc.__class__.__name__}: {exc}"))

    def _redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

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
                    "processed": st.get("processed"),
                    "phase": st.get("phase"), "done": st.get("done"),
                    "total": st.get("total"), "pct": st.get("pct"),
                    "pct_est": st.get("pct_est"),
                    "scan_seen": st.get("scan_seen"), "scan_total": st.get("scan_total"),
                    "exec_total": st.get("exec_total"),
                    "devices": _devices()})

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
            if (q.get("live") or ["0"])[0] == "1":
                # 跑任务时的轻量版：只做聚合查询，几千上万行的库也能 5 秒刷一次
                return self._send(200, report.render_live(tid, st=p.store, cfg=p.cfg).encode("utf-8"),
                                  "text/html; charset=utf-8")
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
            if path in ("/api/cancel", "/api/pause", "/api/resume"):
                tid = int(body.get("task_id") or 0)
                p = PIPES.get(tid)
                if p:
                    if path.endswith("cancel"):
                        p.cancel()
                    elif path.endswith("pause"):
                        p.pause()
                    else:
                        p.resume()
                return self._json({"task_id": tid, path.rsplit("/", 1)[-1]: bool(p)})
            if path == "/api/task/delete":
                # 只删台账，不动磁盘：半途取消、再也不续跑的任务留着十几万条 pending 只会把报告搞花
                tid = int(body.get("task_id") or 0)
                if not tid:
                    raise ValueError("缺少 task_id")
                if str(body.get("confirm") or "") != "yes":
                    raise ValueError("删除任务记录需要二次确认（confirm=yes）")
                st = _pipe_for(tid)
                if st is None:
                    raise ValueError("任务不存在")
                if str((st.store.get_task(tid) or {}).get("state") or "") in ("scanning", "executing"):
                    raise ValueError("任务正在跑，先暂停/取消再删")
                gone = st.store.purge_task(tid)
                with LOCK:
                    PIPES.pop(tid, None)
                _EQ_CACHE.pop(tid, None)
                common.logx("WARN", "已删除任务台账（磁盘文件未动）", task_id=tid, rows=gone.get("files"))
                return self._json({"task_id": tid, "deleted": gone})
        except ValueError as exc:
            return self._json({"error": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001 - 页面要看到错误，不是 500 崩掉
            common.logx("ERROR", "Web API 异常", api=path, err=str(exc)[:120])
            return self._json({"error": f"{exc.__class__.__name__}: {exc}"}, 500)
        return self._json({"error": "not found"}, 404)


def _idle_watchdog(httpd: ThreadingHTTPServer, idle_sec: float) -> None:
    """界面关掉（不再有请求）且没有任务在跑，持续 idle_sec 秒就自己退出。

    idle_sec <= 0 表示关闭该功能（进程常驻）。
    """
    if idle_sec <= 0:
        return
    while True:
        time.sleep(5.0)
        if _busy_any():
            touch()                     # 有任务在跑：算作“忙”，不累计空闲
            continue
        idle = time.time() - LAST_SEEN
        if idle >= idle_sec:
            common.logx("INFO", "界面已关闭且无任务，空闲自动退出",
                        idle_s=int(idle), limit_s=int(idle_sec))
            print("\n界面已关闭且无任务，%d 分钟无活动，自动退出。" % int(idle_sec // 60))
            # 直接硬退出：serve_forever/shutdown 在有长连接（浏览器 keep-alive）时可能回不来，
            # 而这里确实是空闲状态，没有半截写入要收尾。
            try:
                sys.stdout.flush()
            except Exception:  # noqa: BLE001
                pass
            os._exit(0)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="webui.py", description="MediaHub 本地 Web 界面")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    ap.add_argument("--token", default="", help="自定义 token（调试用；默认随机）")
    ap.add_argument("--idle-exit-min", type=float, default=None,
                    help="界面关闭且无任务时，多少分钟没活动就自动退出（0=常驻，默认读配置 app.idle_exit_min）")
    args = ap.parse_args(argv)
    global TOKEN
    if args.token:
        TOKEN = str(args.token)
    if args.idle_exit_min is None:
        try:
            idle_min = float((common.load_config().get("app") or {}).get("idle_exit_min", 5) or 0)
        except (TypeError, ValueError):
            idle_min = 5.0
    else:
        idle_min = float(args.idle_exit_min)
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
    # 浏览器/WebClient 常留 keep-alive 长连接，处理线程会卡在 readline 上；
    # 不设成守护线程的话，serve_forever 返回后进程也退不掉（打包版尤其明显）。
    httpd.daemon_threads = True
    httpd.block_on_close = False
    url = f"http://127.0.0.1:{httpd.server_address[1]}/?t={TOKEN}"
    print("=" * 68)
    print("重要信息提取器已启动（只绑 127.0.0.1，无出站请求）")
    print("请在浏览器打开下面这个带 token 的地址：")
    print(url)
    if idle_min > 0:
        print("提示：关掉界面后，若没有任务在跑，%d 分钟无活动会自动退出进程。" % int(idle_min))
    print("=" * 68)
    if args.open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    touch()
    threading.Thread(target=_idle_watchdog, args=(httpd, idle_min * 60.0),
                     name="idle-exit", daemon=True).start()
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
        # 兜底：还有卡在 socket 上的线程也照样退出（台账已落库，没有半截写入）
        try:
            sys.stdout.flush()
        except Exception:  # noqa: BLE001
            pass
        os._exit(0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
