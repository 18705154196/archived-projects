r"""28GB 字典的结构判定 + 关键字计数（快版）。

上一版太慢的原因：字典里几乎每个分块都能命中（"acg"/"loli" 这类短串天然存在于全排列里），
于是每块都把 64MB 拆成几百万行、再逐行跑 11 个分支的正则 —— 实际只有 4 MB/s。

这版换成：
  1. 用 `[^\r\n]{6}` 判断「有没有长度 ≥6 的行」——固定量词、无分支，速度接近裸读；
  2. 关键字用 bytes.count（C 层字符串扫描），不用正则。
"""
from __future__ import annotations

import re
import time
from pathlib import Path

WL = Path(r"F:\迅雷下载\压缩包密码破解\28GB超大密码字典_28GBwordlist.txt")
CHUNK = 128 << 20
LONG = re.compile(rb"[^\r\n]{6}")
KEYS = [b"soushu", b"sxsy", b"dushu", b"loli", b"cysj", b"acg", b"shu20"]


def main() -> int:
    total = WL.stat().st_size
    cnt = {k: 0 for k in KEYS}
    long_at = None
    read = 0
    t0 = time.time()
    with WL.open("rb") as f:
        while True:
            buf = f.read(CHUNK)
            if not buf:
                break
            if long_at is None:
                m = LONG.search(buf)
                if m:
                    long_at = read + m.start()
            for k in KEYS:
                cnt[k] += buf.count(k)
            read += len(buf)
            if read % (CHUNK * 16) == 0:
                el = time.time() - t0
                print(f"  {read/2**30:.0f}/{total/2**30:.0f} GiB  {read/el/2**20:.0f} MiB/s", flush=True)
    el = time.time() - t0
    print(f"\n扫完 {read/2**30:.2f} GiB，用时 {el:.0f}s（{read/el/2**20:.0f} MiB/s）", flush=True)
    if long_at is None:
        print("★ 全文没有任何长度 ≥6 的行 —— 这个字典只覆盖 1~5 个字符", flush=True)
    else:
        print(f"存在长度 ≥6 的行，首个位置偏移 {long_at:,}", flush=True)
    print("关键字出现次数（区分大小写，仅小写形式）：", flush=True)
    for k, v in cnt.items():
        print(f"  {k.decode():>8}: {v:,}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
