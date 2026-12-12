# -*- coding: utf-8 -*-
"""离线密码核查：用 F 盘 4 本通用字典里、密码本尚未收录的候选，
对 FileRecv 剩余 ZIP 做只读快速校验；命中再用 7z 正式复核。

只读源包，不解压、不删源、不写产物。结果写 logs/ 下，供人工决定是否并入密码本。
可随时中断，重跑会跳过已核查过的包（进度文件按包记录）。
"""
from __future__ import annotations

import json
import pathlib
import sys
import time

BASE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
from core import engine as E
from core.zipcrack import FastZip

SRC = pathlib.Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
AUDIT = BASE / "cache" / "_dict_audit_20261114.json"
LOG = BASE / "logs" / "离线核查进度_20261114.log"
HIT = BASE / "logs" / "离线核查命中_20261114.jsonl"
DONE = BASE / "logs" / "离线核查完成_20261114.json"


def log(msg: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    print(msg, flush=True)


def main() -> None:
    data = json.loads(AUDIT.read_text("utf-8-sig"))
    cands = list(dict.fromkeys(data["miss"]))
    zips = sorted(p for p in SRC.iterdir()
                  if p.is_file() and p.suffix.lower() == ".zip")
    done: set[str] = set()
    if DONE.exists():
        try:
            done = set(json.loads(DONE.read_text("utf-8-sig")).get("checked", []))
        except Exception:
            pass
    log(f"启动：候选 {len(cands)} 条 / ZIP {len(zips)} 个，已完成 {len(done)} 个")

    eng = E.Engine()
    checked = list(done)
    t0 = time.time()
    for p in zips:
        if p.name in done:
            continue
        fz = FastZip.probe(p)
        if fz is None:
            log(f"{p.name}: 无快速校验器，跳过")
            checked.append(p.name)
            continue
        raw_hits = [c for c in cands if fz.check(c)]
        real = []
        for pw in raw_hits[:20]:
            try:
                o = eng.test_password(p, pw, timeout=240)
            except Exception as exc:
                log(f"  {p.name} 复核异常 {pw}: {exc}")
                continue
            if o.ok:
                real.append(pw)
                with HIT.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"file": p.name, "password": pw,
                                        "kind": fz.describe()},
                                       ensure_ascii=False) + "\n")
        log(f"{p.name}: 快速命中 {len(raw_hits)} / 7z确认真命中 {len(real)} "
            f"{real if real else ''}  累计 {round(time.time()-t0,1)}s")
        checked.append(p.name)
        DONE.write_text(json.dumps({"checked": checked,
                                    "elapsed": round(time.time() - t0, 1),
                                    "finished": len(checked) == len(zips)},
                                   ensure_ascii=False, indent=2), "utf-8")

    log(f"全部完成：{len(checked)} 个 ZIP，耗时 {round(time.time()-t0,1)} 秒")


if __name__ == "__main__":
    main()
