# -*- coding: utf-8 -*-
"""批量解压器 - 本地网页界面。

只监听 127.0.0.1，不对外暴露；页面与数据都不出本机。
启动后自动打开浏览器；关掉这个窗口即结束服务。
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

from core import engine as E
from core.passwords import Vault
from core.pending import PendingQueue
from core.probe import order, scan
from core.runner import PAUSED, Config, Processor, Result, status_cn

WEB = BASE / "web" / "index.html"
TOKEN = secrets.token_urlsafe(16)
LOCK = threading.Lock()


class Job:
    """一次批量解压的运行时状态。"""

    def __init__(self):
        self.running = False
        self.stopping = False
        self.total = 0
        self.done = 0
        self.started = 0.0
        self.finished = 0.0
        self.results: list[Result] = []
        self.errors: list[str] = []
        self.pool: ThreadPoolExecutor | None = None
        self.engine_version = ""
        self.passwords_hit: list[str] = []
        self.pw_done = 0          # 全批累计已试密码条数（用于算速率/ETA）
        self.pw_per_pkg = 0       # 每包候选条数（密码本 × 变体膨胀）
        self.fast_zip = 0         # 走快速校验的 ZIP 数
        self.worker_started = False  # 后台线程是否真拉起（异常兜底用）

    def add_pw(self, n: int = 1) -> None:
        self.pw_done += n

    def snapshot(self) -> dict:
        with LOCK:
            ok = [r for r in self.results if r.status in (E.OK, E.OK_WARN)]
            elapsed = ((self.finished or time.time()) - self.started) if self.started else 0.0
            rate = (self.pw_done / elapsed) if (elapsed > 0 and self.pw_done) else 0.0
            remain = max(0, self.total - self.done)
            eta = None
            if self.done and elapsed:
                eta = elapsed / self.done * remain            # 有整包完成过，按每包均耗时估
            elif rate and self.pw_per_pkg:
                eta = max(0.0, remain * self.pw_per_pkg - self.pw_done) / rate
            return {
                "running": self.running,
                "stopping": self.stopping,
                "total": self.total,
                "done": self.done,
                "elapsed": round(elapsed, 1),
                "sumOk": sum(r.size for r in ok),
                "okCount": len(ok),
                "pwDone": self.pw_done,
                "pwPerPkg": self.pw_per_pkg,
                "rate": round(rate, 1),
                "etaSec": round(eta) if eta is not None else None,
                "items": [
                    {
                        "status": r.status,
                        "statusText": status_cn(r.status),
                        "name": r.name,
                        "path": r.path,
                        "kind": r.kind,
                        "password": r.password,
                        "files": r.files,
                        "size": r.size,
                        "elapsed": round(r.elapsed, 1),
                        "tried": r.tried,
                        "outDir": r.out_dir,
                        "deleted": r.deleted,
                        "message": r.message,
                        "child": bool(r.kind == "__child"),
                    }
                    for r in self.results
                ],
                "errors": self.errors[-5:],
            }


JOB = Job()
ENGINE = E.Engine()


def reload_vault(pw_path: str | None) -> Vault:
    # hits_file：命中的新密码回灌到这里，下一轮（以及拷到别的机器时）自动生效
    v = Vault(BASE / "cache", hits_file=BASE / "passwords" / "99_命中回灌.txt")
    pdir = BASE / "passwords"
    if pdir.exists():
        v.load_path(pdir)
    if pw_path:
        v.load_path(pw_path)
    return v


_ENGINE_VERSION = None


def engine_version() -> str:
    """缓存 7-Zip 版本号。

    ★ 旧版 `/api/state` 每次都调 api_config()["engine"] → ENGINE.version() 会
      真起一个 7z.exe 进程；前端 500ms 轮询 = 每秒 2 个进程，挂机一天十几万个，
      7z 被安全软件扫一下还会把整个状态接口卡住。
    """
    global _ENGINE_VERSION
    if _ENGINE_VERSION is None:
        try:
            _ENGINE_VERSION = ENGINE.version()
        except Exception:
            _ENGINE_VERSION = "?"
    return _ENGINE_VERSION


def default_out(src: str) -> str:
    p = Path(src).resolve()
    base = p if p.is_dir() else p.parent
    # ★ 便携包可能跑在 U 盘 / 别的盘，不能写死 D:\unpack-tool\output
    if base.drive.upper().startswith("C"):
        return str(BASE / "output")
    return str(base / "_unpacked")


# ---------------------------------------------------------------- API


def api_config() -> dict:
    v = reload_vault(None)
    return {
        "token": TOKEN,
        "engine": engine_version(),
        "hasUnrar": bool(ENGINE.unrar),
        "passwordCount": len(v.items),
        "passwordDigest": v.digest(),
        "passwordSources": v.sources,
        "cacheHits": len(v.cache),
        "defaultOut": str(BASE / "output"),
        "passwordDir": str(BASE / "passwords"),
        "pendingCount": PendingQueue(BASE / "cache").count(),
        "stuckCount": len(PendingQueue(BASE / "cache").stuck()),
    }


def api_browse(path: str) -> dict:
    p = Path(path or "D:/")
    if not p.exists():
        p = Path("D:/")
    if p.is_file():
        p = p.parent
    dirs = []
    try:
        with os.scandir(p) as it:
            for e in it:
                try:
                    if e.is_dir() and not e.name.startswith(("$", "System Volume")):
                        dirs.append(e.name)
                except OSError:
                    continue
    except OSError as exc:
        return {"ok": False, "error": str(exc), "path": str(p), "dirs": [], "parent": ""}
    dirs.sort(key=str.lower)
    parent = str(p.parent) if p.parent != p else ""
    return {"ok": True, "path": str(p), "dirs": dirs, "parent": parent,
            "isDrive": p.parent == p}


def api_scan(src: str) -> dict:
    if not src or not Path(src).exists():
        return {"ok": False, "error": "路径不存在"}
    tasks = scan([src])
    return {
        "ok": True,
        "count": len(tasks),
        "files": sum(t.volumes for t in tasks),
        "totalSize": sum(t.size for t in tasks),
        "out": default_out(src),
        "tasks": [
            {"name": t.path.name, "path": str(t.path), "kind": t.kind,
             "size": t.size, "volumes": t.volumes}
            for t in tasks
        ],
    }


def _pw_per_pkg(v: Vault, variants: bool) -> int:
    """每包要试多少条候选（密码本 × 变体膨胀），用来算 ETA。"""
    try:
        return len(list(v.candidates(variants=variants)))
    except Exception:
        return 0


def _launch(tasks, out_root: Path, vault: Vault, cfg: Config, jobs: int) -> dict:
    """把一批任务丢到后台线程池里跑。"""
    proc = Processor(cfg, ENGINE, vault, pending=PendingQueue(BASE / "cache"))

    with LOCK:
        JOB.__init__()  # 重置
        JOB.running = True
        JOB.total = len(tasks)
        JOB.started = time.time()
        JOB.engine_version = ENGINE.version()
        JOB.pw_per_pkg = _pw_per_pkg(vault, cfg.variants)
        JOB.pool = ThreadPoolExecutor(max_workers=jobs)

    def worker():
        try:
            futs = submit_tasks(JOB.pool, proc, tasks)
            for fut in as_completed(futs):
                t = futs[fut]
                try:
                    r = fut.result()
                except Exception as exc:
                    r = Result(name=t.path.name, path=str(t.path), kind=t.kind,
                               status=E.ERROR, message=f"内部异常: {exc}")
                with LOCK:
                    JOB.results.append(r)
                    JOB.done += 1
        finally:
            with LOCK:
                JOB.running = False
                JOB.finished = time.time()
                JOB.passwords_hit = list(vault.recent[:5])
                pool, JOB.pool = JOB.pool, None
            if pool:
                pool.shutdown(wait=False, cancel_futures=True)
            try:
                _write_report(JOB.results)
            except Exception:
                pass

    threading.Thread(target=worker, daemon=True).start()
    JOB.worker_started = True
    return {"ok": True, "count": len(tasks), "out": str(out_root)}


def api_start(body: dict) -> dict:
    with LOCK:
        if JOB.running:
            return {"ok": False, "error": "已有任务在跑"}

    srcs = body.get("paths") or [body.get("src")]
    srcs = [s for s in srcs if s and Path(s).exists()]
    if not srcs:
        return {"ok": False, "error": "待解压路径不存在"}

    tasks = scan(srcs)
    if not tasks:
        return {"ok": False, "error": "没找到压缩包"}
    tasks = order(tasks, small_first=not body.get("largeFirst"))

    out_root = Path(body.get("out") or default_out(srcs[0]))
    try:
        out_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"ok": False, "error": f"输出目录不可用: {exc}"}

    notes = []
    flat = bool(body.get("flat"))
    if flat:
        # 平铺会把所有包混在同一个目录：无法确认产物归属、禁止删源包、
        # 「不重复产物」标记也失效。直接关掉并明确告诉用户，不静默改行为。
        flat = False
        notes.append("平铺模式已禁用（各包会混在一起、无法保障不重复产物），已改为每包独立目录")
    if body.get("overwrite"):
        notes.append("覆盖已存在已禁用（旧产物只读），新解压一律另建空目录")

    jobs = max(1, min(16, int(body.get("jobs") or 4)))
    budget = body.get("pwBudget")
    cfg = Config(
        out_root=out_root,
        overwrite=False,
        flat=flat,
        variants=bool(body.get("variants")),
        nested=bool(body.get("nested", True)),
        max_tries=int(body.get("maxTries") or 0),
        delete_after=bool(body.get("deleteAfter")),
        trash_dir=Path(body["trashDir"]) if body.get("trashDir") else None,
        pw_budget_sec=float(budget) if budget is not None else 90.0,
        stop_check=lambda: JOB.stopping,
        on_pw=JOB.add_pw,
        concurrent=jobs,
    )
    vault = reload_vault(body.get("pwPath") or None)
    r = _launch(tasks, out_root, vault, cfg, jobs)
    if notes:
        r["note"] = "；".join(notes)
    return r


def api_pending(pw_path: str | None = None) -> dict:
    q = PendingQueue(BASE / "cache")
    v = reload_vault(pw_path)
    return {"ok": True, "items": q.all(),
            "duePaths": q.paths_due(len(v.items), v.digest()),
            "stuckCount": len(q.stuck()),
            "passwordCount": len(v.items),
            "passwordDigest": v.digest()}


def api_stuck() -> dict:
    """已穷尽的包（当前密码本+变体都试完仍无解），等用户决策。"""
    q = PendingQueue(BASE / "cache")
    v = reload_vault(None)
    items = q.stuck()
    return {"ok": True, "items": items,
            "duePaths": q.paths_due(len(v.items), v.digest()),
            "passwordCount": len(v.items),
            "passwordDigest": v.digest()}


def api_decide(body: dict) -> dict:
    """给某个包设定决策：wait(等密码本) | enumerate(挂机枚举) | retry(立即再试)。"""
    q = PendingQueue(BASE / "cache")
    fp = body.get("fp") or ""
    decision = body.get("decision") or "wait"
    if not fp:
        # 允许按 path 指定
        fp = ""
        for x in q.all():
            if x.get("path") == body.get("path"):
                fp = x["fp"]
                break
    if not fp:
        return {"ok": False, "error": "找不到该包"}
    if q.set_decision(fp, decision):
        return {"ok": True, "fp": fp, "decision": decision}
    return {"ok": False, "error": "无效决策或包不存在"}


def submit_tasks(pool, proc, tasks):
    """提交任务；已点「停止」就不再往池里塞新包（等价于 cancel_futures，但不关池）。"""
    futs = {}
    for t in tasks:
        if JOB.stopping:
            break
        try:
            futs[pool.submit(proc.run, t)] = t
        except RuntimeError:
            break
    return futs


def _run_batch(proc: "Processor", tasks: list) -> None:
    """把一批任务丢进线程池，边完成边写进 JOB 进度。"""
    futs = submit_tasks(JOB.pool, proc, tasks)
    for fut in as_completed(futs):
        t = futs[fut]
        try:
            r = fut.result()
        except Exception as exc:
            r = Result(name=t.path.name, path=str(t.path), kind=t.kind,
                       status=E.ERROR, message=f"内部异常: {exc}")
        with LOCK:
            JOB.results.append(r)
            JOB.done += 1


def api_retry(body: dict) -> dict:
    """待续试续跑：两趟策略，避免死磕一个包、把能解的先解了。

    第 1 趟：只用基础密码本（快，约 1.5 分钟/包），先把「密码在基础列表里」的包解出来——
              能解的先解，进度立竿见影，面板很快能看到成功数往上走。
    第 2 趟：开变体（候选膨胀到 3 万+，单包全扫要 40+ 分钟），但每包设 30 分钟时限；
              时限到就「暂停并记回待续试」，下次续跑从断点继续（续跑偏移），逐步瓦解。
              真正跑完变体列表仍不匹配的包，移出待续试（密码本里无解，不再空转）。
    """
    with LOCK:
        if JOB.running:
            return {"ok": False, "error": "已有任务在跑"}

    q = PendingQueue(BASE / "cache")
    v = reload_vault(body.get("pwPath") or None)

    # 尊重用户决策：默认跳过「已穷尽且 decision=wait(等密码本)」的包，
    # 不拿当前无解的字典反复空转；带 includeWait 才强制重扫全部。
    include_wait = bool(body.get("includeWait"))
    selected = q.select_for_retry(len(v.items), include_wait=include_wait,
                                  pw_digest=v.digest())
    # ★ 前端四个按钮都传了 paths（pendItems / stuckItems），旧版完全忽略，
    #   点「只重试这个卡住包」实际把队列里所有包都拉起来重跑。
    want = body.get("paths")
    if want:
        keep = {str(Path(p).resolve()).lower() for p in want}
        selected = [x for x in selected
                    if str(Path(x["path"]).resolve()).lower() in keep]
    alive = [x for x in selected if x["alive"] and Path(x["path"]).exists()]
    if not alive:
        return {"ok": False,
                "error": "没有可重试的包（文件可能已被移走，或都在「等待新密码本」中——"
                         "补充密码本后再点续跑即可）"}

    jobs = max(1, min(8, int(body.get("jobs") or 2)))
    fast_budget = float(body.get("budgetFast") or 120.0)    # 基础趟时限（秒）
    deep_budget = float(body.get("budgetDeep") or 1800.0)    # 变体趟时限（秒）= 30 分钟

    out_root = Path(body.get("out") or default_out(alive[0]["path"]))
    out_root.mkdir(parents=True, exist_ok=True)

    delete_after = bool(body.get("deleteAfter"))
    flat = bool(body.get("flat"))

    with LOCK:
        JOB.__init__()
        JOB.running = True
        JOB.started = time.time()
        JOB.engine_version = ENGINE.version()
        JOB.pool = ThreadPoolExecutor(max_workers=jobs)

    digest = v.digest()

    def worker():
        try:
            # 第 1 趟：基础密码本。★ 密码本内容变了(补/改/回灌密码)时，
            # 即使 tried_base>0 也必须重扫——新补的密码就在基础列表前段，
            # 旧版只看 tried_base==0，补完密码本点续跑根本试不到它们。
            r1 = [x for x in alive
                  if x.get("tried_base", 0) == 0 or x.get("pwDigest") != digest]
            paths1 = [x["path"] for x in r1]
            tasks1 = scan(paths1) if paths1 else []
            with LOCK:
                JOB.total = len(tasks1)
            if tasks1:
                cfg1 = Config(out_root=out_root, flat=flat, variants=False,
                              nested=True, delete_after=delete_after,
                              pw_budget_sec=fast_budget, concurrent=jobs,
                              stop_check=lambda: JOB.stopping, on_pw=JOB.add_pw)
                with LOCK:
                    JOB.pw_per_pkg = _pw_per_pkg(v, variants=False)
                _run_batch(Processor(cfg1, ENGINE, v, pending=q),
                           order(tasks1, small_first=True))

            # 第 2 趟：变体深试。★ 旧版这里用 q.all() 把「全队列」都拉进来，
            #   导致只点一个卡住包也会把 20 多个包一起跑。现在只取本轮选中的、
            #   且第 1 趟之后仍留在队列里的包。
            still = {str(Path(x["path"]).resolve()).lower()
                     for x in q.all() if x["alive"] and Path(x["path"]).exists()}
            rem = [x["path"] for x in alive
                   if str(Path(x["path"]).resolve()).lower() in still]
            tasks2 = scan(rem) if rem and not JOB.stopping else []
            with LOCK:
                JOB.total = len(tasks1) + len(tasks2)
            if tasks2:
                cfg2 = Config(out_root=out_root, flat=flat, variants=True,
                              nested=True, delete_after=delete_after,
                              pw_budget_sec=deep_budget, concurrent=jobs,
                              stop_check=lambda: JOB.stopping, on_pw=JOB.add_pw)
                with LOCK:
                    JOB.pw_per_pkg = _pw_per_pkg(v, variants=True)
                _run_batch(Processor(cfg2, ENGINE, v, pending=q),
                           order(tasks2, small_first=True))
        finally:
            with LOCK:
                JOB.running = False
                JOB.finished = time.time()
                JOB.passwords_hit = list(v.recent[:5])
                pool, JOB.pool = JOB.pool, None
            if pool:
                pool.shutdown(wait=False, cancel_futures=True)
            try:
                _write_report(JOB.results)
            except Exception:
                pass

    threading.Thread(target=worker, daemon=True).start()
    JOB.worker_started = True
    return {"ok": True, "count": len(alive), "out": str(out_root),
            "mode": "two-pass(base+var)", "fastBudget": fast_budget,
            "deepBudget": deep_budget}


def api_enumerate(body: dict) -> dict:
    """挂机枚举模式：对「已穷尽(待决策)」的包，用当前完整密码本(含变体)做无时限、依次
    (单线程) 的穷举；跑完一轮后**常驻轮询**——一旦你往 passwords 目录补了新密码本，
    立即自动对卡住的包再试，直到你点「停止」。

    这是「自动挂机依次枚举」的落地：留着机器慢慢磨，不用人守着；密码本越大越能发挥。
    """
    with LOCK:
        if JOB.running:
            return {"ok": False, "error": "已有任务在跑"}
    q = PendingQueue(BASE / "cache")
    v0 = reload_vault(body.get("pwPath") or None)
    scope = body.get("scope", "stuck")            # stuck=仅卡住包；all=全部
    if scope == "all":
        targets = [x for x in q.all() if x["alive"]]
    else:
        targets = [x for x in q.stuck() if x["alive"]]
    if not targets:
        return {"ok": False, "error": "没有待枚举的卡住包（都解出来了，或还没穷尽）"}

    jobs = 1                                      # 依次枚举，单线程
    out_root = Path(body.get("out") or default_out(targets[0]["path"]))
    out_root.mkdir(parents=True, exist_ok=True)
    delete_after = bool(body.get("deleteAfter"))
    flat = bool(body.get("flat"))

    with LOCK:
        JOB.__init__()
        JOB.running = True
        JOB.started = time.time()
        JOB.engine_version = ENGINE.version()
        JOB.pool = ThreadPoolExecutor(max_workers=jobs)

    def worker():
        try:
            last_digest = ""
            while True:
                if JOB.stopping:
                    break
                cur = reload_vault(None)
                cur_digest = cur.digest()
                # ★ 旧版只比「条数」：改掉一条密码 / 替换文件（条数不变）时
                #   永远检测不到，挂机枚举会一直空转。改用内容指纹 + 逐包比对。
                grew = bool(last_digest) and cur_digest != last_digest
                items = [x for x in q.all()
                         if x["alive"] and Path(x["path"]).exists()
                         and (x.get("exhausted") or scope == "all")
                         and (x.get("decision") == "enumerate" or grew
                              or not last_digest
                              or x.get("pwDigest") != cur_digest)]
                if not items:
                    # 无新增密码、也没人标记枚举 → 挂机轮询。
                    # ★ 旧版 time.sleep(60) 期间点「停止」要等满 60 秒才生效。
                    for _ in range(120):
                        if JOB.stopping:
                            break
                        time.sleep(0.5)
                    continue
                tasks = scan([x["path"] for x in items])
                if not tasks:
                    break
                cfg = Config(out_root=out_root, flat=flat, variants=True,
                             nested=True, delete_after=delete_after,
                             pw_budget_sec=0,       # 无时限：完整地枚举当前全部候选
                             concurrent=jobs,
                             stop_check=lambda: JOB.stopping, on_pw=JOB.add_pw)
                with LOCK:
                    JOB.total = len(tasks)
                    JOB.pw_per_pkg = _pw_per_pkg(cur, variants=True)
                _run_batch(Processor(cfg, ENGINE, cur, pending=q),
                           order(tasks, small_first=True))
                last_digest = cur_digest
        finally:
            with LOCK:
                JOB.running = False
                JOB.finished = time.time()
                JOB.passwords_hit = list(v0.recent[:5])
                pool, JOB.pool = JOB.pool, None
            if pool:
                pool.shutdown(wait=False, cancel_futures=True)
            try:
                _write_report(JOB.results)
            except Exception:
                pass

    threading.Thread(target=worker, daemon=True).start()
    JOB.worker_started = True
    return {"ok": True, "count": len(targets), "out": str(out_root),
            "mode": "enumerate(挂机依次枚举, 无时限)"}


def api_forget(body: dict) -> dict:
    """把包从待续试队列移除（不想再试了）。"""
    q = PendingQueue(BASE / "cache")
    n = 0
    for p in body.get("paths") or []:
        if q.remove_by_path(p):
            n += 1
    return {"ok": True, "removed": n, "left": q.count()}


def api_stop() -> dict:
    with LOCK:
        if not JOB.running or not JOB.pool:
            return {"ok": False, "error": "没有运行中的任务"}
        JOB.stopping = True
        # ★ 旧版在这里 shutdown(wait=False, cancel_futures=True)。看着能立刻取消
        #   排队任务，但线程池一关就不能再 submit —— 「待续试续跑」的第 2 趟
        #   (变体深试) 会直接抛 RuntimeError，界面显示已停止、实际整趟被吞掉。
        #   改为只置标志：提交前检查、密码循环内检查，线程池由 worker 收尾时关闭。
    return {"ok": True}


def _write_report(results: list[Result]) -> Path:
    import csv
    from core.runner import HEADER
    p = BASE / "logs" / f"web_{time.strftime('%Y%m%d_%H%M%S')}.csv"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        for r in results:
            w.writerow(r.as_row())
    return p


# ---------------------------------------------------------------- HTTP


class Handler(BaseHTTPRequestHandler):
    server_version = "UnpackTool/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _authorized(self) -> bool:
        if self.headers.get("X-Token") != TOKEN:
            return False
        # /api/config 是免鉴权的，跨站页面能读到 token；自定义头本应触发
        # CORS 预检被拒，这里再兜一层 Origin/Referer 校验，防本机被恶意
        # 网页借浏览器发写请求（删源包、启动任务）。不带 Origin 的本地
        # 脚本 / curl 仍放行。
        origin = (self.headers.get("Origin")
                  or self.headers.get("Referer") or "")
        if not origin:
            return True
        from urllib.parse import urlparse
        u = urlparse(origin)
        return (u.hostname in ("127.0.0.1", "localhost")
                and u.port == self.server.server_address[1])

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            try:
                self._send(200, WEB.read_bytes(), "text/html; charset=utf-8")
            except OSError:
                self._send(500, b"web/index.html missing", "text/plain")
            return
        if path == "/api/config":
            self._json(api_config())
            return
        if path == "/api/pending":
            self._json(api_pending())
            return
        if path == "/api/stuck":
            self._json(api_stuck())
            return
        if path == "/api/state":
            snap = JOB.snapshot()
            snap["engine"] = engine_version()
            self._json(snap)
            return
        self._send(404, b"not found", "text/plain")

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
        except (ValueError, OSError):
            body = {}

        if not self._authorized():
            self._json({"ok": False, "error": "token invalid"}, 403)
            return

        try:
            if path == "/api/browse":
                self._json(api_browse(body.get("path", "")))
            elif path == "/api/scan":
                self._json(api_scan(body.get("path", "")))
            elif path == "/api/stuck":
                # ★ 前端 loadStuck() 用的是 POST /api/stuck，旧版只注册了 GET，
                #   返回 404 纯文本 → r.json() 抛异常 → 卡住包面板永远加载不出来
                #   （连带 init() 里的 poll() 都不会执行）。实测 404。
                self._json(api_stuck())
            elif path == "/api/start":
                self._json(api_start(body))
            elif path == "/api/stop":
                self._json(api_stop())
            elif path == "/api/retry":
                self._json(api_retry(body))
            elif path == "/api/enumerate":
                self._json(api_enumerate(body))
            elif path == "/api/decide":
                self._json(api_decide(body))
            elif path == "/api/forget":
                self._json(api_forget(body))
            elif path == "/api/pending":
                self._json(api_pending((body or {}).get("pwPath") or None))
            else:
                self._send(404, b"not found", "text/plain")
        except Exception as exc:  # 任何后端异常都回给前端，不让服务挂掉
            msg = f"{type(exc).__name__}: {exc}"
            # 启动类接口若在拉起后台线程之前就抛异常，JOB.running 会卡在 True，
            # 之后所有按钮都会回「已有任务在跑」。这里把状态复位，不让界面假死。
            if path in ("/api/start", "/api/retry", "/api/enumerate"):
                with LOCK:
                    if JOB.running and not JOB.worker_started:
                        pool, JOB.pool = JOB.pool, None
                        JOB.__init__()
                        if pool:
                            pool.shutdown(wait=False, cancel_futures=True)
                msg = "启动失败（任务未开始，可重试）: " + msg
            self._json({"ok": False, "error": msg}, 500)


def _existing_url() -> str:
    """扫本机端口做 HTTP 探活，确认是不是「自己的另一个界面」。

    ★ 已彻底删掉 `_pid_alive` / `os.kill(pid, 0)`：CPython 在 Windows 上
      除 CTRL_*_EVENT 外一律调用 TerminateProcess，sig=0 也不是无害探测，
      会直接杀掉那个 PID 对应的进程（可能是用户无关的常驻任务）。
    """
    import urllib.request
    urls = []
    try:
        u = (BASE / "logs" / ".url").read_text("utf-8").strip()
        if u.startswith("http"):
            urls.append(u if u.endswith("/") else u + "/")
    except OSError:
        pass
    urls += [f"http://127.0.0.1:{p}/" for p in range(8770, 8782)]
    for u in dict.fromkeys(urls):
        try:
            d = json.load(urllib.request.urlopen(u + "api/config", timeout=0.3))
            if isinstance(d, dict) and d.get("token"):
                return u
        except Exception:
            continue
    return ""


def _acquire_instance_lock() -> bool:
    """保证全局只有一个 webui 实例。

    ★ 旧版只靠 logs/webui.pid + os.kill(pid,0)。Windows 会复用 PID，
      锁里那个号可能早就是别的进程了 → 误判「已有实例在跑」，双击没反应；
      反过来真有实例在跑时又可能换到 8771，用户盯着旧页面看错状态。
      现在优先用 HTTP 探活，PID 锁只作为兜底。
    """
    lock = BASE / "logs" / "webui.pid"
    running_url = _existing_url()
    if running_url:
        print(f"已有另一个批量解压器界面在运行：{running_url}")
        print("请直接用那个页面（本实例退出，避免两个界面状态打架）。")
        return False
    try:
        # HTTP 探活已确认「没有界面在跑」，旧 pid 锁一律当僵尸覆盖：
        # 那个 PID 很可能已被系统复用成完全无关的进程（os.kill 会误判存活）。
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text(str(os.getpid()), "utf-8")
        import atexit
        atexit.register(lambda: lock.exists() and _try_remove(lock))
        return True
    except OSError:
        # 拿不到锁文件也能继续，只是失去保护
        return True


def _try_remove(p: Path) -> None:
    try:
        p.unlink()
    except OSError:
        pass


def pick_port(start: int = 8770) -> int:
    for port in range(start, start + 40):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            # 故意不用 SO_REUSEADDR：端口被占用就直接跳过，
            # 不要允许多个实例绑同一个端口（Windows 下会抢请求）
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError("找不到可用端口")


def main() -> None:
    if not _acquire_instance_lock():
        return
    port = pick_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/"
    print("=" * 54)
    print("  批量解压器 已启动")
    print(f"  地址: {url}")
    print("  浏览器没自动打开的话，手动复制上面地址访问")
    print("  关闭本窗口即停止服务")
    print("=" * 54)
    try:
        (BASE / "logs").mkdir(exist_ok=True)
        (BASE / "logs" / ".url").write_text(url, "utf-8")
    except OSError:
        pass
    if not os.environ.get("UNPACK_NO_BROWSER"):
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
