"""用 pypdf 自造一个已知密码的 R4/AES-128 样本，验证 pdf_r4_fast 的 R4 分支。

R2 分支已用历史命中（8898/8858，R=2 40bit）验证过；R4 分支没有已知正例，
所以这里现场生成一个：密码固定 481455，然后要求 check() 证明它命中、
且相邻密码不命中——正例与反例同时成立才算通过。
"""

import tempfile
from pathlib import Path

import pdf_r4_fast as F
from pypdf import PdfReader, PdfWriter


def main() -> int:
    tmp = Path(tempfile.gettempdir()) / "r4_probe.pdf"
    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    w.encrypt(user_password="481455", owner_password="owner-x", algorithm="AES-128")
    with open(tmp, "wb") as fh:
        w.write(fh)

    rd = PdfReader(str(tmp))
    print(f"探针文件 V={rd._encryption.V} R={rd._encryption.R}")
    c = F.R4Cracker(tmp)
    ok = c.check(b"481455")
    bad = c.check(b"481456")
    print(f"  R4 正例 481455 => {ok}")
    print(f"  R4 反例 481456 => {bad}")
    tmp.unlink(missing_ok=True)
    if not ok or bad:
        print("!! R4 分支未通过")
        return 1
    print("R4 分支通过（正例命中、反例拒绝）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
