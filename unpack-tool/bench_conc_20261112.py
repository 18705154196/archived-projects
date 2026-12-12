r"""并发标定（多包版）：找出本机 7z 试码的最快并发数。

为什么不用单包标定：一开始拿同一个包喂所有并发度，文件被系统缓存命中，
测出 C=8 就到 95 条/秒的平台期，与真实枚举观察值（6 并发 ≈ 75 条/秒）矛盾。
真实枚举是「每个并发位各啃一个不同的包」，有冷读、有包大小差异。

所以这里让**每个并发位独占一个真实待解包**，各跑固定条数，统计总吞吐。
候选全是保证错误的字符串，7z t 不落盘，零副作用。

用法：
  python bench_conc_20261112.py --conc=4,8,12,16 --n=120
"""

from __future__ import annotations

import json
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

BASE = Path(__file__).resolve().parent
S7 = BASE / "bin" / "7z" / "7z.exe"
STATE = BASE / "cache" / "enum_state_20261112.json"
OUT_JSON = BASE / "cache" / "bench_conc_20261112.json"
SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")


def pool(k: int) -> list[Path]:
    """取 k 个真实待解包，按体积从大到小散开取，覆盖不同包型。"""
    names = list(json.loads(STATE.read_text("utf-8")).keys()) if STATE.exists() else []
    cands = [SRC / n for n in names if (SRC / n).exists()]
    cands = [p for p in cands if p.stat().st_size >= 3 * 2**20] or cands
    cands.sort(key=lambda p: p.stat().st_size)
    if len(cands) < k:  # 不够就循环复用（会带缓存，结果偏乐观，仅兜底）
        while len(cands) < k:
            cands += cands[: k - len(cands)]
    step = max(1, len(cands) // k)
    return [cands[i * step] for i in range(k)][:k]


EXTRA: list[str] = []


def one(pw: str, arc: Path) -> float:
    t0 = time.perf_counter()
    try:
        subprocess.run([str(S7), "t", "-y", "-sccUTF-8", "-bd", "-p" + pw] + EXTRA + [str(arc)],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=60, creationflags=0x08000000)
    except subprocess.TimeoutExpired:
        pass
    return time.perf_counter() - t0


def _proc_job(args: tuple[str, str, int, str]) -> list[float]:
    arc, n, tag = args[1], args[2], args[3]
    return [one(f"b{tag}{i:05d}q", Path(arc)) for i in range(n)]


def worker(idx: int, arc: Path, n: int, tag: str, lat: list[float], lock: threading.Lock) -> None:
    local = []
    for i in range(n):
        local.append(one(f"b{tag}{i:05d}q", arc))
    with lock:
        lat.extend(local)


def measure(arcs: list[Path], conc: int, n: int, mode: str = "thread") -> dict:
    lat: list[float] = []
    lock = threading.Lock()
    t0 = time.perf_counter()
    if mode == "process":
        # 进程池绕开 GIL：线程版里 CreateProcess + 管道读写都在父进程内串行
        with ProcessPoolExecutor(max_workers=conc) as ex:
            for chunk in ex.map(_proc_job, [(i, str(arcs[i]), n, f"c{conc}t{i}x") for i in range(conc)]):
                lat.extend(chunk)
    else:
        ts = [threading.Thread(target=worker, args=(i, arcs[i], n, f"c{conc}t{i}x", lat, lock))
              for i in range(conc)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
    el = time.perf_counter() - t0
    total = conc * n
    return {"conc": conc, "mode": mode, "extra": " ".join(EXTRA), "n_per_worker": n,
            "ops": total, "sec": round(el, 1), "rate": round(total / el, 1),
            "p50_ms": round(statistics.median(lat) * 1000),
            "avg_ms": round(sum(lat) / len(lat) * 1000)}


def main(concs: list[int], n: int, mode: str = "thread", extra: str = "") -> int:
    global EXTRA
    EXTRA = [x for x in extra.split() if x]
    arcs = pool(max(concs))
    sizes = [a.stat().st_size / 2**20 for a in arcs]
    print(f"标定包 {len(arcs)} 个，体积 {min(sizes):.0f}~{max(sizes):.0f} MB（真实待解包）")
    print(f"每并发位 {n} 条候选（保证错误）| 模式 {mode} | 额外参数 {' '.join(EXTRA) or '(无)'}\n")
    rows, base = [], None
    for c in concs:
        r = measure(arcs[:c], c, n, mode)
        base = base or r["rate"]
        r["speedup"] = round(r["rate"] / base, 2)
        rows.append(r)
        print(f"  并发 {c:>2}  共 {r['ops']:>5} 条  {r['sec']:>6.1f}s  "
              f"{r['rate']:>6.1f} 条/秒  单次 {r['avg_ms']:>4}ms  提速 {r['speedup']}x", flush=True)
    best = max(rows, key=lambda x: x["rate"])
    print(f"\n最快：并发 {best['conc']} → {best['rate']} 条/秒（基准并发 {concs[0]} 的 {best['speedup']}x）")
    OUT_JSON.write_text(json.dumps({"mode": mode, "extra": extra, "rows": rows, "best": best["conc"]},
                                   ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"结果写入 {OUT_JSON}")
    return 0


if __name__ == "__main__":
    cs, cnt, md, ex = [4, 8, 12, 16], 120, "thread", ""
    for a in sys.argv[1:]:
        if a.startswith("--conc="):
            cs = [int(x) for x in a.split("=", 1)[1].split(",") if x]
        elif a.startswith("--n="):
            cnt = int(a.split("=", 1)[1])
        elif a.startswith("--mode="):
            md = a.split("=", 1)[1]
        elif a.startswith("--extra="):
            ex = a.split("=", 1)[1].strip('"')
    sys.exit(main(cs, cnt, md, ex))
