"""跨文件类型密码复用：把本轮所有已验证密码，逐个套到剩余压缩包上。

依据（用户 19:27 提示 + 本轮实证）：
  * 同一来源的文件密码高度通用；PDF 用 `8898`/`8858` 一次命中 29 个就是铁证。
  * 所以每发现一个新密码，应立刻对所有未解开的包各试一次，而不是等它们各跑 6 万条字典。

只做单密码单次 `7z t`，命中才解压；不写盘、不删源、不产生重复目录。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
S7 = BASE / "bin" / "7z" / "7z.exe"
SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
OUT = SRC / "_unpacked_20261112"
LOGS = BASE / "logs"
CACHE = BASE / "cache"
LOG = LOGS / "cross_20261112.jsonl"
NO_WINDOW = 0x08000000
BAD = re.compile(r"wrong password|password is incorrect|data error|headers error|"
                 r"cannot open|can not open|is not archive|unexpected end|"
                 r"unsupported method|break signaled", re.I)


def known_passwords() -> list[str]:
    pw: list[str] = []
    for name in ("batch_20261112.jsonl", "sweep_20261112.jsonl",
                 "enum_20261112.jsonl", "targeted_20261112.jsonl", "cross_20261112.jsonl"):
        p = LOGS / name
        if not p.exists():
            continue
        for line in p.read_text("utf-8", "replace").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("status") == "ok" and r.get("password") and r["password"] not in pw:
                pw.append(r["password"])
    hp = CACHE / "pdf_hits_20261112.json"
    if hp.exists():
        for h in json.loads(hp.read_text("utf-8")):
            if h.get("password") and h["password"] not in pw:
                pw.append(h["password"])
    return pw


def run7z(args: list[str], timeout: float) -> tuple[int, str]:
    try:
        r = subprocess.run([str(S7)] + args, stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=timeout,
                           creationflags=NO_WINDOW)
        return r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except OSError as e:
        return 125, str(e)


def safe(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", name).strip(" .")[:110]


DISGUISED = {".zip", ".rar", ".7z", ".tar", ".lz4", ".zi删p掉", ".zip欧拉",
             ".tk", ".z968", ".ra", ".rar删除", ".tar删除", ".apk", ".tmp",
             ".002", ".001", ".003", ".z", ".1"}


def stem_clean(name: str) -> str:
    """与 batch_enum / extract_extra 保持一致：同一个包只能有一个输出目录。"""
    s = name
    for _ in range(4):
        stem, ext = os.path.splitext(s)
        if ext.lower() in DISGUISED:
            s = stem
        else:
            break
    return safe(s)


def done(name: str) -> bool:
    """两种命名都算已完成（历史遗留目录保留 .zip/.1 后缀，勿重复解压）。"""
    for cand in (stem_clean(name), safe(name)):
        d = OUT / cand
        if d.is_dir() and any(f.is_file() and f.stat().st_size > 0 for f in d.rglob("*")):
            return True
    return False


def magic_ok(p: Path) -> str | None:
    try:
        h = p.open("rb").read(8)
    except OSError:
        return None
    if h.startswith(b"PK\x03\x04"):
        return "zip"
    if h.startswith(b"Rar!\x1a\x07"):
        return "rar"
    if h.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z"
    return None


def targets() -> list[Path]:
    out = []
    for p in SRC.rglob("*"):
        if not p.is_file():
            continue
        if "_unpacked" in p.parts:
            continue
        if p.suffix.lower() not in (".zip", ".rar", ".7z", ".zi删p掉", ".zip欧拉", ".z968", ".tk", ".1", ".rar删除"):
            continue
        if not magic_ok(p):
            continue
        if done(p.name):
            continue
        out.append(p)
    return sorted(out, key=lambda x: x.stat().st_size)


def extract(p: Path, pw: str) -> tuple[bool, str]:
    od = OUT / stem_clean(p.name)
    od.mkdir(parents=True, exist_ok=True)
    rc, txt = run7z(["x", "-y", "-sccUTF-8", "-bd", "-p" + pw, "-o" + str(od), str(p)], 900)
    if rc == 0:
        n = sum(1 for f in od.rglob("*") if f.is_file() and f.stat().st_size > 0)
        if n:
            return True, f"{n} 文件"
        return False, "解出 0 文件"
    return False, txt.strip().splitlines()[-1][:90] if txt.strip() else f"rc={rc}"


def main() -> int:
    pws = known_passwords()
    ts = targets()
    print(f"已知密码 {len(pws)} 个：{pws}")
    print(f"待测压缩包 {len(ts)} 个（逐个 × 每个密码一次）")
    hits = 0
    t0 = time.time()
    for i, p in enumerate(ts, 1):
        for pw in pws:
            rc, txt = run7z(["t", "-y", "-sccUTF-8", "-bd", "-p" + pw, str(p)], 120)
            if rc == 0:
                ok, note = extract(p, pw)
                rec = {"name": p.name, "status": "ok" if ok else "error",
                       "password": pw, "detail": note, "ts": time.strftime("%F %T")}
                print(f"  [{i}/{len(ts)}] ★{pw!r} -> {p.name[:52]} | {note}")
                with LOG.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                if ok:
                    hits += 1
                break
            if not BAD.search(txt) and rc not in (0, 2, 124, 125):
                break
        if i % 20 == 0:
            print(f"  … 进度 {i}/{len(ts)}，已命中 {hits}，{time.time()-t0:.0f}s")
    print(f"\n完成：命中 {hits} 个，耗时 {time.time()-t0:.0f}s，日志 {LOG}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
