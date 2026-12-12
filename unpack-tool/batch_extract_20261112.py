"""FileRecv 批量解压（2026-11-12 专用，可中断续跑）。

设计要点（都是本轮实测踩出来的坑）：
  1. 固定单一输出目录，目标子目录已有文件就跳过 —— 绝不生成 `_2` 重复份。
  2. 每个 7z 调用都带硬超时；错误密码只做 `7z t` 无盘校验，不写盘不删盘。
  3. 执行顺序：无密码包（按体积升序）→ 数据加密 → 头加密，能解的先解。
  4. 密码分梯队：T0 高命中本(1595 条, xlsx 新增并入) → T1 大字典(6.2 万增量, 挂机档)。
  5. 单包总预算 180s，到点就记入 stuck 清单，不死磕，转下一个。
  6. 进度逐条追加 JSONL，随时可查；中断后重跑自动跳过已完成。
"""
from __future__ import annotations

import csv
import json
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

BASE = Path(__file__).resolve().parent
S7 = BASE / "bin" / "7z" / "7z.exe"
SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
OUT = SRC / "_unpacked_20261112"
LOG = BASE / "logs" / "batch_20261112.jsonl"
NO_WINDOW = 0x08000000

BAD = re.compile(r"wrong password|password is incorrect|encrypted archive", re.I)


def log(rec: dict) -> None:
    rec["ts"] = time.strftime("%H:%M:%S")
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"[{rec['ts']}] {rec.get('status',''):<12} {rec.get('name','')[:56]} "
          f"{rec.get('detail','')[:60]}", flush=True)


def safe(name: str) -> str:
    return "".join("_" if c in '<>:"/\\|?*' else c for c in name).strip(" .")


