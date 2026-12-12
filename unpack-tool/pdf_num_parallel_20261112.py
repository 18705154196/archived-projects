r"""5 位数字并行爆破（只针对同系列 PDF，单文件独占一个进程）。

动机：4 位全量 + 6.6 万通用字典都没命中，说明剩下的密码不是常见弱口令。
但本批 8898/8858 证明发源方用纯数字，所以按「位数」逐档扩：
4 位（已跑完）→ 5 位（本脚本）→ 6 位（备用，耗时 ×10）。

并行理由：单文件 9 万条要 570 秒（handler.verify 实测 159 条/秒），
6 个同系列文件串行要 1 小时；每文件一个进程 6 路并行只需 10 分钟。
"""
from __future__ import annotations

import json
import multiprocessing as mp
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pdf_pw_20261112 import HIT_JSON, SCAN_JSON, confirm, open_handler  # noqa: E402

BASE = Path(__file__).resolve().parent


def run_one(args: tuple[str, str, int]) -> tuple[str, str, str, int]:
    name, path, width = args
    lo = 10 ** (width - 1) if width > 1 else 0
    hi = 10 ** width - 1
    p = Path(path)
    reader, h = open_handler(p)
    if h is None:
        return name, "", "无处理器", 0
    t0 = time.time()
    for i in range(lo, hi + 1):
        pw = str(i).zfill(width)
        try:
            if h.verify(pw):
                ok, detail = confirm(p, pw)
                if ok:
                    return name, pw, detail, int(time.time() - t0)
        except Exception:
            continue
    return name, "", "未命中", int(time.time() - t0)


def main(width: int = 5, only: str = "", skip_kw: str = "") -> int:
    rows = json.loads(SCAN_JSON.read_text("utf-8"))
    raw_hits = json.loads(HIT_JSON.read_text("utf-8")) if HIT_JSON.exists() else []
    # 命中记录在改名后 path 会变（文件名多了「密码xxx」），所以按「原名去密码标记」比对，
    # 否则已解出的文件会被当成未命中重新爆破，白烧几十分钟。
    solved = {Path(h.get("name", "")).stem.split("密码")[0] for h in raw_hits}
    hits = {h["path"]: h for h in raw_hits}
    targets = [r for r in rows
               if r["state"] == "need_pw"
               and r["path"] not in hits
               and Path(r["name"]).stem.split("密码")[0] not in solved]
    if only:
        targets = [r for r in targets if only in r["name"]]
    if skip_kw:
        targets = [r for r in targets if skip_kw not in r["name"]]
    if not targets:
        print("没有目标")
        return 0
    print(f"{width} 位数字爆破 · 目标 {len(targets)} 个 · 每文件 {10**width - 10**(width-1)} 条 · 并行 {len(targets)} 进程")
    args = [(r["name"], r["path"], width) for r in targets if Path(r["path"]).exists()]
    found = 0
    with mp.Pool(min(len(args), 6)) as pool:
        for name, pw, detail, sec in pool.imap_unordered(run_one, args):
            if pw:
                found += 1
                rec = {"path": "", "name": name, "size": 0, "password": pw,
                       "来源": f"{width}位数字爆破", "detail": detail}
                for r in targets:
                    if r["name"] == name:
                        rec["path"], rec["size"] = r["path"], r.get("size", 0)
                hits[rec["path"]] = rec
                HIT_JSON.write_text(json.dumps(list(hits.values()), ensure_ascii=False, indent=1), "utf-8")
                with open(BASE / "logs" / "pdf_20261112.jsonl", "a", encoding="utf-8") as f:
                    f.write(json.dumps({"name": name, "status": "hit", "password": pw,
                                        "detail": detail, "ts": time.strftime("%F %T")},
                                       ensure_ascii=False) + "\n")
                print(f"  ★ {pw} -> {name} ({detail}, {sec}s)", flush=True)
            else:
                print(f"  - {name} {detail} {sec}s", flush=True)
    print(f"\n新增命中 {found} 个")
    return 0


if __name__ == "__main__":
    w, only, sk = 5, "", ""
    for a in sys.argv[1:]:
        if a.startswith("--width="):
            w = int(a.split("=", 1)[1])
        elif a.startswith("--only="):
            only = a.split("=", 1)[1]
        elif a.startswith("--skip="):
            sk = a.split("=", 1)[1]
    sys.exit(main(w, only, sk))
