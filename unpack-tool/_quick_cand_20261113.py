"""对仍未解出的加密包，快速试一批「梗数字/网络用语」候选（不写断点、不干扰主枚举）。

背景：本轮 114514 命中 6 个、666 命中 2 个 —— 这类网络梗数字在这批资源里出现率很高，
而它们的长变体（叠加、加后缀、连写）不一定在 7 万条字典里。66 个包 × ~350 条 ≈ 2 万次校验，
8 并发 2 分钟能出结果。

用法：python _quick_cand_20261113.py
"""
from __future__ import annotations

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

BASE = Path(__file__).resolve().parent
S7 = BASE / "bin" / "7z" / "7z.exe"
SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
OUT = SRC / "_unpacked_20261112"
DIS = {".zip", ".rar", ".7z", ".tar", ".lz4", ".zi删p掉", ".zip欧拉", ".tk", ".z968",
       ".ra", ".rar删除", ".tar删除", ".apk", ".tmp", ".002", ".001", ".003", ".z", ".1"}
SKIP = {".docx", ".xlsx", ".pptx", ".epub", ".doc", ".xls", ".ppt", ".txt", ".pdf"}


def safe(n: str) -> str:
    import re
    return re.sub(r'[<>:"/\\|?*]', "_", n).strip(" .")[:110]


def stem_clean(p: Path) -> str:
    s = p.name
    for _ in range(4):
        st, ex = Path(s).stem, Path(s).suffix
        if ex.lower() in DIS:
            s = st
        else:
            break
    return safe(s)


def has_out(name: str) -> bool:
    for c in (stem_clean(Path(name)), safe(name)):
        d = OUT / c
        if d.is_dir() and any(f.is_file() and f.stat().st_size > 0 for f in d.rglob("*")):
            return True
    return False


def solved_dirs() -> set[str]:
    """一次性扫出所有「确实装了文件」的输出目录名（避免逐包 rglob 深扫 11 万文件）。"""
    ok: set[str] = set()
    for d in OUT.iterdir():
        if not d.is_dir():
            continue
        try:
            if any(f.is_file() and f.stat().st_size > 0 for f in d.rglob("*")):
                ok.add(d.name)
        except OSError:
            pass
    return ok


def magic(p: Path) -> bool:
    try:
        h = p.open("rb").read(8)
    except OSError:
        return False
    return (h.startswith(b"PK\x03\x04") or h.startswith(b"Rar!\x1a\x07")
            or h.startswith(b"7z\xbc\xaf\x27\x1c"))


def build() -> list[str]:
    c: list[str] = []
    base = ["114514", "1919810", "1145141919", "114514114514", "666", "6666", "66666",
            "666666", "6666666", "888", "8888", "88888", "888888", "123", "1234",
            "12345", "123456", "1234567", "12345678", "123456789", "1234567890",
            "0123456789", "9876543210", "520", "521", "1314", "5201314", "1314520",
            "520520", "13141314", "112233", "121212", "123123", "520520520"]
    word = ["woaini", "woaini520", "woaini1314", "aini", "baobao", "honey", "sweet",
            "kksk", "yyds", "gkd", "awsl", "zbc", "emmm", "2333", "233333", "a2333",
            "loli", "lolicon", "loliloli", "loli123", "yuri", "moe", "moemoe",
            "soushu", "soushu8", "soushu2023", "soushu2024", "soushu2025",
            "sxsy", "sxsy.org", "sxsyorg", "86dushu", "shu", "shuba", "soshu",
            "hgame", "galgame", "eroge", "acg", "acg123", "hentai", "h",
            "123456a", "a123456", "abc123", "abc123456", "qwer1234", "qwerty",
            "admin", "admin123", "root", "password", "iloveyou", "5201314520"]
    for b in base:
        c += [b, b + "a", "a" + b, b + ".", b + "..", b + "!", b + "123"]
    c += word
    for w in ["114514", "666", "888", "123", "520"]:
        c += [w + w[::-1], w + "520", "520" + w, w + "1314", w + "888", w + "666"]
    seen, out = set(), []
    for x in c:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


def check(path: Path, cands: list[str]) -> dict:
    for pw in cands:
        try:
            r = subprocess.run([str(S7), "t", "-y", "-sccUTF-8", "-bd", "-p" + pw, str(path)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, creationflags=0x08000000, timeout=120)
        except subprocess.TimeoutExpired:
            continue
        txt = (r.stdout or b"").decode("utf-8", "replace")
        if r.returncode == 0:
            return {"name": path.name, "password": pw}
        # 非「密码错」的异常不打断：可能是偶发抖动，继续下一条。
    return {"name": path.name, "password": None}


def main() -> int:
    cands = build()
    done = solved_dirs()
    todo = []
    for p in sorted(SRC.iterdir()):
        if not p.is_file() or not magic(p):
            continue
        if stem_clean(p) in done or safe(p.name) in done:
            continue
        if p.suffix.lower() in SKIP:
            continue
        todo.append(p)
    print(f"候选 {len(cands)} 条 × 待测 {len(todo)} 个包", flush=True)
    hits = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(check, p, cands): p for p in todo}
        for i, f in enumerate(as_completed(futs), 1):
            r = f.result()
            if r.get("password"):
                hits.append(r)
                print(f"  ★ {r['password']}  {r['name']}", flush=True)
            if i % 20 == 0:
                print(f"  ... {i}/{len(todo)}", flush=True)
    print(f"\n命中 {len(hits)} 个")
    if hits:
        (BASE / "cache" / "quick_cand_hits_20261113.json").write_text(
            json.dumps(hits, ensure_ascii=False, indent=1), "utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
