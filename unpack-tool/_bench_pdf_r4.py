"""对比自实现 R4 校验器与 pypdf verify() 的单进程吞吐。

用真实待破的 R4 目标做基准（都是错密码，走完整计算路径，不是快速返回）。
"""

import json
import time
from pathlib import Path

import pdf_r4_fast as F
from pypdf import PdfReader

SCAN = Path("cache/pdf_scan_20261112.json")
HIT = Path("cache/pdf_hits_20261112.json")


def main() -> int:
    rows = json.loads(SCAN.read_text("utf-8"))
    hits = {h["path"] for h in json.loads(HIT.read_text("utf-8"))}
    targets = [r for r in rows if r["state"] == "need_pw" and r["path"] not in hits]
    if not targets:
        print("没有待破目标")
        return 0

    path = Path(targets[0]["path"])
    if not path.exists():
        alt = list(path.parent.glob(path.stem + "*.pdf"))
        path = alt[0] if alt else path
    c = F.R4Cracker(path)
    print(f"基准文件 R={c.rev} {c.n * 8}bit  待破目标 {len(targets)} 个")

    # ---- 自实现 ----
    cands = [b"%06d" % i for i in range(3000)]
    t0 = time.perf_counter()
    for pw in cands:
        c.check(pw)
    el = time.perf_counter() - t0
    fast = len(cands) / el
    print(f"自实现   : {fast:>8,.0f} 条/秒  单次 {el / len(cands) * 1000:.3f}ms")

    # ---- pypdf ----
    rd = PdfReader(str(path))
    enc = rd._encryption
    n = min(300, len(cands))
    t0 = time.perf_counter()
    for pw in cands[:n]:
        enc.verify(pw)
    el = time.perf_counter() - t0
    slow = n / el
    print(f"pypdf    : {slow:>8,.0f} 条/秒  单次 {el / n * 1000:.3f}ms")
    print(f"加速比   : {fast / slow:.1f}x")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
