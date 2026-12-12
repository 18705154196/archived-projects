r"""批量解压进度速查（离线、只读、双击即用）。

用法：双击运行，或在 D:\unpack-tool 下执行  .venv\Scripts\python.exe 查看进度.py
只读，不修改任何文件，不删除任何东西。
"""
from __future__ import annotations

import json
import time
from collections import Counter
from pathlib import Path

BASE = Path(__file__).resolve().parent
OUT = Path(r"D:\Documents\Tencent Files\753151208\FileRecv") / "_unpacked_20261112"
LOGS = {
    "T0 高命中本": BASE / "logs" / "batch_20261112.jsonl",
    "文件名线索复扫": BASE / "logs" / "sweep_20261112.jsonl",
    "改名包补解压": BASE / "logs" / "extra_20261112.jsonl",
    "定向智能试探": BASE / "logs" / "targeted_20261112.jsonl",
    "Zip64 壳探测": BASE / "logs" / "zip64_20261112.jsonl",
    "T1 挂机枚举": BASE / "logs" / "enum_20261112.jsonl",
}
PROG = BASE / "logs" / "enum_progress_20261112.jsonl"
RUNLOGS = [BASE / "logs" / "enum_20261112_run.log",
           BASE / "logs" / "chain_20261112_run.log"]


def load(p: Path) -> list[dict]:
    if not p.exists():
        return []
    out = []
    for l in p.read_text("utf-8", "replace").splitlines():
        try:
            out.append(json.loads(l))
        except ValueError:
            pass
    return out


def main() -> None:
    print("=" * 70)
    print("  批量解压进度  ", time.strftime("%Y-%m-%d %H:%M:%S"))
    print("=" * 70)

    # 同名包以最后一次记录为准（复扫/补解压会重跑同一批）
    latest: dict[str, dict] = {}
    for tag, p in LOGS.items():
        for r in load(p):
            n = r.get("name")
            if not n:
                continue
            r["_src"] = tag
            old = latest.get(n)
            # 成功结果优先：任一链路解开过就记为已解出，
            # 不被后续链路里同一包的旧异常记录覆盖（.7z.lz4 曾被误算成异常）。
            if old and old.get("status") in ("ok", "skipped") \
                    and r.get("status") not in ("ok", "skipped"):
                continue
            latest[n] = r
    # 已按指令删除的残缺源文件不再计入统计（备份在 backup_残缺源文件_20261112）
    rp = BASE / "cache" / "删除记录_20261112.json"
    removed: set[str] = set()
    if rp.exists():
        try:
            removed = {x["name"] for x in json.loads(rp.read_text("utf-8"))["files"]}
        except (ValueError, KeyError):
            pass
    latest = {k: v for k, v in latest.items() if k not in removed}
    print("  各链路记录数:", {k: len(load(v)) for k, v in LOGS.items()})
    if removed:
        print(f"  已清理残缺源文件: {len(removed)} 个（备份可恢复，不计入下列统计）")
    print("  去重后包数  :", len(latest))
    print("  状态分布    :", dict(Counter(r.get("status", "?") for r in latest.values())))

    ok = [r for r in latest.values() if r.get("status") in ("ok", "skipped")]
    stuck = [r for r in latest.values()
             if r.get("status") in ("stuck", "exhausted", "encrypted", "nomatch", "retry")]
    bad = [r for r in latest.values()
           if r.get("status") in ("unsupported", "error", "timeout", "extract_fail")]
    print(f"  已解出/已有成果 : {len(ok)}")
    print(f"  待挂机枚举      : {len(stuck)}")
    print(f"  特殊/异常       : {len(bad)}")

    allr: list[dict] = []
    for p in LOGS.values():
        allr += load(p)
    pws = sorted({r["password"] for r in allr
                  if r.get("password") and r.get("status") == "ok"})
    if pws:
        print(f"  已验证命中密码  : {', '.join(repr(p) for p in pws)}")

    # T1 逐包候选进度
    pr = load(PROG)
    if pr:
        cur: dict[str, dict] = {}
        for r in pr:
            cur[r.get("name", "")] = r
        tot = sum(r.get("total", 0) for r in cur.values())
        idx = sum(r.get("idx", 0) for r in cur.values())
        print(f"\n  T1 枚举进度    : {len(cur)} 个包在跑 / 累计已试 {idx} 条"
              f" (单包约 {tot//max(len(cur),1)} 条)")
        for n, r in list(sorted(cur.items(), key=lambda kv: -kv[1].get("idx", 0)))[:5]:
            print(f"     {r.get('idx',0):>6}/{r.get('total',0):<6} {n[:44]}")

    nfile, nsize = 0, 0
    if OUT.exists():
        for f in OUT.rglob("*"):
            if f.is_file():
                nfile += 1
                try:
                    nsize += f.stat().st_size
                except OSError:
                    pass
    ndir = len([d for d in OUT.iterdir() if d.is_dir()]) if OUT.exists() else 0
    print(f"\n  唯一输出目录 : {OUT}")
    print(f"  已落盘       : {ndir} 个子目录 / {nfile} 个文件 / {nsize/1024**3:.2f} GB")

    for p in RUNLOGS:
        if p.exists():
            tail = [l.strip() for l in p.read_text("utf-8", "replace").splitlines() if l.strip()]
            if tail:
                print(f"\n  {p.name} 最近 5 行:")
                for l in tail[-5:]:
                    print("   ", l[:100])
                break

    print("\n  三档操作（告诉我就行，不用守着）:")
    print("   继续尝试     -> 用新密码本重扫卡住包")
    print("   等待新密码本 -> 把新 .txt 放进 passwords/，重启 T1 会自动纳入")
    print("   挂机依次枚举 -> T1 正在跑：固定种子 + 定向变体 + 6.2 万大字典")
    print("\n  卡住清单:", BASE / "cache" / "stuck_20261112.json")
    print("  改名包待处理:", BASE / "cache" / "extra_pending_20261112.json")
    print("=" * 70)
    input("\n按回车退出...")


if __name__ == "__main__":
    main()
