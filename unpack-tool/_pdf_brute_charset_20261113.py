"""PDF 定长字符集穷举（可指定字符集与长度），用于 4 个共享同一密码的 PDF。

用法：
    python _pdf_brute_charset_20261113.py --chars=abc --max-width=4
    python _pdf_brute_charset_20261113.py --chars=0123456789abcdefghijklmnopqrstuvwxyz --min-width=5 --max-width=5
"""
from __future__ import annotations

import argparse
import itertools
import sys
import time
from pathlib import Path

import pdf_r4_fast as F

TARGET = Path(r"D:\Documents\Tencent Files\753151208\FileRecv\虎啊.pdf")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chars", default="abcdefghijklmnopqrstuvwxyz")
    ap.add_argument("--min-width", type=int, default=1)
    ap.add_argument("--max-width", type=int, default=5)
    a = ap.parse_args()

    if not TARGET.exists():
        print("靶文件不存在", TARGET)
        return 2
    cs = a.chars
    total = sum(len(cs) ** w for w in range(a.min_width, a.max_width + 1))
    c = F.R4Cracker(str(TARGET))
    t0 = time.perf_counter()
    n = 0
    hit = None
    for width in range(a.min_width, a.max_width + 1):
        for tup in itertools.product(cs, repeat=width):
            n += 1
            pw = "".join(tup)
            if c.check(pw.encode()):
                hit = pw
                break
            if n % 200000 == 0:
                el = time.perf_counter() - t0
                print(f"  {n}/{total}  {n/el:.0f}/s  w{width} {pw}", flush=True)
        print(f"width {width} 完成 累计 {n}/{total}  {time.perf_counter()-t0:.0f}s", flush=True)
        if hit:
            break
    el = time.perf_counter() - t0
    print(f"{'★ 命中 ' + repr(hit) if hit else '未命中'}  试了 {n}/{total} 条 / {el:.0f}s ({n/el:.0f}/s)")
    return 0 if hit else 1


if __name__ == "__main__":
    sys.exit(main())
