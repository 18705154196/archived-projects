"""把 D 盘回收站里属于 FileRecv 的条目真正删掉（释放物理空间）。

背景：本机删除被文件系统过滤驱动劫持，任何删除（含 POSIX 语义）都会落进
`D:\\$RECYCLE.BIN`，`df` 看到的可用空间不变。所以删完源包还得把回收站里
对应条目清掉，空间才真的回来。

只清 orig 路径包含 `FileRecv` 的条目，别的（其它 SID/其它目录）一律不动。

用法:
    python _purge_bin_20261113.py            # 演练
    python _purge_bin_20261113.py --yes      # 真删
"""
from __future__ import annotations

import argparse
import json
import shutil
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _do_cleanup_20261113 import posix_delete  # noqa: E402

BIN = Path("D:/$RECYCLE.BIN")
MARK = "FileRecv"
LOG = Path(r"D:\unpack-tool\logs\bin_purge_20261113.jsonl")


def parse_i(p: Path) -> dict | None:
    try:
        b = p.read_bytes()
    except OSError:
        return None
    if len(b) < 24:
        return None
    ver = struct.unpack("<Q", b[0:8])[0]
    if ver == 1:
        name = b[24:24 + 520].decode("utf-16-le", "replace").split("\x00")[0]
    else:
        nchar = struct.unpack("<I", b[24:28])[0]
        name = b[28:28 + nchar * 2].decode("utf-16-le", "replace")
    return {"ver": ver, "orig": name.rstrip("\x00 ")}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--yes", action="store_true")
    args = ap.parse_args()

    free0 = shutil.disk_usage("D:").free
    picked = []
    keep = []
    for sid in BIN.iterdir():
        if not sid.is_dir():
            continue
        for i in sid.glob("$I*"):
            info = parse_i(i)
            if not info:
                continue
            rid = sid / ("$R" + i.name[2:])
            sz = rid.stat().st_size if rid.exists() else 0
            rec = {"orig": info["orig"], "i": str(i), "r": str(rid), "size": sz}
            (picked if MARK in info["orig"] else keep).append(rec)

    tot = sum(x["size"] for x in picked)
    ktot = sum(x["size"] for x in keep)
    print(f"命中 {len(picked)} 条 / {tot/2**30:.2f} GB；保留 {len(keep)} 条 / {ktot/2**30:.3f} GB")
    for x in sorted(picked, key=lambda y: -y["size"])[:5]:
        print(f"   {x['size']/2**20:8.2f} MB  {x['orig'][:90]}")
    if not args.yes:
        print("（演练模式，未删除；加 --yes 执行）")
        return 0

    ok = fail = 0
    for x in picked:
        e1 = posix_delete(Path(x["r"])) if Path(x["r"]).exists() else ""
        e2 = posix_delete(Path(x["i"])) if Path(x["i"]).exists() else ""
        err = e1 or e2
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({**x, "err": err}, ensure_ascii=False) + "\n")
        if err:
            fail += 1
            print("  FAIL", x["orig"][:70], err)
        else:
            ok += 1
    free1 = shutil.disk_usage("D:").free
    print(f"清空 {ok} 条，失败 {fail} 条；D 盘可用 {free0/2**30:.2f} -> {free1/2**30:.2f} GB "
          f"(+{(free1-free0)/2**30:.2f} GB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
