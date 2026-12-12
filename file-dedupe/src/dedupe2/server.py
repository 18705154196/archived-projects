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
        self.refresh_running = False
        self.refresh_prog = {"done": 0, "total": 0}
        self.refresh_last = None
        # v2.10：执行阶段与「执行后同步」都带上进度。
        # 以前 /api/execute 在请求线程里同步跑完"删文件 + 同步结果集"，
        # 全选 5.7 万组时同步那段（每条路径全表扫 80 万行）能卡 40 分钟，
        # 页面既看不到进度、也拿不到 /api/state —— 现象就是"点了没反应"。
        self.exec_prog = {"running": False, "done": 0, "total": 0,
                          "groups": 0, "deleted": 0, "failed": 0}
        self.sync_running = False
        self.sync_prog = {"done": 0, "total": 0, "stage": ""}
        self.sync_last = None
        self.result = {"files": [], "dirs": [], "progs": [], "video": None,
                       "stats": {}}
        self.roots = []
        self.last_cfg = {}
        self.close_req = False
        self.result_seq = 0
        self.rb_cache = None     # 「用扫描记录重算」的可用性（启动时算一次）
        # v2.1 两段式处置：preview 发 token → execute 凭 token 执行（ARCH §5.2/5.3）
        self.video_plans = {}       # plan_id -> {ts, token, action, plans, used}
        self.video_plan_seq = 0

    def log(self, msg):
        line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
        self.logs.append(line)
        if len(self.logs) > 400:
            self.logs = self.logs[-400:]
        # 写控制台只是"顺便"。--windowed 包里 stdout 可能不存在；
        # 从管道启动时管道一关就抛 OSError(22) —— 这些都**不能**中断扫描，
        # 实测过一次：管道关闭把重算整段掀翻（日志报 "视频归集失败"）。
        try:
            print(line, flush=True)
        except Exception:
            pass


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
        "prog": getattr(f, "prog", "") or "",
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
        _pack_result(st, res)
    except Exception:
        st.log("扫描出错：\n" + traceback.format_exc())
    finally:
        st.busy = False
        st.rb_cache = None      # 目录名册/指纹刚变过，重算可用性要重查


def _pack_result(st, res):
    """把 ScanResult 摊成前端要的结构（扫描与重算共用）。"""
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
            # v2.8：程序内重复从「重复文件」页移到「程序安装」页，
            # 前端按这两个字段分三档（混合 / 同程序内 / 跨程序）。
            "prog_names": list(g.get("prog_names") or []),
            "prog_all": bool(g.get("prog_all")),
            # v2.6：建议保留的那一份（智能规则）；前端据它显示"保留"标记，
            # 用户可在界面上改选，改选结果随执行请求回传给后端。
            "keeper": g.get("keeper", ""),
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


def start_scan(st, roots, cfg):
    if getattr(st, "sync_running", False):
        return False, "上一次执行正在同步结果集，等它结束（几秒）再扫描"
    with st.lock:
        if st.busy:
            return False, "正在扫描中"
        st.busy = True
        st.roots = roots
        st.last_cfg = cfg
        st.result = {"files": [], "dirs": [], "progs": [], "video": None,
                     "stats": {}}
        st.video_plans = {}
    # v2.4：记下这次的扫描范围。换版后靠它"用扫描记录重算"，不用重扫两小时。
    try:
        st.lib.set_meta("last_roots", json.dumps(roots, ensure_ascii=False))
        st.lib.set_meta("last_cfg", json.dumps(cfg, ensure_ascii=False))
        st.lib.set_meta("last_scan_ts", str(int(time.time())))
        st.lib.commit()
    except Exception:
        pass
    st.scanner.reset()
    t = threading.Thread(target=run_scan, args=(st, roots, cfg))
    t.daemon = True
    t.start()
    st.thread = t
    return True, "已开始"


