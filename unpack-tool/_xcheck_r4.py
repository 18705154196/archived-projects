"""自实现 R4 校验器与 pypdf verify() 的逐条一致性交叉验证。

正例只证明「对的密码能过」，还需要证明「判定边界完全一致」——
否则自实现可能对某些候选误判命中（假阳性）或漏判（假阴性）。
这里对每个目标随机抽 300 条候选，要求两边布尔结果 100% 相同。
"""

import json
import random
from pathlib import Path

import pdf_r4_fast as F
from pypdf import PdfReader

SCAN = Path("cache/pdf_scan_20261112.json")
HIT = Path("cache/pdf_hits_20261112.json")


def paths() -> list[Path]:
    rows = json.loads(SCAN.read_text("utf-8"))
    hits = {h["path"] for h in json.loads(HIT.read_text("utf-8"))}
    out = []
    for r in rows:
        if r["state"] != "need_pw" or r["path"] in hits:
            continue
        p = Path(r["path"])
        if not p.exists():
            alt = list(p.parent.glob(p.stem + "*.pdf"))
            p = alt[0] if alt else p
        if p.exists():
            out.append(p)
    return out


def main() -> int:
    random.seed(20261112)
    ok = diff = 0
    for p in paths():
        c = F.R4Cracker(p)
        rd = PdfReader(str(p))
        enc = rd._encryption
        for _ in range(300):
            pw = str(random.randint(0, 9999999)).encode()
            a = c.check(pw)
            b = enc.verify(pw) != 0  # PasswordType.NOT_DECRYPTED == 0
            if a == b:
                ok += 1
            else:
                diff += 1
                print(f"  不一致 {p.name[:24]} pw={pw.decode()} 自实现={a} pypdf={b}")
    print(f"一致 {ok} 条 / 不一致 {diff} 条")
    return 1 if diff else 0


if __name__ == "__main__":
    raise SystemExit(main())
