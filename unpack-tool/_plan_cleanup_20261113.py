"""扫描 FileRecv，算出「哪些源包已成功解出、可以删」，以及「哪些必须留」。

判定口径（只读，不删任何东西）：
  1) 目录式产物：OUT/<safe(stem)> 存在且内部至少有一个非空文件 -> 该源包已解出。
  2) 容器重打包产物：源目录同名的 `<原名>【密码xxx】<原后缀>` 存在且非空 -> 已解开。
  3) 其余一律不动（未破、损坏、异常、非压缩包、PDF 等）。

输出：
  logs/cleanup_plan_20261113.json   完整条目
  logs/cleanup_plan_20261113.txt    人读清单
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
OUT = SRC / "_unpacked_20261112"
BASE = Path(__file__).resolve().parent
LOG = BASE / "logs"

ARCH_EXT = {".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz",
            ".z01", ".001", ".apk", ".tk", ".z968", ".cab", ".iso", ".1",
            # 伪装后缀（QQ 传包常见改名手法，实际是 zip/7z/tar）
            ".zip欧拉", ".zi删p掉", ".tar删除", ".lz4", ".zip删除"}
CONT_EXT = {".epub", ".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt", ".txt"}


def dir_candidates(p: Path) -> list[str]:
    """产物目录可能的命名（历史上两套脚本对 .apk.1 的双扩展处理不同）。"""
    out = [safe(p.stem)]
    if p.stem.lower().endswith(".apk"):
        out.append(safe(p.stem[:-4]))
    if p.name.lower().endswith(".apk.1"):
        out.append(safe(p.name[:-2]))   # 去掉 .1 -> xxx.apk
    seen, uniq = set(), []
    for s in out:
        if s and s not in seen:
            seen.add(s)
            uniq.append(s)
    return uniq


def safe(name: str) -> str:
    return "".join("_" if c in '<>:"/\\|?*' else c for c in name).strip(" .")


def nonempty_dir(d: Path) -> int:
    """返回目录内非空文件数（不递归太深，扫到有就够）。"""
    if not d.is_dir():
        return 0
    n = 0
    for root, _dirs, files in os.walk(d):
        for f in files:
            try:
                if (Path(root) / f).stat().st_size > 0:
                    n += 1
                    if n >= 1:
                        return n
            except OSError:
                continue
    return n


def main() -> None:
    rows: list[dict] = []
    seen_out: dict[str, list[str]] = {}

    sources = [p for p in SRC.rglob("*")
               if p.is_file() and not any(x in p.parts for x in ("_unpacked_20261112",))]

    for p in sources:
        ext = p.suffix.lower()
        name = p.name
        # 我们重打包出来的产物（`原件.epub【密码x】.epub`）：本身不是待删源包，
        # 但若有同名（去掉后缀）的产物目录，也不算源包；统一跳过，避免重复计入。
        if "【密码" in name and (p.parent / name.split("【密码")[0]).exists():
            continue
        is_arch = ext in ARCH_EXT
        is_cont = ext in CONT_EXT
        if not (is_arch or is_cont):
            continue

        row = {"path": str(p), "name": name, "ext": ext,
               "size": p.stat().st_size, "kind": "arch" if is_arch else "cont",
               "out": "", "action": "keep", "why": ""}

        stem = p.stem
        cand = OUT / safe(stem)
        cand_hit = None
        for cname in dir_candidates(p):
            c = OUT / cname
            if c.is_dir():
                cand = c
                cand_hit = cname
                break
        rebuilt = p.with_name(f"{name}【密码")
        rebuilt_hit = ""
        for sib in p.parent.glob(f"{name}【密码*】{name[name.rfind('.'):]}"):
            rebuilt_hit = str(sib)

        if is_arch or not rebuilt_hit:
            if cand.is_dir():
                n = nonempty_dir(cand)
                if n:
                    row.update(out=str(cand), action="delete", why="产物目录非空")
                    seen_out.setdefault(cand.name, []).append(str(p))
                else:
                    row.update(out=str(cand), why="产物目录为空壳，保留源包")
            elif rebuilt_hit:
                row.update(out=rebuilt_hit, action="delete", why="已重打包")
            else:
                row["why"] = "无产物（未解出/损坏/异常）"
        else:
            row.update(out=rebuilt_hit, action="delete", why="已重打包")

        # 重打包风格命名（原件.epub【密码x】.epub）对 epub 走这里
        if is_cont and rebuilt_hit and Path(rebuilt_hit).stat().st_size > 0:
            row.update(out=rebuilt_hit, action="delete", why="已重打包")

        rows.append(row)

    # 同名 stem 冲突：一个产物目录可能对应多个源包
    dup = {k: v for k, v in seen_out.items() if len(v) > 1}
    for r in rows:
        if r["action"] == "delete" and r["out"] and Path(r["out"]).name in dup:
            r["conflict"] = dup[Path(r["out"]).name]

    dels = [r for r in rows if r["action"] == "delete"]
    keeps = [r for r in rows if r["action"] != "delete"]
    total = sum(r["size"] for r in dels)

    LOG.mkdir(exist_ok=True)
    (LOG / "cleanup_plan_20261113.json").write_text(
        json.dumps({"rows": rows, "dup": dup}, ensure_ascii=False, indent=1), encoding="utf-8")

    lines = [f"待删源包 {len(dels)} 个，合计 {total/1048576:.1f} MB",
             f"保留 {len(keeps)} 个", ""]
    for r in sorted(dels, key=lambda x: -x["size"]):
        lines.append(f"DELETE {r['size']/1048576:8.2f} MB  {r['path']}  <- {r['why']}")
    lines.append("")
    for r in sorted(keeps, key=lambda x: -x["size"]):
        lines.append(f"KEEP   {r['size']/1048576:8.2f} MB  {r['path']}  <- {r['why']}")
    if dup:
        lines.append("")
        lines.append("=== 同名冲突 ===")
        for k, v in dup.items():
            lines.append(f"{k}: {len(v)} 个源包")
    (LOG / "cleanup_plan_20261113.txt").write_text("\n".join(lines), encoding="utf-8")

    print(f"待删 {len(dels)} 个 / {total/1048576:.1f} MB ；保留 {len(keeps)} 个；冲突 {len(dup)} 组")
    print(f"清单 {LOG/'cleanup_plan_20261113.txt'}")


if __name__ == "__main__":
    sys.exit(main())
