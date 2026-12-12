r"""文件名线索复扫（T0 补漏）。

背景：T0 启动时读的是 8 条旧文件名线索，后来补入的 cysjakt / cysjxs 没进内存，
导致「文件名里明写密码」的包被误判为 stuck。实测 7z t -pcysjakt 返回 rc=0。
本脚本只读源包、只写唯一输出目录，对所有未解出的包重扫一遍线索并立即解压。
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

BASE = Path(__file__).resolve().parent
S7 = str((BASE / "bin" / "7z" / "7z.exe").resolve())
SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
OUT = SRC / "_unpacked_20261112"
LOG = BASE / "logs" / "sweep_20261112.jsonl"
NO_WINDOW = 0x08000000
BAD = re.compile(r"wrong password|password is incorrect|encrypted archive", re.I)
NOTARC = re.compile(r"can ?not open.*as archive|is not archive|unsupported|unknown method|can ?not open file", re.I)
EXTS = (".7z", ".rar", ".zip", ".lz4")


def safe(name: str) -> str:
    return "".join("_" if c in '<>:"/\\|?*' else c for c in name).strip(" .")


def run7z(args: list[str], timeout: float) -> tuple[int, str]:
    try:
        p = subprocess.run([S7] + args, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           creationflags=NO_WINDOW, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return 124, "TIMEOUT"
    except OSError as e:
        return 1, f"OSERROR {e}"


def done(od: Path) -> bool:
    return od.is_dir() and any(f.is_file() and f.stat().st_size > 0 for f in od.rglob("*"))


def clues() -> list[str]:
    out: list[str] = []

    def add(s: str) -> None:
        s = s.strip()
        if s and 1 <= len(s) <= 64 and s not in out:
            out.append(s)

    f = BASE / "passwords" / "00_文件名线索.txt"
    for l in f.read_text("utf-8").splitlines():
        if not l.startswith("#"):
            add(l)
    # T0 已验证命中的密码
    t0 = BASE / "logs" / "batch_20261112.jsonl"
    if t0.exists():
        for l in t0.read_text("utf-8", "replace").splitlines():
            try:
                pw = json.loads(l).get("password")
                if pw:
                    add(pw)
            except ValueError:
                pass
    # 文件名里明写的密码 / 解压码
    for p in SRC.rglob("*"):
        if not p.is_file():
            continue
        s = p.stem
        for m in re.finditer(r"(?:密码|解压码|提取码|pw|pwd)\s*[:：]?\s*([^\s【】\[\]()（）]{1,24})", s, re.I):
            add(m.group(1))
        for m in re.finditer(r"【(?:解压码|密码)\s*[:：]\s*([^】]{1,24})】", s):
            add(m.group(1))
    # 中文/站点常见标签，字典里通常没有
    for s in ("云泥之别", "冷狐", "冷狐三核版", "慕因", "搜书吧", "搜书吧资源",
              "阳光", "AKT", "akt", "cysjakt", "cysjxs", "Ray-Kbys",
              "soushu2022.com", "soushu2023.com", "soushu2025.com",
              "soushu555.org", "sxsy.org", "www.86dushu.com", "86dushu.com",
              "123", "muin"):
        add(s)
    return out


def process(path: Path, cands: list[str]) -> dict:
    od = OUT / safe(path.stem)
    if done(od):
        return {"name": path.name, "status": "skipped", "detail": "已有成果"}
    t = time.time()
    for i, pw in enumerate(cands):
        rc, txt = run7z(["t", "-y", "-sccUTF-8", "-bd", "-p" + pw, str(path)], 45)
        if NOTARC.search(txt) and not BAD.search(txt):
            return {"name": path.name, "status": "unsupported",
                    "detail": (txt.strip().splitlines() or [""])[-1][:90]}
        if rc == 0 or (rc != 0 and not BAD.search(txt)):
            od.mkdir(parents=True, exist_ok=True)
            rc2, txt2 = run7z(["x", "-y", "-sccUTF-8", "-bd", "-o" + str(od),
                               "-p" + pw, str(path)], 420)
            if rc2 == 0 and done(od):
                return {"name": path.name, "status": "ok", "password": pw,
                        "tried": i + 1, "sec": round(time.time() - t, 1)}
            return {"name": path.name, "status": "error", "password": pw,
                    "detail": (txt2.strip().splitlines() or [""])[-1][:90]}
    return {"name": path.name, "status": "nomatch", "tried": len(cands)}


def main() -> None:
    cands = clues()
    print(f"线索候选 {len(cands)} 条: {cands}", flush=True)
    targets = []
    for p in SRC.rglob("*"):
        if not p.is_file():
            continue
        if OUT in p.parents:
            continue
        if not p.name.lower().endswith(EXTS):
            continue
        if done(OUT / safe(p.stem)):
            continue
        targets.append(p)
    targets.sort(key=lambda x: x.stat().st_size)
    print(f"待复扫 {len(targets)} 个（已解出的跳过）", flush=True)
    hits: list[dict] = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(process, p, cands): p for p in targets}
        for fut in as_completed(futs):
            try:
                r = fut.result()
            except Exception as exc:
                r = {"name": futs[fut].name, "status": "error",
                     "detail": f"{type(exc).__name__}: {exc}"[:100]}
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
            if r.get("status") == "ok":
                hits.append(r)
            print(f"[{time.strftime('%H:%M:%S')}] {r.get('status',''):<9} "
                  f"{r.get('name','')[:48]:<48} {r.get('password','') or r.get('detail','')}", flush=True)
    from collections import Counter
    rows = [json.loads(l) for l in LOG.read_text("utf-8").splitlines() if l.strip()]
    print("\n=== 复扫汇总 ===", dict(Counter(r["status"] for r in rows)), flush=True)
    print("命中密码:", sorted({r["password"] for r in rows if r.get("password")}), flush=True)


if __name__ == "__main__":
    main()
