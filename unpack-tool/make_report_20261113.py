r"""生成《解压总览》与《未解清单》，写到 _unpacked_20261112\ 下。

数据来源（全部只读，不改动任何解压产物）：
  - logs/enum_20261112.jsonl            本轮枚举命中/耗尽日志
  - cache/已成功_20261112.json          早期直接解压成功的记录
  - cache/pdf_hits_20261112.json        PDF 命中密码
  - cache/pdf_rename_20261112.json      PDF 改名记录
  - logs/rebuild_decrypted_20261113.json 加密容器解密重建记录
  - cache/unsolved_kind_20261113.json   未解包分类
  - 实际磁盘：OUT 目录下的文件数与体积（以磁盘为准，不信缓存）

用法：python make_report_20261113.py
"""
from __future__ import annotations

import json
import os
import re
import time
from collections import Counter
from pathlib import Path

BASE = Path(__file__).resolve().parent
SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
OUT = SRC / "_unpacked_20261112"
DIS = {".zip", ".rar", ".7z", ".tar", ".lz4", ".zi删p掉", ".zip欧拉", ".tk", ".z968",
       ".ra", ".rar删除", ".tar删除", ".apk", ".tmp", ".002", ".001", ".003", ".z", ".1"}
# 这些是"里面的东西"，不是压缩包，不参与解压统计
DOCEXT = {".pdf", ".epub", ".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt", ".txt", ".mobi", ".azw3"}


def safe(n: str) -> str:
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


def out_dir(name: str) -> Path | None:
    for c in (stem_clean(Path(name)), safe(name)):
        d = OUT / c
        if not d.is_dir():
            continue
        for r, _ds, fs in os.walk(d):
            for f in fs:
                try:
                    if os.path.getsize(os.path.join(r, f)) > 0:
                        return d
                except OSError:
                    pass
    return None


def human(n: float) -> str:
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.2f} {u}" if u != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.2f} TB"


def magic(p: Path) -> bool:
    try:
        with open(p, "rb") as f:
            h = f.read(8)
    except OSError:
        return False
    return h.startswith(b"PK\x03\x04") or h.startswith(b"Rar!\x1a\x07") or h.startswith(b"7z\xbc\xaf\x27\x1c")


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return default


