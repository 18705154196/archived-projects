r"""输出目录规范化：把「带扩展名」的输出目录统一成「去扩展名」，并合并重复份。

背景（2026-11-12）：
  cross_seed_20261112.py 用 `OUT/safe(p.name)` 建目录，保留了 `.zip/.1/.rar` 后缀；
  而 T0/T1 解压链路用 `stem_clean()` 去后缀。同一个包因此可能落成两个目录 → 重复份。

规则（保守，先合并再删空目录，绝不递归删数据）：
  1. 只有「目录名以可识别压缩后缀结尾」的目录才参与改名。
  2. 同组（规范化后同名）取文件数最多者为 keeper；并列时取体积大的。
  3. 搬运：把其余目录里 keeper 没有的相对路径文件 move 过去（os.replace，原子）；
     keeper 已存在同名文件则比较大小，保留大的，小的记入报告，不删除。
  4. 搬运完成后只 rmdir 空目录；非空目录一律保留并在报告里标「残留」。
  5. 全部动作写 cache/normalize_20261112.json 便于复核与回滚。
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
OUT = SRC / "_unpacked_20261112"
REPORT = BASE / "cache" / "normalize_20261112.json"

DISGUISED = {".zi删p掉", ".zip欧拉", ".tk", ".z968", ".ra", ".rar删除", ".tar删除",
             ".apk", ".tmp", ".lz4", ".002", ".001", ".003", ".z",
             ".zip", ".rar", ".7z", ".tar", ".1"}


def safe(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", name).strip(" .")[:110]


def stem_clean(name: str) -> str:
    s = name
    for _ in range(4):
        stem, ext = os.path.splitext(s)
        if ext.lower() in DISGUISED:
            s = stem
        else:
            break
    return safe(s)


def stat_dir(d: Path) -> tuple[int, int]:
    n = b = 0
    for dp, _dn, fn in os.walk(d):
        for f in fn:
            n += 1
            try:
                b += os.path.getsize(os.path.join(dp, f))
            except OSError:
                pass
    return n, b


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


def merge(src: Path, dst: Path, rep: dict) -> None:
    """把 src 里有、dst 里没有的文件搬过去；同名不同大小保留大的。"""
    for rel, size in files_of(src).items():
        sp, dp = src / rel, dst / rel
        try:
            if not dp.exists():
                dp.parent.mkdir(parents=True, exist_ok=True)
                os.replace(sp, dp)
                rep["moved"] += 1
            else:
                dsz = dp.stat().st_size
                if size > dsz:
                    os.replace(sp, dp)
                    rep["moved"] += 1
                    rep["replaced"].append(f"{dst.name}/{rel}")
                else:
                    rep["kept_dup"] += 1
        except OSError as e:
            rep["errors"].append(f"{rel}: {e}")


def prune_empty(d: Path) -> int:
    """自底向上删空目录，返回删掉的个数。非空一律跳过。"""
    removed = 0
    for dp, dn, fn in os.walk(d, topdown=False):
        p = Path(dp)
        if p == d:
            continue
        if not any(p.iterdir()):
            try:
                os.rmdir(p)
                removed += 1
            except OSError:
                pass
    try:
        if not any(d.iterdir()):
            os.rmdir(d)
            removed += 1
    except OSError:
        pass
    return removed


def main() -> int:
    if not OUT.is_dir():
        print(f"输出目录不存在：{OUT}")
        return 1
    dirs = [p for p in OUT.iterdir() if p.is_dir()]
    groups: dict[str, list[Path]] = {}
    for d in dirs:
        groups.setdefault(stem_clean(d.name), []).append(d)

    plan = []
    for canon, ds in groups.items():
        if len(ds) == 1 and ds[0].name == canon:
            continue
        ranked = sorted(ds, key=lambda p: (lambda t: (-t[0], -t[1]))(stat_dir(p)))
        plan.append((canon, ranked))

    print(f"输出目录 {len(dirs)} 个 | 需规范化 {len(plan)} 组")
    report = {"groups": [], "total_moved": 0, "total_pruned": 0}
    for canon, ranked in plan:
        keeper = ranked[0]
        rec = {"canonical": canon, "keeper": keeper.name, "merged": [],
               "renamed": None, "leftover": [], "kept_dup": 0, "moved": 0,
               "errors": [], "replaced": []}
        for other in ranked[1:]:
            n_before = len(files_of(other))
            merge(other, keeper, rec)
            rec["merged"].append({"dir": other.name, "files_before": n_before})
            pruned = prune_empty(other)
            if other.exists():
                rec["leftover"].append(other.name)
        if keeper.name != canon and not (OUT / canon).exists():
            os.rename(keeper, OUT / canon)
            rec["renamed"] = f"{keeper.name} -> {canon}"
        report["groups"].append(rec)
        report["total_moved"] += rec["moved"]
        print(f"  {keeper.name[:46]:<46} 合并{len(ranked)-1} 搬运{rec['moved']} "
              f"同名留大{len(rec['replaced'])} 残留{len(rec['leftover'])}")

    leftovers = [r["canonical"] for r in report["groups"] if r["leftover"]]
    report["leftover_groups"] = leftovers
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=1), "utf-8")
    print(f"\n搬运合计 {report['total_moved']} 个文件；有残留的组 {len(leftovers)}")
    print(f"报告：{REPORT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
