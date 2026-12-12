"""盘点 D 盘回收站条目（解析 $I 记录），并与本轮删除清单对照。

只读，不做任何删除。
"""
from __future__ import annotations

import json
import struct
import sys
from pathlib import Path

BIN = Path(r"D:\$RECYCLE.BIN")
LOG = Path(r"D:\unpack-tool\logs\cleanup_run_20261113.jsonl")


def parse_i(p: Path) -> dict | None:
    try:
        b = p.read_bytes()
    except OSError:
        return None
    if len(b) < 24:
        return None
    ver = struct.unpack("<Q", b[0:8])[0]
    size = struct.unpack("<Q", b[8:16])[0]
    if ver == 1:
        name = b[24:24 + 520].decode("utf-16-le", "replace").split("\x00")[0]
    else:
        nchar = struct.unpack("<I", b[24:28])[0]
        name = b[28:28 + nchar * 2].decode("utf-16-le", "replace")
    return {"ver": ver, "size": size, "orig": name}


def main() -> None:
    ours = set()
    if LOG.exists():
        for line in LOG.read_text("utf-8").splitlines():
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("result") == "deleted":
                ours.add(r["path"].lower())

    total_all = total_hit = 0
    hits = []
    others = []
    for sid in BIN.iterdir():
        if not sid.is_dir():
            continue
        for i in sid.glob("$I*"):
            info = parse_i(i)
            if not info:
                continue
            rid = sid / ("$R" + i.name[2:])
            on_disk = rid.stat().st_size if rid.exists() else 0
            info.update(sid=sid.name, r=str(rid), on_disk=on_disk, i=str(i))
            total_all += on_disk
            if info["orig"].lower() in ours:
                total_hit += on_disk
                hits.append(info)
            else:
                others.append(info)
    print(f"回收站总计 {total_all/2**30:.2f} GB；命中本轮删除 {len(hits)} 条 / {total_hit/2**30:.2f} GB")
    print(f"其它条目 {len(others)} 条 / {(total_all-total_hit)/2**30:.2f} GB")
    rest = sorted(others, key=lambda x: -x["on_disk"])[:10]
    for o in rest:
        print(f"   {o['on_disk']/2**20:8.2f} MB  {o['orig'][:90]}")
    Path(r"D:\unpack-tool\logs\bin_inventory_20261113.json").write_text(
        json.dumps({"hits": hits, "others": others}, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
