"""从未解密的 PDF 原始字节里找线索：加密器指纹、Info 字典残留、XMP 片段。

加密只针对 stream 与 string 对象；结构关键字（/Producer、/Creator、/Title）本身
若在未加密的字典里仍可明文看到，能反推生成工具，进而猜密码规则。
"""

import json
import re
from pathlib import Path

SCAN = Path("cache/pdf_scan_20261112.json")
HIT = Path("cache/pdf_hits_20261112.json")

KEYS = (b"/Producer", b"/Creator", b"/Title", b"/Author", b"/Filter", b"/Encrypt",
        b"/ID", b"/R ", b"/V ", b"/Length", b"/StmF", b"/CF", b"/Permissions")

TOOLS = (b"Foxit", b"Adobe", b"PDF-XChange", b"pdfFactory", b"WPS", b"Nitro",
         b"GPL Ghostscript", b"qpdf", b"iText", b"pdftk", b"Skia", b"Chromium",
         b"Microsoft", b"Word", b"PowerPoint", b"Cairo", b"OpenOffice", b"LibreOffice")


def main() -> int:
    rows = json.loads(SCAN.read_text("utf-8"))
    hits = {h["path"] for h in json.loads(HIT.read_text("utf-8"))}
    for r in rows:
        if r["state"] != "need_pw" or r["path"] in hits:
            continue
        p = Path(r["path"])
        if not p.exists():
            alt = list(p.parent.glob(p.stem + "*.pdf"))
            p = alt[0] if alt else p
        if not p.exists():
            continue
        raw = p.read_bytes()
        head = raw[:4096]
        print(f"\n=== {p.name}  {len(raw) / 2**20:.1f} MB ===")
        print("  头部:", head[:8].decode("latin-1").strip())
        for t in TOOLS:
            if t.lower() in raw.lower():
                idx = raw.lower().find(t.lower())
                print(f"  工具指纹 {t.decode()}: ...{raw[max(0, idx - 40):idx + 60]!r}")
        for k in KEYS[:2] + KEYS[3:5]:
            idx = raw.find(k)
            if idx >= 0:
                seg = raw[idx:idx + 120].split(b">>")[0]
                if b"(" in seg and seg.count(b"(") == seg.count(b")"):
                    print(f"  {k.decode()}: {seg[:110]!r}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
