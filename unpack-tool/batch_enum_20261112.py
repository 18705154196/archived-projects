r"""第二梯队挂机枚举（T1）：对 T0 卡住的加密包，用 6.2 万条大字典依次穷举。

设计要点：
  1. 只处理未解出的包，输出沿用同一个目录，绝不产生 `_2` 重复份。
  2. 「文件名线索 + 已验证命中密码」是固定种子，永远排在候选队首
     （2026-11-12 教训：T0 启动时漏读后补的 cysjakt/cysjxs，
      导致文件名明写密码的包被误判 stuck；固定种子杜绝此类漏读）。
  3. 每 1000 条候选落一次盘，进度可见、中断可续。
  4. 每个 7z t 带 60s 硬超时；错误密码零磁盘副作用。
  5. 三阶段：代表包找系列共用密码 → 同组套用 → 其余完整挂机枚举。
  6. 命中只认 rc==0（2026-11-12 修正）：旧写法把「System ERROR: 系统找不到指定的文件」
     这类畸形候选误判为命中，hit() 失败后直接 return error，整包剩余 3 万条候选被跳过。
     现在非「错误密码」的异常只记 warn 并继续，绝不中断整包枚举。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

BASE = Path(__file__).resolve().parent
S7 = BASE / "bin" / "7z" / "7z.exe"
SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
OUT = SRC / "_unpacked_20261112"
LOG = BASE / "logs" / "enum_20261112.jsonl"
PROG = BASE / "logs" / "enum_progress_20261112.jsonl"
WARN = BASE / "logs" / "enum_warn_20261112.jsonl"
STATE = BASE / "cache" / "enum_state_20261112.json"
NO_WINDOW = 0x08000000
BAD = re.compile(r"wrong password|password is incorrect|encrypted archive", re.I)
NOTARC = re.compile(r"can ?not open.*as archive|is not archive|unsupported|unknown method", re.I)
DISGUISED = {".zi删p掉", ".zip欧拉", ".tk", ".z968", ".ra", ".rar删除", ".tar删除",
             ".apk", ".tmp", ".lz4", ".002", ".001", ".003", ".z"}
IO_LOCK = threading.Lock()
WORKERS = 8


def _spawn_probe(conc: int, n: int = 12) -> float:
    """测「每秒能起几个 7z 进程」——这就是试码链路的物理天花板。

    一条候选 = 一次 7z t 子进程，所以整条链路的吞吐 ≈ min(并发数, 进程创建上限)。
    本机实测：CreateProcess 单次约 44ms，且线程/进程两种方式都无法突破
    ~85~120 次/秒（ctypes 直连 CreateProcess 也一样，说明是 OS 级而非 Python GIL）。
    """
    import ctypes
    from ctypes import wintypes

    class _SI(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("r1", wintypes.LPWSTR), ("r2", wintypes.LPWSTR),
                    ("r3", wintypes.LPWSTR), ("x", wintypes.DWORD), ("y", wintypes.DWORD),
                    ("xs", wintypes.DWORD), ("ys", wintypes.DWORD), ("xc", wintypes.DWORD),
                    ("yc", wintypes.DWORD), ("fill", wintypes.DWORD), ("flags", wintypes.DWORD),
                    ("show", wintypes.WORD), ("r4", wintypes.WORD), ("r5", ctypes.c_void_p),
                    ("h1", wintypes.HANDLE), ("h2", wintypes.HANDLE), ("h3", wintypes.HANDLE)]

    class _PI(ctypes.Structure):
        _fields_ = [("hp", wintypes.HANDLE), ("ht", wintypes.HANDLE),
                    ("pid", wintypes.DWORD), ("tid", wintypes.DWORD)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p,
                                   ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD,
                                   ctypes.c_void_p, wintypes.LPCWSTR,
                                   ctypes.POINTER(_SI), ctypes.POINTER(_PI)]

    def one() -> None:
        si = _SI()
        si.cb = ctypes.sizeof(si)
        pi = _PI()
        if k32.CreateProcessW(str(S7), None, None, None, False, NO_WINDOW,
                              None, None, ctypes.byref(si), ctypes.byref(pi)):
            k32.WaitForSingleObject(pi.hp, 30000)
            k32.CloseHandle(pi.ht)
            k32.CloseHandle(pi.hp)

    rounds = max(1, n // conc)
    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=conc) as ex:
        for _ in range(rounds):
            list(ex.map(lambda _i: one(), range(conc)))
    el = time.perf_counter() - t0
    return rounds * conc / el


def autotune(concs: tuple[int, ...] = (2, 4, 8, 12, 16)) -> int:
    """起进程实测各并发档的吞吐，返回「够用且最小」的那档。

    取「达到最高吞吐 95% 的最小并发」而不是绝对最高值：进程创建有全局上限，
    8 和 12 只差 4%，但 12 的单次延迟是 8 的两倍，纯属互相排队。
    QQVC_ENUM_WORKERS 可强制覆盖。
    """
    forced = os.environ.get("QQVC_ENUM_WORKERS")
    if forced:
        return max(1, int(forced))
    rates: list[tuple[int, float]] = []
    for c in concs:
        try:
            r = _spawn_probe(c)
        except Exception:  # noqa: BLE001
            continue
        rates.append((c, r))
        print(f"   并发标定 {c:>2} → {r:>6.1f} 次/秒", flush=True)
    if not rates:
        return 8
    top = max(r for _, r in rates)
    pick = next(c for c, r in rates if r >= top * 0.95)
    print(f"   选定并发 {pick}（{dict(rates)[pick]:.1f} 次/秒，最高 {top:.1f}）", flush=True)
    return pick


def log(rec: dict) -> None:
    rec["ts"] = time.strftime("%H:%M:%S")
    with IO_LOCK:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"[{rec['ts']}] {rec.get('status',''):<10} {rec.get('name','')[:52]} "
          f"{rec.get('detail','')[:56]}", flush=True)


def prog(rec: dict) -> None:
    rec["ts"] = time.strftime("%H:%M:%S")
    with IO_LOCK:
        with open(PROG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def warn(rec: dict) -> None:
    rec["ts"] = time.strftime("%H:%M:%S")
    with IO_LOCK:
        with open(WARN, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def save_state(state: dict) -> None:
    with IO_LOCK:
        STATE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def safe(name: str) -> str:
    return "".join("_" if c in '<>:"/\\|?*' else c for c in name).strip(" .")


def stem_clean(p: Path) -> str:
    """与 extract_extra_20261112.py 保持一致，避免同一包出现两个输出目录。"""
    s = p.name
    for _ in range(4):
        stem, ext = os.path.splitext(s)
        if ext.lower() in DISGUISED or ext.lower() in (".zip", ".rar", ".7z", ".tar", ".lz4"):
            s = stem
        else:
            break
    return safe(s)


def run7z(args: list[str], timeout: float) -> tuple[int, str]:
    try:
        p = subprocess.run([str(S7)] + args, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           creationflags=NO_WINDOW, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return 124, "TIMEOUT"
    except OSError as e:
        return 1, f"OSERROR {e}"


def done(od: Path) -> bool:
    return od.is_dir() and any(f.is_file() and f.stat().st_size > 0 for f in od.rglob("*"))


def done_any(name: str) -> bool:
    """去后缀名 / 原名 两种目录任一已完成即算完成（cross_seed 历史遗留带后缀目录）。"""
    return done(OUT / stem_clean(Path(name))) or done(OUT / safe(name))


def hit(path: Path, pw: str) -> str:
    od = OUT / stem_clean(path)
    od.mkdir(parents=True, exist_ok=True)
    rc, txt = run7z(["x", "-y", "-sccUTF-8", "-bd", "-o" + str(od),
                     "-p" + pw, str(path)], timeout=420)
    return "" if rc == 0 and done(od) else (txt.strip().splitlines() or [""])[-1][:90]


def read_pw_log(p: Path) -> list[str]:
    out: list[str] = []
    if not p.exists():
        return out
    for l in p.read_text("utf-8", "replace").splitlines():
        try:
            r = json.loads(l)
            pw = r.get("password") if r.get("status") == "ok" else None
            if pw and pw not in out:
                out.append(pw)
        except ValueError:
            pass
    return out


def main() -> None:
    global WORKERS
    print("=== 并发自标定（约 5 秒，只看进程创建上限）===", flush=True)
    WORKERS = autotune()
    # ---------- 候选 ----------
    t0: list[str] = []
    for f in ("00_文件名线索.txt", "高命中密码本_20261112.txt"):
        for l in (BASE / "passwords" / f).read_text("utf-8").splitlines():
            s = l.strip()
            if s and not s.startswith("#") and s not in t0:
                t0.append(s)
    big = [l.strip() for l in (BASE / "dict_tiers/大字典_仅增量.txt").read_text("utf-8").splitlines()
           if l.strip()]
    focus_p = BASE / "dict_tiers/定向变体_站点域名.txt"
    focus = [l.strip() for l in focus_p.read_text("utf-8").splitlines()
             if l.strip() and not l.startswith("#")] if focus_p.exists() else []
    # ★ 文件名派生候选（曾命中 qxr）：比 6.2 万大字典便宜 60 倍，必须排在最前
    derived_p = BASE / "dict_tiers/文件名派生_20261112.txt"
    derived = [l.strip() for l in derived_p.read_text("utf-8").splitlines()
               if l.strip() and not l.startswith("#")] if derived_p.exists() else []
    cands = list(dict.fromkeys(derived + focus + big))

    # ★ 固定种子：文件名线索 + 所有已验证命中密码（T0 / 线索复扫 / 本脚本历史命中）
    seeds: list[str] = []
    for l in (BASE / "passwords" / "00_文件名线索.txt").read_text("utf-8").splitlines():
        s = l.strip()
        if s and not s.startswith("#") and s not in seeds:
            seeds.append(s)
    for f in ("logs/batch_20261112.jsonl", "logs/sweep_20261112.jsonl",
              "logs/targeted_20261112.jsonl", "logs/extra_20261112.jsonl",
              "logs/enum_20261112.jsonl"):
        for pw in read_pw_log(BASE / f):
            if pw not in seeds:
                seeds.append(pw)
    # 动态命中优先队列（同系列/同来源往往共用密码）
    hot: list[str] = list(seeds)
    print(f"固定种子 {len(seeds)} 条: {seeds}", flush=True)
    print(f"T1 候选 {len(cands)} 条 (文件名派生 {len(derived)} + 定向变体 {len(focus)} + 大字典增量；T0 的 {len(t0)} 条已排除)", flush=True)

    # ---------- 目标 ----------
    # 扩展名不能作为唯一依据：本批有 .zip欧拉 / .zi删p掉 / .TK / .z968 等
    # QQ 防屏蔽改名包。补解压脚本已把它们之中「加密」的记进 extra 日志。
    extra: set[str] = set()
    xlog = BASE / "logs" / "extra_20261112.jsonl"
    if xlog.exists():
        for l in xlog.read_text("utf-8", "replace").splitlines():
            try:
                r = json.loads(l)
                if r.get("status") == "encrypted":
                    extra.add(r["name"])
            except ValueError:
                pass
    # 已判定无解的包不再占枚举位：APK 本来就不是压缩包，损坏包的密码对了也解不开。
    # 名单来自 classify_unsolved_20261113.py 的空密码探测结果。
    dead: set[str] = set()
    kf = BASE / "cache" / "unsolved_kind_20261113.json"
    if kf.exists():
        try:
            for r in json.loads(kf.read_text("utf-8")):
                if r.get("kind") in ("损坏", "异常"):
                    dead.add(r["name"])
        except ValueError:
            pass
    targets = [p for p in SRC.rglob("*")
               if p.is_file() and OUT not in p.parents
               and p.name not in dead
               and (p.name.lower().endswith((".7z", ".rar", ".zip")) or p.name in extra)
               and not done_any(p.name)]
    if dead:
        print(f"跳过已知无解 {len(dead)} 个（APK/损坏）: {sorted(dead)}", flush=True)
    print(f"含改名加密包 {len(extra)} 个", flush=True)
    targets.sort(key=lambda x: x.stat().st_size)
    print(f"待枚举 {len(targets)} 个（已解出的自动跳过）", flush=True)
    if not targets:
        print("没有待枚举的包，全部已完成。", flush=True)
        return

    def series(p: Path) -> str:
        s = p.stem.lower()
        m = re.search(r"[a-z0-9\-]+\.(?:com|org|net|cn|cc|xyz)", s)
        if m:
            return m.group(0)
        for tag in ("sxsy", "soushu", "搜书吧", "【akt】", "冷狐"):
            if tag in s:
                return tag
        return "__misc__"

    groups: dict[str, list[Path]] = {}
    for p in targets:
        groups.setdefault(series(p), []).append(p)
    reps = [sorted(v, key=lambda x: x.stat().st_size)[0] for v in groups.values()]
    rest = [p for p in targets if p not in set(reps)]
    print(f"系列分组 {len(groups)} 组 | 代表包 {len(reps)} | 其余 {len(rest)}", flush=True)
    for k, v in sorted(groups.items(), key=lambda kv: -len(kv[1]))[:8]:
        print(f"   {k[:28]:<28} {len(v)} 个", flush=True)

    state = {}
    if STATE.exists():
        try:
            state = json.loads(STATE.read_text("utf-8"))
        except ValueError:
            state = {}

    def promote(pw: str) -> None:
        with IO_LOCK:
            if pw in hot:
                hot.remove(pw)
            hot.insert(0, pw)
            del hot[24:]

    def process(path: Path) -> dict:
        if done_any(path.name):
            return {"name": path.name, "status": "skipped", "detail": "已有成果"}
        offset = int(state.get(path.name, 0))
        with IO_LOCK:
            seq = list(dict.fromkeys(seeds + hot + cands))
        t0_ = time.time()
        for i, pw in enumerate(seq):
            if i < offset and pw not in seeds and pw not in hot:
                continue
            rc, txt = run7z(["t", "-y", "-sccUTF-8", "-bd", "-p" + pw, str(path)], timeout=60)
            if rc == 124:
                # ★ 单次 60 秒超时几乎都是环境抖动（复跑同一条实测 0.06 秒），
                # 不是「这条候选会卡死」。旧写法一超时就整包落断点退出，结果
                # 83 个包全卡在断点上永远推进不了。这里给同一条候选一次长超时
                # 重试，仍超时才认账。
                rc, txt = run7z(["t", "-y", "-sccUTF-8", "-bd", "-p" + pw, str(path)], timeout=180)
            if NOTARC.search(txt) and not BAD.search(txt):
                return {"name": path.name, "status": "unsupported",
                        "detail": (txt.strip().splitlines() or [""])[-1][:90]}
            if rc == 124:
                state[path.name] = i
                return {"name": path.name, "status": "timeout", "tried": i + 1,
                        "detail": "单次校验超时"}
            # 命中只认 rc==0。畸形候选（含 " | ^ & 等字符）会让 7z 返回
            # rc=2 / System ERROR: 系统找不到指定的文件，输出里没有 Wrong password，
            # 旧写法把它当命中并 return error，导致整包剩余 3 万条候选被跳过。
            if rc == 0:
                msg = hit(path, pw)
                if not msg:
                    promote(pw)
                    return {"name": path.name, "status": "ok", "password": pw,
                            "tried": i + 1, "sec": round(time.time() - t0_, 1)}
                return {"name": path.name, "status": "extract_fail", "password": pw,
                        "tried": i + 1, "detail": msg}
            # 非「错误密码」的异常：留痕后继续，绝不终止整包枚举。
            if not BAD.search(txt):
                warn({"name": path.name, "pw": pw, "rc": rc,
                      "detail": (txt.strip().splitlines() or [""])[-1][:90]})
            if (i + 1) % 1000 == 0:
                state[path.name] = i + 1
                prog({"name": path.name, "idx": i + 1, "total": len(seq),
                      "sec": round(time.time() - t0_, 1)})
                if (i + 1) % 5000 == 0:
                    print(f"    ... {path.name[:34]:<34} {i+1}/{len(seq)} "
                          f"{round(time.time()-t0_)}s", flush=True)
                save_state(state)
        return {"name": path.name, "status": "exhausted", "tried": len(seq),
                "detail": "6.2 万条全试完仍无匹配", "sec": round(time.time() - t0_, 1)}

    def collect(batch: list[Path]) -> list[dict]:
        out = []
        # 并发数由 main() 里的 autotune() 现场标定（QQVC_ENUM_WORKERS 可强制覆盖）。
        # 换 CPU/内存后实测：单条候选=一次 7z t 子进程，瓶颈是进程创建（单次 44ms，
        # 线程/进程都突破不了 ~120 次/秒），C 超过 8~12 后只是把单次延迟从 83ms 拉到 196ms。
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            futs = {ex.submit(process, p): p for p in batch}
            for fut in as_completed(futs):
                try:
                    r = fut.result()
                except Exception as exc:
                    r = {"name": futs[fut].name, "status": "error",
                         "detail": f"{type(exc).__name__}: {exc}"[:100]}
                log(r)
                out.append(r)
                save_state(state)
        return out

    # 第 1 阶段：每组只跑 1 个代表包，找出该系列的共用密码
    print("\n=== 阶段1：代表包枚举 ===", flush=True)
    rep_results = collect(reps)
    series_pw: dict[str, str] = {}
    for r in rep_results:
        if r.get("status") == "ok" and r.get("password"):
            for k, v in groups.items():
                if any(x.name == r["name"] for x in v):
                    series_pw[k] = r["password"]
                    break
    print(f"系列命中密码: {series_pw}", flush=True)

    # 第 2 阶段：同组其余包先直接套用该系列密码（几乎零成本）
    print("\n=== 阶段2：同系列套用命中密码 ===", flush=True)
    remain: list[Path] = []
    for p in rest:
        pw = series_pw.get(series(p))
        if not pw:
            remain.append(p)
            continue
        rc, txt = run7z(["t", "-y", "-sccUTF-8", "-bd", "-p" + pw, str(p)], timeout=60)
        if rc == 0 or (rc != 0 and not BAD.search(txt)):
            msg = hit(p, pw)
            log({"name": p.name, "status": "ok" if not msg else "error",
                 "password": pw, "detail": msg or "同系列密码直接命中"})
        else:
            remain.append(p)
    print(f"套用后仍需枚举: {len(remain)} 个", flush=True)

    # 第 3 阶段：剩余包完整挂机枚举
    if remain:
        print(f"\n=== 阶段3：剩余 {len(remain)} 个完整枚举 ===", flush=True)
        for pw in series_pw.values():
            promote(pw)
        collect(remain)
    save_state(state)
    rs = [json.loads(l) for l in LOG.read_text("utf-8").splitlines() if l.strip()]
    print("\n=== T1 汇总 ===", dict(Counter(r["status"] for r in rs)), flush=True)
    print("命中密码:", list(dict.fromkeys(r["password"] for r in rs if r.get("password"))), flush=True)


if __name__ == "__main__":
    main()
