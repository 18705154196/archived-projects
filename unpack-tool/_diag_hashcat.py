"""诊断 hashcat 10500 是否能处理 V=4/R=4：先用 R=3（RC4-128）样本做对照。

若 R=3 能破而 R=4 不能 → hashcat 10500 不支持 V=4（Acrobat 9 的 AES-128/RC4-128）。
若两者都不能 → 哈希串格式（尤其 /ID 编码）有问题。
"""

import subprocess
import sys
import tempfile
from pathlib import Path

HC = Path(r"D:\unpack-tool\tools\hashcat-6.2.6\hashcat.exe")
POT = Path(r"D:\unpack-tool\tools\hashcat-6.2.6\_diag.pot")


def make_pdf(algorithm: str, password: str) -> Path:
    from pypdf import PdfWriter

    p = Path(tempfile.gettempdir()) / f"diag_{algorithm.replace('-', '')}.pdf"
    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    w.encrypt(user_password=password, owner_password="owner-x", algorithm=algorithm)
    with open(p, "wb") as fh:
        w.write(fh)
    return p


def to_hash(path: Path) -> str:
    from pypdf import PdfReader

    e = PdfReader(str(path))._encryption
    P = e.P - 0x100000000 if e.P > 0x7FFFFFFF else e.P
    em = 1 if e.EncryptMetadata else 0
    id0 = bytes(e.id1_entry)
    u = bytes(e.values.U)
    o = bytes(e.values.O)
    return (f"$pdf${e.V}*{e.R}*{e.Length}*{P}*{em}*"
            f"{len(id0)}*{id0.hex()}*{len(u)}*{u.hex()}*{len(o)}*{o.hex()}")


def run(h: str, pw: str, label: str) -> bool:
    hf = Path(r"D:\unpack-tool\tools\hashcat-6.2.6\_diag.hash")
    hf.write_text(h + "\n", encoding="utf-8")
    POT.unlink(missing_ok=True)
    cmd = [str(HC), "-m", "10500", "-a", "3", str(hf), pw,
           "--potfile-path=" + str(POT), "--self-test-disable", "--quiet",
           "--force", "--runtime=120"]
    r = subprocess.run(cmd, capture_output=True, text=True, errors="ignore", timeout=200)
    got = POT.exists() and POT.read_text(errors="ignore").strip() != ""
    print(f"  {label}: {'破出' if got else '未破出'}  (rc={r.returncode})")
    if got:
        print("    potfile:", POT.read_text(errors="ignore").strip()[:120])
    return got


def main() -> int:
    for alg in ("RC4-128", "AES-128"):
        try:
            pdf = make_pdf(alg, "481455")
        except Exception as exc:  # noqa: BLE001
            print(f"{alg}: 造样本失败 {exc}")
            continue
        h = to_hash(pdf)
        print(f"{alg}: {h[:40]}…")
        run(h, "481455", alg)
        pdf.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
