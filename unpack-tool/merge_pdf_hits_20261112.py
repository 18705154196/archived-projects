"""把并行数字爆破写进 pdf_20261112.jsonl 的命中记录并入 pdf_hits_20261112.json。

并行脚本（pdf_num_parallel_20261112.py）只追加 jsonl，不进 HIT_JSON，
否则 rename 阶段看不到新命中。这里做一次带校验的合并：
  1. 只认 state=hit 且 password 非空；
  2. 落盘前用 pypdf 真打开一次，验证密码有效（防止 jsonl 里的假命中）；
  3. 已在 HIT_JSON 的（按 path 或 name+password）跳过。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
CACHE = BASE / "cache"
HIT_JSON = CACHE / "pdf_hits_20261112.json"
JSONL = BASE / "logs" / "pdf_20261112.jsonl"
SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")


def verify(path: Path, pw: str) -> tuple[bool, str]:
    try:
        from pypdf import PdfReader
    except ImportError:
        return True, "跳过校验(无pypdf)"
    try:
        r = PdfReader(str(path))
        if r.is_encrypted:
            if r.decrypt(pw) == 0:
                return False, "decrypt=0"
        n = len(r.pages)
        return True, f"{n} 页"
    except Exception as e:  # noqa: BLE001
        return False, str(e)[:60]


def main(apply: bool = False) -> int:
    hits = json.loads(HIT_JSON.read_text("utf-8")) if HIT_JSON.exists() else []
    known = {h["path"] for h in hits}
    known_np = {(h["name"], h["password"]) for h in hits}

    recs = []
    if JSONL.exists():
        for line in JSONL.read_text("utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                recs.append(json.loads(line))
            except json.JSONDecodeError:
                continue

    new = []
    seen = set()
    for r in recs:
        if r.get("status") != "hit" or not r.get("password"):
            continue
        name = r.get("name", "")
        pw = r["password"]
        key = (name.split("密码")[0], pw)
        if key in seen or (name, pw) in known_np:
            continue
        # 源文件可能已被改名（名字里带 密码xxx），在 SRC 里按前缀找
        cand = None
        for p in SRC.glob("*.pdf"):
            if p.name == name or p.stem.startswith(Path(name).stem):
                cand = p
                break
        if cand is None:
            print(f"  跳过（源文件找不到）{name}")
            continue
        if str(cand) in known:
            continue
        ok, detail = verify(cand, pw)
        if not ok:
            print(f"  校验失败，丢弃 {name} | {detail}")
            continue
        seen.add(key)
        new.append({
            "path": str(cand),
            "name": cand.name,
            "size": cand.stat().st_size,
            "password": pw,
            "来源": "6位数字并行爆破",
            "detail": detail,
        })
        print(f"  + 命中 {pw}  ({detail})  文件 #{len(new) + 1}")

    print(f"新增 {len(new)} 条；现有 {len(hits)} 条")
    if apply and new:
        hits.extend(new)
        HIT_JSON.write_text(json.dumps(hits, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"已写入 {HIT_JSON}（共 {len(hits)} 条）")
    elif new:
        print("（预演模式，加 --apply 才写盘）")
    return 0


if __name__ == "__main__":
    sys.exit(main("--apply" in sys.argv))