def rebuild_info(st):
    """「能不能用上次的扫描记录重算」的判据。

    全盘扫描在 4TB 机械盘上要两个多小时。改了一版识别规则就让用户重扫，
    没人受得了 —— 指纹已经落库，目录名册也在，重算只要几十秒。
    """
    if st.rb_cache is not None:
        return st.rb_cache
    info = {"ok": False, "roots": [], "ts": "", "files": 0, "dirs": 0,
            "dirs_exact": False}
    try:
        raw = st.lib.get_meta("last_roots")
        roots = json.loads(raw) if raw else []
        if not isinstance(roots, list):
            roots = []
        db = st.lib.stats()
        ts = st.lib.get_meta("last_scan_ts")
        if not roots:
            # v2.3 及更早的库没记扫描范围（那时还没有重算这条路）。
            # 按库里涉及的盘符推断一个等价范围 —— 用户换版本上来就能直接用，
            # 不用为了"能重算"先白扫一遍。范围会原样显示在确认框里。
            vols = st.lib.all_volumes()
            roots = [v["drive"] + "\\" for v in vols if v.get("drive")]
            if roots:
                info["inferred"] = True
        info.update({
            "roots": roots,
            "ts": util.human_time(float(ts)) if ts else "",
            "files": int(db.get("files") or 0),
            "dirs": int(st.lib.dir_count()),
        })
        info["dirs_exact"] = info["dirs"] > 0
        info["ok"] = bool(roots) and info["files"] > 0
        if info.get("inferred"):
            info["note"] = ("旧版库没记扫描范围，按库里涉及的盘符推断：%s"
                            % "、".join(roots))
        elif not info["dirs_exact"]:
            # v2.3 的库没有目录名册：能重算，但空目录信息缺失，
            # 「重复文件夹」会比实扫略多。第一次新扫描后自动补齐。
            info["note"] = "这个库里没有目录名册（旧版扫描留下的），文件夹判定会略宽"
    except Exception:
        pass
    st.rb_cache = info
    return info


def run_rebuild(st, cfg):
    try:
        roots = list(rebuild_info(st).get("roots") or [])
        st.log("用扫描记录重算（不读盘）：%d 个根" % len(roots))
        # v2.5：视频归集也进重算 —— 强制 no_io，只用库内已核对的记录离线
        # 分组；库里没核过的视频保持"未核对"（进无参照），绝不读盘。
        vopts = _video_opts(cfg)
        vopts["no_io"] = True
        res = st.scanner.rebuild(
            roots=roots,
            min_size=int(cfg.get("min_size", 1024)),
            do_dirs=bool(cfg.get("do_dirs", True)),
            dir_min_files=int(cfg.get("dir_min_files", 3)),
            dir_min_bytes=int(cfg.get("dir_min_bytes", 32 * 1024)),
            collect_programs=bool(cfg.get("programs", True)),
            skip_app_resources=bool(cfg.get("skip_app_resources", True)),
            video_opts=vopts,
        )
        _pack_result(st, res)
    except Exception:
        st.log("重算出错：\n" + traceback.format_exc())
    finally:
        st.busy = False


