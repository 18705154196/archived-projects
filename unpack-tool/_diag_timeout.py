r"""诊断：复现 T1 的「单次校验超时」——找出到底哪条候选会让 7z 卡 60 秒。

用法：
  ./.venv/Scripts/python.exe -u _diag_timeout.py --arc="忘欢.rar" --from=21300 --n=300
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
S7 = BASE / "bin" / "7z" / "7z.exe"
SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")


def build_cands() -> list[str]:
    def lines(p: Path) -> list[str]:
        return [l.strip() for l in p.read_text("utf-8", "replace").splitlines()
                if l.strip() and not l.startswith("#")]

    big = lines(BASE / "dict_tiers/大字典_仅增量.txt")
    focus = lines(BASE / "dict_tiers/定向变体_站点域名.txt")
    derived = lines(BASE / "dict_tiers/文件名派生_20261112.txt")
    return list(dict.fromkeys(derived + focus + big))


def main() -> int:
    arc, start, n = "", 0, 200
    for a in sys.argv[1:]:
        if a.startswith("--arc="):
            arc = a.split("=", 1)[1]
        elif a.startswith("--from="):
            start = int(a.split("=", 1)[1])
        elif a.startswith("--n="):
            n = int(a.split("=", 1)[1])
    path = SRC / arc
    if not path.exists():
        raise SystemExit(f"找不到 {path}")
    seq = build_cands()
    print(f"候选 {len(seq)} 条；{path.name} 体积 {path.stat().st_size/1024:.0f}KB；"
          f"试 {start} ~ {start+n}", flush=True)
    slow, tot = [], 0.0
    for i in range(start, min(start + n, len(seq))):
        pw = seq[i]
        t0 = time.perf_counter()
        try:
            p = subprocess.run([str(S7), "t", "-y", "-sccUTF-8", "-bd", "-p" + pw, str(path)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, creationflags=0x08000000, timeout=60)
            rc, el = p.returncode, time.perf_counter() - t0
            tail = (p.stdout or b"").decode("utf-8", "replace").strip().splitlines()
            last = tail[-1][:60] if tail else ""
        except subprocess.TimeoutExpired:
            print(f"  ★ 第 {i} 条候选挂住 >60s：{pw!r}", flush=True)
            slow.append((i, pw, 60.0))
            continue
        tot += el
        if el > 3:
            slow.append((i, pw, round(el, 1)))
            print(f"  ! 第 {i} 条 {el:.1f}s rc={rc} {pw!r} {last}", flush=True)
    done = min(start + n, len(seq)) - start
    print(f"\n共 {done} 条，总耗时 {tot:.1f}s，均 {tot/max(1,len(slow)+done-len(slow)):.3f}s；"
          f"慢条 {len(slow)} 条", flush=True)
    for i, pw, el in slow[:20]:
        print(f"   {i:>6}  {el:>6}s  {pw!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
