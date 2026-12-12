"""核对本次被工具删掉的源包，在 D 盘回收站里是否还能捞回来。只读。"""
from __future__ import annotations

import csv
import struct
from pathlib import Path

BIN = Path("D:/$RECYCLE.BIN")
CSV = Path(r"D:\unpack-tool\发布包_20261113\批量解压器完整版_20261113\logs\web_20261113_181356.csv")


def parse(p: Path) -> str:
    try:
        b = p.read_bytes()
    except OSError:
        return ""
    if len(b) < 24:
        return ""
    ver = struct.unpack("<Q", b[0:8])[0]
    if ver == 1:
        return b[24:24 + 520].decode("utf-16-le", "replace").split("\x00")[0]
    n = struct.unpack("<I", b[24:28])[0]
    return b[28:28 + n * 2].decode("utf-16-le", "replace").rstrip("\x00 ")


def main() -> None:
    items: dict[str, tuple[Path, int]] = {}
    for sid in BIN.iterdir():
        if not sid.is_dir():
            continue
        for i in sid.glob("$I*"):
            name = parse(i)
            if not name:
                continue
            r = sid / ("$R" + i.name[2:])
            items[name] = (r, r.stat().st_size if r.exists() else 0)

    rows = list(csv.DictReader(open(CSV, encoding="utf-8-sig")))
    delr = [r for r in rows if r["已删原包"] == "1"]
    names = {Path(k).name: k for k in items}
    hit = [r for r in delr if r["压缩包"] in names]
    miss = [r for r in delr if r["压缩包"] not in names]
    print(f"回收站条目 {len(items)} 条；本次被判删 {len(delr)} 个；可恢复 {len(hit)} 个；"
          f"不在回收站 {len(miss)} 个")
    tot = sum(items[names[r["压缩包"]]][1] for r in hit) if hit else 0
    print(f"可恢复体积 {tot/2**30:.2f} GB")
    for r in miss[:10]:
        print("   不在回收站:", r["压缩包"])
    if hit:
        print("   例:", hit[0]["压缩包"], "->", names[hit[0]["压缩包"]])


if __name__ == "__main__":
    main()