def start_rebuild(st, cfg):
    if getattr(st, "sync_running", False):
        return False, "上一次执行正在同步结果集，等它结束（几秒）再重算"
    with st.lock:
        if st.busy:
            return False, "正在扫描中"
        info = rebuild_info(st)
        if not info.get("ok"):
            return False, "库里没有可重算的扫描记录"
        st.busy = True
        st.roots = list(info.get("roots") or [])
        st.last_cfg = cfg
        st.result = {"files": [], "dirs": [], "progs": [], "video": None,
                     "stats": {}}
        st.video_plans = {}
    st.scanner.reset()
    t = threading.Thread(target=run_rebuild, args=(st, cfg))
    t.daemon = True
    t.start()
    st.thread = t
    return True, "开始重算"


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "FileDedupe/2.10"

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
                    # v2.8：这些文件组落在程序目录内，界面把它们从「重复文件」
                    # 那一栏摘出去、归到「程序安装」页（用户要求分类处理）
                    n["prog_files"] = int(stats.get("inprog_groups") or 0)
                    n["videos"] = len(
                        (st.result.get("video") or {}).get("groups") or [])
                    seq = st.result_seq
                self._json({"busy": busy, "progress": prog, "stats": stats,
                            "counts": n, "logs": st.logs[-40:], "seq": seq,
                            "db": st.lib.stats(), "db_path": st.db_path,
                            "rebuild": rebuild_info(st),
                            # v2.10：执行 / 执行后同步的进度（全选时唯一能看出
                            # "还在动"的地方）
                            "exec": dict(st.exec_prog),
                            "sync": {"running": st.sync_running,
                                     "stage": st.sync_prog.get("stage", ""),
                                     "done": st.sync_prog.get("done", 0),
                                     "total": st.sync_prog.get("total", 0),
                                     "last": st.sync_last},
                            "refresh": {
                                "running": st.refresh_running,
                                "done": st.refresh_prog.get("done", 0),
                                "total": st.refresh_prog.get("total", 0),
                                "last": st.refresh_last}})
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
            if p == "/api/rebuild":
                ok, msg = start_rebuild(st, body.get("cfg") or {})
                self._json({"ok": ok, "msg": msg})
                return
            if p == "/api/refresh":
                ok, msg = start_refresh(st)
                self._json({"ok": ok, "msg": msg})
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
        if st.busy:
            return ({"ok": False,
                     "error": "正在扫描/重算/刷新核对中，请等它结束再执行"},
                    409)
        if getattr(st, "sync_running", False):
            return ({"ok": False,
                     "error": "上一次执行正在同步结果集（只剩收尾，通常几秒），"
                              "稍等一下再点「执行去重」"}, 409)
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
        mode = body.get("mode") or "keep_smart"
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
                # 程序组 = 同一程序的多个安装位置。
                # 三条硬规则（v2.4）：
                #   1. 只处理「内容完全相同」的那几份 —— 同一程序的不同版本
                #      各自有价值，绝不能因为"同名"就删掉另一版本；
                #   2. 系统组件（Windows 自带 exe 共用同一产品名）一份都不动；
                #   3. 安装包内部的组件不动 —— 删了以后安装包就装不完整了。
                groups = []
                blocked = []
                for i in idxs:
                    if not (0 <= i < len(items)):
                        continue
                    g = items[i]
                    if g.get("kind") == "generic":
                        blocked.append("%s 是系统自带组件，不在清理范围"
                                       % g.get("name", ""))
                        continue
                    if g.get("mirror"):
                        blocked.append("%s 的位置在安装包内部" % g.get("name", ""))
                        continue
                    sizes = {it["dir"]: it.get("size", 0)
                             for it in g.get("items", [])}
                    sets = [s for s in (g.get("identical_sets") or [])
                            if len(s) >= 2]
                    if not sets:
                        if (g.get("identical_all") or []):
                            blocked.append(
                                "%s 里内容相同的那几份是软件自带的运行环境或"
                                "安装包内文件，动了会坏，不在清理范围"
                                % g.get("name", ""))
                        else:
                            blocked.append("%s 的各份内容不一致，不能按同名清理"
                                           % g.get("name", ""))
                        continue
                    for s in sets:
                        groups.append({
                            "sig": g.get("key", ""),
                            "dirs": [{"path": p, "size": sizes.get(p, 0)}
                                     for p in s],
                        })
                if blocked and not groups:
                    return ({"ok": False,
                             "error": "；".join(blocked[:5])}, 400)
                k = "dir"
            else:
                groups = []
                keeps = body.get("keeps") or {}
                for i in idxs:
                    if 0 <= i < len(items):
                        g = items[i]
                        paths = set(f["path"] for f in g["files"])
                        # v2.6：用户在哪份点过「保留」，就留那份；没点则留空，
                        # 由执行层按保留策略（智能/最短/最新/最早）自己挑。
                        kp = keeps.get(g["key"]) or ""
                        if kp not in paths:
                            kp = ""
                        groups.append({
                            "key": g["key"], "keep_path": kp,
                            "files": [{"path": f["path"], "size": f["size"],
                                       "mtime": f["mtime"],
                                       "prog": f.get("prog", "")}
                                      for f in g["files"]],
                        })
                k = "file"
        # v2.10：执行阶段进度（全选 5.7 万组要跑一个多小时，界面得看得见）
        if not isinstance(getattr(st, "exec_prog", None), dict):
            st.exec_prog = {"running": False, "done": 0, "total": 0}

        def _prog(done, total):
            st.exec_prog["done"] = int(done)
            st.exec_prog["total"] = int(total)

        r = st.executor.execute(groups, kind=k, mode=mode, dry_run=dry,
                                roots=st.roots, progress=_prog)
        st.exec_prog["running"] = False
        if not dry:
            ok_n = err_n = 0
            for g in r.get("results") or []:
                for a in g.get("actions") or []:
                    if a.get("result") == "ok":
                        ok_n += 1
                    elif a.get("result") == "error":
                        err_n += 1
            st.log("执行完成：%d 组 / 成功 %d 个 / 失败 %d 个 / 回收 %s"
                   % (len(groups), ok_n, err_n,
                      util.human_size(r.get("reclaimed") or 0)))
            # v2.10：同步丢到后台线程 —— 全选时这一步以前会把请求线程和
            # st.lock 一起占住几十分钟，界面看起来就是卡死。
            if _start_sync(st, kind, idxs, r):
                r["syncing"] = True
        return r


