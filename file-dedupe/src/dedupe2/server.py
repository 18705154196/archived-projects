# -*- coding: utf-8 -*-
"""本地 Web 服务：把引擎包成一个浏览器界面。

只监听 127.0.0.1，不对外开端口，不联网。
"""
import json
import os
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import util
from .executor import Executor, guard
from .library import Library
from .scanner import Scanner

HERE = os.path.dirname(os.path.abspath(__file__))


def _ui_path():
    cands = [os.path.join(HERE, "ui.html")]
    base = getattr(sys, "_MEIPASS", None)
    if base:
        cands.insert(0, os.path.join(base, "dedupe2", "ui.html"))
        cands.append(os.path.join(base, "ui.html"))
    for c in cands:
        if os.path.exists(c):
            return c
    return cands[0]


class AppState(object):
    def __init__(self, data_dir):
        self.data_dir = os.path.abspath(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        self.db_path = os.path.join(self.data_dir, "dedupe.db")
        self.quarantine_dir = os.path.join(self.data_dir, "_quarantine")
        self.lib = Library(self.db_path)
        self.logs = []
        self.scanner = Scanner(self.lib, log=self.log)
        self.executor = Executor(self.lib, self.quarantine_dir, log=self.log)
        self.lock = threading.Lock()
        self.thread = None
        self.busy = False
        self.result = {"files": [], "dirs": [], "progs": [], "video": None,
                       "stats": {}}
        self.roots = []
        self.last_cfg = {}
        self.close_req = False
        self.result_seq = 0
        # v2.1 两段式处置：preview 发 token → execute 凭 token 执行（ARCH §5.2/5.3）
        self.video_plans = {}       # plan_id -> {ts, token, action, plans, used}
        self.video_plan_seq = 0

    def log(self, msg):
        line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
        self.logs.append(line)
        if len(self.logs) > 400:
            self.logs = self.logs[-400:]
        print(line, flush=True)


STATE = None


def get_state():
    global STATE
    if STATE is None:
        env = os.environ.get("FDEDUPE_DATA")
        if env:
            base = env
        elif getattr(sys, "frozen", False):
            base = os.path.join(os.path.dirname(os.path.abspath(
                sys.executable)), "data")
        else:
            base = os.path.join(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))), "data")
        STATE = AppState(base)
    return STATE


# ---------------------------------------------------------------- 业务

def _file_dict(f):
    return {
        "path": f.path, "name": f.name, "ext": f.ext, "size": f.size,
        "mtime": f.mtime, "kind": f.kind, "vol": f.vol or "",
        "danger": f.danger, "zero": f.zero,
    }


def _video_opts(cfg):
    """把界面配置翻译成 scanner 的视频层选项（缺省 = 开启，v2.1 默认能力）。"""
    cfg = dict(cfg or {})
    raw = cfg.get("video")
    sub = dict(raw) if isinstance(raw, dict) else {}
    enable = True
    if isinstance(raw, bool):
        enable = raw
    elif "video_enable" in cfg:
        enable = bool(cfg.get("video_enable"))
    elif cfg.get("no_video"):
        enable = False
    opts = {
        "enable": enable,
        "min_size": int(cfg.get("video_min_size") or 1024 * 1024),
        "group_limit": int(cfg.get("video_max_parts") or 8),
        "cmp_cap": int(cfg.get("video_cmp_cap") or 8 * 1024 ** 3),
        "cmp_seconds": int(cfg.get("video_cmp_seconds") or 90),
        # 默认 24GiB：必须容得下"2×单组上限"（F4），否则 3.1GB 的未完整件
        # 会被全局预算先拦下，永远只能停在「疑似未完整」
        "io_budget": int(cfg.get("video_io_budget") or 24 * 1024 ** 3),
        "use_cache": bool(cfg.get("use_cache", True)),
    }
    for k, v in sub.items():
        if v is not None:
            opts[k] = v
    return opts


