"""RAR/7z 没有可算的校验值，只能起 7z t。用 N 路分片把密码本基础条目全跑一遍。

用途：复核「那批包到底有没有被 60 秒校验超时误判掉正解」。
错误密码 7z t 约 130ms 就返回，1615 条 8 路并行约 30 秒。
"""
from __future__ import annotations

import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

BASE = Path(__file__).resolve().parent
SEVEN = BASE / "发布包_20261113" / "批量解压器完整版_20261113" / "bin" / "7z" / "7z.exe"
REL = BASE / "发布包_20261113" / "批量解压器完整版_20261113"


def worker(args):
    target, pws = args
    for pw in pws:
        r = subprocess.run([str(SEVEN), "t", "-y", "-bd", "-sccUTF-8", f"-p{pw}", str(target)],
                           capture_output=True, timeout=900)
        if r.returncode in (0, 1):
            return pw
    return None


def main() -> int:
    target = Path(sys.argv[1])
    procs = int(sys.argv[2]) if len(sys.argv) > 2 else 8
    pws = []
    seen = set()
    for f in sorted((REL / "passwords").rglob("*.txt")):
        for line in f.read_text("utf-8", "replace").splitlines():
            s = line.strip()
            if s and not s.startswith("#") and s not in seen:
                seen.add(s)
                pws.append(s)
    print(f"目标 {target.name} | 候选 {len(pws)} 条 | {procs} 路并行")
    chunk = (len(pws) + procs - 1) // procs
    jobs = [(target, pws[i:i + chunk]) for i in range(0, len(pws), chunk)]
    t0 = time.time()
    with ProcessPoolExecutor(max_workers=procs) as ex:
        for hit in ex.map(worker, jobs):
            if hit:
                print(f"★ 命中：{hit}（{time.time()-t0:.0f}s）")
                return 0
    print(f"未命中（{time.time()-t0:.0f}s / {len(pws)} 条）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