def _norm_lc(p):
    return os.path.normcase(os.path.abspath(p or "")).replace("/", "\\")


def _under_any_dir(lc, dir_keys):
    for d in dir_keys:
        if lc == d or lc.startswith(d + "\\"):
            return True
    return False


def _exists_many(paths, workers=6):
    """并行存在性核对（v2.10）。返回仍然存在的那些路径。

    全选执行后要核对几万组、十几万条路径；单线程逐条 stat 在机械盘上要跑
    十几分钟。路径先排序再分片（磁头单向走），然后多线程跑。
    """
    todo = sorted(p for p in (paths or []) if p)
    if not todo:
        return set()
    alive = set()
    n = max(1, min(int(workers or 1), 8, len(todo)))
    chunk = (len(todo) + n - 1) // n
    blocks = [todo[i:i + chunk] for i in range(0, len(todo), chunk)]
    lock = threading.Lock()

    def sweep(block):
        ok = []
        for p in block:
            try:
                if os.path.exists(util.long_path(p)):
                    ok.append(p)
            except OSError:
                pass
        with lock:
            alive.update(ok)

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=n) as ex:
        list(ex.map(sweep, blocks))
    return alive


def _after_execute(st, kind, idxs, r):
    """执行去重后的结果集同步（v2.5 起；v2.10 重构为"后台跑、不占锁"）。

    v2.10 之前整个函数泡在 st.lock 里跑完：库标记（旧实现每条路径全表扫
    80 万行）+ 逐组 stat。全选 5.7 万组时实测卡了 40 分钟以上，期间
    /api/state、/api/result 全被这把锁挡住 —— 界面停在"执行中"不动，
    用户只看到硬盘不读了、点什么都没反应（2026-12-12 实际撞到）。

    现在四步：
      1. 库标记：不占 st.lock（Library 自带锁），且 mark_missing_paths
         已改单趟 UPDATE；
      2. 存在性核对：并行跑，也不占锁；
      3. 结果集：构造**新列表**再整体替换，中间态界面看不到
         （旧列表在替换前始终完整，不会渲染出"只剩 1 份"的怪组）；
      4. 进度经 st.sync_prog 上报，界面显示"正在同步 X / Y"。
    """
    deleted_files, deleted_dirs = [], []
    for g in r.get("results") or []:
        for a in g.get("actions") or []:
            if a.get("result") != "ok":
                continue
            src = a.get("src") or ""
            if not src:
                continue
            # dirs/progs 组的 quarantine 也是整夹进隔离区
            if a.get("action") == "delete_dir" or (
                    a.get("action") == "quarantine" and kind != "files"):
                deleted_dirs.append(src)
            else:
                deleted_files.append(src)
    if not deleted_files and not deleted_dirs:
        return
    dir_keys = [_norm_lc(d) for d in deleted_dirs]
    prog = getattr(st, "sync_prog", None)
    if not isinstance(prog, dict):
        prog = {"stage": "", "done": 0, "total": 0}
        st.sync_prog = prog

    # ---- ① 库标记
    prog.update({"stage": "标记库内记录", "done": 0, "total": 0})
    try:
        n = 0
        if deleted_files:
            n += st.lib.mark_missing_paths(deleted_files)
        if deleted_dirs:
            n += st.lib.mark_missing_under(deleted_dirs)
            st.lib.remove_dirs(deleted_dirs)
        st.lib.commit()
        if n:
            st.log("执行后同步：库内 %d 条记录标为已消失" % n)
    except Exception:
        st.log("执行后同步：库标记失败\n" + traceback.format_exc())

    # ---- ② 快照结果集，收齐要 stat 的路径
    with st.lock:
        res = st.result or {}
        fitems = list(res.get("files") or [])
        ditems = list(res.get("dirs") or [])
        pitems = list(res.get("progs") or [])
    exec_f = set(i for i in idxs if isinstance(i, int)
                 and 0 <= i < len(fitems)) if kind == "files" else set()
    exec_d = set(i for i in idxs if isinstance(i, int)
                 and 0 <= i < len(ditems)) if kind == "dirs" else set()
    exec_p = set(i for i in idxs if isinstance(i, int)
                 and 0 <= i < len(pitems)) if kind == "progs" else set()
    need = set()
    for i in exec_f:
        for f in fitems[i].get("files") or []:
            need.add(f.get("path") or "")
    for i in exec_d:
        for d in ditems[i].get("dirs") or []:
            need.add(d.get("path") or "")
    for i in exec_p:
        for it in pitems[i].get("items") or []:
            need.add(it.get("dir") or "")
    need.discard("")
    prog.update({"stage": "核对文件是否还在", "done": 0, "total": len(need)})
    alive = _exists_many(need)
    prog["done"] = prog["total"]

    # ---- ③ 内存里构造新列表（旧列表此时仍完整）
    prog["stage"] = "整理结果集"

    def _recount(ng, key, n):
        ng[key] = n
        ng["reclaim"] = int(ng.get("size") or 0) * (n - 1)
        ng["reclaim_h"] = util.human_size(ng["reclaim"])

    out_f = []
    for i, g in enumerate(fitems):
        if i in exec_f:
            fs = [f for f in (g.get("files") or []) if f.get("path") in alive]
            if len(fs) < 2:
                continue            # 不足两份，整组丢弃
            ng = dict(g)
            ng["files"] = fs
            _recount(ng, "count", len(fs))
            out_f.append(ng)
        elif dir_keys:
            fs = [f for f in (g.get("files") or [])
                  if not _under_any_dir(_norm_lc(f.get("path")), dir_keys)]
            if len(fs) < 2:
                continue
            ng = dict(g)
            ng["files"] = fs
            _recount(ng, "count", len(fs))
            out_f.append(ng)
        else:
            out_f.append(g)

    out_d = []
    for i, g in enumerate(ditems):
        if i in exec_d or dir_keys:
            ds = [d for d in (g.get("dirs") or []) if d.get("path") in alive]
            if len(ds) < 2:
                continue
            ng = dict(g)
            ng["dirs"] = ds
            _recount(ng, "copies", len(ds))
            out_d.append(ng)
        else:
            out_d.append(g)

    out_p = []
    for i, g in enumerate(pitems):
        if i in exec_p:
            its = [it for it in (g.get("items") or []) if it.get("dir") in alive]
            if len(its) < 2:
                continue
            alive_d = set(it["dir"] for it in its)
            ng = dict(g)
            ng["items"] = its
            for fld in ("identical_sets", "identical_all"):
                sets = []
                for s in g.get(fld) or []:
                    s2 = [p for p in s if p in alive_d]
                    if len(s2) >= 2:
                        sets.append(s2)
                ng[fld] = sets
            ng["copies"] = len(its)
            rec = 0
            for s in ng["identical_sets"]:
                sizes = sorted((int(it2.get("size") or 0) for it2 in its
                                if it2.get("dir") in set(s)), reverse=True)
                rec += sum(sizes[1:])
            ng["reclaim"] = rec
            out_p.append(ng)
        else:
            out_p.append(g)

    # ---- ④ 落回结果集（持锁，秒级）+ 视频组联动剪枝
    prog["stage"] = "更新结果集"
    with st.lock:
        res = st.result or {}
        v = res.get("video")
        if dir_keys and isinstance(v, dict) and (v.get("_groups") or
                                                 v.get("groups")):
            try:
                _vrefresh(st, v, prune=True)
            except Exception:
                st.log("执行后同步：视频组剪枝失败\n" + traceback.format_exc())
        res["files"] = out_f
        res["dirs"] = out_d
        res["progs"] = out_p
        stats = res.get("stats") or {}
        stats["file_groups"] = len(out_f)
        stats["reclaim_files"] = sum(int(g["reclaim"]) for g in out_f)
        # v2.8：程序目录内的重复单列合计（界面把它从「重复文件」那一格减出来，
        # 归到「程序安装」页显示）
        _ip = [g for g in out_f if g.get("in_prog")]
        stats["inprog_groups"] = len(_ip)
        stats["reclaim_inprog"] = sum(int(g["reclaim"]) for g in _ip)
        stats["dir_groups"] = len(out_d)
        stats["reclaim_dirs"] = sum(int(g["reclaim"]) for g in out_d)
        stats["prog_groups"] = len(out_p)
        stats["reclaim_prog"] = sum(int(g["reclaim"]) for g in out_p)
        res["stats"] = stats
        st.result_seq += 1
    st.log("执行后同步：剩文件 %d 组 / 目录 %d 组 / 程序 %d 组"
           % (stats["file_groups"], stats["dir_groups"],
              stats["prog_groups"]))


