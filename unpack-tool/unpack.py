#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""批量解压器 —— 一次把目录里所有压缩包解开，自动匹配密码。

用法示例
    python unpack.py D:\\下载
    python unpack.py D:\\下载 -o F:\\解压结果
    python unpack.py D:\\下载 --passwords D:\\unpack-tool\\passwords --variants
    python unpack.py D:\\下载 --dry-run          # 只列清单不动手

密码本放 passwords/ 目录即可自动加载（txt / csv / json 都行）。
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

from core import engine as E          # noqa: E402
from core.passwords import Vault      # noqa: E402
from core.probe import Task, order, scan     # noqa: E402
from core.pending import PendingQueue  # noqa: E402
from core.runner import PAUSED, Config, HEADER, Processor, Result, status_cn  # noqa: E402

try:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except (AttributeError, ValueError):
    pass

PRINT_LOCK = threading.Lock()

# 试密码计数（给心跳线程用）：变体模式单包几万条，没有心跳会让人以为卡死
PW_STAT = {"n": 0, "t0": time.time()}


def _pw_tick(n: int = 1) -> None:
    PW_STAT["n"] += n


def _heartbeat() -> None:
    last, last_t = -1, time.time()
    while True:
        time.sleep(15)
        n = PW_STAT["n"]
        if n == last:
            continue
        now = time.time()
        span = (now - last_t) if last >= 0 else (now - PW_STAT["t0"])
        rate = (n - last) / span if last >= 0 else n / max(span, 1e-6)
        last, last_t = n, now
        with PRINT_LOCK:
            print(f"  … 累计试密码 {n} 条（约 {rate:.0f} 条/秒）", flush=True)
DEFAULT_CFG = BASE / "config.json"


def p(msg: str = "") -> None:
    with PRINT_LOCK:
        print(msg, flush=True)


