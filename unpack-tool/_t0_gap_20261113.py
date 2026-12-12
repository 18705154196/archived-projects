r"""补齐 T0 高频本：对「没走过 T0」的 5 个未解包，用同一份高命中本快扫一遍。

只读校验（7z t），命中则解压到标准输出目录。并发压到 3，避免干扰正在跑的主枚举。
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

BASE = Path(__file__).resolve().parent
S7 = BASE / "bin" / "7z" / "7z.exe"
SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
OUT = SRC / "_unpacked_20261112"
NO_WINDOW = 0x08000000

TARGETS = [
    "【SLG 隐姦】晚饭前，我来照顾妹妹啦.TK",
    "【洛pc】妊星少女绫音.zi删p掉",
    "安卓 萝莉控 重生萝莉岛.z968",
    "Liangxing梁星 - 2023.02 · cheongsam Tifa Aerith [007P-058M].RA",
    "【SLG loli】与狐狸女孩同居的生活.TK",
]


def safe(n: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", n).strip(" .")[:110]


def build_cands() -> list[str]:
    out: list[str] = []
    for f in ("00_文件名线索.txt", "高命中密码本_20261112.txt"):
        p = BASE / "passwords" / f
        if not p.exists():
            continue
        for l in p.read_text("utf-8", "replace").splitlines():
            s = l.strip()
            if s and not s.startswith("#") and s not in out:
                out.append(s)
    return out


def test(path: Path, pw: str) -> tuple[int, str]:
    try:
        r = subprocess.run([str(S7), "t", "-y", "-sccUTF-8", "-bd", "-p" + pw, str(path)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, creationflags=NO_WINDOW, timeout=180)
        return r.returncode, (r.stdout or b"").decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return 124, "timeout"


def main() -> int:
    cands = build_cands()
    print(f"高频本 {len(cands)} 条 × {len(TARGETS)} 包 = {len(cands) * len(TARGETS):,} 次校验", flush=True)
    findings = []
    for name in TARGETS:
        p = SRC / name
        if not p.exists():
            print(f"跳过（源不存在）{name}", flush=True)
            continue
        t0 = time.time()
        hit = None
        with ThreadPoolExecutor(max_workers=3) as ex:
            futs = {ex.submit(test, p, pw): pw for pw in cands}
            for f in as_completed(futs):
                rc, txt = f.result()
                if rc == 0:
                    hit = futs[f]
                    for x in futs:
                        x.cancel()
                    break
        dt = time.time() - t0
        if hit:
            print(f"★ 命中 {name}  ->  {hit!r}  ({dt:.0f}s)", flush=True)
            findings.append({"name": name, "password": hit, "ts": time.strftime("%H:%M:%S")})
        else:
            print(f"× 无匹配 {name}  ({dt:.0f}s, {len(cands)} 条)", flush=True)
    Path("logs/t0_gap_20261113.json").write_text(
        json.dumps(findings, ensure_ascii=False, indent=1), "utf-8")
    print(f"完成，命中 {len(findings)} 个", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