def _start_sync(st, kind, idxs, r):
    """把「执行后同步」丢到后台线程（v2.10）。返回是否已启动。"""
    if getattr(st, "sync_running", False):
        return False
    st.sync_running = True
    st.sync_prog = {"stage": "准备", "done": 0, "total": 0}
    t = threading.Thread(target=_sync_worker,
                         args=(st, kind, list(idxs), r), daemon=True)
    t.daemon = True
    t.start()
    return True


def _sync_worker(st, kind, idxs, r):
    t0 = time.time()
    st.log("执行后同步：开始（%d 组已处置）" % len(idxs))
    try:
        _after_execute(st, kind, idxs, r)
        st.sync_last = {"ok": True, "seconds": round(time.time() - t0, 1)}
        st.log("执行后同步完成，用时 %.1fs" % (time.time() - t0))
    except Exception:
        st.log("执行后同步失败（不影响已完成的处置）：\n"
               + traceback.format_exc())
        st.sync_last = {"ok": False, "error": "同步出错，详见运行日志"}
    finally:
        st.sync_running = False
        st.sync_prog = {"stage": "", "done": 0, "total": 0}
        st.result_seq += 1


def start_refresh(st):
    """POST /api/refresh —— 外部改动后的存在性核对（v2.5.1）。

    场景：用户在工具外整夹删除/移动了文件，列表里还挂着指向已删路径的
    重复组。点一下刷新：对结果集里每条唯一路径做一次存在性核对（不读
    内容），消失的标 missing 并从组里摘掉，凑不齐 2 份的整组剔除。
    全程只 stat、不写不删任何文件；未插盘的卷一律跳过（保留原样，
    不误标 missing，对齐视频工具"未插盘保留 offline"的口径）。

    v2.5.1 首版实测教训：11.4 万条路径乱序 stat 要 461 秒，且全程持锁
    把 /api/state 也堵死、界面冻住。所以这版：后台线程跑、路径排序
    分片（HDD 磁头单向走）、核对阶段不持锁、进度经 /api/state 上报。
    """
    if st.busy:
        return False, "正在扫描/重算中，稍后再刷新"
    if getattr(st, "sync_running", False):
        return False, "上一次执行正在同步结果集，等它结束（几秒）再刷新"
    if getattr(st, "refresh_running", False):
        return False, "刷新核对正在进行中"
    with st.lock:
        res = st.result or {}
        has = (res.get("files") or res.get("dirs") or res.get("progs")
               or (res.get("video") or {}).get("groups"))
    if not has:
        return False, "还没有核对结果，先扫描或重算"
    threading.Thread(target=_refresh_worker, args=(st,), daemon=True).start()
    return True, "刷新核对已启动"


