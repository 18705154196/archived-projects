# -*- coding: utf-8 -*-
"""通用「包内分片并行」试密码：把一个包的候选切成 N 片，N 个进程各跑一片，谁命中整体停。

用于 ZIP(非 AES)/RAR/7z 等没有快速校验值可算的格式。
用法：
  python _pwpar_20261113.py <压缩包> [--procs 8] [--variants] [--limit N]
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

SEVENZ = Path(r"D:\unpack-tool\发布包_20261113\批量解压器完整版_20261113\bin\7z\7z.exe")
RELROOT = Path(r"D:\unpack-tool\发布包_20261113\批量解压器完整版_20261113")


def _worker(args):
    pws, target = args
    for pw in pws:
        try:
            r = subprocess.run([str(SEVENZ), "t", "-y", "-bd", "-sccUTF-8", f"-p{pw}", target],
                               capture_output=True, timeout=300)
        except subprocess.TimeoutExpired:
            continue
        if r.returncode == 0:
            return pw
    return None


def build_candidates(variants: bool) -> list[str]:
    sys.path.insert(0, str(RELROOT))
    from core.passwords import Vault
    v = Vault(RELROOT / "cache")
    v.load_path(RELROOT / "passwords")
    return list(v.candidates(variants=variants))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("target")
    ap.add_argument("--procs", type=int, default=8)
    ap.add_argument("--variants", action="store_true")
    ap.add_argument("--chunk", type=int, default=400)
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()

    cands = build_candidates(a.variants)
    if a.limit:
        cands = cands[:a.limit]
    chunks = [(cands[i:i + a.chunk], a.target) for i in range(0, len(cands), a.chunk)]
    print(f"候选 {len(cands)} 条，分 {len(chunks)} 片，并发 {a.procs}", flush=True)

    t0 = time.time()
    done = 0
    with ProcessPoolExecutor(max_workers=a.procs) as ex:
        for hit in ex.map(_worker, chunks, chunksize=1):
            done += a.chunk
            if hit:
                print(f"\n>>> 命中：{hit}  （{time.time()-t0:.0f}s，已试约 {done} 条）", flush=True)
                ex.shutdown(wait=False, cancel_futures=True)
                return 0
    print(f"\n未命中（{time.time()-t0:.0f}s / {len(cands)} 条）", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