def run7z(args: list[str], timeout: float) -> tuple[int, str]:
    try:
        p = subprocess.run([str(S7)] + args, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           creationflags=NO_WINDOW, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return 124, "TIMEOUT"
    except OSError as e:
        return 1, f"OSERROR {e}"


def out_for(path: Path) -> Path:
    return OUT / safe(path.stem)


def already_done(od: Path) -> bool:
    return od.is_dir() and any(f.is_file() and f.stat().st_size > 0
                               for f in od.rglob("*"))


def extract(path: Path, od: Path, pw: str | None) -> tuple[bool, str]:
    od.mkdir(parents=True, exist_ok=True)
    args = ["x", "-y", "-sccUTF-8", "-bd", "-o" + str(od), "-p" + (pw or ""), str(path)]
    rc, txt = run7z(args, timeout=420)
    if rc == 0:
        return True, ""
    return False, (txt.strip().splitlines() or [""])[-1][:100]


def process(path_str: str, state: str, t0_pw: list[str], budget: float = 180.0):
    path = Path(path_str)
    od = out_for(path)
    if already_done(od):
        return {"name": path.name, "status": "skipped", "detail": "已有成果，跳过避免重复份"}
    t0 = time.time()
    try:
        # 1) 先试无密码（50 个包走这条，秒级出成果）
        if state == "plain":
            ok, msg = extract(path, od, None)
            return {"name": path.name, "status": "ok" if ok else "error",
                    "detail": "" if ok else msg, "sec": round(time.time() - t0, 1)}
        # 2) 加密包：T0 高命中本逐条 7z t 无盘校验
        tried = 0
        for pw in t0_pw:
            if time.time() - t0 > budget:
                return {"name": path.name, "status": "stuck", "tried": tried,
                        "detail": "T0 预算用尽，转挂机枚举", "sec": round(time.time() - t0, 1)}
            rc, txt = run7z(["t", "-y", "-sccUTF-8", "-bd", "-p" + pw, str(path)], timeout=60)
            tried += 1
            if rc == 124:
                return {"name": path.name, "status": "stuck", "tried": tried,
                        "detail": "单次校验超时，转挂机枚举"}
            if rc == 0 or (rc != 0 and not BAD.search(txt)):
                ok, msg = extract(path, od, pw)
                if ok:
                    return {"name": path.name, "status": "ok", "password": pw,
                            "tried": tried, "sec": round(time.time() - t0, 1)}
                return {"name": path.name, "status": "error", "tried": tried, "detail": msg}
        return {"name": path.name, "status": "stuck", "tried": tried,
                "detail": "T0 全试完不匹配，等大字典", "sec": round(time.time() - t0, 1)}
    except Exception as exc:
        return {"name": path.name, "status": "error", "detail": f"异常 {type(exc).__name__}: {exc}"[:120]}


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    probe = json.loads((BASE / "cache/probe_20261112.json").read_text("utf-8"))
    t0_pw: list[str] = []
    for f in ("00_文件名线索.txt", "高命中密码本_20261112.txt"):
        p = BASE / "passwords" / f
        for l in p.read_text("utf-8").splitlines():
            s = l.strip()
            if s and not s.startswith("#") and s not in t0_pw:
                t0_pw.append(s)
    print(f"T0 候选 {len(t0_pw)} 条 | 输出 {OUT}", flush=True)

    groups = {"plain": [], "data_encrypted": [], "header_encrypted": []}
    for p, v in probe.items():
        if Path(p).exists() and v["state"] in groups:
            groups[v["state"]].append(p)
    for k in groups:
        groups[k].sort(key=lambda x: Path(x).stat().st_size)
    order = groups["plain"] + groups["data_encrypted"] + groups["header_encrypted"]
    states = {p: v["state"] for p, v in probe.items()}

    # 已完成清单（上次跑出来的 8 个成功 + 本次 JSONL 记录）
    done_names = set()
    try:
        for x in json.loads((BASE / "cache/已成功_20261112.json").read_text("utf-8")):
            done_names.add(x.get("name"))
    except OSError:
        pass
    if LOG.exists():
        for line in LOG.read_text("utf-8").splitlines():
            try:
                r = json.loads(line)
                if r.get("status") in ("ok", "skipped"):
                    done_names.add(r.get("name"))
            except ValueError:
                pass
    todo = [p for p in order if Path(p).name not in done_names]
    print(f"扫描 {len(order)} 包 | 已完成 {len(order)-len(todo)} | 本轮待处理 {len(todo)}", flush=True)
    print(f"  无密码 {len(groups['plain'])} / 数据加密 {len(groups['data_encrypted'])} / 头加密 {len(groups['header_encrypted'])}", flush=True)

    results = []
    # 无密码包并发解压（IO 密集，4 路）；加密包并发试密码（进程密集，6 路）
    for label, batch, workers in (("无密码", [p for p in todo if states[p] == "plain"], 4),
                                  ("加密", [p for p in todo if states[p] != "plain"], 6)):
        if not batch:
            continue
        print(f"\n=== {label}批次 {len(batch)} 个, {workers} 并发 ===", flush=True)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(process, p, states[p], t0_pw): p for p in batch}
            for fut in as_completed(futs):
                r = fut.result()
                results.append(r)
                log(r)
    # 报告
    rep = BASE / "logs" / "batch_20261112_report.csv"
    with open(rep, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["name", "status", "password", "tried", "sec", "detail"])
        for r in results:
            w.writerow([r.get("name"), r.get("status"), r.get("password", ""),
                        r.get("tried", ""), r.get("sec", ""), r.get("detail", "")])
    from collections import Counter
    c = Counter(r.get("status") for r in results)
    print("\n=== 本轮汇总 ===", dict(c), flush=True)
    print("报告:", rep, flush=True)
    stuck = [r for r in results if r.get("status") == "stuck"]
    (BASE / "cache/stuck_20261112.json").write_text(
        json.dumps(stuck, ensure_ascii=False, indent=1), encoding="utf-8")
    print("卡住清单:", BASE / "cache/stuck_20261112.json", f"({len(stuck)} 个)", flush=True)


if __name__ == "__main__":
    main()
