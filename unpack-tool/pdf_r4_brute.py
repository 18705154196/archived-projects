"""PDF R4 定宽数字并行爆破。

单进程实测 2,700 条/秒（pdf_r4_fast.check），比 pypdf verify 快 3.3 倍。
本脚本把同一个文件的候选空间按 `i % 分片数` 切给多个进程，近线性扩展。

用法：
    python pdf_r4_brute.py --width=7 --procs=2          # 4 个待破文件，各 2 进程
    python pdf_r4_brute.py --width=8 --procs=2 --only=虎啊
"""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import sys
import time
from pathlib import Path

SCAN = Path("cache/pdf_scan_20261112.json")
HIT = Path("cache/pdf_hits_20261112.json")
OUT = Path("cache/pdf_r4_brute_20261112.jsonl")


def targets(only: str = "") -> list[Path]:
    rows = json.loads(SCAN.read_text("utf-8"))
    hits = {h["path"] for h in json.loads(HIT.read_text("utf-8"))}
    out: list[Path] = []
    for r in rows:
        if r["state"] != "need_pw" or r["path"] in hits:
            continue
        if only and only not in r["name"]:
            continue
        p = Path(r["path"])
        if not p.exists():
            alt = list(p.parent.glob(p.stem + "*.pdf"))
            p = alt[0] if alt else p
        if p.exists():
            out.append(p)
    return out


def _worker(path: str, width: int, shard: int, shards: int) -> None:
    import pdf_r4_fast as F

    c = F.R4Cracker(path)
    lo, hi = 10 ** (width - 1), 10 ** width
    t0 = time.perf_counter()
    n = 0
    hit = None
    for i in range(lo + shard, hi, shards):
        n += 1
        if c.check(b"%d" % i):
            hit = str(i)
            break
    el = time.perf_counter() - t0
    rec = {"name": Path(path).name, "width": width, "shard": shard, "shards": shards,
           "tried": n, "sec": round(el, 1), "rate": round(n / el, 1) if el else 0,
           "hit": hit, "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
    line = json.dumps(rec, ensure_ascii=False)
    print(line, flush=True)
    with open(OUT, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def main() -> int:
    width, procs, only = 7, 2, ""
    for a in sys.argv[1:]:
        if a.startswith("--width="):
            width = int(a.split("=", 1)[1])
        elif a.startswith("--procs="):
            procs = int(a.split("=", 1)[1])
        elif a.startswith("--only="):
            only = a.split("=", 1)[1]

    tg = targets(only)
    if not tg:
        print("没有待破目标")
        return 0
    total = 9 * 10 ** (width - 1)
    print(f"{width} 位数字爆破 · 目标 {len(tg)} 个 · 每文件 {total:,} 条 · 每文件 {procs} 进程",
          flush=True)

    ctx = mp.get_context("spawn")
    procs_list = []
    for p in tg:
        for s in range(procs):
            pr = ctx.Process(target=_worker, args=(str(p), width, s, procs))
            pr.start()
            procs_list.append((p, pr))
    for p, pr in procs_list:
        pr.join()

    hits: dict[str, str] = {}
    if OUT.exists():
        for line in OUT.read_text("utf-8").splitlines():
            try:
                r = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if r.get("hit") and r.get("width") == width:
                hits[r["name"]] = r["hit"]
    print(f"\n新增命中 {len(hits)} 个", flush=True)
    for k, v in hits.items():
        print(f"  ★ {k} → {v}", flush=True)
    return 0


if __name__ == "__main__":
    mp.freeze_support()
    raise SystemExit(main())
