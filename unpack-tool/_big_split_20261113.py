r"""对「候选量最大的几个包」做包内分片并行枚举。

背景：batch_enum 的并发单位是「包」，一个大包只能占 1 个 worker。
实测 70~90 MB 的 7z，单条候选 `7z t` 固定约 138 ms（进程创建 + 7z 启动 +
AES KDF），4 万条要跑 100 分钟；而机器有 16 个逻辑核，其余 worker 在空转。

做法：把同一个包的候选按 stride 切成 N 片，N 个线程各跑自己那份，
谁先命中就记下来并整体停止。命中后单独用 7z x 解压（不走这里的快路径）。

用法：
    python _big_split_20261113.py --procs 16            # 自动挑剩余最大的包
    python _big_split_20261113.py --match "三日的照顾"    # 只跑指定包
    python _big_split_20261113.py --list                # 只看有哪些包待跑

结果写 logs/big_split_20261113.jsonl（逐包一行）。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BASE = Path(__file__).resolve().parent
SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
OUT = SRC / "_unpacked_20261112"
S7 = BASE / "bin" / "7z" / "7z.exe"
STATE = BASE / "cache" / "enum_state_20261112.json"
LOG = BASE / "logs" / "big_split_20261113.jsonl"
NO_WINDOW = 0x08000000
DISGUISED = {".zi删p掉", ".zip欧拉", ".tk", ".z968", ".ra", ".rar删除", ".tar删除", ".1", ".z"}


def safe(n: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", n).strip(" .")[:110]


def stem_clean(p: Path) -> str:
    s = p.name
    for _ in range(4):
        stem, ext = os.path.splitext(s)
        if ext.lower() in DISGUISED or ext.lower() in (".zip", ".rar", ".7z", ".tar", ".lz4"):
            s = stem
        else:
            break
    return safe(s)


def done_dir(name: str) -> bool:
    for c in (stem_clean(Path(name)), safe(name)):
        d = OUT / c
        if d.is_dir():
            for r, _ds, fs in os.walk(d):
                for f in fs:
                    try:
                        if os.path.getsize(os.path.join(r, f)) > 0:
                            return True
                    except OSError:
                        pass
    return False


def load_cands() -> list[str]:
    """与 batch_enum 的 T1 候选顺序严格一致：文件名派生 + 定向变体 + 大字典增量。
    固定种子是每个包开头单独试的，不在这份列表里（否则下标会整体偏移）。"""
    derived = [l.strip() for l in (BASE / "dict_tiers/文件名派生_20261112.txt")
               .read_text("utf-8").splitlines() if l.strip() and not l.startswith("#")]
    focus_p = BASE / "dict_tiers/定向变体_站点域名.txt"
    focus = [l.strip() for l in focus_p.read_text("utf-8").splitlines()
             if l.strip() and not l.startswith("#")] if focus_p.exists() else []
    big = [l.strip() for l in (BASE / "dict_tiers/大字典_仅增量.txt").read_text("utf-8").splitlines()
           if l.strip()]
    return list(dict.fromkeys(derived + focus + big))


def test_one(path: Path, pw: str, timeout: float = 200.0) -> int:
    try:
        p = subprocess.run([str(S7), "t", "-y", "-sccUTF-8", "-bd", "-p" + pw, str(path)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, creationflags=NO_WINDOW, timeout=timeout)
        return p.returncode
    except subprocess.TimeoutExpired:
        return 124
    except OSError:
        return 1


def extract(path: Path, pw: str) -> tuple[bool, str]:
    od = OUT / stem_clean(path)
    od.mkdir(parents=True, exist_ok=True)
    try:
        p = subprocess.run([str(S7), "x", "-y", "-sccUTF-8", "-bd", "-o" + str(od),
                            "-p" + pw, str(path)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, creationflags=NO_WINDOW, timeout=900)
        return p.returncode == 0, od.name
    except subprocess.TimeoutExpired:
        return False, od.name


def crack(path: Path, cands: list[str], procs: int, start: int = 0) -> tuple[str | None, int, float]:
    """stride 分片：从 start 开始，第 i 个 worker 跑 start+i, start+i+procs ..."""
    hit: list[str] = []
    stop = threading.Event()
    tested = [0] * procs
    t0 = time.time()

    def work(idx: int) -> None:
        n = 0
        for i in range(start + idx, len(cands), procs):
            if stop.is_set():
                break
            pw = cands[i]
            if not pw:
                continue
            rc = test_one(path, pw)
            n += 1
            if rc == 0:
                if not stop.is_set():
                    stop.set()
                    hit.append(pw)
                break
        tested[idx] = n

    with ThreadPoolExecutor(max_workers=procs) as ex:
        for i in range(procs):
            ex.submit(work, i)
        # with 退出时会 shutdown(wait=True)，等所有分片线程结束
    return (hit[0] if hit else None), sum(tested), time.time() - t0


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--procs", type=int, default=16)
    ap.add_argument("--match", default="")
    ap.add_argument("--top", type=int, default=3, help="按文件体积取前 N 个待跑包")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()

    state = {}
    if STATE.exists():
        try:
            state = json.loads(STATE.read_text("utf-8"))
        except ValueError:
            state = {}
    T = 71440

    cands = load_cands()
    print(f"候选 {len(cands)} 条，并发 {a.procs}", flush=True)

    todo = []
    for p in sorted(SRC.iterdir(), key=lambda x: -x.stat().st_size if x.is_file() else 0):
        if not p.is_file() or p.name.startswith("_"):
            continue
        if done_dir(p.name):
            continue
        if p.suffix.lower() not in (".7z", ".rar", ".zip", ".tk", ".z968", ".zi删p掉", ".ra"):
            continue
        if a.match and a.match.lower() not in p.name.lower():
            continue
        todo.append(p)
    if a.list:
        for p in todo[:20]:
            v = state.get(p.name, 0)
            print(f"  {p.stat().st_size/1048576:>7.1f}MB  已跑 {v:>6}/{T}  {p.name[:56]}")
        return 0
    if a.match:
        targets = todo
    elif a.top <= 0:
        targets = todo
    else:
        targets = todo[:a.top]
    if not targets:
        print("没有待跑的大包", flush=True)
        return 0

    LOG.parent.mkdir(parents=True, exist_ok=True)
    for p in targets:
        mb = p.stat().st_size / 1048576
        start = int(state.get(p.name, 0))
        if start >= len(cands):
            print(f"\n=== {p.name[:60]} 断点已在末尾（{start}），跳过", flush=True)
            continue
        print(f"\n=== {p.name[:60]}  {mb:.1f} MB  从第 {start:,} 条起，剩 {len(cands)-start:,} ===",
              flush=True)
        pw, n, sec = crack(p, cands, a.procs, start)
        rec = {"name": p.name, "size_mb": round(mb, 1), "start": start, "tested": n,
               "sec": round(sec, 1), "password": pw, "rate": round(n / max(sec, 1e-6), 1),
               "ts": time.strftime("%F %T")}
        if pw:
            ok, od = extract(p, pw)
            rec["extract_ok"] = ok
            rec["out"] = od
            print(f"★ 命中 {pw!r}  试了 {n:,} 条 / {sec:.0f}s  -> 解压 {'成功' if ok else '失败'} ({od})", flush=True)
        else:
            print(f"× 无匹配  试了 {n:,} 条 / {sec:.0f}s（{n/max(sec,1e-6):.0f} 条/秒）", flush=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        # 同步断点，免得主枚举以为这个包还没跑过
        try:
            st = json.loads(STATE.read_text("utf-8")) if STATE.exists() else {}
            st[p.name] = len(cands)
            STATE.write_text(json.dumps(st, ensure_ascii=False), "utf-8")
        except (OSError, ValueError):
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
