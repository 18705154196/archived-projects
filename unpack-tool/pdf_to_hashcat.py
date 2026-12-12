"""把加密 PDF 转成 hashcat 10600（PDF 1.7 Level 3 / R4）哈希字符串。

hashcat 的 module_10600 解析格式（%u*%u*%u*%d*%u*%u*%s*%u*%s*%u*%s）：
    $pdf$<V>*<R>*<Length>*<P signed>*<EncryptMetadata>*<id_len>*<id_hex>*<u_len>*<U_hex>*<o_len>*<O_hex>
其中 id_len/u_len/o_len 是**字节数**（16/32/32），不是 hex 字符数。

R2/R3（V=1/2）属于 10500，格式不同，本脚本只处理 R4。
"""

import json
import struct
from pathlib import Path

SCAN = Path("cache/pdf_scan_20261112.json")
HIT = Path("cache/pdf_hits_20261112.json")


def to_hash(path: Path | str) -> tuple[str, str]:
    """返回 (hashcat 哈希串, 文件名)。"""
    from pypdf import PdfReader

    rd = PdfReader(str(path))
    if not rd.is_encrypted:
        raise ValueError("未加密")
    e = rd._encryption
    if e.V != 4:
        raise ValueError(f"V={e.V} 不是 R4，请用 10500 模式")

    P = e.P
    if P > 0x7FFFFFFF:                      # hashcat 要 signed int32
        P -= 0x100000000
    em = 1 if e.EncryptMetadata else 0
    id0 = bytes(e.id1_entry)
    u = bytes(e.values.U)
    o = bytes(e.values.O)
    h = (f"$pdf${e.V}*{e.R}*{e.Length}*{P}*{em}*"
         f"{len(id0)}*{id0.hex()}*{len(u)}*{u.hex()}*{len(o)}*{o.hex()}")
    return h, Path(path).stem


def targets(only: str = "") -> list[Path]:
    rows = json.loads(SCAN.read_text("utf-8"))
    hits = {h["path"] for h in json.loads(HIT.read_text("utf-8"))}
    out = []
    for r in rows:
        if r["state"] != "need_pw" or r["path"] in hits:
            continue
        if only and only not in r["name"]:
            continue
        p = Path(r["path"])
        if not p.exists():
            alt = list(p.parent.glob(p.stem + "*.pdf"))
            p = alt[0] if alt else p
        if p.exists():
            out.append(p)
    return out


def main() -> int:
    import tempfile

    from pypdf import PdfWriter

    # 1) 造一个已知密码的 R4 探针，验证哈希格式能被 hashcat 正确解析
    tmp = Path(tempfile.gettempdir()) / "hc_probe.pdf"
    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    w.encrypt(user_password="481455", owner_password="owner-x", algorithm="AES-128")
    with open(tmp, "wb") as fh:
        w.write(fh)
    probe_hash, _ = to_hash(tmp)
    tmp.unlink(missing_ok=True)
    print("PROBE_HASH=" + probe_hash)

    for p in targets():
        try:
            h, name = to_hash(p)
        except Exception as exc:  # noqa: BLE001
            print(f"跳过 {p.name}: {exc}")
            continue
        print(f"HASH\t{name}\t{h}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
