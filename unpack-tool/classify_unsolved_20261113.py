r"""把未解出包分成三类：真加密 / 损坏 / 未加密但格式异常。

判据：`7z t` 不带 -p（空密码）。
  - 输出含 "Wrong password"        → 真加密，值得继续枚举
  - 输出含 "Data Error"/"CRC Failed" → 流已解密但数据坏，密码无用（源损坏）
  - rc==0                           → 根本没加密（之前判定有误）
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
S7 = BASE / "bin" / "7z" / "7z.exe"
SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
OUT = SRC / "_unpacked_20261112"
DIS = {".zip", ".rar", ".7z", ".tar", ".lz4", ".zi删p掉", ".zip欧拉", ".tk", ".z968",
       ".ra", ".rar删除", ".tar删除", ".apk", ".tmp", ".002", ".001", ".003", ".z", ".1"}
SKIP_EXT = {".docx", ".xlsx", ".pptx", ".epub", ".doc", ".xls", ".ppt", ".txt", ".pdf"}


def safe(n: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", n).strip(" .")[:110]


def stem_clean(p: Path) -> str:
    s = p.name
    for _ in range(4):
        st, ex = Path(s).stem, Path(s).suffix
        if ex.lower() in DIS:
            s = st
        else:
            break
    return safe(s)


def has_output(name: str) -> bool:
    for c in (stem_clean(Path(name)), safe(name)):
        d = OUT / c
        if d.is_dir() and any(f.is_file() and f.stat().st_size > 0 for f in d.rglob("*")):
            return True
    return False


def magic(p: Path) -> bool:
    try:
        h = p.open("rb").read(8)
    except OSError:
        return False
    return (h.startswith(b"PK\x03\x04") or h.startswith(b"Rar!\x1a\x07")
            or h.startswith(b"7z\xbc\xaf\x27\x1c"))


def main() -> int:
    rows = []
    for p in sorted(SRC.iterdir()):
        if not p.is_file() or not magic(p) or has_output(p.name):
            continue
        if p.suffix.lower() in SKIP_EXT and p.suffix.lower() != ".txt":
            rows.append({"name": p.name, "kind": "非压缩包(办公/电子书)", "detail": p.suffix.lower()})
            continue
        r = subprocess.run([str(S7), "t", "-y", "-sccUTF-8", "-bd", "-p", str(p)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, creationflags=0x08000000, timeout=300)
        txt = (r.stdout or b"").decode("utf-8", "replace")
        if r.returncode == 0:
            kind, detail = "未加密", "空密码即可测试通过"
        elif "Wrong password" in txt or "Data Error in encrypted" in txt:
            kind, detail = "真加密", "空密码报 Wrong password"
        elif "CRC Failed" in txt or "Data Error" in txt:
            kind, detail = "损坏", "已能解密但校验失败"
        else:
            kind = "异常"
            detail = (txt.strip().splitlines() or [""])[-1][:70]
        rows.append({"name": p.name, "kind": kind, "detail": detail,
                     "size": p.stat().st_size})
    print(f"共 {len(rows)} 个")
    from collections import Counter
    for k, v in Counter(r["kind"] for r in rows).most_common():
        print(f"  {k:<20}{v}")
    print()
    for r in rows:
        if r["kind"] != "真加密":
            print(f"  [{r['kind']}] {r['name'][:56]}  | {r['detail']}")
    (BASE / "cache" / "unsolved_kind_20261113.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=1), "utf-8")
    print("\n写入 cache/unsolved_kind_20261113.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
