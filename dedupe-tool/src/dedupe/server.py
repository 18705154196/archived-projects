# -*- coding: utf-8 -*-
"""本地 HTTP 服务 + JSON API。

只监听 127.0.0.1，不对外暴露。界面是单页 HTML，浏览器打开即用。
"""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import integrity, util
from .util import long_path
from .crossmatch import CrossMatcher
from .executor import (Executor, cleanup_empty_dirs, recycle_bin_available,
                       send_to_recycle)
from .folders import build_folder_groups, scan_dir_files
from .library import Library
from .scanner import Scanner, normalize_roots

HERE = os.path.dirname(os.path.abspath(__file__))


def _ui_path():
    """定位 ui.html。

    PyInstaller 单文件模式会把附加数据解压到 sys._MEIPASS 下，
    源码运行时则直接在包目录里，两种情况都要能找到。
    """
    candidates = [os.path.join(HERE, "ui.html")]
    base = getattr(sys, "_MEIPASS", None)
    if base:
        candidates.insert(0, os.path.join(base, "dedupe", "ui.html"))
        candidates.append(os.path.join(base, "ui.html"))
    for c in candidates:
        if os.path.exists(c):
            return c
    return candidates[0]


UI_PATH = _ui_path()


class AppState(object):
    """全局应用状态。"""

    def __init__(self, data_dir):
        self.data_dir = os.path.abspath(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        self.db_path = os.path.join(self.data_dir, "dedupe.db")
        self.quarantine_dir = os.path.join(self.data_dir, "_quarantine")
        self.lib = Library(self.db_path)
        self.logs = []
        self.scanner = Scanner(self.lib, log=self.log)
        self.matcher = CrossMatcher(self.lib, log=self.log)
        self.executor = Executor(self.lib, self.quarantine_dir, log=self.log)
        self.groups = []
        self.cross_groups = []
        self.folder_groups = []      # 整目录重复（"这个文件夹在那边还有一份"）
        self.bad_files = []
        self.scan_mode = "dup"
        self.scan_cfg = {}
        self.lock = threading.Lock()
        self.busy = False
        # 完整性校验缓存（路径 -> (status, detail)）
        self.integ_cache = {}
        self.integ_lock = threading.Lock()
        self.integ_busy = False
        self.integ_done = 0
        self.integ_total = 0
        # ---- 进程生命周期
        # 打包成无控制台 exe 后既没有窗口也没有 Ctrl+C，浏览器一关就成
        # 孤儿进程，只能去任务管理器杀。这里用两个时间戳配合看门狗线程
        # 实现"关掉页面就自动收摊"，同时在界面上给一个显式退出按钮。
        self.last_req = time.time()          # 最后一次收到界面请求的时刻
        self.page_closed_at = 0.0            # 页面发出 pagehide 的时刻（0=页面还在）
        self.quit_at = 0.0                   # 已受理退出请求的时刻（防重复）
        self.idle_exit_min = 0               # 关页面后多少分钟自动退出（0=不自动）
        # ★ 写操作互斥。删除/导出这些会动磁盘的接口串行执行：
        #   点两次「执行去重」、或者一边整目录删一边清空目录，都会互相踩。
        self.exec_lock = threading.Lock()
        # 结果集版本号，用于让"预览白名单"这类缓存知道该重建了
        self.results_ver = 0

    def touch(self):
        """任何界面请求都算"人还在"，更新最后活动时间。

        ★ v2.0.22：这里以前顺手把 page_closed_at 也清成 0，结果是关页后
        sendBeacon(/api/pagehide) 刚打上关闭标记，任何一个在途的
        /api/progress（界面每 700ms 一次）晚到就把它抹掉 —— 关闭路径永远
        不成立，只剩 30 分钟的兜底，用户看到的就是"关页 3 分钟不退"。
        关闭标记只能由 /api/hello（页面重新载入/从 bfcache 恢复）清除。
        """
        self.last_req = time.time()

    def log(self, msg):
        line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
        self.logs.append(line)
        if len(self.logs) > 500:
            self.logs = self.logs[-500:]
        try:
            print(line, flush=True)
        except Exception:
            # ★ v2.0.24：控制台编码不认某些字符（GBK 撞上 emoji，例如路径里
            #   的 U+26AB ⚫️）时，以前直接抛 UnicodeEncodeError —— 而 log()
            #   是从 build_folder_groups 内部调用的，异常一路穿到扫描主流程的
            #   except，把**整目录重复结果整体丢弃**（folder_groups=[]）。
            #   实测 2026-12-13 全盘扫描：已识别出 21 个整目录重复组，只因最后
            #   一个 emoji 路径打日志失败而全部作废。日志永远不该有能力中断业务。
            try:
                enc = getattr(sys.stdout, "encoding", None) or "utf-8"
                print(line.encode(enc, "replace").decode(enc, "replace"),
                      flush=True)
            except Exception:
                pass


STATE = None

VERSION = "2.0.25"


def _graceful_exit(st, delay=0.35):
    """中断正在进行的工作并结束进程。

    先回包再退：调用方 _send 完才走到这里，delay 留给 TCP 把响应刷出去。
    不关 sqlite 连接——扫描线程可能正在写，强关反而容易炸；WAL 模式下
    已提交的事务都在 dedupe.db-wal 里，下次启动自动重放，不会丢。
    """
    def run():
        time.sleep(delay)
        try:
            st.scanner.stop()
            st.matcher.stop()
        except Exception:
            pass
        try:
            print("[%s] 工具已退出" % time.strftime("%H:%M:%S"), flush=True)
        except Exception:
            pass
        os._exit(0)

    threading.Thread(target=run, daemon=True, name="quit").start()


def start_watchdog(st, idle_min=5, tick=20.0):
    """关掉页面后自动退出的看门狗。

    规则（都要满足"当前没有任务在跑"，扫描不会因为关了浏览器而中断）：
      1. 页面发过 pagehide 且已过 idle_min 分钟 → 退出（正常关浏览器走这条）
      2. 完全没有任何请求超过 idle_min 分钟 → 退出（兜底，防止 pagehide
         没发出来留下孤儿进程）。界面每 700ms 轮询一次，页面还在时这个
         时钟一直被刷新，所以 5 分钟无请求就等价于页面真的关了。
    idle_min=0 表示不自动退出，只能点界面按钮。
    """
    if idle_min <= 0:
        return None
    idle_sec = idle_min * 60
    # ★ v2.0.22：兜底以前是 max(3*10, 30)=30 分钟，等于"关页后基本不会退"。
    #   现在两条路径都是 5 分钟，pagehide 丢了也能按时收摊。
    hard_sec = idle_sec

    def loop():
        while True:
            time.sleep(tick)
            try:
                if st.busy or st.integ_busy:
                    continue
                now = time.time()
                closed = st.page_closed_at
                if closed and now - closed > idle_sec:
                    st.log("界面已关闭 %d 分钟且无任务，自动退出" % idle_min)
                    _graceful_exit(st, delay=0.1)
                    return
                if now - st.last_req > hard_sec:
                    st.log("已 %d 分钟无界面活动，自动退出" % (hard_sec // 60))
                    _graceful_exit(st, delay=0.1)
                    return
            except Exception:
                pass

    t = threading.Thread(target=loop, daemon=True, name="watchdog")
    t.start()
    return t


def get_state():
    global STATE
    if STATE is None:
        env = os.environ.get("DEDUPE_DATA")
        if env:
            base = env
        else:
            if getattr(sys, "frozen", False):
                base = os.path.join(os.path.dirname(os.path.abspath(
                    sys.executable)), "data")
            else:
                base = os.path.join(os.path.dirname(os.path.dirname(
                    os.path.abspath(__file__))), "data")
        try:
            STATE = AppState(base)
        except Exception as e:
            # 打包成无控制台 exe 后 print 谁也看不见，进程会静默退出 ——
            # 用户只知道"双击了没反应"。这里必须弹框说清楚。
            msg = ("打开指纹库失败：%s\n\n数据库：%s\n\n"
                   "常见原因：另一个实例正占用、库文件损坏、数据目录没有写权限。\n"
                   "可以先关掉所有本工具窗口再试；仍然不行就把 data 目录改名备份，\n"
                   "工具会自动新建一个空库（历史指纹需要重扫）。"
                   % (e, os.path.join(base, "dedupe.db")))
            try:
                import ctypes
                ctypes.windll.user32.MessageBoxW(
                    None, msg, "视频图片去重工具", 0x10)
            except Exception:
                print(msg, flush=True)
            raise
    return STATE


# ---------------------------------------------------------------- 业务

def start_scan_thread(st, roots, skip_dirs=None, min_size=0, use_cache=True,
                      workers=2, cross=True, mode="dup", fast_verify=False,
                      skip_app_resources=True):
    """启动扫描线程（busy 在调用方线程里同步置位）。

    ★ 为什么不能把 busy 写在 do_scan 内部：线程调度有毫秒级窗口，双击
      「开始扫描」时第二个请求会在 busy 置位之前通过 409 检查，于是两轮扫描
      共用同一个 Scanner 实例 —— reset() 会清掉前一轮的停止指令，
      last_records 被后来者覆盖，两轮各自 mark_missing 把对方的文件判成
      "已消失"。库里几万条记录的 missing 标记被写坏，跨盘比对从此认不出老文件。
    """
    st.busy = True
    st.scan_mode = mode

    def run():
        try:
            do_scan(st, roots, skip_dirs, min_size, use_cache, workers,
                    cross, mode, fast_verify, skip_app_resources)
        except Exception as e:
            st.log("扫描异常：%s" % e)
        finally:
            st.busy = False

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def do_scan(st, roots, skip_dirs=None, min_size=0, use_cache=True,
            workers=2, cross=True, mode="dup", fast_verify=False,
            skip_app_resources=True):
    """扫描入口。mode='dup' 做重复查重；mode='bad' 做坏文件清单。

    busy 的置位/清位由 start_scan_thread 负责，这里只管干活。
    """
    if mode == "bad":
        return scan_bad(st, roots, skip_dirs, min_size, workers)
    st.scan_mode = "dup"
    # ★ 扫描前把数据目录本身加入排除名单：工具自己的 _quarantine 隔离区、
    #   回收站残留等若被扫进指纹库，删掉的重复文件会以"历史副本"身份反复出现。
    #   按目录名匹配（scanner.walk 里 basename 匹配），所以只加目录名即可。
    skip_dirs = list(skip_dirs or [])
    _qdir = getattr(st, "quarantine_dir", "") or ""
    _qname = os.path.basename(os.path.normpath(_qdir)) if _qdir else ""
    if _qname and _qname.lower() not in (
            os.path.basename(str(d).rstrip("\\/")).lower() for d in skip_dirs):
        skip_dirs.append(_qdir)
    # 每次扫描重置完整性缓存（避免上一轮的残留）
    with st.integ_lock:
        st.integ_cache = {}
        st.integ_busy = False
        st.integ_done = 0
        st.integ_total = 0
    try:
        st.scanner.reset()
        # ★ 历史尺寸快照必须在**扫描前**取走，并按本次扫描根排除。
        #   扫描过程中会边跑边落库，等扫完再查 all_sizes()，本轮每个文件的
        #   尺寸都成了"历史尺寸"，跨盘匹配就会把所有新文件都当候选去算全量
        #   哈希 —— 等于把整块盘重读一遍（实测 13.3 TB / 5.9 万文件）。
        #   排除扫描根之后，"历史"只剩本次不扫的那些盘/目录，语义与
        #   v2.0 的"逐条排除本轮记录"一致，但不用把整表拉进内存比对。
        try:
            pre_sizes = st.lib.all_sizes(exclude_prefixes=roots)
        except Exception as e:
            st.log("取历史尺寸失败（按无历史处理）：%s" % e)
            pre_sizes = set()
        res = st.scanner.scan(roots, skip_dirs=skip_dirs, min_size=min_size,
                              use_cache=use_cache, hash_workers=workers,
                              fast_verify=fast_verify,
                              skip_app_resources=skip_app_resources)
        st.groups = res.groups
        st.cross_groups = []
        # ★ 必须在这里清空整目录结果：扫描"没有候选"时会提前返回，
        #   根本走不到下面的 build_folder_groups，旧的一轮文件夹建议就
        #   一直挂在界面上 —— 用户点删除才发现那些目录早就没了。
        st.folder_groups = []
        # 用户点了停止就别再往下跑了：以前停止只打断扫描，接着还会继续做
        # 跨盘匹配、完整性校验，界面上看起来"停了还在转"。
        if st.scanner.stopped:
            n = len(getattr(res, "groups", None) or [])
            st.scanner._set_progress(
                phase="stopped",
                message="已停止（已遍历 %d 个文件，可点「开始」续扫）" % len(st.scanner.last_records))
            try:
                st.groups = res.groups
            except Exception:
                pass
            return res
        # 整目录重复（"这个文件夹整个在那边还有一份"）——基于本次扫描的
        # 全部记录算。单目录上限已放宽到 5 万文件，5000+ 张图的整文件夹
        # 也能识别；实测 5.9 万文件全库 0.4 秒，直接同步做掉。
        try:
            st.folder_groups = build_folder_groups(
                st.scanner.last_records, min_files=2, log=st.log)
            if st.folder_groups:
                st.log("发现 %d 个整目录重复，可整体回收 %s"
                       % (len(st.folder_groups),
                          util.human_size(sum(g["drop_bytes"]
                                              for g in st.folder_groups))))
        except Exception as e:
            st.folder_groups = []
            st.log("整目录比对失败：%s" % e)
        if cross and roots:
            st.matcher.reset()
            # 复用扫描阶段已经拿到的记录，避免再走一遍磁盘
            recs = st.scanner.last_records
            st.cross_groups = st.matcher.match(recs, hash_workers=workers,
                                               hist_sizes=pre_sizes)
            # 兜底：同一批文件可能同时挂在同盘组和跨盘组下（跨盘组还多了
            # 历史副本）。按文件集合去重——完全相同丢跨盘组，同盘组是跨盘组
            # 的真子集时丢同盘组，避免同一批文件展示两遍、可回收空间翻倍。
            st.groups, st.cross_groups = _dedup_overlap(
                st.groups, st.cross_groups)
        # 后台做完整性校验（只校验重复组里的文件），组头直接挂损坏标记
        t = threading.Thread(target=verify_groups, daemon=True, args=(st,))
        t.start()
        return res
    finally:
        st.results_ver += 1        # 结果集变了，预览白名单缓存该重建


def scan_bad(st, roots, skip_dirs=None, min_size=0, workers=2):
    """坏文件清单模式：遍历全部媒体文件，逐个做结构完整性校验，
    收集 status 为 bad/warn 的文件。不依赖去重、不删除。

    busy 由 start_scan_thread 负责。
    """
    st.scan_mode = "bad"
    st.bad_files = []
    try:
        st.scanner.reset()
        recs = []
        for root in roots:
            if st.scanner.stopped:
                break
            st.scanner._set_progress(phase="walk", current=root,
                                    message="正在遍历目录...")
            got, _serial, _label, _fstype = st.scanner.walk(
                root, skip_dirs, min_size)
            recs.extend(got)
        total = len(recs)
        st.scanner._set_progress(phase="check", total=total, done=0,
                                message="校验文件完整性...")
        bad = []
        done = 0
        for r in recs:
            if st.scanner.stopped:
                break
            res = integrity.check_file(r.path)
            if res[0] in ("bad", "warn"):
                bad.append({
                    "path": r.path, "size": r.size, "ext": r.ext,
                    "kind": r.kind, "drive": r.drive,
                    "status": res[0], "detail": res[1],
                })
            done += 1
            if done % 50 == 0 or done == total:
                st.scanner._set_progress(
                    phase="check", done=done, total=total,
                    message="已校验 %d / %d" % (done, total))
        bad.sort(key=lambda x: -x["size"])
        st.bad_files = bad
        st.scanner._set_progress(
            phase="done", message="发现 %d 个可疑文件" % len(bad))
        return bad
    finally:
        st.results_ver += 1


def verify_groups(st):
    """后台线程：对当前所有重复组里的文件做结构完整性校验。

    只校验重复组（结果里出现的）文件，不拖慢主扫描；进度写回 st。
    """
    paths = []
    for g in (st.groups + st.cross_groups):
        for f in g.get("files", []):
            p = f.path if hasattr(f, "path") else (f.get("path") if isinstance(
                f, dict) else None)
            if p:
                paths.append(p)
    seen = set()
    uniq = []
    for p in paths:
        if p not in seen:
            seen.add(p)
            uniq.append(p)
    with st.integ_lock:
        st.integ_total = len(uniq)
        st.integ_done = 0
        st.integ_busy = True
    try:
        for p in uniq:
            if st.scanner.stopped:
                break          # 用户点了停止就别在后台继续读盘
            with st.integ_lock:
                if p in st.integ_cache:
                    st.integ_done += 1
                    continue
            res = integrity.check_file(p)
            with st.integ_lock:
                st.integ_cache[p] = res
                st.integ_done += 1
    finally:
        with st.integ_lock:
            st.integ_busy = False


def _as_file_dict(f):
    """把 FileRec 对象或 dict 统一转成可 JSON 序列化的 dict。"""
    if isinstance(f, dict):
        d = dict(f)
    else:
        d = f.to_dict()
    d.setdefault("name", d.get("path", "").rsplit("\\", 1)[-1])
    d.setdefault("mtime_h", util.human_time(d.get("mtime")))
    d.setdefault("size_h", util.human_size(d.get("size")))
    d.setdefault("from_history", False)
    d.setdefault("missing", False)
    return d


def group_payload(g):
    files = []

    def _vol_ready(p):
        """盘符此刻可不可用。

        ★ 缓存提到 util.DRIVE_READY（3 秒 TTL）：以前这个 dict 是每个组
          新建一份，5000 组 × 5 块盘就是两万多次 os.path.exists，离线盘
          每次都走一遍失败路径 —— 结果接口能慢到十几秒。
        """
        return util.DRIVE_READY.ready(p)

    for f in g["files"]:
        d = _as_file_dict(f)
        d["size_h"] = util.human_size(d.get("size"))
        d["mtime_h"] = util.human_time(d.get("mtime"))
        # ★ 「未插盘」和「已删掉」是两回事，界面上必须能分开：
        #   盘符当前不可用 ⇒ 这份根本没法核对，标 offline；
        #   盘插着但记录已被标 missing ⇒ 说明它确实离开了原位置。
        #   不区分的话用户点「位置」只会看到"文件不存在"，分不清是
        #   自己删成功了还是移动硬盘没插。
        p = d.get("path") or ""
        d["offline"] = bool(p) and not _vol_ready(p)
        files.append(d)
    # 同盘组与跨盘组的哈希可能相同，key 必须带前缀区分，
    # 否则界面上元素 id 冲突，勾选会张冠李戴。
    key = g["key"]
    if not key.startswith("x:"):
        key = "s:" + key
    # ★ v2.0.12：只统计「此刻真的能删」的份数。未插盘（offline）和已移走
    #   （missing）的文件既删不掉、也不该算进可回收空间——否则界面上
    #   「可回收 2000」实际只能删 1000，用户会以为工具算错了。
    alive = [f for f in files
             if not f.get("missing") and not f.get("offline")]
    reclaim = g["size"] * max(0, len(alive) - 1)
    return {
        "key": key,
        "size": g["size"],
        "size_h": util.human_size(g["size"]),
        "kind": g.get("kind", ""),
        "count": len(files),
        "alive_count": len(alive),
        "files": files,
        "hardlink_skipped": g.get("hardlink_skipped", 0),
        "cross_volume": g.get("cross_volume", False),
        "reclaimable": reclaim,
        "reclaimable_h": util.human_size(reclaim),
    }


# ---------------------------------------------------------------- 访问白名单

def _normcase(p):
    return os.path.normcase(os.path.normpath(str(p)))


def _known_media(st):
    """本次结果集里出现过的路径集合，供预览/定位做白名单。

    ★ 以前 /api/file 只判 os.path.isfile(p)，等于给了一个任意文件读取接口：
      配合 DNS rebinding，任意网页都能读本机任意文件（实测能读到
      C:\\Windows\\win.ini）。现在只放行"本次扫描结果里真的出现过"的路径。

    缓存按 results_ver 失效：5.9 万条建一次约 9 MB，而且只在用户真的点
    预览时才建，扫描过程中不占内存。
    """
    ver = getattr(st, "results_ver", 0)
    if getattr(st, "_pv_ver", None) == ver and \
            getattr(st, "_pv_set", None) is not None:
        return st._pv_set
    s = set()
    for groups in (st.groups, st.cross_groups):
        for g in groups:
            for f in g.get("files", ()):
                p = f.path if hasattr(f, "path") else f.get("path")
                if p:
                    s.add(_normcase(p))
    for b in st.bad_files:
        p = b.get("path")
        if p:
            s.add(_normcase(p))
    for g in st.folder_groups:
        for k in ("drop", "keep"):
            p = g.get(k)
            if p:
                s.add(_normcase(p))
    st._pv_set, st._pv_ver = s, ver
    return s


def _under_roots(st, p):
    roots = (st.scan_cfg or {}).get("roots") or []
    np = _normcase(p)
    for r in roots:
        rn = _normcase(r).rstrip("\\")
        if np == rn or np.startswith(rn + "\\"):
            return True
    return False


def _prune_groups_by_dirs(groups, deleted_dirs):
    """整目录删除后，把落在被删目录里的文件从文件级结果集里摘掉。

    用户删掉「文件夹 A」后，A 下的文件已经进了回收站。但文件视图的组
    （st.groups / st.cross_groups）是按单文件算的，里面仍留着指向 A 的
    条目，于是「按文件看」照旧显示这些重复、顶部统计（重复组数/可回收
    空间）也纹丝不动 —— 用户会觉得"文件夹删了怎么没联动"。

    这里按路径前缀裁剪每个组：
      * 组内文件在被删目录下 → 移除这一份；
      * 移除后不足 2 份 → 不再是"重复组"，整组丢弃；
      * keep 选的那份若也被删（理论上不会，目录建议保证 keep 不被别组删），
        仍按上面的规则裁剪，不额外假设。
    组对象本身不原地改（copy 一份），避免污染别处引用。
    """
    if not deleted_dirs:
        return groups
    dirs = [_normcase(d).rstrip("\\") for d in deleted_dirs]
    out = []
    for g in groups:
        files = g.get("files", ())
        kept = []
        for f in files:
            p = f.path if hasattr(f, "path") else f.get("path")
            np = _normcase(p).rstrip("\\") if p else ""
            if any(np == d or np.startswith(d + "\\") for d in dirs):
                continue
            kept.append(f)
        if len(kept) < 2:
            continue
        if len(kept) != len(files):
            g = dict(g)
            g["files"] = kept
        out.append(g)
    return out


def _fpath(f):
    if hasattr(f, "path"):
        return f.path
    return f.get("path") if isinstance(f, dict) else ""


def _group_sig(g):
    return tuple(sorted(_normcase(_fpath(f)) for f in g.get("files", ())))


def _prune_groups_by_files(groups, gone_paths):
    """把"已经被删掉的文件"从每个组里剔掉，组内不足 2 份就整组丢弃。

    ★ v2.0.11：只按组 key 摘是不够的——同一批文件可能同时挂在同盘组
      （key=哈希）和跨盘组（key=x:哈希）里，删掉其中一组后另一组仍然
      指向已经进回收站的文件：界面上一行都不少，点「位置」却说文件不存在，
      用户根本没法判断到底删没删干净。按实际删除的路径裁一遍才彻底。
    """
    if not gone_paths:
        return groups
    gone = set(_normcase(p) for p in gone_paths if p)
    out = []
    for g in groups:
        files = list(g.get("files", ()))
        kept = [f for f in files if _normcase(_fpath(f)) not in gone]
        if len(kept) < 2:
            continue
        if len(kept) != len(files):
            g = dict(g)
            g["files"] = kept
        out.append(g)
    return out


def _dedup_overlap(same_groups, cross_groups):
    """同盘组与跨盘组去重，保证同一批文件只展示一次、统计只算一遍。

    两条规则（v2.0.12）：
      1) 跨盘组的文件集合与某同盘组**完全相同** → 丢跨盘组（本次扫描组已够）。
      2) 同盘组是某跨盘组的**真子集** → 丢同盘组。跨盘组已把这些文件连同历史
         副本一起列出来了，再单独展示一遍会让「重复组数 / 可回收空间」翻倍，
         用户还会把同一批文件在两个组里各勾一次。
         只认真子集：两边互有对方没有的文件时必须都保留。

    用 _normcase 做签名，避免同一路径因大小写 / 斜杠写法不同而漏判。
    """
    def sig(g):
        return frozenset(_normcase(_fpath(f)) for f in g.get("files", ()))

    same_sigs = [sig(g) for g in same_groups]
    cross_sigs = [sig(g) for g in cross_groups]
    # 被某个跨盘组完整包含（真子集）的同盘组不再单独展示
    out_same = [g for g, s in zip(same_groups, same_sigs)
                if not any(s < c for c in cross_sigs)]
    # 与某个同盘组集合相同的跨盘组不重复展示
    same_set = set(same_sigs)
    out_cross = [g for g, c in zip(cross_groups, cross_sigs)
                 if c not in same_set]
    return out_same, out_cross


def _drop_twins(same_groups, cross_groups):
    """兼容旧调用：只返回去重后的跨盘组。

    保留是因为外部脚本/旧测试可能直接引用这个名字；新代码请用
    _dedup_overlap（它同时返回裁剪后的同盘组）。
    """
    return _dedup_overlap(same_groups, cross_groups)[1]


def _reconcile_with_disk(st):
    """把当前结果集和磁盘核对一遍：盘插着但文件已不在的条目剔掉。

    用于"我用别的软件删了文件 / 上一版工具删了但没刷新"的情况。
    只对**盘当前插着**的路径做 stat：盘没插上的记录保留（那是正常的
    「未插盘」，不是幽灵），否则会把有用的历史比对结果一起抹掉。
    """
    gone = []

    def _ready(p):
        # 走统一缓存（3 秒 TTL）：一次核对几万个文件时不重复探盘
        return util.DRIVE_READY.ready(p)

    def _filt(groups):
        out = []
        for g in groups:
            files = list(g.get("files", ()))
            kept = []
            for f in files:
                p = _fpath(f)
                if not p:
                    continue
                if _ready(p):
                    try:
                        # ★ 长路径（>260 字符）必须走 \\?\ 前缀，否则 isfile 恒 False，
                        #   深层目录的文件会被误判成"已不存在"从结果里摘掉。
                        if not os.path.isfile(long_path(p)):
                            gone.append(p)
                            continue
                    except OSError:
                        pass
                kept.append(f)
            if len(kept) < 2:
                continue
            if len(kept) != len(files):
                g = dict(g)
                g["files"] = kept
            out.append(g)
        return out

    before = len(st.groups) + len(st.cross_groups)
    st.groups = _filt(st.groups)
    st.groups, st.cross_groups = _dedup_overlap(
        st.groups, _filt(st.cross_groups))
    if gone:
        try:
            st.lib.mark_missing_paths(gone)
        except Exception:
            pass
    return before, len(st.groups) + len(st.cross_groups), len(gone)


# ---------------------------------------------------------------- Handler

# 预览用的 MIME 表（覆盖界面会尝试预览的类型）
_MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".jfif": "image/jpeg",
    ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp",
    ".bmp": "image/bmp", ".ico": "image/x-icon", ".tif": "image/tiff",
    ".tiff": "image/tiff", ".avif": "image/avif",
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm",
    ".mov": "video/quicktime", ".mkv": "video/x-matroska",
    ".ts": "video/mp2t", ".3gp": "video/3gpp",
    ".mpg": "video/mpeg", ".mpeg": "video/mpeg", ".flv": "video/x-flv",
    ".wmv": "video/x-ms-wmv", ".avi": "video/x-msvideo",
}


def parse_range(spec, total):
    """解析 Range 请求头，返回 (start, end, code)。

    code: 200=整个文件，206=部分，416=不可满足。

    ★ 只取第一段：浏览器 <video> 只发单段，多段请求（bytes=0-99,200-299）
      以前会让 int("99,200") 抛 ValueError，然后整个文件从头返回 200 ——
      播放器拖进度条直接错乱。宁可按单段处理，也不要"顶 206 却发全量"。
    """
    whole = (0, max(0, total - 1), 200)
    if not spec or not spec.strip().lower().startswith("bytes="):
        return whole
    body = spec.strip()[6:].split(",")[0].strip()
    try:
        if body.startswith("-"):
            n = int(body[1:])
            if n <= 0:
                return whole
            start = max(0, total - n)
            end = total - 1
        else:
            s = body.split("-")
            start = int(s[0])
            end = int(s[1]) if len(s) > 1 and s[1] else total - 1
    except (ValueError, IndexError):
        return whole
    if total <= 0 or start < 0 or start >= total or start > end:
        return (0, 0, 416)
    return (start, min(end, total - 1), 206)


class Handler(BaseHTTPRequestHandler):
    # 版本号只留一处：以前这里和 VERSION 各写一份，改版本时经常漏掉一边，
    # 排查时对不上到底跑的是哪个版本。
    server_version = "DedupeTool/" + VERSION
    timeout = 30            # 慢速请求不会无限占着一个线程

    # 会改动磁盘或进程状态的接口：额外要求自定义头。
    # 跨站的 no-cors 请求无法携带自定义头（带了就会触发预检，而我们不应答
    # OPTIONS），所以这一层能彻底挡住 CSRF；Host/Origin 校验挡住 DNS rebinding。
    GUARDED = ("/api/scan", "/api/stop", "/api/quit", "/api/execute",
               "/api/execute-folders", "/api/cleanup-empty", "/api/export",
               "/api/badfiles_recycle", "/api/clear_actions",
               "/api/resync", "/api/open_folder")

    def _allowed_hosts(self):
        port = self.server.server_address[1]
        return ("127.0.0.1:%d" % port, "localhost:%d" % port)

    def _origin_ok(self):
        """同源校验。

        服务只听 127.0.0.1，所以没有公网攻击者；真正的威胁是用户浏览器里
        同时开着的任意网页。两个入口必须同时堵死：
          1) DNS rebinding —— 攻击者的域名解析到 127.0.0.1，浏览器视作同源，
             我们的 API 就会被完整调用（所以校验 Host 头）；
          2) 跨站 POST —— _body() 不看 Content-Type 直接 json.loads，
             攻击页用 no-cors + text/plain 发不触发预检的请求照样能执行
             （所以校验 Origin，并对危险接口要求自定义头）。
        """
        hosts = self._allowed_hosts()
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in hosts:
            return False
        org = (self.headers.get("Origin") or "").strip().lower()
        if org and org not in ("http://" + hosts[0], "http://" + hosts[1]):
            return False
        return True

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # 界面只用同源资源，顺手把 XSS 的收益压到最低
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' data: blob:; "
                         "media-src 'self' blob:; style-src 'self' "
                         "'unsafe-inline'; script-src 'self' 'unsafe-inline'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _body(self):
        """读请求体。限制大小并容错，避免恶意 Content-Length 把内存吃光。"""
        raw = self.headers.get("Content-Length") or 0
        try:
            n = int(raw)
        except (TypeError, ValueError):
            return {}
        if n <= 0 or n > (1 << 20):      # 1 MB 足够所有接口用
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    # ---------------- GET
    def do_GET(self):
        if not self._origin_ok():
            return self._send(403, {"error": "forbidden"})
        st = get_state()
        st.touch()
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            try:
                with open(UI_PATH, "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            except Exception as e:
                return self._send(500, {"error": str(e)})
        if path == "/api/state":
            # ★ 盘信息整体缓存（util.disk_snapshot）：以前每次调用都对每个盘
            #   CreateFile + IOCTL 探测介质和物理盘号，5 块盘就是 20+ 次句柄
            #   操作，扫描正在读盘时还会互相抢。界面上的「刷新磁盘」按钮带
            #   ?fresh=1，插拔盘后能立刻看到。
            qs = urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query)
            if (qs.get("fresh") or [""])[0] in ("1", "true", "yes"):
                util.disk_snapshot_reset()
            snap = util.disk_snapshot()
            drives = snap["drives"]
            return self._send(200, {
                "drives": drives,
                "volumes": st.lib.all_volumes(),
                "stats": st.lib.stats(),
                "busy": st.busy,
                "logs": st.logs[-80:],
                "data_dir": st.data_dir,
                "db_path": st.db_path,
                "actions": st.lib.recent_actions(60),
                # 以前这里写死 True：回收站不可用时界面还宣称"可还原"，
                # 实际走了隔离区。如实探测。
                "recycle_ok": recycle_bin_available(),
                "version": VERSION,
                "idle_exit": st.idle_exit_min,
                "host": {"cpus": os.cpu_count() or 4,
                         "recommend_workers": snap["recommend"],
                         "media": snap["media"], "disks": snap["disks"]},
            })
        if path == "/api/progress":
            return self._send(200, {
                "scan": st.scanner.progress,
                "cross": st.matcher.progress,
                "busy": st.busy,
                "mode": st.scan_mode,
            })
        if path == "/api/results":
            # ★ 一条坏记录不能毁掉整个结果集：这里兜住异常并回 500 + 原因，
            #   否则 handler 抛出去 → 连接直接被关 → 前端只看到"Failed to
            #   fetch"，界面上一片空白，看起来像"结果丢了"。
            try:
                payload = {
                    "groups": [group_payload(g) for g in st.groups],
                    "cross": [group_payload(g) for g in st.cross_groups],
                    "folders": st.folder_groups,
                    "logs": st.logs[-120:],
                }
            except Exception as e:
                import traceback
                tb = traceback.format_exc(limit=3).strip().splitlines()[-1]
                st.log("读取结果失败：%s（%s）" % (e, tb))
                return self._send(500, {"error": "读取结果失败：%s" % e})
            return self._send(200, payload)
        if path == "/api/actions":
            return self._send(200, {"actions": st.lib.recent_actions(300)})
        if path == "/api/integrity":
            with st.integ_lock:
                # ★ key 直接用原始路径，不做 URL 编码：前端 window.__integ 也用原始
                #   路径作 key。若服务端用 quote()、前端用 encodeURIComponent，
                #   两边对 ! ' ( ) * 的编码规则不同，含这些字符的路径永远对不上。
                results = {}
                for raw, res in st.integ_cache.items():
                    results[raw] = {
                        "status": res[0], "detail": res[1]}
                busy = st.integ_busy
                done = st.integ_done
                total = st.integ_total
            return self._send(200, {"results": results, "busy": busy,
                                     "done": done, "total": total})
        if path == "/api/badfiles":
            return self._send(200, {"files": st.bad_files,
                                    "total": len(st.bad_files)})
        if path == "/api/file":
            return self._serve_file()
        return self._send(404, {"error": "not found"})

    def _serve_file(self):
        """把磁盘上的原文件流给浏览器做预览（图片/视频）。

        支持 HTTP Range，这样 <video> 可以拖进度条；文件不存在返回 404。
        只放行本次结果集里的媒体文件 —— 否则这就是一个任意文件读取接口。
        """
        qs = urllib.parse.parse_qs(
            urllib.parse.urlparse(self.path).query)
        p = (qs.get("path") or [""])[0]
        # ★ 超过 260 字符的长路径必须走 \\?\ 前缀，否则 isfile/getsize/open 全部
        #   返回"不存在"，深层目录的文件预览永远 404。
        if not p or not os.path.isfile(long_path(p)):
            return self._send(404, {"error": "文件不存在（盘没插上？）"})
        if os.path.splitext(p)[1].lower() not in _MIME:
            return self._send(403, {"error": "只允许预览图片/视频"})
        if _normcase(p) not in _known_media(get_state()):
            return self._send(403, {"error": "只允许预览本次扫描结果里的文件"})
        try:
            total = os.path.getsize(long_path(p))
            ext = os.path.splitext(p)[1].lower()
            ctype = _MIME.get(ext, "application/octet-stream")
            start, end, code = parse_range(self.headers.get("Range"), total)
            if code == 416:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % total)
                self.end_headers()
                return
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if code == 206:
                self.send_header("Content-Range",
                                 "bytes %d-%d/%d" % (start, end, total))
            self.end_headers()
            with open(long_path(p), "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(1048576, left))
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except Exception:
                        return
                    left -= len(chunk)
        except Exception as e:
            try:
                self._send(500, {"error": str(e)})
            except Exception:
                pass

    # ---------------- POST
    def do_POST(self):
        if not self._origin_ok():
            return self._send(403, {"error": "forbidden"})
        st = get_state()
        st.touch()
        path = self.path.split("?")[0]
        if path in self.GUARDED and \
                self.headers.get("X-Requested-With") != "dedupe":
            return self._send(403, {"error": "forbidden"})
        body = self._body()

        if path == "/api/quit":
            """显式退出整个工具进程（不只是停扫描）。"""
            force = bool(body.get("force"))
            if (st.busy or st.integ_busy) and not force:
                return self._send(409, {
                    "error": "正在扫描/校验中，退出会中断当前任务",
                    "busy": True})
            if st.quit_at:
                return self._send(200, {"ok": True, "already": True})
            st.quit_at = time.time()
            st.log("收到退出指令，工具即将结束")
            self._send(200, {"ok": True, "bye": True})
            _graceful_exit(st)
            return None

        if path == "/api/hello":
            # 页面载入 / 从 bfcache 恢复：明确标记"人回来了"。
            # ★ 只有这里能清 page_closed_at —— do_POST 开头的 touch() 不行，
            #   否则关页后的在途轮询会把关闭标记抹掉（v2.0.22 修的坑）。
            st.page_closed_at = 0.0
            return self._send(200, {"ok": True, "version": VERSION,
                                    "idle_exit": st.idle_exit_min})

        if path == "/api/pagehide":
            # 页面卸载时用 sendBeacon 打过来（此时浏览器已经准备关闭它了）
            st.page_closed_at = time.time()
            return self._send(200, {"ok": True})

        if path == "/api/scan":
            if st.busy:
                return self._send(409, {"error": "正在扫描中"})
            # ★ 规范化：去掉重复项和被别的根包含的根（E:\ 与 E:\视频）。
            #   不规范化的话同一个文件会被遍历两次、记两条，按大小分组时
            #   "自己跟自己重复"，执行时会把唯一的那份删掉。
            roots = normalize_roots(body.get("roots") or [])
            if not roots:
                return self._send(400, {"error": "请至少选择一个盘"})
            skip = body.get("skip_dirs") or []
            min_size = int(body.get("min_size") or 0)
            workers = max(1, min(16, int(body.get("workers") or 4)))
            use_cache = bool(body.get("use_cache", True))
            cross = bool(body.get("cross", True))
            fast_verify = bool(body.get("fast_verify", True))
            skip_app = bool(body.get("skip_app_resources", True))
            mode = body.get("mode") or "dup"
            st.scan_cfg = {"roots": roots, "skip": skip, "min_size": min_size,
                           "workers": workers, "use_cache": use_cache,
                           "cross": cross, "mode": mode,
                           "fast_verify": fast_verify,
                           "skip_app_resources": skip_app}
            start_scan_thread(st, roots, skip, min_size, use_cache,
                              workers, cross, mode, fast_verify, skip_app)
            return self._send(200, {"ok": True, "started": True})

        if path == "/api/stop":
            st.scanner.stop()
            st.matcher.stop()
            return self._send(200, {"ok": True})

        if path == "/api/execute":
            # ★ 扫描/校验进行中不允许删文件：扫描线程正在读这些文件算哈希，
            #   边读边删会让它读到半截、把结果算错，还会让"结果集"和磁盘
            #   对不上。以前只有 exec_lock 互斥（只防两次删除并发），
            #   完全没管扫描 —— 用户完全可以在扫描中把正在扫的文件删掉。
            if st.busy:
                return self._send(409, {
                    "error": "正在扫描/校验中，等这一轮结束再执行删除"})
            keys = body.get("keys") or []
            mode = body.get("mode") or "keep_newest"
            backup_dir = body.get("backup_dir") or ""
            dry = bool(body.get("dry_run", False))
            # 界面上"保留这一份"的单选结果：{组 key: 路径}
            keepers = body.get("keepers") or {}
            if not isinstance(keepers, dict):
                keepers = {}
            groups = []
            for g in (st.groups + st.cross_groups):
                # 界面传来的 key 带 s:/x: 前缀，这里匹配原始 key
                raw = g.get("key", "")
                if raw in keys or ("s:" + raw) in keys or ("x:" + raw) in keys:
                    groups.append(g)
            if not groups:
                return self._send(400, {"error": "没有选中的重复组"})
            clean_empty = bool(body.get("clean_empty", True))
            # ★ 串行 + 计入 busy：以前整批删除直接跑在 HTTP 线程里，既不置
            #   busy 也不互斥。后果是（a）点两次「执行去重」两组线程同时删；
            #   （b）用户关闭页面 5 分钟后看门狗 os._exit 会在删除跑到一半时
            #   开火，/api/quit 的 409 保护也一并失效。
            if not st.exec_lock.acquire(blocking=False):
                return self._send(409, {"error": "已有删除任务在执行中，请稍候"})
            st.busy = True
            try:
                res = st.executor.execute(groups, mode=mode,
                                          backup_dir=backup_dir or None,
                                          dry_run=dry, keepers=keepers,
                                          clean_empty=clean_empty,
                                          roots=(st.scan_cfg or {}).get("roots"),
                                          # 默认开：快速校验的指纹只覆盖采样点，
                                          # 删之前把字节比一遍才敢动回收站
                                          byte_verify=bool(
                                              body.get("byte_verify", True)))
            finally:
                st.busy = False
                st.exec_lock.release()
            if not dry:
                st.results_ver += 1
                # ★ 和 /api/execute-folders 同一个坑：删成功却不从结果集摘掉，
                #   loadResults() 再从 /api/results 拉回来，界面上被删的组继续
                #   "复活"、勾选也还在（用户以为没删掉）。用服务端回传的原始
                #   key 精确摘除，前缀 s:/x: 在 group_payload 时才加，这里存的
                #   是裸 key。
                done_keys = set(
                    r.get("key") for r in res.get("results", [])
                    if r.get("ok") and r.get("key"))
                # ★ 只摘 key 还不够：同一批文件可能同时挂在同盘组和跨盘组里，
                #   还有的组只是部分文件被删。按"实际删掉的路径"再裁一遍，
                #   组内不足 2 份就整组丢掉 —— 否则界面上留着指向已删文件的
                #   残影，点「位置」只会得到"文件不存在"。
                gone = list(res.get("gone") or [])
                if not gone:
                    for r in res.get("results", []):
                        for a in (r.get("actions") or ()):
                            if a.get("result") == "ok" and a.get("action") in (
                                    "delete", "quarantine", "backup"):
                                if a.get("src"):
                                    gone.append(a["src"])
                st.groups = _prune_groups_by_files(
                    [g for g in st.groups
                     if g.get("key") not in done_keys], gone)
                st.cross_groups = _prune_groups_by_files(
                    [g for g in st.cross_groups
                     if g.get("key") not in done_keys], gone)
                st.groups, st.cross_groups = _dedup_overlap(
                    st.groups, st.cross_groups)
                if gone:
                    st.log("已从结果里移除 %d 个已删除文件，剩余 %d 组"
                           % (len(gone),
                              len(st.groups) + len(st.cross_groups)))
            return self._send(200, res)

        if path == "/api/folder-check":
            # 删除前核对：这些目录里有没有夹带非媒体文件（字幕/文档等）
            #
            # ★ 支持批量：以前前端要为每个勾选的文件夹各发一次请求，41 个
            #   大目录就是 41 次 HTTP、41 遍 os.walk，点「执行」后要等好几分钟
            #   界面才动。现在一次请求核完。
            paths = body.get("paths")
            if not isinstance(paths, list):
                paths = [body.get("path") or ""]
            paths = [p for p in paths if p][:500]
            if not paths:
                return self._send(400, {"error": "目录不存在"})
            results = {}
            for p in paths:
                if not os.path.isdir(long_path(p)):
                    results[p] = {"error": "目录不存在"}
                    continue
                info = st.executor.inspect_folder(p)
                results[p] = {
                    "media": len(info["media"]),
                    "junk": len(info["junk"]),
                    "others": len(info["others"]),
                    "truncated": info["truncated"],
                    "samples": info["others"][:20],
                }
            if "path" in body and "paths" not in body:
                # 兼容旧前端：单路径时仍返回扁平结构
                one = results.get(body.get("path") or "") or {}
                return self._send(200, one)
            return self._send(200, {"results": results})

        if path == "/api/execute-folders":
            keys = body.get("keys") or []
            dry = bool(body.get("dry_run", False))
            force = bool(body.get("force", False))
            groups = [g for g in st.folder_groups
                      if g.get("key") in keys or g.get("drop") in keys]
            if not groups:
                return self._send(400, {"error": "没有选中的文件夹"})
            if not st.exec_lock.acquire(blocking=False):
                return self._send(409, {"error": "已有删除任务在执行中，请稍候"})
            st.busy = True
            try:
                # force 以前读了却没往下去，含字幕/文档的目录永远删不掉
                res = st.executor.execute_folders(
                    groups, dry_run=dry, progress=None, force=force,
                    byte_verify=bool(body.get("byte_verify", True)))
            finally:
                st.busy = False
                st.exec_lock.release()
            if not dry:
                st.results_ver += 1
                # ★ 删除成功后立刻从结果里摘掉这些组：否则刷新页面/重新拉
                #   /api/results 时，已经进回收站的目录会"复活"显示在列表里。
                done_keys = set(r.get("key") for r in res.get("results", [])
                                if r.get("ok") and r.get("key"))
                if done_keys:
                    st.folder_groups = [g for g in st.folder_groups
                                        if g.get("key") not in done_keys]
                # ★ 跨视图联动：文件夹删了，里面的文件也进了回收站，文件视图
                #   里指向这些文件的重复组和顶部统计必须同步去掉，否则用户
                #   会看到"文件夹没了、按文件看还显示、回收空间也没变"。
                deleted_dirs = [r.get("drop") for r in res.get("results", [])
                                if r.get("ok") and r.get("drop")]
                if deleted_dirs:
                    st.groups = _prune_groups_by_dirs(st.groups, deleted_dirs)
                    st.cross_groups = _prune_groups_by_dirs(
                        st.cross_groups, deleted_dirs)
                    st.groups, st.cross_groups = _dedup_overlap(
                        st.groups, st.cross_groups)
                    st.log("已同步清理文件视图中位于这些目录里的重复项")
            st.log("整目录处理完成：%d/%d 个，回收 %s"
                   % (res["ok_count"], res["folders"],
                      util.human_size(res["bytes"])))
            return self._send(200, res)

        if path == "/api/resync":
            # 手工核对：「结果里列的文件，磁盘上还在不在？」
            # 适用于用别的软件删了文件、或上一次删除后半路退出没刷新界面的情况。
            if st.busy or st.integ_busy:
                return self._send(409, {"error": "正在扫描/校验中，稍后再试"})
            before, after, n = _reconcile_with_disk(st)
            st.results_ver += 1
            st.log("同步磁盘状态：%d 条记录已不存在，重复组 %d → %d"
                   % (n, before, after))
            return self._send(200, {"ok": True, "groups_before": before,
                                    "groups_after": after,
                                    "files_missing": n})

        if path == "/api/cleanup-empty":
            # 单独清空目录：只处理指定目录链上的空壳，不动别人
            dirs = body.get("dirs") or []
            if not dirs:
                return self._send(400, {"error": "没指定目录"})
            roots = (st.scan_cfg or {}).get("roots") or []
            # ★ 没有扫描根就整个拒绝：cleanup_empty_dirs 会一路向上删空目录，
            #   没有上界时能删到盘根，把"本来就该空着"的挂载点/待用目录清掉。
            rn = [os.path.normcase(os.path.normpath(r)).rstrip("\\")
                  for r in roots]
            safe = []
            for d in dirs:
                nd = os.path.normcase(os.path.normpath(str(d)))
                if len(nd.rstrip("\\")) <= 2:            # 盘根
                    continue
                if rn and any(nd == r or nd.startswith(r + "\\") for r in rn):
                    safe.append(d)
            if not rn or not safe:
                return self._send(400, {"error": "没有可清理的目录（需先完成一次扫描）"})
            removed = cleanup_empty_dirs(
                safe, stop_at=roots,
                dry_run=bool(body.get("dry_run", False)), log=st.log)
            return self._send(200, {"removed": removed,
                                    "count": len(removed)})

        if path == "/api/export":
            path_out = body.get("path") or ""
            rows = []
            for g in st.groups + st.cross_groups:
                for f in g["files"]:
                    fd = _as_file_dict(f)
                    rows.append("\t".join([
                        str(g["size"]), util.human_size(g["size"]),
                        fd.get("path", ""), str(fd.get("mtime") or ""),
                        util.human_time(fd.get("mtime")),
                        fd.get("drive", ""),
                        "跨盘" if g.get("cross_volume") else "同盘",
                    ]))
            if path_out:
                # ★ 只允许写进数据目录：以前是任意路径 open(...,"w")，
                #   等于给了个"覆盖任意可写文件"的接口。
                target = os.path.abspath(path_out)
                base = os.path.abspath(st.data_dir)
                try:
                    inside = os.path.commonpath([base, target]) == base
                except ValueError:          # 跨盘
                    inside = False
                if not inside or os.path.splitext(target)[1].lower() not in (
                        ".txt", ".csv", ".tsv"):
                    return self._send(400, {
                        "error": "只允许导出到数据目录下的 .txt/.csv/.tsv 文件"})
                try:
                    with open(target, "w", encoding="utf-8") as fh:
                        fh.write("大小\t可读大小\t路径\t时间戳\t修改时间\t盘符\t类型\n")
                        fh.write("\n".join(rows))
                except Exception as e:
                    return self._send(400, {"error": str(e)})
            return self._send(200, {"ok": True, "rows": len(rows),
                                    "text": "\n".join(rows)})

        if path == "/api/clear_actions":
            st.lib.clear_actions()
            return self._send(200, {"ok": True})

        if path == "/api/open_folder":
            p = body.get("path") or ""
            # ★ UNC / 网络路径一律拒绝：os.path.isfile("\\\\attacker\\share\\x")
            #   会让 Windows 立刻向对方发起 SMB 连接并附带 NTLM 哈希，是典型的
            #   凭据外泄手法；而且这条路径完全由请求体决定。
            if p.startswith("\\\\") or p.startswith("//"):
                return self._send(400, {"error": "不支持网络路径"})
            if not p:
                return self._send(400, {"error": "路径不存在"})
            # 文件可能已经被删掉了：这时退一步打开它原来的目录，方便用户确认
            target = p
            if not (os.path.isfile(long_path(p)) or os.path.isdir(long_path(p))):
                parent = os.path.dirname(p)
                if parent and os.path.isdir(long_path(parent)):
                    target = parent
                else:
                    return self._send(400, {"error": "路径不存在（盘没插上？）"})
            if not (_normcase(target) in _known_media(st)
                    or _under_roots(st, target)):
                return self._send(403, {"error": "路径不在本次扫描范围内"})
            try:
                if os.path.isfile(long_path(target)):
                    # 在资源管理器中打开并选中该文件（比只开文件夹更直观）
                    subprocess.Popen(["explorer", "/select,", target])
                else:
                    os.startfile(target)
                return self._send(200, {"ok": True})
            except Exception as e:
                return self._send(400, {"error": str(e)})

        if path == "/api/badfiles_recycle":
            paths = body.get("paths") or []
            if not paths:
                return self._send(400, {"error": "没有选中任何文件"})
            # 只接受"当前坏文件清单里真的有"的路径：否则这就是个
            # 传什么删什么的接口。
            known = set(b.get("path") for b in st.bad_files)
            paths = [p for p in paths if p in known]
            if not paths:
                return self._send(400, {"error": "所选文件不在坏文件清单里"})
            # 过滤掉已不存在的文件（盘没插上/已被移动），避免无谓报错
            real = [p for p in paths if os.path.isfile(long_path(p))]
            if not real:
                return self._send(400, {"error": "所选文件都已不存在（盘没插上或被移动？）"})
            ok, failed = send_to_recycle(real, log=st.log)
            failed_paths = {f["path"] for f in (failed or [])}
            recycled = [p for p in real if p not in failed_paths]
            # 从当前坏文件清单移除已成功回收的项，界面即时刷新；
            # 重新扫描时它们仍在回收站里，会再次被列出来（符合预期）。
            with st.lock:
                st.bad_files = [b for b in st.bad_files
                                if b["path"] not in set(recycled)]
            return self._send(200, {"ok": ok, "failed": failed,
                                    "recycled": recycled})

        return self._send(404, {"error": "not found"})


def serve(port=0, data_dir=None, idle_exit=5):
    """启动服务，返回 (server, url)。"""
    global STATE
    if data_dir:
        STATE = AppState(data_dir)
    else:
        get_state()
    STATE.idle_exit_min = max(0, int(idle_exit))
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    port = httpd.server_address[1]
    start_watchdog(STATE, STATE.idle_exit_min)
    return httpd, "http://127.0.0.1:%d/" % port
