"""针对剩余 4 个 PDF 生成定向字典并逐个校验。

纯数字 4/5/6/7 位（各约 1000 万条）已全部试完不中，说明密码不是短纯数字。
这里换成「内容相关」的候选：

  1. 文件名拼音：全拼、首字母、全拼+数字后缀、每词首字母组合
  2. 站点/域名族：sxsy.org、soushu2022 等已知发源站点及其变体
  3. 日期族：这次批量下载/加密的时间（2024~2026 的年月日各种写法）
  4. 已知密码的变体：8898 / 8858 / 128000 / 481455 的 ±1、重复、前后缀
  5. 通用中文弱口令与键盘序列

每条都过 pdf_r4_fast 的校验，命中即写 jsonl。
"""

from __future__ import annotations

import itertools
import json
import re
from pathlib import Path

SCAN = Path("cache/pdf_scan_20261112.json")
HIT = Path("cache/pdf_hits_20261112.json")
DICT = Path("dicts/pdf_target_20261112.txt")
RESULT = Path("logs/pdf_target_dict_20261112.jsonl")

SITES = [
    "sxsy", "sxsy.org", "sxsyorg", "www.sxsy.org",
    "soushu", "soushu2022", "soushu2022.com", "soushu2023", "soushu2025",
    "qmsacg", "qmxs", "qiumingshan", "秋名山",
    "88", "8899", "8858", "8898", "5188", "518", "888",
]

GENERIC = [
    "123456", "1234567", "12345678", "123456789", "1234567890",
    "888888", "88888888", "666666", "66668888", "1314520", "5201314",
    "111111", "000000", "abc123", "a123456", "qwerty", "qwerty123",
    "admin", "admin123", "password", "passw0rd", "woaini1314",
    "aini1314", "wangyi", "taobao", "baidu", "qq123456", "qazwsx",
    "zxc123", "asd123", "1qaz2wsx", "1q2w3e4r", "zxcvbnm",
    "a1b2c3", "abcd1234", "test123", "guest", "root", "toor",
]

# 已知命中密码（压缩包 6 个 + PDF 4 个），做 ±1 与重复变体
KNOWN = ["123", "muin", "cysjakt", "cysjxs", "qxr", "8898", "8858", "128000", "481455"]


def variants_of_known() -> list[str]:
    out: list[str] = []
    for k in KNOWN:
        if k.isdigit():
            n = int(k)
            for d in (-2, -1, 1, 2, 10, 100):
                out.append(str(n + d))
            out.append(k + k)
            out.append(k * 2)
            for pre in ("a", "qq", "wx", "vip", "svip"):
                out.append(pre + k)
            for suf in ("a", "b", "abc", "vip", "520"):
                out.append(k + suf)
        else:
            out += [k, k.upper(), k.capitalize(), k + "123", k + "888"]
    return out


def date_family() -> list[str]:
    out: list[str] = []
    years = ["2024", "2025", "2026"]
    months = [f"{m:02d}" for m in range(1, 13)]
    days = [f"{d:02d}" for d in (1, 8, 11, 15, 16, 18, 20, 26, 28)]
    for y in years:
        out.append(y)
        out.append(y + "520")
        for m in months:
            out.append(y + m)
            for d in days:
                out.append(y + m + d)
    # 这次批量下载/加密的日期（10-26）与其前后几天
    for m in ("09", "10", "11"):
        for d in range(1, 32):
            out.append(f"{m}{d:02d}")
            out.append(f"2025{m}{d:02d}")
            out.append(f"2026{m}{d:02d}")
    return out


def name_family(stem: str) -> list[str]:
    from pypinyin import Style, lazy_pinyin

    py = lazy_pinyin(stem)
    full = "".join(py)
    first = "".join(lazy_pinyin(stem, style=Style.FIRST_LETTER))
    out = {full, full.upper(), full.capitalize(), first, first.upper()}
    # 每个词首字母（若拼音有多个音节）
    out.add("".join(p[0] for p in py if p))
    # 常见后缀拼接
    for base in (full, first):
        for suf in ("", "123", "888", "666", "520", "1314", "2025", "2026", "01", "1"):
            out.add(base + suf)
    # 按音节切分后的常见缩写（前 2~4 个音节）
    for k in (2, 3, 4):
        if len(py) >= k:
            out.add("".join(py[:k]))
            out.add("".join(p[0] for p in py[:k]))
    return [x for x in out if x and len(x) <= 24]


def targets() -> list[Path]:
    rows = json.loads(SCAN.read_text("utf-8"))
    hits = {h["path"] for h in json.loads(HIT.read_text("utf-8"))}
    out = []
    for r in rows:
        if r["state"] != "need_pw" or r["path"] in hits:
            continue
        p = Path(r["path"])
        if not p.exists():
            alt = list(p.parent.glob(p.stem + "*.pdf"))
            p = alt[0] if alt else p
        if p.exists():
            out.append(p)
    return out


def build() -> list[str]:
    cand: set[str] = set(SITES) | set(GENERIC)
    cand |= set(variants_of_known())
    cand |= set(date_family())
    for p in targets():
        cand |= set(name_family(p.stem))
    # 拼音候选补数字后缀（覆盖率最高的一类）
    base = [c for c in list(cand) if c.isalpha() and len(c) <= 12]
    for b, suf in itertools.product(base, ("1", "12", "123", "1234", "888", "666", "520")):
        cand.add(b + suf)
    clean = sorted({c for c in cand if c and len(c) <= 32})
    DICT.parent.mkdir(exist_ok=True)
    DICT.write_text("\n".join(clean) + "\n", encoding="utf-8")
    return clean


def main() -> int:
    import pdf_r4_fast as F

    cands = build()
    tg = targets()
    print(f"定向候选 {len(cands):,} 条 × 目标 {len(tg)} 个")
    total_hits = 0
    for p in tg:
        c = F.R4Cracker(p)
        got = None
        for pw in cands:
            if c.check(pw.encode()):
                got = pw
                break
        rec = {"name": p.name, "hit": got, "tried": len(cands)}
        print(json.dumps(rec, ensure_ascii=False), flush=True)
        with open(RESULT, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        total_hits += 1 if got else 0
    print(f"命中 {total_hits} 个")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
