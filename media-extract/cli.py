# -*- coding: utf-8 -*-
"""媒体提取器 —— 命令行入口。

用法示例：
  python cli.py drives                         列出所有盘与容量
  python cli.py scan  --roots F:\\             只统计不判定
  python cli.py run   --roots F:\\ --limit 300 小样试跑
  python cli.py run   --roots F:\\ --mode link --out D:\\media-extract\\out
  python cli.py run   --roots E:\\ D:\\xwechat_files --skip D:\\media-extract

模式：link 硬链接（同盘零占用，跨盘自动复制）/ copy 复制 / move 剪切
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core import paths, scanner  # noqa: E402
from core.runner import Runner  # noqa: E402


def _fmt(b):
    return f"{b/2**30:.2f} GB" if b >= 2**30 else f"{b/2**20:.1f} MB"


def cmd_drives(args):
    for d in scanner.list_drives():
        used = d["total_gb"] - d["free_gb"]
        print(f"{d['drive']}:  总 {d['total_gb']:>7.1f} GB   "
              f"已用 {used:>7.1f} GB   空闲 {d['free_gb']:>7.1f} GB")


def cmd_scan(args):
    n_img = n_vid = 0
    b_img = b_vid = 0
    t0 = time.time()
    for path, kind, size, mtime in scanner.walk(args.roots, args.skip):
        if kind == "image":
            n_img += 1
            b_img += size
        else:
            n_vid += 1
            b_vid += size
        if (n_img + n_vid) % 5000 == 0:
            print(f"  ... 已扫 {n_img + n_vid:,}（{time.time()-t0:.0f}s）", flush=True)
    print(f"\n图片 {n_img:,} 张  {_fmt(b_img)}")
    print(f"视频 {n_vid:,} 个  {_fmt(b_vid)}")
    print(f"耗时 {time.time()-t0:.0f} 秒")


def cmd_archives(args):
    """统计压缩包：里面的内容扫不到，得先用解压工具摊开。"""
    import collections
    n = 0
    total = 0
    by_ext = collections.Counter()
    biggest = []
    for path, size in scanner.walk_archives(args.roots, args.skip or ()):
        n += 1
        total += size
        by_ext[os.path.splitext(path)[1].lower()] += 1
        biggest.append((size, path))
        if n % 5000 == 0:
            print(f"  ... 已发现 {n:,} 个压缩包", flush=True)
    print(f"\n压缩包合计 {n:,} 个，{_fmt(total)}")
    for ext, c in by_ext.most_common(8):
        print(f"  {ext:6s} {c:>7,}")
    biggest.sort(reverse=True)
    print("\n最大的 10 个：")
    for size, path in biggest[:10]:
        print(f"  {_fmt(size):>10s}  {path}")


def cmd_run(args):
    out = args.out or paths.OUT
    skip = list(args.skip or [])
    skip.append(paths.ROOT)          # 永远排除自身，防自噬
    skip.append(out)

    r = Runner(out_root=out, mode=args.mode, threads=args.threads,
               workers=args.workers,
               do_extract=not args.no_extract,
               log=lambda m: print("  " + m, flush=True))

    def tick(st):
        if st["total"]:
            pct = st["done"] / st["total"] * 100
            eta = ((time.time() - st["started"]) / max(1, st["done"])
                   * (st["total"] - st["done"]))
            print(f"  [{st['done']:,}/{st['total']:,}] {pct:5.1f}%  "
                  f"命中 {st['hits']:,}  错 {st['errors']}  "
                  f"{st['speed']} 个/秒  剩约 {eta/60:.0f} 分", flush=True)

    print(f"输出目录: {out}")
    print(f"提取方式: {args.mode}  线程: {args.threads}")
    print(f"扫描根  : {', '.join(args.roots)}")
    print(f"跳过    : {', '.join(skip)}\n")

    st = r.run(args.roots, skip_paths=skip, resume=not args.no_resume,
               limit=args.limit, on_tick=tick)

    print("\n=== 结果 ===")
    tiers = st["tiers"]
    print(f"成人向 {tiers.get('adult', 0):,}   擦边 {tiers.get('edge', 0):,}   "
          f"疑似 {tiers.get('suspect', 0):,}   未命中 {tiers.get('none', 0):,}")
    print(f"命中合计 {st['hits']:,} 个，{_fmt(st['bytes_hit'])}")
    print(f"错误 {st['errors']}   用时 {(time.time()-st['started'])/60:.1f} 分钟")
    print(f"\n已提取到: {out}")


def cmd_retry_errors(args):
    """把上次判定失败的文件重跑一遍。

    典型场景：程序 bug（如 CLIP 并发竞态）、文件临时被占用、内存不足导致
    ONNX 加载失败 —— 这些文件当时被记成 none，其实是被漏掉的内容。
    做法：先清掉 err 非空的记录让它们回到未判定，再从库里取出清单直接重判。
    """
    from core.store import Store

    s = Store()
    reasons = args.reasons or None
    items = s.failed_items(reasons)
    if not items:
        print("没有失败记录，无需重判")
        return

    # 只重判此刻仍然存在的文件；已被删除的顺手清掉记录
    alive, gone = [], []
    for it in items:
        (alive if os.path.exists(it[0]) else gone).append(it)
    print(f"失败记录 {len(items):,} 条：存在 {len(alive):,}，已不存在 {len(gone):,}")
    if args.dry:
        import collections
        c = collections.Counter(it[1] for it in alive)
        print(f"  按类型 {dict(c)}")
        print("（--dry 只看不动）")
        return

    # 不先删记录：run_items 会直接覆盖写。这样中途中断也不会把记录弄丢，
    # 只是保持原来的失败状态，下次还能再重跑一次。
    n_before = s.count()
    print(f"库内现有 {n_before:,} 条记录，本次重判 {len(alive):,} 个")
    if not alive:
        print("没有可重判的文件")
        return

    out = args.out or paths.OUT
    skip = list(args.skip or []) + [paths.ROOT, out]
    r = Runner(out_root=out, mode=args.mode, threads=args.threads,
               workers=args.workers,
               do_extract=not args.no_extract,
               log=lambda m: print("  " + m, flush=True))

    def tick(st):
        if st["total"]:
            print(f"  [{st['done']:,}/{st['total']:,}] 命中 {st['hits']:,} "
                  f"错 {st['errors']}  {st['speed']} 个/秒", flush=True)

    st = r.run_items(alive, on_tick=tick)
    tiers = st["tiers"]
    print("\n=== 重判结果 ===")
    print(f"成人向 {tiers.get('adult', 0):,}   擦边 {tiers.get('edge', 0):,}   "
          f"疑似 {tiers.get('suspect', 0):,}   未命中 {tiers.get('none', 0):,}")
    print(f"仍失败 {st['errors']} 个")
    _ = skip


def main():
    ap = argparse.ArgumentParser(description="媒体提取器（本地离线）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("drives", help="列出所有盘").set_defaults(func=cmd_drives)

    p = sub.add_parser("scan", help="只统计媒体文件数量")
    p.add_argument("--roots", nargs="+", required=True)
    p.add_argument("--skip", nargs="*", default=None)
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("run", help="判定并提取")
    p.add_argument("--roots", nargs="+", required=True)
    p.add_argument("--skip", nargs="*", default=None)
    p.add_argument("--out", default=None)
    p.add_argument("--mode", choices=["link", "copy", "move"], default="link")
    p.add_argument("--threads", type=int, default=4, help="每个模型的算子线程数")
    p.add_argument("--workers", type=int, default=2, help="并行判定的文件数（内存紧就降到 1）")
    p.add_argument("--limit", type=int, default=0, help="只跑前 N 个（试跑）")
    p.add_argument("--no-extract", action="store_true",
                   help="只判定不搬运（先看有多少，跨盘时省复制时间）")
    p.add_argument("--no-resume", action="store_true", help="忽略已有结果重跑")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("archives", help="统计压缩包（里面的内容需要先解压才能判定）")
    p.add_argument("--roots", nargs="+", required=True)
    p.add_argument("--skip", nargs="*", default=None)
    p.set_defaults(func=cmd_archives)

    p = sub.add_parser("retry-errors", help="把上次判定失败的文件重跑一遍")
    p.add_argument("--out", default=None)
    p.add_argument("--mode", choices=["link", "copy", "move"], default="link")
    p.add_argument("--threads", type=int, default=4)
    p.add_argument("--workers", type=int, default=2)
    p.add_argument("--skip", nargs="*", default=None)
    p.add_argument("--no-extract", action="store_true")
    p.add_argument("--reasons", nargs="*", default=None,
                   help="只重判这些失败原因（如 open_error）；不给则全部")
    p.add_argument("--dry", action="store_true", help="只看数量和类型，不动数据库")
    p.set_defaults(func=cmd_retry_errors)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
