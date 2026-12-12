r"""低成本定向试探：从文件名/站点标签派生候选，只打每个系列的最小代表包。

与 T1 的大字典穷举并行、互不干扰（2 线程），命中后立刻套用到同系列其它包。
T1 自身的 process() 开头会检查输出目录，已解出的会自动跳过。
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
LOG = BASE / "logs" / "targeted_20261112.jsonl"
NO_WINDOW = 0x08000000
BAD = re.compile(r"wrong password|password is incorrect|encrypted archive", re.I)
NOTARC = re.compile(r"can ?not open.*as archive|is not archive|unsupported|unknown method", re.I)


def safe(name: str) -> str:
    return "".join("_" if c in '<>:"/\\|?*' else c for c in name).strip(" .")


def stem_clean(p: Path) -> str:
    import os
    s = p.name
    dis = {".zi删p掉", ".zip欧拉", ".tk", ".z968", ".ra", ".rar删除", ".tar删除",
           ".apk", ".tmp", ".lz4", ".002", ".001", ".003"}
    for _ in range(4):
        stem, ext = os.path.splitext(s)
        if ext.lower() in dis or ext.lower() in (".zip", ".rar", ".7z", ".tar", ".lz4"):
            s = stem
        else:
            break
    return safe(s)


def run7z(args: list[str], timeout: float) -> tuple[int, str]:
    try:
        r = subprocess.run([S7] + args, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           creationflags=NO_WINDOW, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return 124, "TIMEOUT"
    except OSError as e:
        return 1, f"OSERROR {e}"


def done(od: Path) -> bool:
    return od.is_dir() and any(f.is_file() and f.stat().st_size > 0 for f in od.rglob("*"))


def series(p: Path) -> str:
    s = p.stem.lower()
    m = re.search(r"[a-z0-9\-]+\.(?:com|org|net|cn|cc|xyz)", s)
    if m:
        return m.group(0)
    for tag in ("sxsy", "soushu", "搜书吧", "【akt】", "冷狐"):
        if tag in s:
            return tag
    return "__misc__"


def gen_candidates(names: list[str]) -> list[str]:
    out: list[str] = []

    def add(s: str) -> None:
        s = s.strip()
        if s and 1 <= len(s) <= 40 and s not in out:
            out.append(s)

    # 已验证密码永远优先
    f = BASE / "passwords" / "00_文件名线索.txt"
    for l in f.read_text("utf-8").splitlines():
        if not l.startswith("#"):
            add(l)
    for p in (BASE / "logs" / "batch_20261112.jsonl",
              BASE / "logs" / "sweep_20261112.jsonl"):
        if p.exists():
            for l in p.read_text("utf-8", "replace").splitlines():
                try:
                    r = json.loads(l)
                    if r.get("status") == "ok" and r.get("password"):
                        add(r["password"])
                except ValueError:
                    pass

    sites = ["soushu2022.com", "soushu2023.com", "soushu2025.com", "soushu555.org",
             "sxsy.org", "86dushu.com", "www.86dushu.com", "www.soushu2023.com",
             "www.sxsy.org", "soushu2022", "soushu2023", "soushu2025", "sxsy"]
    tails = ["", "@", "@搜书吧", "[搜书吧]", "【搜书吧】", "搜书吧", "密码",
             "123", "1234", "123456", "888", "666", "520", "001", "2022", "2023",
             "2024", "2025", "2026", "!", "#", ".", "@sxsy.org", "[sxsy.org]",
             "资源", "资源站", "免费", "com"]
    for s in sites:
        for t in tails:
            add(s + t)
            add(t + s)

    # 文件名里的括号内容、字母数字串、长数字串
    for n in names:
        for m in re.finditer(r"[【\[（(]([^】\]）)]{1,24})[】\]）)]", n):
            add(m.group(1))
        for m in re.finditer(r"[A-Za-z][A-Za-z0-9@._\-]{2,23}", n):
            add(m.group(0))
        for m in re.finditer(r"\d{4,12}", n):
            add(m.group(0))
        add(n[:24])
    return out[:1400]


def extract(path: Path, pw: str) -> dict:
    od = OUT / stem_clean(path)
    if done(od):
        return {"name": path.name, "status": "skipped", "password": pw}
    od.mkdir(parents=True, exist_ok=True)
    rc, txt = run7z(["x", "-y", "-sccUTF-8", "-bd", "-p" + pw,
                     "-o" + str(od), str(path)], 420)
    if rc == 0 and done(od):
        return {"name": path.name, "status": "ok", "password": pw}
    return {"name": path.name, "status": "error", "password": pw,
            "detail": (txt.strip().splitlines() or [""])[-1][:90]}


def main() -> None:
    targets = [p for p in SRC.rglob("*")
               if p.is_file() and OUT not in p.parents
               and not done(OUT / stem_clean(p))]
    extra: set[str] = set()
    xlog = BASE / "logs" / "extra_20261112.jsonl"
    if xlog.exists():
        for l in xlog.read_text("utf-8", "replace").splitlines():
            try:
                r = json.loads(l)
                if r.get("status") == "encrypted":
                    extra.add(r["name"])
            except ValueError:
                pass
    targets = [p for p in targets
               if p.name.lower().endswith((".7z", ".rar", ".zip")) or p.name in extra]
    names = [p.name for p in targets]
    cands = gen_candidates(names)
    print(f"定向候选 {len(cands)} 条 / 目标 {len(targets)} 个", flush=True)

    groups: dict[str, list[Path]] = {}
    for p in targets:
        groups.setdefault(series(p), []).append(p)
    reps = [sorted(v, key=lambda x: x.stat().st_size)[0] for v in groups.values()]
    print(f"代表包 {len(reps)} 个", flush=True)

    hits: dict[str, str] = {}

    def probe(path: Path) -> dict:
        t = time.time()
        for i, pw in enumerate(cands):
            rc, txt = run7z(["t", "-y", "-sccUTF-8", "-bd", "-p" + pw, str(path)], 45)
            if NOTARC.search(txt) and not BAD.search(txt):
                return {"name": path.name, "status": "unsupported", "tried": i}
            if rc == 0 or (rc != 0 and not BAD.search(txt)):
                r = extract(path, pw)
                r["tried"] = i + 1
                r["sec"] = round(time.time() - t, 1)
                return r
        return {"name": path.name, "status": "nomatch", "tried": len(cands),
                "sec": round(time.time() - t, 1)}

    def rec(r: dict) -> None:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
        print(f"[{time.strftime('%H:%M:%S')}] {r.get('status',''):<11} "
              f"{r.get('name','')[:44]:<44} {r.get('password','') or r.get('tried','')}", flush=True)

    with ThreadPoolExecutor(max_workers=2) as ex:
        futs = {ex.submit(probe, p): p for p in reps}
        for fut in as_completed(futs):
            try:
                r = fut.result()
            except Exception as e:
                r = {"name": futs[fut].name, "status": "error",
                     "detail": f"{type(e).__name__}: {e}"[:90]}
            rec(r)
            if r.get("status") == "ok":
                hits[series(futs[fut])] = r["password"]

    print(f"\n系列命中: {hits}", flush=True)
    # 命中密码套用到同系列其它包；所有命中密码也对其余包各试一次
    allpw = list(dict.fromkeys(hits.values()))
    if allpw:
        rest = [p for p in targets if p not in set(reps) and not done(OUT / stem_clean(p))]
        print(f"套用阶段：{len(rest)} 个包 × {len(allpw)} 个密码", flush=True)
        for p in rest:
            for pw in allpw:
                rc, txt = run7z(["t", "-y", "-sccUTF-8", "-bd", "-p" + pw, str(p)], 45)
                if rc == 0 or (rc != 0 and not BAD.search(txt)):
                    rec(extract(p, pw))
                    break
    from collections import Counter
    rows = [json.loads(l) for l in LOG.read_text("utf-8").splitlines() if l.strip()]
    print("\n=== 定向试探汇总 ===", dict(Counter(r["status"] for r in rows)), flush=True)
    print("命中密码:", sorted({r["password"] for r in rows if r.get("password")}), flush=True)


if __name__ == "__main__":
    main()
