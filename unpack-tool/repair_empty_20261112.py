r"""修复「有目录但零字节」的解压产物（2026-11-12 17:03 会话中断留下的空壳）。

现象：输出目录里文件数对得上（167 files），但每个文件 0 字节 ——
7z 是先建条目再写数据，进程被强杀就会留下 0 字节占位。

做法：
  1. 找出所有「目录存在但无任何非空文件」的产物；
  2. 能用「去后缀名」对上源包的，删掉空壳目录后按密码重解（先空密码，再已验证密码）；
  3. 对不上源包（源已丢失 / 包还在别的目录）的，只删空壳目录并记账，不做别的动作。
删除走 delutil.rmtree（原生 API，不进回收站）。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, r"D:\media-extract\core")
import delutil  # noqa: E402

BASE = Path(__file__).resolve().parent
S7 = BASE / "bin" / "7z" / "7z.exe"
SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
OUT = SRC / "_unpacked_20261112"
REPORT = BASE / "cache" / "repair_empty_20261112.json"
NO_WINDOW = 0x08000000
DIS = {".zip", ".rar", ".7z", ".tar", ".lz4", ".zi删p掉", ".zip欧拉", ".tk", ".z968",
       ".ra", ".rar删除", ".tar删除", ".apk", ".tmp", ".002", ".001", ".003", ".z", ".1"}


def safe(n: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", n).strip(" .")[:110]


def sc(n: str) -> str:
    s = n
    for _ in range(4):
        st, ex = os.path.splitext(s)
        if ex.lower() in DIS:
            s = st
        else:
            break
    return safe(s)


def magic_ok(p: Path) -> bool:
    try:
        h = p.open("rb").read(8)
    except OSError:
        return False
    return (h.startswith(b"PK\x03\x04") or h.startswith(b"Rar!\x1a\x07")
            or h.startswith(b"7z\xbc\xaf\x27\x1c"))


def known_pws() -> list[str]:
    out: list[str] = [""]
    for name in ("batch_20261112.jsonl", "sweep_20261112.jsonl", "extra_20261112.jsonl",
                 "targeted_20261112.jsonl", "enum_20261112.jsonl", "cross_20261112.jsonl"):
        p = BASE / "logs" / name
        if not p.exists():
            continue
        for line in p.read_text("utf-8", "replace").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            pw = r.get("password")
            if pw and r.get("status") in ("ok", "hit") and pw not in out:
                out.append(pw)
    return out


def run7z(args: list[str], timeout: float) -> tuple[int, str]:
    try:
        cp = subprocess.run([str(S7)] + args, capture_output=True, timeout=timeout,
                            creationflags=NO_WINDOW)
        txt = (cp.stdout + cp.stderr).decode("utf-8", "replace")
        return cp.returncode, txt
    except subprocess.TimeoutExpired:
        return 124, "timeout"


def has_content(d: Path) -> bool:
    return any(f.is_file() and f.stat().st_size > 0 for f in d.rglob("*"))


def main(apply: bool = False) -> int:
    srcs = [p for p in SRC.iterdir() if p.is_file() and magic_ok(p)]
    idx: dict[str, list[Path]] = {}
    for p in srcs:
        idx.setdefault(sc(p.name), []).append(p)

    bad = [d for d in OUT.iterdir()
           if d.is_dir() and not has_content(d)] if OUT.is_dir() else []
    pws = known_pws()
    print(f"空壳目录 {len(bad)} 个 · 可用密码 {[p or '空密码' for p in pws]}")
    todo = []
    for d in bad:
        cand = idx.get(d.name, [])
        todo.append({"dir": d.name, "source": [str(x) for x in cand]})
        print(f"  {'可修' if cand else '无源'} {d.name[:44]}")

    if not apply:
        print("\n[预演] 未改动。加 --apply 执行。")
        return 0

    rec = []
    for t in todo:
        d = OUT / t["dir"]
        if not d.is_dir():
            continue
        delutil.rmtree(str(d))
        t["cleared"] = not d.exists()
        if not t["source"]:
            t["result"] = "无源包，已删空壳"
            rec.append(t)
            continue
        src = Path(t["source"][0])
        ok = False
        for pw in pws:
            d.mkdir(parents=True, exist_ok=True)
            rc, txt = run7z(["x", "-y", "-sccUTF-8", "-bd", "-p" + pw,
                             "-o" + str(d), str(src)], 1800)
            if rc == 0 and has_content(d):
                t["password"] = pw
                t["result"] = "重新解出"
                ok = True
                break
            delutil.rmtree(str(d))
            if rc == 124:
                break
        if not ok:
            t["result"] = "重解失败（可能已加密且密码未知）"
        rec.append(t)
        print(f"  {t['result']}: {t['dir'][:40]} {t.get('password','')!r}", flush=True)

    REPORT.write_text(json.dumps(rec, ensure_ascii=False, indent=1), "utf-8")
    fixed = sum(1 for r in rec if r.get("result") == "重新解出")
    print(f"\n修复 {fixed} 个 / 共 {len(rec)} 个；记录 {REPORT}")
    return 0


if __name__ == "__main__":
    sys.exit(main("--apply" in sys.argv))