def run_scan(st, roots, cfg):
    try:
        res = st.scanner.scan(
            roots,
            skip_dirs=cfg.get("skip_dirs"),
            min_size=int(cfg.get("min_size", 1024)),
            use_cache=bool(cfg.get("use_cache", True)),
            workers=int(cfg.get("workers", 2)),
            full_verify=bool(cfg.get("full_verify", True)),
            do_dirs=bool(cfg.get("do_dirs", True)),
            dir_min_files=int(cfg.get("dir_min_files", 3)),
            dir_min_bytes=int(cfg.get("dir_min_bytes", 32 * 1024)),
            collect_programs=bool(cfg.get("programs", True)),
            video_opts=_video_opts(cfg),
            skip_app_resources=bool(cfg.get("skip_app_resources", True)),
        )
        out = {
            "stats": res.stats,
            "files": [],
            "dirs": [],
            "progs": res.prog_groups,
            "video": None,
        }
        for g in res.file_groups:
            out["files"].append({
                "key": g["key"], "size": g["size"],
                "size_h": util.human_size(g["size"]),
                "count": len(g["files"]), "kind": g["kind"],
                "danger": g["danger"], "zero": g["zero"],
                "in_prog": g.get("in_prog", ""),
                "reclaim": g["reclaim"],
                "reclaim_h": util.human_size(g["reclaim"]),
                "files": [_file_dict(f) for f in g["files"]],
            })
        for g in res.dir_groups:
            out["dirs"].append({
                "sig": g["sig"], "size": g["size"],
                "size_h": util.human_size(g["size"]),
                "files": g["files"], "copies": g["copies"],
                "covered": g.get("covered", 0),
                "prog": g.get("prog", ""), "is_prog": g.get("is_prog"),
                "is_pkg": g.get("is_pkg"), "danger": g.get("danger"),
                "in_prog": g.get("in_prog", ""),
                "reclaim": g["reclaim"],
                "reclaim_h": util.human_size(g["reclaim"]),
                "dirs": g["dirs"],
            })
        # ---- 视频归集（v2.1）
        # "groups" 是给前端的成品字典；"_groups"/"_analyzer" 等是本进程内的活
        # 对象（预览/执行/深度校验要用），**绝不序列化出去**（ARCH §5.1）。
        # "stats" 直接指向 out["stats"] 同一个 dict：/api/state 与
        # /api/result 因此天然是同一份统计（团队约束）。
        vres = res.video or {}
        out["video"] = {
            "groups": list(vres.get("groups") or []),
            "multi_main": list(vres.get("multi_main") or []),
            "_groups": list(vres.get("_groups") or []),
            "_analyzer": vres.get("_analyzer"),
            "_dir_groups": res.dir_groups,
            "_file_groups": res.file_groups,
            "stats": out["stats"],
        }
        with st.lock:
            st.result = out
            st.result_seq += 1
        st.log("完成：文件 %d 组 / 目录 %d 组 / 程序 %d 组 / 视频 %d 组"
               % (len(out["files"]), len(out["dirs"]), len(out["progs"]),
                  len((out.get("video") or {}).get("groups") or [])))
    except Exception:
        st.log("扫描出错：\n" + traceback.format_exc())
    finally:
        st.busy = False