def _refresh_worker(st):
    st.refresh_running = True
    try:
        if st.busy:                     # 极小窗口里有人先启动了扫描/重算
            st.refresh_last = {"ok": False,
                               "error": "扫描/重算已启动，本次刷新取消"}
            return
        st.busy = True
        st.refresh_prog = {"done": 0, "total": 0}
        st.refresh_last = _do_refresh(st)
    except Exception:
        st.log("刷新核对失败：\n" + traceback.format_exc())
        st.refresh_last = {"ok": False, "error": "刷新核对出错，详见运行日志"}
    finally:
        st.busy = False
        st.refresh_running = False
        st.result_seq += 1          # 前端拉一次最终结果


def _do_refresh(st):
    """刷新核对主体（可同步调用；_refresh_worker 在后台线程里调它）。"""
    t0 = time.time()
    prog = getattr(st, "refresh_prog", None) or {"done": 0, "total": 0}
    st.refresh_prog = prog

    # ---- ① 持锁收集唯一路径（同一文件出现在多个组里，stat 一次就够）
    with st.lock:
        res = st.result or {}
        if not (res.get("files") or res.get("dirs") or res.get("progs")
                or (res.get("video") or {}).get("groups")):
            return {"ok": False, "error": "还没有核对结果，先扫描或重算"}
        file_paths, dir_paths = set(), set()
        for g in res.get("files") or []:
            for f in g.get("files") or []:
                file_paths.add(f.get("path") or "")
        for g in res.get("dirs") or []:
            for d in g.get("dirs") or []:
                dir_paths.add(d.get("path") or "")
        for g in res.get("progs") or []:
            for it in g.get("items") or []:
                dir_paths.add(it.get("dir") or "")
        # 视频组的份/广告路径也进核对池，剪枝时直接查死集，不再逐个 stat
        video_groups = None
        v = res.get("video")
        if isinstance(v, dict) and (v.get("_groups") or v.get("groups")):
            video_groups = list(v.get("_groups") or [])
            for g in video_groups:
                for p in list(g.parts) + list(g.overflow):
                    file_paths.add(p.main.path or "")
                for p in g.parts:
                    for a in p.ads or []:
                        file_paths.add(a.get("path") or "")
        file_paths.discard("")
        dir_paths.discard("")

    # ---- ② 盘就绪判定
    def drive_of(p):
        d = os.path.splitdrive(p or "")[0]
        return (d.lower() + "\\") if d else ""

    drives = set(drive_of(p) for p in file_paths | dir_paths)
    drives.discard("")
    ready = set(d for d in drives if os.path.exists(d))
    to_check = sorted(p for p in file_paths | dir_paths
                      if drive_of(p) in ready)  # 排序：HDD 磁头单向走
    prog["total"] = len(to_check)

    # ---- ③ 多线程存在性核对（不持锁，/api/state 与轮询照常走）
    dead = set()
    if to_check:
        from concurrent.futures import ThreadPoolExecutor
        n_workers = 6
        chunk = (len(to_check) + n_workers - 1) // n_workers
        prog_lock = threading.Lock()

        def sweep(block):
            gone = []
            for p in block:
                try:
                    okp = os.path.exists(util.long_path(p))
                except OSError:
                    okp = False
                if not okp:
                    gone.append(p)
                with prog_lock:
                    prog["done"] += 1
            return gone

        chunks = [to_check[i:i + chunk]
                  for i in range(0, len(to_check), chunk)]
        with ThreadPoolExecutor(max_workers=n_workers) as ex:
            for gone in ex.map(sweep, chunks):
                dead.update(gone)
    dead_files = dead - dir_paths
    dead_dirs = dead & dir_paths

    # ---- ④ 持锁落库与剪枝
    with st.lock:
        res = st.result or {}
        stats = res.get("stats") or {}
        try:
            if dead_files:
                st.lib.mark_missing_paths(sorted(dead_files))
            if dead_dirs:
                st.lib.mark_missing_under(sorted(dead_dirs))
                st.lib.remove_dirs(sorted(dead_dirs))
            if dead_files or dead_dirs:
                st.lib.commit()
        except Exception:
            st.log("刷新核对：库标记失败\n" + traceback.format_exc())

        dir_keys = [_norm_lc(d) for d in dead_dirs]

        # 文件组：摘死路径 + 死目录前缀下的成员；不足 2 份整组丢
        out_f, drop_f = [], 0
        for g in res.get("files") or []:
            g["files"] = [f for f in g.get("files") or []
                          if f.get("path") not in dead_files
                          and not _under_any_dir(_norm_lc(f.get("path") or ""),
                                                 dir_keys)]
            n = len(g["files"])
            if n < 2:
                drop_f += 1
                continue
            g["count"] = n
            g["reclaim"] = int(g["size"]) * (n - 1)
            g["reclaim_h"] = util.human_size(g["reclaim"])
            out_f.append(g)
        res["files"] = out_f

        # 目录组
        out_d, drop_d = [], 0
        for g in res.get("dirs") or []:
            g["dirs"] = [d for d in g.get("dirs") or []
                         if d.get("path") not in dead_dirs]
            n = len(g["dirs"])
            if n < 2:
                drop_d += 1
                continue
            g["copies"] = n
            g["reclaim"] = int(g["size"]) * (n - 1)
            g["reclaim_h"] = util.human_size(g["reclaim"])
            out_d.append(g)
        res["dirs"] = out_d

        # 程序组：位置核对 + 相同集合裁剪
        out_p, drop_p = [], 0
        for g in res.get("progs") or []:
            g["items"] = [it for it in g.get("items") or []
                          if it.get("dir") not in dead_dirs]
            alive_dirs = set(it["dir"] for it in g["items"])
            for fld in ("identical_sets", "identical_all"):
                sets = []
                for s in g.get(fld) or []:
                    s = [p2 for p2 in s if p2 in alive_dirs]
                    if len(s) >= 2:
                        sets.append(s)
                g[fld] = sets
            n = len(g["items"])
            if n < 2:
                drop_p += 1
                continue
            g["copies"] = n
            rec = 0
            for s in g["identical_sets"]:
                sizes = sorted(
                    (int(it2["size"]) for it2 in g["items"]
                     if it2["dir"] in set(s)), reverse=True)
                rec += sum(sizes[1:])
            g["reclaim"] = rec
            out_p.append(g)
        res["progs"] = out_p

        # 视频组：用预核对死集剪枝（不逐个 stat）
        v = res.get("video")
        if video_groups is not None and isinstance(v, dict):
            try:
                v["_groups"] = _vprune_parts(video_groups, dead_files)
                _vrefresh(st, v, prune=False)
            except Exception:
                st.log("刷新核对：视频组剪枝失败\n"
                       + traceback.format_exc())

        # 汇总数字重算
        stats["file_groups"] = len(res.get("files") or [])
        stats["reclaim_files"] = sum(
            int(g["reclaim"]) for g in res.get("files") or [])
        # v2.8：程序目录内的重复单列合计（界面把它从「重复文件」那一格减出来，
        # 归到「程序安装」页显示）
        _ip = [g for g in (res.get("files") or []) if g.get("in_prog")]
        stats["inprog_groups"] = len(_ip)
        stats["reclaim_inprog"] = sum(int(g["reclaim"]) for g in _ip)
        stats["dir_groups"] = len(res.get("dirs") or [])
        stats["reclaim_dirs"] = sum(
            int(g["reclaim"]) for g in res.get("dirs") or [])
        stats["prog_groups"] = len(res.get("progs") or [])
        stats["reclaim_prog"] = sum(
            int(g["reclaim"]) for g in res.get("progs") or [])
        res["stats"] = stats
        st.result_seq += 1
        secs = round(time.time() - t0, 1)
        st.log("刷新核对：%.1f 秒，核对 %d 条路径，消失 %d 文件 / %d 目录，"
               "剔除 %d 组；剩文件 %d / 目录 %d / 程序 %d 组"
               % (secs, len(to_check), len(dead_files), len(dead_dirs),
                  drop_f + drop_d + drop_p, stats["file_groups"],
                  stats["dir_groups"], stats["prog_groups"]))
        return {"ok": True, "checked": len(to_check),
                "gone_files": len(dead_files), "gone_dirs": len(dead_dirs),
                "dropped": drop_f + drop_d + drop_p,
                "file_groups": stats["file_groups"],
                "dir_groups": stats["dir_groups"],
                "prog_groups": stats["prog_groups"],
                "seconds": secs}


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
                 "keep_one", "export_only")
