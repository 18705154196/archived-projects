"""把 C 盘输出目录里「图片/证件」两类的现状，镜像到 H 盘那份副本。

只处理这两类（这次复检只动了这两类）：C 有的补到 H，C 没有的从 H 删掉。
其他类别一个字节都不碰。用法：
  python tools\同步H盘.py [--dry-run]
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys

SRC = r'<实测输出目录>'
DST = r'<归档输出盘>\微信4.0提取_20261206'
CATS = ("图片", "证件")


def walk_rel(root: str, cats):
    out = {}
    for cat in cats:
        base = os.path.join(root, cat)
        if not os.path.isdir(base):
            continue
        for dirpath, _dirs, files in os.walk(base):
            for f in files:
                full = os.path.join(dirpath, f)
                out[os.path.relpath(full, root)] = os.path.getsize(full)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    src = walk_rel(SRC, CATS)
    dst = walk_rel(DST, CATS)
    print("C 侧 %d 件，H 侧 %d 件" % (len(src), len(dst)))

    add = [k for k in src if k not in dst]
    dele = [k for k in dst if k not in src]
    print("需补到 H：%d 件；需从 H 删：%d 件" % (len(add), len(dele)))
    if args.dry_run:
        for k in add[:5] + dele[:5]:
            print("  ", k)
        return 0

    for rel in add:
        s = os.path.join(SRC, rel)
        d = os.path.join(DST, rel)
        os.makedirs(os.path.dirname(d), exist_ok=True)
        shutil.copy2(s, d)
    for rel in dele:
        try:
            os.remove(os.path.join(DST, rel))
        except OSError as exc:
            print("删不掉", rel, exc)

    src2 = walk_rel(SRC, CATS)
    dst2 = walk_rel(DST, CATS)
    same = set(src2) == set(dst2) and all(src2[k] == dst2[k] for k in src2)
    print("同步后：C %d 件 / H %d 件，一致：%s" % (len(src2), len(dst2), same))
    return 0 if same else 1


if __name__ == "__main__":
    sys.exit(main())