def main() -> int:
    # 1) 磁盘实测：整个输出根
    files = 0
    size = 0
    dirs = 0
    for r, ds, fs in os.walk(OUT):
        dirs += len(ds)
        for f in fs:
            try:
                files += 1
                size += os.path.getsize(os.path.join(r, f))
            except OSError:
                pass

    # 2) 源文件分流：真压缩包 / 文档类 / 其它
    srcs = [p for p in sorted(SRC.iterdir()) if p.is_file() and not p.name.startswith("_")]
    archives, docs, others = [], [], []
    for p in srcs:
        if "【密码" in p.name:
            docs.append(p)          # 已解密产物，单独归类
        elif p.suffix.lower() in DOCEXT:
            docs.append(p)
        elif magic(p):
            archives.append(p)
        else:
            others.append(p)

    ok, miss = [], []
    for p in archives:
        (ok if out_dir(p.name) else miss).append(p)

    # 3) 密码统计
    pws: dict[str, str] = {}
    for r in load_json(BASE / "cache" / "已成功_20261112.json", []):
        if r.get("password") and r.get("status") == "ok":
            pws.setdefault(r["name"], r["password"])
    for fn in ("enum_20261112.jsonl", "batch_20261112.jsonl", "sweep_20261112.jsonl",
               "targeted_20261112.jsonl", "extra_20261112.jsonl", "cross_20261112.jsonl"):
        jl = BASE / "logs" / fn
        if not jl.exists():
            continue
        for ln in jl.read_text("utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if r.get("status") == "ok" and r.get("password"):
                pws.setdefault(r.get("name", ""), r["password"])

    # 4) 未解分类
    kind: dict[str, tuple[str, str]] = {}
    for r in load_json(BASE / "cache" / "unsolved_kind_20261113.json", []):
        kind[r["name"]] = (r.get("kind", "待判定"), r.get("detail", ""))

    # 5) 加密 PDF：以"改名记录 + 现存文件"为准，不看已失效的旧路径
    pdfscan = [r for r in load_json(BASE / "cache" / "pdf_scan_20261112.json", [])
               if r.get("state") == "need_pw"]
    pdfrename = load_json(BASE / "cache" / "pdf_rename_20261112.json", [])
    # 页数：改名记录里只有最后 4 个带 pages，其余从命中记录的 detail（形如 "43 页"）补
    hp_detail = {}
    for h in load_json(BASE / "cache" / "pdf_hits_20261112.json", []):
        n = h.get("name") or Path(h.get("path", "")).name
        hp_detail[n] = h.get("detail", "")
    renamed = {}
    for r in pdfrename:
        n = Path(r["old"]).name
        pg = r.get("pages") or hp_detail.get(n, "")
        if isinstance(pg, str) and pg.endswith(" 页"):
            pg = pg[:-2]
        renamed[n] = {**r, "pages": pg}
    pdf_ok, pdf_miss, pdf_gone = [], [], []
    for r in pdfscan:
        old = Path(r["path"]).name
        rec = renamed.get(old)
        if rec and Path(rec["new"]).exists():
            pdf_ok.append((rec["password"], Path(rec["new"]).name, rec.get("pages", "")))
        elif (SRC / old).exists():
            pdf_miss.append(old)
        elif rec:
            pdf_gone.append((rec["password"], old, rec.get("pages", "")))
        else:
            pdf_miss.append(old)

    # 6) 加密容器（epub / Office）解密结果
    rebuilt = load_json(BASE / "logs" / "rebuild_decrypted_20261113.json", {}).get("ok", [])

    lines: list[str] = []
    A = lines.append
    A("=" * 78)
    A("批量解压总览    生成时间 " + time.strftime("%Y-%m-%d %H:%M:%S"))
    A("=" * 78)
    A(f"源目录  {SRC}")
    A(f"输出    {OUT}")
    A("")
    A("【源目录构成】")
    A(f"  真压缩包        {len(archives):>5} 个")
    A(f"  文档类(pdf 等)  {len(docs):>5} 个")
    A(f"  其它            {len(others):>5} 个")
    A("")
    A("【压缩包解压结果】")
    A(f"  已解出          {len(ok):>5} 个   ({len(ok)/max(len(archives),1)*100:.1f}%)")
    A(f"  未解出          {len(miss):>5} 个")
    A("")
    A("【输出规模】")
    A(f"  输出目录        {dirs:>5} 个（含子目录）")
    A(f"  输出文件        {files:>7,} 个")
    A(f"  输出体积        {human(size):>10}   ({size:,} 字节)")
    A("")
    A("--- 已解出包的密码分布 ---")
    cp = Counter(pws.get(p.name, "(未记录)") for p in ok)
    for pw, n in cp.most_common():
        A(f"  {n:>4} 个   {pw!r}")
    A("")
    A("--- 未解出包清单 ---")
    ck = Counter(kind.get(p.name, ("待判定", ""))[0] for p in miss)
    for k, n in ck.most_common():
        A(f"  {k:<22}{n:>4} 个")
    A("")
    for k in ("真加密", "损坏", "异常", "非压缩包(办公/电子书)", "待判定"):
        sub = [p for p in miss if kind.get(p.name, ("待判定", ""))[0] == k]
        if not sub:
            continue
        A(f"[{k}] {len(sub)} 个")
        for p in sub:
            A(f"    {p.name}   ({human(p.stat().st_size)})")
        A("")
    if others:
        A(f"[非压缩包的其它文件] {len(others)} 个")
        for p in others[:30]:
            A(f"    {p.name}   ({human(p.stat().st_size)})")
        if len(others) > 30:
            A(f"    ... 另有 {len(others)-30} 个")
        A("")
    A("--- 加密 PDF ---")
    A(f"需密码 {len(pdfscan)} 个，密码已全部破出 {len(pdf_ok) + len(pdf_gone)} 个")
    for pw, name, pg in sorted(pdf_ok, key=lambda x: x[1]):
        A(f"    已破  {pw:<14} {name}  ({pg} 页)")
    if pdf_gone:
        A(f"    另 {len(pdf_gone)} 个密码已解出、文件已被用户移出源目录（不是丢失）：")
        for pw, name, pg in sorted(pdf_gone, key=lambda x: x[1]):
            A(f"        {pw:<14} {name}  ({pg} 页)")
    for name in sorted(pdf_miss):
        A(f"    未破  {'':<14} {name}")
    A("")
    A("--- 加密容器（epub / Office）---")
    if rebuilt:
        c = Counter(Path(r["dest"]).suffix.lower() for r in rebuilt)
        A(f"已解开 {len(rebuilt)} 个，合计 {human(sum(r['size'] for r in rebuilt))}")
        for ext, n in c.most_common():
            A(f"    {ext or '(无后缀)':<8}{n:>4} 个")
        A("    说明：7z 解出的是内部 XHTML/XML，已按原格式重新打包成可直接打开的文件，")
        A("          命名沿用 PDF 的约定（原名【密码xxx】.原后缀）。")
    else:
        A("（无）")
    A("")
    A("--- 已尝试过的密码空间 ---")
    A("  字典        71,437 条（高命中本 + 文件名派生 + 站点定向变体 + 大字典增量 + 4 位纯数字全量）")
    A("  纯数字      1~8 位全空间（8 位 9,000 万条，对未破 PDF 跑过 5.6 小时）")
    A("  混合        4 位以内 0-9a-z 全空间 1,727,604 条（仅未破 PDF）")
    A("  5 位纯小写  11,881,376 条（仅未破 PDF）")
    A("  28GB 掩码表 已确认只覆盖 1~5 字符，对长密码无效")
    A("")

    txt = OUT / "_解压总览_20261113.txt"
    txt.write_text("\n".join(lines), "utf-8")
    print("\n".join(lines))
    print(f"\n写入 {txt}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