VIDEO_ACTION_TEXT = {"clean_incomplete": "清理未完整",
                     "clean_ads": "清理广告",
                     "clean_folder": "清理文件夹",
                     "keep_one": "保留一份（其余移入回收站）",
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


def _vprune_parts(groups, dead=None):
    """执行/刷新后把已经不存在的份/广告摘掉，同时剪断指向它们的引用。

    dead 传预核对的死路径集合（刷新核对已经全量 stat 过），免得视频组
    再逐个 stat 一遍；不传则保持逐个 stat（执行后同步的量小，无所谓）。
    """
    def _alive(path):
        if dead is not None:
            return (path or "") not in dead
        try:
            return os.path.exists(util.long_path(path))
        except OSError:
            return False

    alive = []
    for g in groups:
        g.parts = [p for p in g.parts if _alive(p.main.path)]
        g.overflow = [p for p in g.overflow if _alive(p.main.path)]
        keep = set(id(p) for p in list(g.parts) + list(g.overflow))
        for p in g.parts:
            p.ads = [a for a in p.ads if _alive(a.get("path"))]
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
    keeps = body.get("keeps") or {}      # v2.6：{组 id: 要保留的份 id}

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
        if keeps and action == "keep_one":
            # v2.6：用户指定了保留份 —— 必须是该组内真实存在的份 id，
            # 且该组确实允许 keep_one，否则一律拒绝（不信任前端）。
            for g in groups:
                pid = str(keeps.get(g.id) or "")
                if not pid:
                    continue
                if not any(p.id == pid for p in g.parts):
                    return ({"ok": False,
                             "error": "指定的保留份不在该组里（可能已被深度"
                                      "校验重排），请刷新后重试"}, 400)
                g.keeper_id = pid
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
            keep_one = (getattr(plan, "action", "") == "keep_one")
            keeper = V._keeper_obj(g)
            if keeper is None and keep_one:
                # v2.6：只读组的 keep_one —— 保留份以计划里定的为准，
                # 没有就按"完全相同"的规则重挑一份（不会一个都不留）。
                keeper = V.keeper_by_id(g) or V._keeper_obj(g, readonly_ok=True)
            g.keeper_id = keeper.id if keeper is not None else None
            ok_i, why_i = V.assert_keep_invariant(g, plan.units,
                                                  readonly_ok=keep_one)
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
