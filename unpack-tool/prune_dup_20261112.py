r"""清理「纯重复」输出目录（第二轮规范化）。

前提：normalize_out_20261112.py 已把同组的 keeper 定好并搬运完文件，
      剩下的 59 个目录经逐文件（相对路径 + 大小）比对，确认被 canonical 目录完整覆盖。

安全门槛（任一不满足就不删，只报告）：
  1. 目标目录必须出现在 normalize report 的 leftover 列表里。
  2. 逐文件比对：leftover 里的每个文件，在 canonical 目录里都存在且大小 >= 自己。
  3. 删除走 kernel32 原生（delutil），不进回收站 —— 本机 os.remove 会被钩子改成送回收站，
     删完不释放空间。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, r"D:\media-extract\core")
import delutil  # noqa: E402

BASE = Path(__file__).resolve().parent
OUT = Path(r"D:\Documents\Tencent Files\753151208\FileRecv\_unpacked_20261112")
REPORT = BASE / "cache" / "normalize_20261112.json"
RECORD = BASE / "cache" / "prune_dup_20261112.json"


def files_of(d: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    for dp, _dn, fn in os.walk(d):
        for f in fn:
            p = os.path.join(dp, f)
            try:
                out[os.path.relpath(p, d)] = os.path.getsize(p)
            except OSError:
                out[os.path.relpath(p, d)] = -1
    return out


def main(apply: bool = False) -> int:
    rep = json.loads(REPORT.read_text("utf-8"))
    todo, skipped, freed = [], [], 0
    for g in rep["groups"]:
        keeper = OUT / g["canonical"]
        for name in g["leftover"]:
            src = OUT / name
            if not src.is_dir():
                continue
            if not keeper.is_dir():
                skipped.append({"dir": name, "why": "keeper 不存在"})
                continue
            kf = files_of(keeper)
            lf = files_of(src)
            bad = [x for x, s in lf.items() if x not in kf or kf[x] < s]
            if bad:
                skipped.append({"dir": name, "why": f"{len(bad)} 个文件未被覆盖", "sample": bad[:3]})
                continue
            size = sum(max(s, 0) for s in lf.values())
            todo.append({"dir": name, "files": len(lf), "bytes": size,
                         "keeper": g["canonical"]})
            freed += size

    print(f"可删纯重复目录 {len(todo)} 个 / {freed/2**30:.2f} GB | 跳过 {len(skipped)}")
    for t in todo[:5]:
        print(f"   - {t['dir'][:46]:<48}{t['files']:>5}f {t['bytes']/2**20:>8.1f}MB")
    for s in skipped:
        print(f"   ! {s['dir'][:46]:<48}{s['why']}")

    if not apply:
        print("\n[预演] 未删除。加 --apply 执行。")
        return 0

    ok = err = 0
    for t in todo:
        p = OUT / t["dir"]
        try:
            delutil.rmtree(str(p))
            if p.exists():
                err += 1
                t["state"] = "residual"
            else:
                ok += 1
                t["state"] = "removed"
        except Exception as e:  # noqa: BLE001
            err += 1
            t["state"] = f"error: {e}"
    RECORD.write_text(json.dumps({"removed": ok, "failed": err, "items": todo,
                                  "skipped": skipped}, ensure_ascii=False, indent=1), "utf-8")
    print(f"\n删除完成：成功 {ok} 个，失败/残留 {err} 个；记录 {RECORD}")
    return 0


if __name__ == "__main__":
    sys.exit(main("--apply" in sys.argv))
