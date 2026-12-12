"""比较 4 个待破 PDF 的 /U /O /ID 指纹，判断是否同一条密码。

/O 由 owner 密码 + user 密码共同派生，/U 由 user 密码派生。
若 /O 完全相同 → 同一对 (owner, user) 密码，破一个即全破。
若只有 /U 相同 → 同一 user 密码。
"""

import json
from pathlib import Path

SCAN = Path("cache/pdf_scan_20261112.json")
HIT = Path("cache/pdf_hits_20261112.json")


def main() -> int:
    import pdf_r4_fast as F

    rows = json.loads(SCAN.read_text("utf-8"))
    hits = {h["path"] for h in json.loads(HIT.read_text("utf-8"))}
    seen: dict[str, list[str]] = {"U": [], "O": []}
    print(f"{'文件':<22}{'R':>3}{'Key':>6}  U[0:8]    O[0:8]    ID0[0:8]")
    for r in rows:
        if r["state"] != "need_pw" or r["path"] in hits:
            continue
        p = Path(r["path"])
        if not p.exists():
            alt = list(p.parent.glob(p.stem + "*.pdf"))
            p = alt[0] if alt else p
        if not p.exists():
            continue
        c = F.R4Cracker(p)
        print(f"{p.stem[:20]:<22}{c.rev:>3}{c.n * 8:>6}  "
              f"{c.U[:8].hex()}  {c.O[:8].hex()}  {c.id1[:8].hex()}")
        seen["U"].append(c.U[:8].hex())
        seen["O"].append(c.O[:8].hex())

    print()
    for k, v in seen.items():
        uniq = len(set(v))
        print(f"{k} 唯一值 {uniq} / 共 {len(v)}  → "
              f"{'全部相同（同一密码）' if uniq == 1 else '各文件不同'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
