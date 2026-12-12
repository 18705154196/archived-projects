#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""本地补收：把「已经下载到本机、但当时拿不到直链」的视频补进归档。

背景
----
历史回补（backfill）翻出来的老视频，NapCat 只给本地缓存路径
（`D:\\Documents\\Tencent Files\\<QQ>\\nt_qq\\客户端本地数据目录\\Video\\...\\<fid>.mp4`），
不给 CDN 直链。无头客户端不缓存媒体，所以这些路径当时都是空的，
统一记进了 `inbox/unfetchable.jsonl`（reason=no_downloadable_source）。

但只要哪天这些视频真的被 QQ 下载到本地（例如用桌面版 QQ 把那条聊天记录
点开、视频缓冲出来），文件就会出现在那个路径上。这个脚本就是干这个的：

    读 unfetchable.jsonl → 路径上真有文件 → 拷进 inbox → 走正常归档 → 记账 → 删掉这条记录

★ 全程零网络请求、不碰 NapCat、不改 bot 的任何状态，可以随时跑。
★ 没有可用文件的记录会原样保留，不丢账。

用法
----
    python 本地补收.py                 # 执行
    python 本地补收.py --dry-run       # 只看有哪些能收，不动任何文件
    python 本地补收.py --limit 20      # 最多处理 20 条
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE / "src"
PY = HERE / "runtime" / "python" / "python.exe"
if not PY.exists():
    PY = Path(sys.executable)


def _inbox() -> Path:
    p = os.environ.get("QQVC_INBOX")
    return Path(p) if p else Path(r"D:\qq-video-collector\inbox")


def _output_dir() -> Path:
    """优先读 config/config.json 的 output_dir，读不到就退回默认。"""
    try:
        raw = json.loads((HERE / "config" / "config.json").read_text(encoding="utf-8"))
        v = str(raw.get("output_dir") or "").strip()
        if v:
            p = Path(os.path.expandvars(os.path.expanduser(v)))
            return p if p.is_absolute() else (HERE / p)
    except Exception:
        pass
    return Path(r"D:\qq-video-collector\output")


def _is_local_path(s: str) -> bool:
    if not s:
        return False
    if s.lower().startswith("file://"):
        return True
    return len(s) > 2 and s[1] == ":" and s[2] in ("\\", "/")


def _norm(s: str) -> str:
    if s.lower().startswith("file://"):
        s = s[7:]
    return s.replace("/", "\\")


def _safe_fid(fid: str) -> str:
    import re
    base = re.sub(r'[{}<>:*?"|\\/\s]', "", fid or "")
    base = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", base)
    return (base or "vid")[:40]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只报告，不动文件")
    ap.add_argument("--limit", type=int, default=0, help="最多处理几条（0=不限）")
    ap.add_argument("--output", help="临时指定归档根目录（测试用）")
    args = ap.parse_args()

    inbox = _inbox()
    unf = inbox / "unfetchable.jsonl"
    done_path = inbox / "done.json"
    out_dir = Path(args.output) if args.output else _output_dir()

    if not unf.exists():
        print(f"没有待补清单：{unf}")
        return 0

    rows = []
    for line in unf.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            continue

    print(f"待补清单：{len(rows)} 条")
    print(f"inbox  ：{inbox}")
    print(f"归档根 ：{out_dir}")
    if args.dry_run:
        print("（dry-run：只报告，不改任何文件）\n")

    try:
        done = json.loads(done_path.read_text(encoding="utf-8")) if done_path.exists() else {}
        if not isinstance(done, dict):
            done = {}
    except Exception:
        done = {}

    keep: list[dict] = []
    picked = skipped_done = missing = ok = failed = 0
    limit = args.limit if args.limit > 0 else 10 ** 9

    for r in rows:
        url = str(r.get("url") or "")
        fid = str(r.get("fid") or "")

        if fid and fid in done:
            skipped_done += 1
            continue  # 已经归档过，这条记录可以清掉

        if not (_is_local_path(url) and Path(_norm(url)).exists()):
            missing += 1
            keep.append(r)
            continue

        src = Path(_norm(url))
        try:
            size = src.stat().st_size
        except OSError:
            size = 0
        if size <= 0:
            missing += 1
            keep.append(r)
            continue

        picked += 1
        if picked > limit:
            keep.append(r)
            continue

        if args.dry_run:
            print(f"可收：{fid}  {size/1024/1024:.1f}MB  {src}")
            keep.append(r)
            continue

        ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        base = inbox / f"{ts}_{_safe_fid(fid)}.mp4"
        n = 1
        while base.exists():
            base = inbox / f"{ts}_{_safe_fid(fid)}_{n}.mp4"
            n += 1

        try:
            shutil.copyfile(src, base)
            meta = {
                "group": r.get("group") or "协议端",
                "group_id": r.get("group_id"),
                "sender": r.get("sender"),
                "time": r.get("time"),
                "fid": fid,
                "source": "local-pickup",
            }
            base.with_suffix(base.suffix + ".meta.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception as e:
            print(f"  ✗ 拷贝失败 {fid}: {e}")
            failed += 1
            keep.append(r)
            continue

        env = dict(os.environ)
        env["PYTHONPATH"] = str(SRC)
        r2 = subprocess.run(
            [str(PY), "-m", "qqvc", "proto-record", str(base),
             "--group", str(r.get("group") or "协议端"),
             "--date", datetime.now().strftime("%Y-%m-%d"),
             "--orig", fid,
             "--output", str(out_dir)],
            cwd=str(HERE), capture_output=True, text=True,
            encoding="utf-8", errors="replace", env=env,
        )
        out = ((r2.stdout or "") + (r2.stderr or "")).strip()
        hit = (r2.returncode == 0) and ("状态: done" in out or "状态: dup" in out)

        if hit:
            ok += 1
            try:
                base.unlink()
            except OSError:
                pass
            try:
                base.with_suffix(base.suffix + ".meta.json").unlink()
            except OSError:
                pass
            done[fid] = {
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                "group": r.get("group"),
                "size": size,
            }
            print(f"  ✓ {fid}  ({size/1024/1024:.1f}MB) → 已归档")
        else:
            failed += 1
            keep.append(r)
            try:
                base.unlink()
            except OSError:
                pass
            try:
                base.with_suffix(base.suffix + ".meta.json").unlink()
            except OSError:
                pass
            print(f"  ✗ {fid} 归档失败：{out[-200:]}")

    if not args.dry_run:
        if ok:
            done_path.write_text(json.dumps(done, ensure_ascii=False, indent=2), encoding="utf-8")
        # 回写：只保留仍需等待的记录
        with unf.open("w", encoding="utf-8") as f:
            for r in keep:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    print()
    print(f"合计 {len(rows)} 条：")
    print(f"  本地已有文件并可收 : {picked}")
    print(f"  成功归档           : {ok}")
    print(f"  归档失败           : {failed}")
    print(f"  已在 done 里（可清）: {skipped_done}")
    print(f"  仍然没有文件       : {missing}")
    print(f"  清单剩余           : {len(keep)} 条")
    if missing and not picked:
        print("\n提示：这些视频目前本机确实没有缓存。要补，需要先用桌面版 QQ 打开")
        print("      对应聊天记录、让视频真正缓冲一次；然后再跑一次本脚本。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