def start_scan(st, roots, cfg):
    with st.lock:
        if st.busy:
            return False, "正在扫描中"
        st.busy = True
        st.roots = roots
        st.last_cfg = cfg
        st.result = {"files": [], "dirs": [], "progs": [], "video": None,
                     "stats": {}}
        st.video_plans = {}
    st.scanner.reset()
    t = threading.Thread(target=run_scan, args=(st, roots, cfg))
    t.daemon = True
    t.start()
    st.thread = t
    return True, "已开始"


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "FileDedupe/2.3"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    # -------------------------------------------------------- GET

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        p = u.path
        st = get_state()
        try:
            if p in ("/", "/index.html"):
                path = _ui_path()
                with open(path, "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
                return
            if p == "/api/drives":
                self._json({"drives": util.list_drives(),
                            "data_dir": st.data_dir})
                return
            if p == "/api/state":
                with st.lock:
                    busy = st.busy
                    prog = dict(st.scanner.progress)
                    # 与 /api/result 取的是同一个 stats 对象（同一个 dict）
                    stats = st.result.get("stats", {})
                    n = {k: len(st.result.get(k, []))
                         for k in ("files", "dirs", "progs")}
                    n["videos"] = len(
                        (st.result.get("video") or {}).get("groups") or [])
                    seq = st.result_seq
                self._json({"busy": busy, "progress": prog, "stats": stats,
                            "counts": n, "logs": st.logs[-40:], "seq": seq,
                            "db": st.lib.stats(), "db_path": st.db_path})
                return
            if p == "/api/result":
                kind = (q.get("kind") or ["files"])[0]
                extra = {}
                with st.lock:
                    if kind == "videos":
                        # 只取成品字典列表；_groups/_analyzer 留在进程里
                        v = st.result.get("video") or {}
                        data = list(v.get("groups") or [])
                        extra["multi_main"] = list(v.get("multi_main") or [])
                    else:
                        data = st.result.get(kind, [])
                    stats = st.result.get("stats", {})
                if kind == "videos":
                    extra["noref_groups"] = int(
                        stats.get("video_groups_noref") or 0)
                    # v2.2 S3：只读提示是**独立指标**，界面单独一位展示，
                    # 绝不并入 reclaim_video（颜色是承诺）。
                    extra["readonly_groups"] = int(
                        stats.get("video_readonly_groups") or 0)
                    extra["readonly_bytes"] = int(
                        stats.get("video_readonly_bytes") or 0)
                body = {"kind": kind, "items": data, "stats": stats}
                body.update(extra)
                self._json(body)
                return
            if p == "/api/dirfiles":
                d = (q.get("path") or [""])[0]
                self._json(self._dir_files(st, d))
                return
            if p == "/api/actions":
                self._json({"items": st.lib.recent_actions(300)})
                return
            if p == "/api/open":
                d = (q.get("path") or [""])[0]
                self._json(self._reveal(d))
                return
            self._json({"error": "not found"}, 404)
        except Exception:
            self._json({"error": traceback.format_exc()}, 500)

    def _dir_files(self, st, d):
        """展开一个目录的文件明细（用于确认"这个文件夹里到底是什么"）。"""
        out = []
        if not d or not os.path.isdir(util.long_path(d)):
            return {"items": [], "error": "目录不存在"}
        try:
            with os.scandir(util.long_path(d)) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            out.append({"name": e.name, "is_dir": True,
                                        "size": 0})
                        else:
                            s = e.stat(follow_symlinks=False)
                            out.append({"name": e.name, "is_dir": False,
                                        "size": s.st_size})
                    except OSError:
                        continue
        except OSError as e:
            return {"items": [], "error": str(e)}
        out.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
        return {"items": out[:500], "path": d}

    def _reveal(self, d):
        if not d:
            return {"ok": False}
        try:
            import subprocess
            d = os.path.abspath(d)
            if os.path.isdir(util.long_path(d)):
                subprocess.Popen(["explorer", util.strip_long(d)])
            else:
                subprocess.Popen(["explorer", "/select,", util.strip_long(d)])
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # -------------------------------------------------------- POST

    def do_POST(self):
        u = urlparse(self.path)
        p = u.path
        st = get_state()
        body = self._body()
        try:
            if p == "/api/scan":
                roots = util.normalize_roots(body.get("roots") or [])
                if not roots:
                    self._json({"ok": False, "error": "没有选择目录"}, 400)
                    return
                ok, msg = start_scan(st, roots, body.get("cfg") or {})
                self._json({"ok": ok, "msg": msg})
                return
            if p == "/api/stop":
                st.scanner.stop()
                self._json({"ok": True})
                return
            if p == "/api/execute":
                r = self._execute(st, body)
                if isinstance(r, tuple):
                    self._json(r[0], r[1])
                else:
                    self._json(r)
                return
            if p == "/api/video/preview":
                self._json(*_split(video_preview(st, body)))
                return
            if p == "/api/video/execute":
                self._json(*_split(video_execute(st, body)))
                return
            if p == "/api/video/deep_verify":
                self._json(*_split(video_deep_verify(st, body)))
                return
            if p == "/api/video/export":
                self._json(*_split(video_export(st, body)))
                return
            if p == "/api/clear_actions":
                st.lib.clear_actions()
                self._json({"ok": True})
                return
            if p == "/api/shutdown":
                self._json({"ok": True})
                threading.Thread(target=self.server.shutdown,
                                 daemon=True).start()
                return
            self._json({"error": "not found"}, 404)
        except Exception:
            self._json({"error": traceback.format_exc()}, 500)

    def _execute(self, st, body):
        kind = body.get("kind", "files")
        # ---- 坑 2（双端防御之一）：视频组绝不能落到这里。
        # 下面的 else 分支会把任何未知 kind 当"文件组"处理，走 v2.0 的
        # _pick_keeper（按路径/时间留一份删其余）—— 对视频而言等于可能删掉
        # 完整版、留下未完整版。服务端这一道不能省。
        if kind == "videos":
            return ({"ok": False, "error": "视频归集需走 /api/video/execute"
                                           "（此处会按“留一份删其余”处理主视频，"
                                           "已阻止）"}, 400)
        idxs = body.get("indexes") or []
        mode = body.get("mode", "keep_newest")
        dry = bool(body.get("dry_run", True))
        with st.lock:
            items = st.result.get(kind, [])
            # 先整理成引擎要的结构
            if kind == "dirs":
                groups = []
                for i in idxs:
                    if 0 <= i < len(items):
                        g = items[i]
                        groups.append({
                            "sig": g["sig"],
                            "dirs": [{"path": d["path"], "size": d["size"]}
                                     for d in g["dirs"]],
                        })
                k = "dir"
            elif kind == "progs":
                # 程序组 = 同一程序的多个安装目录。
                # 关键：只处理「内容完全相同」的那几份 —— 同一程序的不同版本
                # 各自有价值，绝不能因为"同名"就删掉另一版本。
                groups = []
                for i in idxs:
                    if not (0 <= i < len(items)):
                        continue
                    g = items[i]
                    sizes = {it["dir"]: it.get("size", 0)
                             for it in g.get("items", [])}
                    sets = [s for s in (g.get("identical_sets") or [])
                            if len(s) >= 2]
                    if sets:
                        for s in sets:
                            groups.append({
                                "sig": g.get("key", ""),
                                "dirs": [{"path": p, "size": sizes.get(p, 0)}
                                         for p in s],
                            })
                    else:
                        # 一份都不完全相同：按用户意愿整组处理（会有明确提示）
                        groups.append({
                            "sig": g.get("key", ""),
                            "dirs": [{"path": it["dir"],
                                      "size": it.get("size", 0)}
                                     for it in g.get("items", [])],
                        })
                k = "dir"
            else:
                groups = []
                for i in idxs:
                    if 0 <= i < len(items):
                        g = items[i]
                        groups.append({
                            "key": g["key"],
                            "files": [{"path": f["path"], "size": f["size"],
                                       "mtime": f["mtime"]}
                                      for f in g["files"]],
                        })
                k = "file"
        return st.executor.execute(groups, kind=k, mode=mode, dry_run=dry,
                                   roots=st.roots)


def serve(port=0, data_dir=None):
    global STATE
    if data_dir:
        STATE = AppState(data_dir)
    st = get_state()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.daemon_threads = True
    p = httpd.server_address[1]
    return httpd, "http://127.0.0.1:%d/" % p

# ================================================================ 视频归集路由
# 五个入口：/api/result?kind=videos、/api/video/preview、/api/video/execute、
# /api/video/deep_verify、/api/video/export（契约见 ARCH §5.1~§5.5）。
#
# 三条铁律：
#   1. preview / execute 都必须**自己重跑** I1（保留不变量），不信任前端传的
#      plan —— 前端可以改请求体，服务端不能跟着删；
#   2. token 一次性、10 分钟有效、最多存 20 条；不匹配/过期/复用一律 403；
#   3. 本文件里**没有** os.remove / os.unlink：删除只在
#      executor.send_to_recycle（回收站）与 Quarantine 里发生（I4）。

VIDEO_TOKEN_TTL = 600          # 10 分钟（ARCH §5.2）
VIDEO_PLAN_MAX = 20            # 最多保留 20 条计划（防内存泄漏）
VIDEO_ACTIONS = ("clean_incomplete", "clean_ads", "clean_folder",
                 "export_only")
VIDEO_ACTION_TEXT = {"clean_incomplete": "清理未完整",
                     "clean_ads": "清理广告",
                     "clean_folder": "清理文件夹",
                     "export_only": "仅导出清单"}


def _split(r):
    """把 (body, code) 或 body 统一成二元组（路由里 `self._json(*_split(x))`）。"""
    if isinstance(r, tuple):
        return r[0], (r[1] if len(r) > 1 else 200)
    return r, 200


def _vlib():
    """延迟导入 videos：启动期不加载整条视频链，也避开任何导入环。"""
    from . import videos
    return videos


def _vres(st):
    """取视频结果容器（缺省给空壳，任何字段都不会 KeyError）。"""
    v = st.result.get("video")
    if not isinstance(v, dict):
        v = {"groups": [], "stats": {}, "_groups": [], "_analyzer": None,
             "_dir_groups": None, "_file_groups": None, "multi_main": []}
        st.result["video"] = v
    for k, d in (("groups", []), ("_groups", []), ("multi_main", [])):
        if v.get(k) is None:
            v[k] = d
    return v


def _vgroup(v, gid):
    for g in v.get("_groups") or []:
        if getattr(g, "id", "") == gid:
            return g
    return None


def _vprune_plans(st):
    """清掉过期计划，并压到上限以内（最老的先走）。"""
    now = time.time()
    for k in [k for k, rec in st.video_plans.items()
              if now - float(rec.get("ts") or 0) > VIDEO_TOKEN_TTL]:
        st.video_plans.pop(k, None)
    while len(st.video_plans) > VIDEO_PLAN_MAX:
        oldest = sorted(st.video_plans.items(),
                        key=lambda kv: float(kv[1].get("ts") or 0))[0][0]
        st.video_plans.pop(oldest, None)


def _vnext_plan_id(st):
    st.video_plan_seq += 1
    return "vp%d" % st.video_plan_seq


def _vprune_parts(groups):
    """执行后把已经不存在的份/广告摘掉，同时剪断指向它们的对象引用。"""
    alive = []
    for g in groups:
        g.parts = [p for p in g.parts
                   if os.path.exists(util.long_path(p.main.path))]
        g.overflow = [p for p in g.overflow
                      if os.path.exists(util.long_path(p.main.path))]
        keep = set(id(p) for p in list(g.parts) + list(g.overflow))
        for p in g.parts:
            p.ads = [a for a in p.ads
                     if os.path.exists(util.long_path(a["path"]))]
            p.same_as = [q for q in p.same_as if id(q) in keep]
            p.is_prefix_of = [q for q in p.is_prefix_of if id(q) in keep]
            p.contains = [q for q in p.contains if id(q) in keep]
            p.capped_with = [q for q in p.capped_with if id(q) in keep]
            p.capped = bool(p.capped and p.capped_with)
        if g.parts or g.overflow:
            alive.append(g)
    return alive


def _vrefresh(st, v, prune=False):
    """重算派生字段并刷新前端可见数据（只重算，不重新读盘比对）。"""
    groups = list(v.get("_groups") or [])
    if prune:
        groups = _vprune_parts(groups)
    ana = v.get("_analyzer")
    if ana is not None:
        try:
            groups = ana.recompute(groups, st.roots, v.get("_dir_groups"),
                                   v.get("_file_groups"))
            st.result["stats"].update(ana.stats or {})
        except Exception:
            st.log("视频归集重算失败：\n" + traceback.format_exc())
    v["_groups"] = list(groups)
    v["groups"] = [g.to_dict() for g in groups]
    v["stats"] = st.result["stats"]
    st.result_seq += 1
    return list(groups)


def _vcheck_units(units, roots):
    """保底检查：逐单元过一遍 video_guard 的前置项（盘根/系统/诱饵/网络）。"""
    from .executor import video_guard
    bad = 0
    for u in units or []:
        ok, _why = video_guard(u, roots, (), "")
        if not ok:
            bad += 1
    return bad


def video_preview(st, body):
    """POST /api/video/preview —— 干跑，不碰任何文件（ARCH §5.2）。"""
    V = _vlib()
    action = (body.get("action") or "").strip() or "export_only"
    if action not in VIDEO_ACTIONS:
        return {"ok": False, "error": "未知动作：%s" % action}, 400
    gids = [str(x) for x in (body.get("groups") or []) if x]
    one = body.get("group_id")
    if one and str(one) not in gids:
        gids.append(str(one))
    if not gids:
        return {"ok": False, "error": "没有选择视频组"}, 400

    sel_ids = body.get("selections") or None
    ad_sel = body.get("ad_selections") or None
    folder_sel = body.get("folders") or None

    with st.lock:
        _vprune_plans(st)
        v = _vres(st)
        groups = []
        for gid in gids:
            g = _vgroup(v, gid)
            if g is None:
                return ({"ok": False,
                         "error": "视频组 %s 已失效（可能已重新扫描），"
                                  "请刷新后重试" % gid}, 400)
            groups.append(g)

        # ---- 前端不得绕过服务端的"可处置"判定
        for g in groups:
            if not sel_ids:
                continue
            byid = {p.id: p for p in g.parts}
            for pid in sel_ids:
                p = byid.get(pid)
                if p is None:
                    continue
                if not p.selectable:
                    return ({"ok": False,
                             "error": "「%s」当前不满足可处置条件：%s"
                                      % (p.name(), p.status_text)}, 400)

        # ---- 动作前置条件（动作 C 不满足要 400，而不是给个空计划）
        for g in groups:
            act_state = (g.actions or {}).get(action) or {}
            if action != "export_only" and not act_state.get("enabled", True):
                return ({"ok": False,
                         "error": "动作「%s」前置条件不满足：%s"
                                  % (VIDEO_ACTION_TEXT.get(action, action),
                                     act_state.get("reason") or "不满足条件")},
                        400)

        plan_id = _vnext_plan_id(st)
        token = "%s-%04x" % (plan_id, int(time.time() * 997) & 0xFFFF)
        plans = []
        items = []
        skipped = []
        for g in groups:
            sel = ad_sel if action == "clean_ads" and ad_sel else sel_ids
            plan = V.build_plan(g, action, sel, st.roots, plan_id, token)
            units = list(plan.units)
            if action == "clean_folder" and folder_sel:
                keep = set(util.norm_key(d) for d in folder_sel)
                units = [u for u in units
                         if util.norm_key(u.get("path", "")) in keep]
            plan.units = units
            plan.bytes = sum(int(u.get("size") or 0) for u in units)
            plans.append({"group_id": g.id, "plan": plan})
            for u in units:
                items.append({
                    "group_id": g.id, "title": g.title,
                    "kind": u.get("kind", "file"),
                    "path": u.get("path", ""),
                    "size": int(u.get("size") or 0),
                    "size_h": util.human_size(int(u.get("size") or 0)),
                    "reason": u.get("reason", ""),
                    "part_id": u.get("part_id", ""),
                })
            for s in plan.skipped:
                skipped.append({"group_id": g.id, "path": s.get("path", ""),
                                "reason": s.get("reason", "")})

        all_units = [u for it in plans for u in it["plan"].units]
        total = sum(int(u.get("size") or 0) for u in all_units)
        keep_ok = all(bool(it["plan"].ok) for it in plans)
        floor_bad = _vcheck_units(all_units, st.roots)
        over_cap = sum(1 for g in groups for p in g.parts if p.capped)

        st.video_plans[plan_id] = {"ts": time.time(), "token": token,
                                  "action": action, "plans": plans,
                                  "used": False}
        _vprune_plans(st)

    checks = {"keep_ok": bool(keep_ok), "floor_ok": floor_bad == 0,
              "over_cap": over_cap > 0}
    detail = [
        {"code": "KEEP", "ok": bool(keep_ok),
         "text": "保留检查：每组处置后仍保留至少 1 份主视频"},
        {"code": "BAIT", "ok": floor_bad == 0,
         "text": "保底检查：无 !!! 诱饵 / 无系统目录 / 无盘根 / 无网络位置"
                 if floor_bad == 0 else
                 "保底检查：%d 个单元命中保护规则，执行时会被拒绝" % floor_bad},
        {"code": "CAP", "ok": over_cap == 0,
         "text": "比对上限检查：本批没有超出上限的份" if over_cap == 0 else
                 "%d 份只做了片段核对（超出比对上限），建议先做深度校验"
                 % over_cap},
    ]
    return {"ok": True, "plan_id": plan_id, "token": token,
            "groups": len(plans), "units": len(all_units),
            "bytes": total, "bytes_h": util.human_size(total),
            "items": items, "skipped": skipped,
            "checks": checks, "checks_detail": detail,
            "dry_run": True, "expires_in": VIDEO_TOKEN_TTL,
            "action": action}, 200


def video_execute(st, body):
    """POST /api/video/execute —— 凭 token 执行（ARCH §5.3）。

    执行顺序：token 校验 → 重跑 I1 → 逐单元 video_guard → 回收站。
    I1 不过直接 400，**一个文件也不动**。
    """
    V = _vlib()
    plan_id = str(body.get("plan_id") or "")
    token = str(body.get("token") or "")
    dry = bool(body.get("dry_run", True))       # 缺省干跑：宁可少删，不可误删

    with st.lock:
        _vprune_plans(st)
        rec = st.video_plans.get(plan_id)
        if not rec:
            return ({"ok": False, "error": "预览凭证无效或已过期（10 分钟），"
                                           "请重新预览后再执行"}, 403)
        if rec.get("used"):
            return ({"ok": False, "error": "该预览凭证已用过（一次性），"
                                           "请重新预览"}, 403)
        if token != rec.get("token"):
            return ({"ok": False, "error": "预览凭证不匹配，请重新预览"}, 403)
        if time.time() - float(rec.get("ts") or 0) > VIDEO_TOKEN_TTL:
            st.video_plans.pop(plan_id, None)
            return ({"ok": False, "error": "预览凭证已过期（10 分钟），"
                                           "请重新预览"}, 403)

        v = _vres(st)
        pairs = []
        for it in rec.get("plans") or []:
            g = _vgroup(v, it["group_id"])
            if g is None:
                return ({"ok": False, "error": "视频组 %s 已失效（可能已重新"
                                               "扫描），请刷新后重新预览"
                                               % it["group_id"]}, 400)
            pairs.append((g, it["plan"]))

        # ---- I1 服务端重跑：keeper 重算，再看会不会删掉最后一份主视频
        for g, plan in pairs:
            keeper = V._keeper_obj(g)
            g.keeper_id = keeper.id if keeper is not None else None
            ok_i, why_i = V.assert_keep_invariant(g, plan.units)
            if not ok_i:
                return ({"ok": False, "results": [],
                         "error": "保留检查未通过：%s（本次一个文件也没有动）"
                                  % why_i}, 400)

        rec["used"] = True       # 无论成败都作废：一次性

    agg = {"ok": True, "groups": len(pairs), "units": 0, "reclaimed": 0,
           "dry_run": dry, "results": [], "skipped": [], "failed": [],
           "blocked": [], "invariant": {"checked": 0, "violated": 0},
           "action": rec.get("action"), "plan_id": plan_id}
    for g, plan in pairs:
        try:
            r = st.executor.execute_video_plan(plan, dry_run=dry,
                                               roots=st.roots, group=g)
        except Exception:
            r = {"ok": False, "results": [], "skipped": [],
                 "failed": [{"path": "", "reason": traceback.format_exc()}],
                 "reclaimed": 0, "units": 0,
                 "invariant": {"checked": 0, "violated": 0}}
        agg["units"] += int(r.get("units") or 0)
        agg["reclaimed"] += int(r.get("reclaimed") or 0)
        agg["invariant"]["checked"] += int(
            (r.get("invariant") or {}).get("checked") or 0)
        agg["invariant"]["violated"] += int(
            (r.get("invariant") or {}).get("violated") or 0)
        for s in r.get("skipped") or []:
            agg["skipped"].append(dict(s, group_id=g.id))
        for s in r.get("failed") or []:
            agg["failed"].append(dict(s, group_id=g.id))
        for a in r.get("results") or []:
            if a.get("result") == "blocked":
                agg["blocked"].append({"src": a.get("src", ""),
                                       "reason": a.get("detail", ""),
                                       "group_id": g.id})
        if not r.get("ok", True):
            agg["ok"] = False
        agg["results"].append({
            "group_id": g.id, "title": g.title,
            "keeper": (g.keeper_id or ""),
            "actions": list(r.get("results") or []),
            "reclaimed": int(r.get("reclaimed") or 0),
            "reclaimed_h": util.human_size(int(r.get("reclaimed") or 0)),
        })

    if not dry:
        with st.lock:
            _vrefresh(st, _vres(st), prune=True)
        st.log("视频处置：%d 组 / %d 个单元 / 回收 %s"
               % (agg["groups"], agg["units"],
                  util.human_size(agg["reclaimed"])))
    return agg, 200


def video_deep_verify(st, body):
    """POST /api/video/deep_verify —— 只读补核（ARCH §5.4）。

    做两件事（全部只读，不删不改）：
      1. 同尺寸、头尾一致的份补中段抽样 —— 不一致就拆出本组转「无参照」；
      2. 只有抽样证据的份补逐字节核对 —— 一致升级为「逐字节已证」，写入
         前缀缓存（R1），下次扫描不再重读这段字节。
    """
    V = _vlib()
    gids = [str(x) for x in (body.get("groups") or []) if x]
    full = bool(body.get("full_hash", False))
    if st.busy:
        return {"ok": False, "error": "正在扫描，请扫描结束后再做深度校验"}, 409

    with st.lock:
        v = _vres(st)
        groups = []
        for gid in gids or [g.id for g in (v.get("_groups") or [])]:
            g = _vgroup(v, gid)
            if g is not None:
                groups.append(g)
        if not groups:
            return {"ok": False, "error": "没有可校验的视频组"}, 400
        ana = v.get("_analyzer")
        cap = int(ana.cfg.get("cmp_cap") or 8 * 1024 ** 3) if ana else \
            8 * 1024 ** 3
        secs = int(ana.cfg.get("cmp_seconds") or 90) if ana else 90

    reports = []
    extra = []
    for g in groups:
        try:
            rep, new_groups = V.deep_verify_group(
                g, lib=st.lib, log=st.log, stop=st.scanner._stop,
                roots=st.roots, cap_bytes=cap, seconds=secs, full_hash=full)
        except Exception:
            st.log("深度校验失败：\n" + traceback.format_exc())
            reports.append({"group_id": getattr(g, "id", ""), "error":
                            "校验过程出错，已跳过该组"})
            continue
        reports.append(rep)
        extra.extend(new_groups)
    try:
        st.lib.commit()
    except Exception:
        pass

    with st.lock:
        v = _vres(st)
        merged = list(v.get("_groups") or []) + extra
        v["_groups"] = merged
        groups2 = _vrefresh(st, v, prune=False)
    st.log("深度校验：%d 组 / 读盘 %s / 用时 %.1fs"
           % (len(reports),
              util.human_size(sum(int(r.get("bytes_read") or 0)
                                  for r in reports)),
              sum(float(r.get("seconds") or 0) for r in reports)))
    return {"ok": True, "groups": reports,
            "items": [g.to_dict() for g in groups2],
            "stats": st.result["stats"],
            "multi_main": list(v.get("multi_main") or [])}, 200


def _vsuggest(gd):
    """从组的 4 个动作状态里挑一条"建议动作"文案（导出用）。

    v2.2 S3：只读组的三个删除动作全部禁用，所以这里**不能**落到
    「仅导出清单」就完事 —— 用户要的是"那我自己该怎么办"，答案写死成
    「手动确认后自行处理」。
    """
    if gd.get("readonly"):
        return "手动确认后自行处理"
    acts = gd.get("actions") or {}
    for a in ("clean_incomplete", "clean_ads", "clean_folder"):
        stt = acts.get(a) or {}
        if stt.get("enabled") and int(stt.get("units") or 0) > 0:
            return VIDEO_ACTION_TEXT.get(a, a)
    return VIDEO_ACTION_TEXT["export_only"]


def _vpart_reclaim(gd, p):
    """这一份"如果被处置"能省多少字节（导出列 `可回收(字节)` 用）。

    口径 = 组的 reclaim 口径（可勾选 且 非 keeper 的份占用之和），摊到份级，
    这样 Excel 里对整列 SUM 就等于组级可回收，不会因为"组级数字重复写在每行"
    被放大 N 倍。只读组、keeper、不可勾选的份一律 0 —— 也就没有 `—`，
    Excel 求和不会因为文本格断掉。
    """
    if gd.get("readonly"):
        return 0
    if p.get("keeper") or not p.get("selectable"):
        return 0
    return int(p.get("occupied") or p.get("size") or 0)


def _vexport_rows(items):
    """把 VideoGroupDict 摊平成导出行（列序与 ARCH §5.5 + v2.2 增列一致）。"""
    rows = []
    for gd in items:
        ask = _vsuggest(gd)
        gtype = "只读" if gd.get("readonly") else "可处置"
        parts = list(gd.get("parts") or []) + list(gd.get("overflow_parts") or [])
        if not parts:
            rows.append([gd.get("id", ""), "", "", "", "", "", 0, 0, 0, 0,
                         gtype, ask])
            continue
        for p in parts:
            ev = "；".join((e or {}).get("text", "")
                           for e in (p.get("evidence") or []))
            rows.append([gd.get("id", ""), p.get("name", ""), p.get("path", ""),
                         p.get("drive", ""), p.get("status_text", ""), ev,
                         int(p.get("size") or 0), int(p.get("ads_count") or 0),
                         int(p.get("ads_bytes") or 0),
                         _vpart_reclaim(gd, p), gtype, ask])
    return rows


def video_export(st, body):
    """POST /api/video/export —— 导出清单到数据目录（不删任何文件，§5.5）。"""
    fmt = (body.get("format") or "csv").lower()
    if fmt not in ("csv", "txt"):
        fmt = "csv"
    gids = [str(x) for x in (body.get("groups") or []) if x]
    with st.lock:
        v = _vres(st)
        items = list(v.get("groups") or [])
        stats = st.result["stats"]
    if gids and not body.get("all"):
        keep = set(gids)
        items = [g for g in items if g.get("id") in keep]
    if not items:
        return {"ok": False, "error": "没有可导出的视频组"}, 400

    head = ["组号", "主文件名", "路径", "盘符", "完整度", "证据",
            "体积(字节)", "广告数", "广告体积(字节)", "可回收(字节)",
            "组类型", "建议动作"]
    rows = _vexport_rows(items)
    out_dir = os.path.join(st.data_dir, "exports")
    os.makedirs(out_dir, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M")
    name = "视频归集_%s.%s" % (stamp, fmt)
    path = os.path.join(out_dir, name)
    n = 1
    while os.path.exists(path):
        name = "视频归集_%s_%d.%s" % (stamp, n, fmt)
        path = os.path.join(out_dir, name)
        n += 1
    try:
        if fmt == "csv":
            import csv
            # UTF-8 BOM：不然 Excel 打开中文全是乱码（PRD P1-2）
            with open(path, "w", encoding="utf-8-sig", newline="") as f:
                wr = csv.writer(f)
                wr.writerow(head)
                for r in rows:
                    wr.writerow(r)
        else:
            lines = ["\t".join(head)]
            for r in rows:
                lines.append("\t".join(str(x) for x in r))
            with open(path, "w", encoding="utf-8-sig") as f:
                f.write("\r\n".join(lines))
    except Exception as e:
        return {"ok": False, "error": "写入失败：%s" % e}, 500
    st.log("视频清单导出：%s（%d 行）" % (path, len(rows)))
    return {"ok": True, "path": path, "rows": len(rows), "format": fmt,
            "groups": len(items),
            "reclaim_h": util.human_size(
                int(stats.get("reclaim_video") or 0))}, 200
