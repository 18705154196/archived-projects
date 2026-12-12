"""查两件事：
1) 文件名是纯数字的 PDF，密码是否就是文件名（验证「文件名即密码」这条规律）
2) 4 个待破 PDF 在解压产物里有没有同名/同大小副本（那份可能未加密或带密码标记）
"""

import json
from pathlib import Path

SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
OUT = SRC / "_unpacked_20261112"
SCAN = Path("cache/pdf_scan_20261112.json")
HIT = Path("cache/pdf_hits_20261112.json")


def main() -> int:
    import pdf_r4_fast as F

    rows = {r["path"]: r for r in json.loads(SCAN.read_text("utf-8"))}
    hits = {h["path"]: h for h in json.loads(HIT.read_text("utf-8"))}

    # ---- 1) 纯数字文件名 ----
    print("=== 文件名是纯数字的 PDF ===")
    for p in sorted(SRC.glob("*.pdf")):
        stem = p.stem.split("密码")[0].strip()
        if not stem.isdigit():
            continue
        rec = rows.get(str(p)) or rows.get(str(p.resolve()))
        st = rec["state"] if rec else "?"
        pw = hits.get(str(p), {}).get("password")
        note = f"已破={pw}" if pw else st
        trial = ""
        if st in ("need_pw", "encrypted") and p.exists():
            try:
                c = F.R4Cracker(p)
                trial = f" 文件名当密码→{'命中' if c.check(stem.encode()) else '不中'}"
            except Exception as exc:  # noqa: BLE001
                trial = f" ({exc})"
        print(f"  {p.name[:44]:<46} {st:<12}{note}{trial}")

    # ---- 2) 解压产物里的同名副本 ----
    print("\n=== 待破 PDF 在解压产物里的副本 ===")
    need = []
    for path, r in rows.items():
        if r["state"] == "need_pw" and path not in hits:
            pp = Path(path)
            if not pp.exists():
                alt = list(pp.parent.glob(pp.stem + "*.pdf"))
                pp = alt[0] if alt else pp
            if pp.exists():
                need.append(pp)
    all_pdf = [q for q in OUT.rglob("*.pdf")] if OUT.is_dir() else []
    print(f"解压产物里 PDF 共 {len(all_pdf)} 个")
    for p in need:
        same = [q for q in all_pdf if q.name == p.name]
        by_size = [q for q in all_pdf if q.stat().st_size == p.stat().st_size]
        print(f"  {p.stem[:20]:<22} 同名 {len(same)} 个 / 同大小 {len(by_size)} 个")
        for q in (same + by_size)[:3]:
            print(f"      → {q}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
