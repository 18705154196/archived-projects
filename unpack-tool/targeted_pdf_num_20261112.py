r"""定向数字爆破：对剩余未破解的加密 PDF 先扫「纯数字」短密码。

依据（2026-11-12 实证）：本批 PDF 命中的 8898 / 8858 全是 4 位数字，
说明发源方习惯用 4~6 位纯数字做解压码。通字典（6.6 万条）已经跑完没命中，
但通用字典里的数字条目是稀疏的（多为常见弱口令），并不覆盖全部 4 位 / 6 位组合。

复用 pdf_pw_20261112.open_handler 的 handler，RC4 实测 6400 条/秒。
候选顺序：4 位全量 → 站点/文件名派生 → 5 位全量（可选）→ 6 位全量（可选）。
命中后立刻写 cache/pdf_hits_20261112.json，并可交给 cmd_rename 改名。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pdf_pw_20261112 import HIT_JSON, SCAN_JSON, confirm, log, open_handler  # noqa: E402

BASE = Path(__file__).resolve().parent


def numeric(lo: int, hi: int) -> list[str]:
    return [f"{i:0{len(str(hi))}d}" for i in range(lo, hi + 1)]


def candidates(level: int) -> list[str]:
    out: list[str] = []
    out += numeric(0, 9999)
    seeds = ["qms", "qiumingshan", "秋名山", "qmsacg", "qmsacg.com", "秋名山见",
             "秋名山车神", "qms520", "qmsx", "虎啊", "hu'a", "hua"]
    out += seeds
    if level >= 2:
        out += numeric(10000, 99999)
    if level >= 3:
        out += numeric(100000, 999999)
    return list(dict.fromkeys(out))


def main(level: int = 1, only: str = "", skip: int = 0) -> int:
    rows = json.loads(SCAN_JSON.read_text("utf-8"))
    hits = {h["path"]: h for h in json.loads(HIT_JSON.read_text("utf-8"))} \
        if HIT_JSON.exists() else {}
    targets = [r for r in rows if r["state"] == "need_pw" and r["path"] not in hits]
    if only:
        targets = [r for r in targets if only in r["name"]]
    if not targets:
        print("没有待破解的加密 PDF")
        return 0

    cands = candidates(level)[skip:]
    print(f"目标 {len(targets)} 个 · 候选 {len(cands)} 条（1~{max(int(c) if c.isdigit() else 0 for c in cands)}）")
    found = 0
    for ti, r in enumerate(targets, 1):
        path = Path(r["path"])
        if not path.exists():
            print(f"  [{ti}/{len(targets)}] 已不存在 {r['name'][:46]}")
            continue
        reader, h = open_handler(path)
        if h is None:
            print(f"  [{ti}/{len(targets)}] 无加密处理器，跳过 {r['name'][:46]}")
            continue
        t0 = time.time()
        hit = ""
        for i, pw in enumerate(cands, 1):
            try:
                if h.verify(pw):
                    hit = pw
                    break
            except Exception:
                continue
            if i % 20000 == 0:
                print(f"      … {r['name'][:34]} 已试 {i} / {time.time()-t0:.0f}s", flush=True)
        if not hit:
            print(f"  [{ti}/{len(targets)}] 未命中（{len(cands)} 条 / {time.time()-t0:.0f}s）| {r['name'][:40]}")
            continue
        ok, detail = confirm(path, hit)
        rec = {"path": str(path), "name": r["name"], "size": r.get("size", 0),
               "password": hit, "来源": "数字定向爆破", "detail": detail}
        if ok:
            found += 1
            hits[str(path)] = rec
            HIT_JSON.write_text(json.dumps(list(hits.values()), ensure_ascii=False, indent=1), "utf-8")
            log({"name": r["name"], "status": "hit", "password": hit, "detail": detail})
            print(f"  [{ti}/{len(targets)}] ★命中 {hit!r} -> {r['name'][:40]} ({detail})")
        else:
            print(f"  [{ti}/{len(targets)}] verify 命中但复验失败 {hit!r} {detail}")
    print(f"\n本轮新增命中 {found} 个；跑 python pdf_pw_20261112.py rename 追加到文件名")
    return 0


if __name__ == "__main__":
    lvl, only, skip = 1, "", 0
    for a in sys.argv[1:]:
        if a.startswith("--level="):
            lvl = int(a.split("=", 1)[1])
        elif a.startswith("--only="):
            only = a.split("=", 1)[1]
        elif a.startswith("--skip="):
            skip = int(a.split("=", 1)[1])
    sys.exit(main(lvl, only, skip))
