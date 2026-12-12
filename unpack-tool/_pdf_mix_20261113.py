"""4 个共享同一密码的 PDF：小字符集混合穷举（补齐纯数字剩下的空白）。

依据：这 4 个文件 /O 值完全相同（4E21B5F9...05ECE），R4 的 O 只由
owner pw + user pw 决定、不含 /ID，因此它们**必然是同一个密码**。
所以只需命中一个即可全部解开，先拿最小的那个做靶子。

字符集：0-9 a-z（36），长度 1-4：36+1296+46656+1679616 = 1,727,604 条
单进程 2,400 条/秒 ≈ 12 分钟。
"""
from __future__ import annotations

import itertools
import sys
import time
from pathlib import Path

import pdf_r4_fast as F

TARGET = Path(r"D:\Documents\Tencent Files\753151208\FileRecv\虎啊.pdf")
CHARS = "0123456789abcdefghijklmnopqrstuvwxyz"


def main() -> int:
    if not TARGET.exists():
        print("靶文件不存在", TARGET)
        return 2
    c = F.R4Cracker(str(TARGET))
    t0 = time.perf_counter()
    n = 0
    hit = None
    for width in (1, 2, 3, 4):
        total = len(CHARS) ** width
        for tup in itertools.product(CHARS, repeat=width):
            n += 1
            pw = "".join(tup)
            if c.check(pw.encode()):
                hit = pw
                break
            if n % 50000 == 0:
                el = time.perf_counter() - t0
                print(f"  {n}/{1727604}  {n/el:.0f}/s  width{width} {pw}", flush=True)
        print(f"width {width} 完成（{total} 条）累计 {n} {time.perf_counter()-t0:.0f}s", flush=True)
        if hit:
            break
    el = time.perf_counter() - t0
    if hit:
        print(f"★ 命中 {hit!r}  试了 {n} 条 / {el:.0f}s")
    else:
        print(f"未命中  试了 {n} 条 / {el:.0f}s（{n/el:.0f}/s）")
    return 0 if hit else 1


if __name__ == "__main__":
    sys.exit(main())