def load_cfg() -> dict:
    try:
        return json.loads(DEFAULT_CFG.read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def build_parser(cfg: dict) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="unpack",
        description="批量解压器：自动识别格式、自动串分卷、自动匹配密码",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    ap.add_argument("paths", nargs="+", help="压缩包或目录（可多个）")
    ap.add_argument("-o", "--out", help="输出根目录（默认：源目录下的 _unpacked）")
    ap.add_argument("-p", "--passwords", action="append", default=[],
                    help="密码本文件或目录，可重复指定")
    ap.add_argument("-j", "--jobs", type=int, default=cfg.get("jobs", 4),
                    help="并发数（默认 %(default)s）")
    ap.add_argument("--variants", action="store_true",
                    help="对每条密码再生成后缀/大小写变体（更慢但更能撞上）")
    ap.add_argument("--max-tries", type=int, default=0,
                    help="每个包最多试多少个密码，0=不限")
    ap.add_argument("--overwrite", action="store_true",
                    help="输出目录已存在时清空重解（默认自动加 _2 后缀）")
    ap.add_argument("--flat", action="store_true",
                    help="所有内容平铺到输出根，不按包名建子目录")
    ap.add_argument("--no-recursive", action="store_true", help="只扫一层，不递归子目录")
    ap.add_argument("--timeout", type=float, default=None, help="单包解压超时秒数")
    ap.add_argument("--no-space-check", action="store_true", help="跳过磁盘空间预检")
    ap.add_argument("--delete-after", action="store_true",
                    help="解压成功后删除原压缩包（分卷整组删；只有确认解出文件才会删）")
    ap.add_argument("--trash-dir", metavar="DIR",
                    help="配合 --delete-after：不真删，把原包移到这个目录（可反悔）")
    ap.add_argument("--pw-budget", type=float, default=90.0, metavar="秒",
                    help="单个包试密码的时间预算，超了就跳过、记进待续试队列（默认 %(default)s，0=不限）")
    ap.add_argument("--retry-pending", action="store_true",
                    help="把待续试队列里「密码本已更新」的包一并重新排队")
    ap.add_argument("--dry-run", action="store_true", help="只列计划，不解压")
    ap.add_argument("--large-first", action="store_true",
                    help="按体积从大到小扫（默认小包优先：命中后解压快、占盘少）")
    ap.add_argument("--list-passwords", action="store_true", help="显示密码本加载情况后退出")
    return ap


def fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024
    return f"{n:.1f}GB"


def default_out(paths: list[str]) -> Path:
    first = Path(paths[0]).resolve()
    base = first if first.is_dir() else first.parent
    if base.drive.upper().startswith("C"):
        # C 盘空间紧张，默认落到 D
        return Path("D:/unpack-tool/output")
    return base / "_unpacked"


def main(argv: list[str] | None = None) -> int:
    cfg = load_cfg()
    args = build_parser(cfg).parse_args(argv)
    t_start = time.time()

    # ---- 引擎 ----
    try:
        eng = E.Engine(cfg.get("seven_zip"), cfg.get("unrar"))
    except FileNotFoundError as exc:
        p(f"[!] {exc}")
        return 2

    # ---- 密码本 ----
    vault = Vault(BASE / "cache", hits_file=BASE / "passwords" / "99_命中回灌.txt")
    for d in cfg.get("password_dirs", ["passwords"]):
        dp = Path(d)
        if not dp.is_absolute():
            dp = BASE / dp
        if dp.exists():
            vault.load_path(dp)
    for extra in args.passwords:
        vault.load_path(extra)

    pending = PendingQueue(BASE / "cache")

    if args.list_passwords:
        p(f"7-Zip {eng.version()}  密码本 {len(vault.items)} 条")
        p("来源: " + (", ".join(vault.sources) if vault.sources else "（空）"))
        p("缓存命中记录: %d 条" % len(vault.cache))
        p(f"待续试队列: {pending.count()} 个包")
        return 0

    # ---- 扫描 ----
    p(f"7-Zip {eng.version()} | 密码本 {len(vault.items)} 条")
    if pending.count():
        due = pending.paths_due(len(vault.items), vault.digest())
        if args.retry_pending:
            if due:
                p(f"待续试队列里 {len(due)} 个包（密码本已更新）重新排队")
                args.paths.extend(due)
        elif due:
            p(f"提示: 待续试队列里有 {len(due)} 个包因密码本更新已可重试"
              f"（加 --retry-pending；共 {pending.count()} 个在等）")
        else:
            p(f"待续试队列里有 {pending.count()} 个包在等密码本更新")
    p("扫描中...")
    tasks = scan(args.paths, recursive=not args.no_recursive)
    if not tasks:
        p("[!] 没找到任何压缩包")
        return 1
    tasks = order(tasks, small_first=not args.large_first)
    p(f"顺序: {'小包优先' if not args.large_first else '大包优先'}"
      f"（{fmt_size(tasks[0].size)} ~ {fmt_size(tasks[-1].size)}）")

    out_root = Path(args.out).resolve() if args.out else default_out(args.paths)
    total_bytes = sum(t.size for t in tasks)
    total_vol = sum(t.volumes for t in tasks)
    p(f"找到 {len(tasks)} 个压缩包（共 {total_vol} 个分卷文件），合计 {fmt_size(total_bytes)}")
    p(f"输出目录: {out_root}")
    p()

    if args.dry_run:
        for i, t in enumerate(tasks, 1):
            vol = f" [{t.volumes}卷]" if t.volumes > 1 else ""
            p(f"  {i:>3}. {t.path.name}{vol}  ({t.kind}, {fmt_size(t.size)})")
        p(f"\n(预演模式，未解压) 预计输出到 {out_root}")
        return 0

    out_root.mkdir(parents=True, exist_ok=True)
    cfg_obj = Config(
        out_root=out_root,
        overwrite=args.overwrite,
        flat=args.flat,
        variants=args.variants,
        max_tries=args.max_tries,
        timeout=args.timeout,
        check_space=not args.no_space_check,
        delete_after=args.delete_after,
        trash_dir=Path(args.trash_dir) if args.trash_dir else None,
        pw_budget_sec=args.pw_budget,
        concurrent=max(1, args.jobs),
        on_pw=_pw_tick,
    )
    proc = Processor(cfg_obj, eng, vault, pending=pending)

    results: list[Result] = []
    done = 0
    width = len(str(len(tasks)))

    p("开始解压...\n")
    threading.Thread(target=_heartbeat, daemon=True).start()
    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        futures = {pool.submit(proc.run, t): t for t in tasks}
        try:
            for fut in as_completed(futures):
                task = futures[fut]
                try:
                    res = fut.result()
                except Exception as exc:  # 线程内异常不该拖垮整批
                    res = Result(name=task.path.name, path=str(task.path),
                                 kind=task.kind, status=E.ERROR,
                                 message=f"内部异常: {exc}")
                results.append(res)
                done += 1
                line = (f"[{done:>{width}}/{len(tasks)}] {status_cn(res.status):<8} "
                        f"{res.name}")
                if res.password:
                    line += f"  密码={res.password}"
                if res.status not in (E.OK, E.OK_WARN):
                    line += f"  ({res.message})"
                p(line)
        except KeyboardInterrupt:
            p("\n[!] 已中断，等待当前任务收尾...")
            pool.shutdown(wait=False, cancel_futures=True)

    # ---- 汇总 ----
    ok = [r for r in results if r.status in (E.OK, E.OK_WARN)]
    no_pw = [r for r in results if r.status == E.NEED_PW]
    bad_pw = [r for r in results if r.status == E.BAD_PW]
    paused = [r for r in results if r.status == PAUSED]
    failed = [r for r in results if r.status not in
              (E.OK, E.OK_WARN, E.NEED_PW, E.BAD_PW, PAUSED)]

    p("\n" + "=" * 62)
    p(f"成功 {len(ok)} / 待续试 {len(paused)} / 缺密码 {len(no_pw)} / "
      f"密码未命中 {len(bad_pw)} / 失败 {len(failed)}"
      f"    用时 {time.time() - t_start:.1f}s")
    p(f"已解出 {fmt_size(sum(r.size for r in ok))}，共 {sum(r.files for r in ok)} 个文件")
    deleted = sum(r.deleted for r in ok)
    if deleted:
        p(f"已按设置删除原压缩包 {deleted} 个文件")
    if vault.recent:
        p(f"本次命中密码: {', '.join(vault.recent[:5])}")

    groups = (("待续试（密码没试完，可稍后继续）", paused),
              ("缺密码", no_pw),
              ("密码未命中（密码本已试完）", bad_pw),
              ("失败", failed))
    for label, group in groups:
        if group:
            p(f"\n-- {label} ({len(group)}) --")
            for r in group[:30]:
                p(f"  {r.name}  {r.message}")
            if len(group) > 30:
                p(f"  ... 其余 {len(group) - 30} 个见报告")

    if pending.count():
        p(f"\n待续试队列累计 {pending.count()} 个包。密码本更新后加 --retry-pending 自动重试，"
          f"或用界面里「继续试」按钮。")

    # ---- 报告 ----
    results.sort(key=lambda r: (r.status not in (E.OK, E.OK_WARN), r.name.lower()))
    report = (BASE / "logs" / f"report_{time.strftime('%Y%m%d_%H%M%S')}.csv")
    report.parent.mkdir(parents=True, exist_ok=True)
    with open(report, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        for r in results:
            w.writerow(r.as_row())
    p(f"\n报告: {report}")

    return 0 if not failed else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        p("\n已取消")
        sys.exit(130)
