r"""针对一批指定密码，对当前所有未解出的真加密包做一次快扫（不落枚举进度）。

用法：
    python _probe_pw_20261113.py --pw "www.soushu111.com,soushu2023.com" --workers 3
    python _probe_pw_20261113.py --file 我的密码.txt --workers 3
命中即解压到标准输出目录（不重名、不覆盖已有成果）。
"""
from __future__ import annotations

import argparse
import json
import os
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
DIS = {".zip", ".rar", ".7z", ".tar", ".lz4", ".zi删p掉", ".zip欧拉", ".tk", ".z968",
       ".ra", ".rar删除", ".tar删除", ".apk", ".tmp", ".002", ".001", ".003", ".z", ".1"}


def safe(n: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", n).strip(" .")[:110]


def stem(name: str) -> str:
    s = name
    for _ in range(4):
        st, ex = os.path.splitext(s)
        if ex.lower() in DIS:
            s = st
        else:
            break
    return safe(s)


def magic(p: Path) -> bool:
    try:
        h = p.open("rb").read(8)
    except OSError:
        return False
    return (h.startswith(b"PK\x03\x04") or h.startswith(b"Rar!\x1a\x07")
            or h.startswith(b"7z\xbc\xaf\x27\x1c"))


def has_out(name: str) -> bool:
    for c in (stem(name), safe(name)):
        d = OUT / c
        if d.is_dir():
            for r, _, fs in os.walk(d):
                for f in fs:
                    try:
                        if os.path.getsize(os.path.join(r, f)) > 0:
                            return True
                    except OSError:
                        pass
    return False


def targets() -> list[Path]:
    out = []
    for e in os.scandir(SRC):
        if not e.is_file():
            continue
        p = Path(e.path)
        if "【密码" in p.name:          # 已解密的产物，不能当目标（任何密码都 rc=0）
            continue
        if not magic(p) or has_out(p.name):
            continue
        out.append(p)
    return sorted(out, key=lambda p: p.name)


def is_encrypted(p: Path) -> bool:
    """用一条必然错误的密码试一次：rc==0 说明根本没加密（7z 对无密码包忽略 -p）。"""
    rc, _ = test(p, "@@__definitely_wrong_pw__@@")
    return rc != 0


def test(path: Path, pw: str) -> tuple[int, str]:
    try:
        r = subprocess.run([str(S7), "t", "-y", "-sccUTF-8", "-bd", "-p" + pw, str(path)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, creationflags=NO_WINDOW, timeout=180)
        return r.returncode, (r.stdout or b"").decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return 124, "timeout"


def extract(path: Path, pw: str) -> tuple[int, int, float]:
    d = OUT / stem(path.name)
    if d.exists() and any(f.stat().st_size > 0 for f in d.rglob("*") if f.is_file()):
        return 0, 0, 0.0     # 已有成果，绝不覆盖
    r = subprocess.run([str(S7), "x", "-y", "-sccUTF-8", "-bd", "-p" + pw, "-o" + str(d), str(path)],
                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, creationflags=NO_WINDOW, timeout=1800)
    n, sz = 0, 0
    for f in d.rglob("*"):
        if f.is_file():
            n += 1
            sz += f.stat().st_size
    return r.returncode, n, sz / 1048576


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pw", default="")
    ap.add_argument("--file", default="")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--no-extract", action="store_true")
    ap.add_argument("--match", default="", help="只测文件名包含该子串的包")
    a = ap.parse_args()

    pws: list[str] = []
    for src in (a.pw.split(",") if a.pw else []):
        s = src.strip()
        if s and s not in pws:
            pws.append(s)
    if a.file:
        for l in Path(a.file).read_text("utf-8", "replace").splitlines():
            s = l.strip()
            if s and not s.startswith("#") and s not in pws:
                pws.append(s)
    if not pws:
        print("没给密码")
        return 2

    tgt = targets()
    if a.match:
        keys = [k.strip().lower() for k in a.match.split(",") if k.strip()]
        tgt = [p for p in tgt if any(k in p.name.lower() for k in keys)]
    keep = []
    for p in tgt:
        if is_encrypted(p):
            keep.append(p)
        else:
            print(f"  跳过（未加密，任何密码都通过）{p.name}", flush=True)
    tgt = keep
    print(f"密码 {len(pws)} 条 × 未解包 {len(tgt)} 个 = {len(pws)*len(tgt):,} 次校验（{a.workers} 并发）", flush=True)
    hits: list[dict] = []
    t0 = time.time()
    for i, p in enumerate(tgt, 1):
        found = None
        with ThreadPoolExecutor(max_workers=a.workers) as ex:
            futs = {ex.submit(test, p, pw): pw for pw in pws}
            for f in as_completed(futs):
                rc, txt = f.result()
                if rc == 0:
                    found = futs[f]
                    for x in futs:
                        x.cancel()
                    break
        if found:
            print(f"★ 命中 [{i}/{len(tgt)}] {p.name}  ->  {found!r}", flush=True)
            rec = {"name": p.name, "password": found, "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
            if not a.no_extract:
                rc, n, mb = extract(p, found)
                rec.update({"rc": rc, "files": n, "mb": round(mb, 1)})
                print(f"    解压 rc={rc} {n} 个文件 {mb:.1f} MB", flush=True)
            hits.append(rec)
        elif i % 10 == 0 or i == len(tgt):
            print(f"  ... 已扫 {i}/{len(tgt)}  命中 {len(hits)}  {time.time()-t0:.0f}s", flush=True)
    print(f"完成：{len(hits)} 命中 / {len(tgt)} 包，用时 {time.time()-t0:.0f}s", flush=True)
    if hits:
        Path("logs/probe_hits_20261113.json").write_text(
            json.dumps(hits, ensure_ascii=False, indent=1), "utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
