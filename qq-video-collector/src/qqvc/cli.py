"""命令行入口。"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from .archiver import human_size
from .collector import Collector
from .config import load_config, default_config, discover_roots, discover_accounts, mark_active
from .index import Index
from .scanner import iter_videos

BANNER = r"""
  ___  ___ __   __ _    ___
 / _ \/ _ \\ \ / /| |  / __|  QQ 视频自动归集器
| (_) | (_) \ V / | |_| (__   增量 · 去重 · 分组
 \__\_\\___/ \_/  |_(_)\___|
"""


def _fmt_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


# --------------------------------------------------------------------------
def cmd_probe(args: argparse.Namespace) -> int:
    cfg = load_config()
    print(BANNER)
    print("=== 1. QQ 数据根目录 ===")
    roots = cfg.roots or discover_roots()
    if not roots:
        print("  [X] 未找到 Tencent Files 目录")
        return 1
    for r in roots:
        print(f"  [OK] {r}")

    print("\n=== 2. 账号与缓存目录 ===")
    accs = discover_accounts(cfg)
    mark_active(accs)
    if not accs:
        print("  [X] 未发现包含视频目录的账号")
        return 1
    for a in accs:
        tag = "  <- 最近活跃（当前登录）" if a.is_active else ""
        print(f"  账号 {a.qq}{tag}")
        print(f"    基础目录: {a.base}")
        print(f"    最近写入: {_fmt_ts(a.last_mtime) if a.last_mtime else '未知'}")
        for d in a.display_sources:
            vids = iter_videos(d, exts=cfg.video_exts)
            total = sum(v.size for v in vids)
            newest = max((v.mtime for v in vids), default=0)
            label = "视频缓存" if "Video" in d.name else "文件接收"
            print(f"    [{label}] {d}")
            print(f"       视频 {len(vids)} 个 / {human_size(total)}"
                  + (f" / 最新 {_fmt_ts(newest)}" if newest else ""))

    print("\n=== 3. 当前配置 ===")
    print(f"  输出目录      : {cfg.output_dir}")
    print(f"  归档方式      : {cfg.organize}" + ("（含日期子目录）" if cfg.date_folders else ""))
    print(f"  增量起点      : ", end="")
    ep = cfg.baseline_epoch
    print(_fmt_ts(ep) + " 之后的新文件" if ep else "全量（会收集所有历史文件）")
    print(f"  最小文件大小  : {cfg.min_size_kb} KB")
    print(f"  写入稳定等待  : {cfg.stable_seconds} 秒")
    print(f"  是否移动源文件: {'是' if cfg.move_instead_of_copy else '否（复制，安全）'}")
    return 0


# --------------------------------------------------------------------------
def cmd_setup(args: argparse.Namespace) -> int:
    cfg = load_config()
    if args.reset:
        cfg = default_config(cfg.base_dir)
        print("已重置配置。")

    roots = cfg.roots or discover_roots()
    if not roots:
        print("[X] 未找到 QQ 数据目录，请用 --root 手动指定")
        return 1
    cfg.raw["qq_data_roots"] = [str(r) for r in roots]

    accs = discover_accounts(cfg)
    mark_active(accs)
    if args.account:
        cfg.raw["accounts"] = [args.account]
    elif accs:
        # 不自动锁定任何账号。
        # 账号由用户在启动器第一步手动选择（协议端抓取的账号必须经用户授权），
        # 这里若默认填死，会让人以为"程序自己挑了个号"——与安全诉求相悖。
        cfg.raw.setdefault("accounts", [])

    if args.output:
        cfg.raw["output_dir"] = str(Path(args.output))

    if args.include_existing:
        cfg.raw["baseline_epoch"] = 0
    elif not cfg.raw.get("baseline_epoch"):
        cfg.raw["baseline_epoch"] = time.time() - 300

    cfg.save()

    print("[OK] 配置已保存到 config/config.json")
    print(f"  数据根目录: {cfg.raw['qq_data_roots']}")
    print(f"  收集账号  : {cfg.raw.get('accounts')}")
    print(f"  输出目录  : {cfg.output_dir}")
    ep = cfg.raw.get("baseline_epoch", 0)
    print(f"  增量起点  : {'全量历史' if not ep else _fmt_ts(ep) + ' 之后'}")
    return 0


# --------------------------------------------------------------------------
def cmd_run(args: argparse.Namespace) -> int:
    cfg = load_config()
    if args.output:
        cfg.raw["output_dir"] = str(Path(args.output))
    if args.all:
        cfg.raw["baseline_epoch"] = 0
    if args.group:
        cfg.raw["group_mappings"][args.group] = args.group

    col = Collector(cfg)
    print(BANNER)
    print(f"输出目录: {col.archiver.out}")
    print(f"增量起点: {col.baseline_desc()}")
    print("-" * 60)

    stats = col.run_once(
        include_existing=bool(args.all or not cfg.baseline_epoch),
        dry_run=args.dry_run,
        group=args.group,
        verbose=not args.quiet,
    )
    print("-" * 60)
    print(("【演练】" if args.dry_run else "") + stats.summary())
    col.index.close()
    return 0 if stats.failed == 0 else 2


# --------------------------------------------------------------------------
def cmd_watch(args: argparse.Namespace) -> int:
    cfg = load_config()
    if args.output:
        cfg.raw["output_dir"] = str(Path(args.output))
    interval = args.interval or cfg.poll_interval_seconds
    col = Collector(cfg)

    print(BANNER)
    print(f"守护模式启动：每 {interval} 秒扫描一次，Ctrl+C 退出")
    print(f"输出目录: {col.archiver.out}")
    print(f"增量起点: {col.baseline_desc()}")
    print("-" * 60)

    total = 0
    cycle = 0
    try:
        while True:
            cycle += 1
            ts = datetime.now().strftime("%H:%M:%S")
            stats = col.run_once(verbose=bool(stats_verbose(args)))
            if stats.collected or stats.failed:
                total += stats.collected
                print(f"[{ts}] {stats.summary()}")
                print(f"       本次累计已归集 {total} 个")
            else:
                if args.verbose:
                    print(f"[{ts}] 无新视频")
            if args.once:
                break
            time.sleep(interval)
    except KeyboardInterrupt:
        print(f"\n已停止，共归集 {total} 个视频。")
    finally:
        col.index.close()
    return 0


def stats_verbose(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "verbose", False))


# --------------------------------------------------------------------------
def cmd_group(args: argparse.Namespace) -> int:
    """切群打标：记录「从此刻起」的视频属于哪个群。"""
    cfg = load_config()
    col = Collector(cfg)
    if args.list:
        sessions = cfg.raw.get("group_sessions", [])
        if not sessions:
            print("还没有任何群时段记录。")
            return 0
        print("群时段记录：")
        for s in sessions[-20:]:
            print(f"  {s['group']:<24} {_fmt_ts(s['start'])} -> {_fmt_ts(s['end'])}")
        return 0

    if not args.name:
        print("用法: qqvc group <群名>   （切换群后执行，之后的新视频归到该群）")
        return 1
    col.set_group_window(args.name)
    print(f"[OK] 已开始打标：从现在起（{_fmt_ts(time.time())}）收到的视频归到「{args.name}」")
    print("  下次切换群时再执行一次即可。")
    col.index.close()
    return 0


# --------------------------------------------------------------------------
def cmd_list(args: argparse.Namespace) -> int:
    cfg = load_config()
    idx = Index(cfg.base_dir / "config" / "index.db")
    recs = idx.all_records()
    if args.status:
        recs = [r for r in recs if r.status == args.status]
    if not recs:
        print("索引里还没有记录。")
        return 0
    print(f"{'时间':<20}{'状态':<8}{'大小':>10}  文件")
    for r in recs[: args.limit]:
        print(f"{_fmt_ts(r.mtime):<20}{r.status:<8}{human_size(r.size):>10}  "
              f"{Path(r.dst_path).name if r.dst_path else r.name}")
    print(f"\n共 {len(recs)} 条；统计：{idx.stats()}")
    idx.close()
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    cfg = load_config()
    idx = Index(cfg.base_dir / "config" / "index.db")
    st = idx.stats()
    print(f"索引统计: {st or '空'}")
    recs = idx.all_records()
    done = [r for r in recs if r.status == "done"]
    print(f"已归集 {len(done)} 个，共 {human_size(sum(r.size for r in done))}")
    if done:
        print(f"最近一个: {_fmt_ts(done[0].collected_at)}  {done[0].dst_path}")
    idx.close()
    return 0


def cmd_reset_index(args: argparse.Namespace) -> int:
    cfg = load_config()
    p = cfg.base_dir / "config" / "index.db"
    if not p.exists():
        print("索引文件不存在。")
        return 0
    if not args.yes:
        print(f"将删除索引 {p}（不会删除已归档的视频）。加 --yes 确认。")
        return 1
    p.unlink()
    print("[OK] 索引已清空，下次运行会重新扫描。")
    return 0


# --------------------------------------------------------------------------
def cmd_init_task(args: argparse.Namespace) -> int:
    """生成 Windows 计划任务注册命令（打印，不自动执行）。"""
    cfg = load_config()
    exe = Path(sys.executable)
    proj = cfg.base_dir
    wrapper = proj / "qqvc.cmd"
    if not wrapper.exists():
        wrapper.write_text(
            f'@echo off\r\n'
            f'cd /d "{proj}"\r\n'
            f'"{exe}" -m qqvc watch --quiet >> "{proj / "logs" / "watch.log"}" 2>&1\r\n',
            encoding="utf-8",
        )
    (proj / "logs").mkdir(exist_ok=True)
    print("把下面命令用「管理员 PowerShell」执行一次，即可开机自启：\n")
    print(f'schtasks /Create /TN "QQVideoCollector" /SC ONLOGON /RL HIGHEST /TR "\\"{wrapper}\\"" /F')
    print("\n删除任务：")
    print('schtasks /Delete /TN "QQVideoCollector" /F')
    return 0


def _parse_time(s: str) -> float:
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M", "%m-%d %H:%M"):
        try:
            return datetime.strptime(s.strip(), fmt).timestamp()
        except ValueError:
            continue
    raise SystemExit(f"无法解析时间：{s!r}（请用 2026-10-19 08:50 这样的格式）")


# --------------------------------------------------------------------------
def cmd_self(args: argparse.Namespace) -> int:
    """转发给自己提取：把某时间之后出现在 QQ 缓存的视频全部抠出来。"""
    cfg = load_config()
    if args.output:
        cfg.raw["output_dir"] = str(Path(args.output))
    col = Collector(cfg)

    if args.after:
        since = _parse_time(args.after)
        event = args.after.replace(":", "-").replace(" ", "_").replace("/", "-")
    elif args.today:
        since = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        event = "today"
    elif args.minutes:
        since = time.time() - args.minutes * 60
        event = None
    else:
        cur = col.load_self_cursor()
        since = cur if cur else time.time() - 3600
        event = None

    until = _parse_time(args.until) if args.until else None

    print(BANNER)
    print(f"提取时间窗: {datetime.fromtimestamp(since):%Y-%m-%d %H:%M:%S} 之后"
          + (f" ~ {datetime.fromtimestamp(until):%H:%M:%S}" if until else ""))
    print(f"输出目录  : {col.archiver.out / '转发给自己'}")
    print("-" * 60)
    stats = col.run_self(since, until, event, dry_run=args.dry_run, verbose=not args.quiet)
    print("-" * 60)
    print(("【演练】" if args.dry_run else "") + stats.summary())
    col.index.close()
    return 0 if stats.failed == 0 else 2


def cmd_auto(args: argparse.Namespace) -> int:
    """引导式自动归集：程序提示你逐个打开群，检测到后自动打标并归集新视频。"""
    from .auto import run_guided

    cfg = load_config()
    if args.output:
        cfg.raw["output_dir"] = str(Path(args.output))
    groups = [g.strip() for g in args.groups.split(",") if g.strip()]
    if not groups:
        print("请用 --groups 指定群名，多个用英文逗号分隔。")
        return 1

    print(BANNER)
    print("引导式模式：屏幕上会出现提示窗，请按提示逐个打开并浏览群聊。")
    print(f"目标群: {groups}")
    print("-" * 60)
    result = run_guided(cfg, groups, poll_seconds=args.interval)
    print("-" * 60)
    for note in result["notes"]:
        print(note)
    for g, n in result["per_group"].items():
        print(f"《{g}》归集 {n} 个新视频")
    print(f"合计归集 {result['total']} 个")
    return 0


# --------------------------------------------------------------------------
def cmd_proto_record(args: argparse.Namespace) -> int:
    """协议端机器人下载一个文件后调用：归并入 output/协议端/<群>/<日期>/ 并去重。"""
    cfg = load_config()
    if args.output:
        cfg.raw["output_dir"] = str(Path(args.output))
    col = Collector(cfg)
    src = Path(args.path)
    if not src.exists():
        print(f"[X] 文件不存在：{src}")
        return 1
    status = col.ingest_proto_file(
        src,
        group=args.group or "协议端",
        date=args.date,
        orig_name=args.orig,
        dry_run=args.dry_run,
        verbose=True,
    )
    print(f"  状态: {status}")
    col.index.close()
    return 0 if status in ("done", "dup", "dry", "skipped_small") else 2


def cmd_proto(args: argparse.Namespace) -> int:
    """批量把 proto/inbox 里协议端下载的视频归并入库（去重）。"""
    cfg = load_config()
    if args.output:
        cfg.raw["output_dir"] = str(Path(args.output))
    # inbox 统一由 qqvc.paths 解析（跨机自适应，与 bot.js 一致）；
    # 老的 proto/inbox（C 盘）若仍存在则作为兼容回退。
    try:
        from qqvc.paths import INBOX as _default_inbox
    except ImportError:
        from qqvc.paths import INBOX as _default_inbox
    default_inbox = Path(_default_inbox)
    if not default_inbox.is_dir():
        legacy = cfg.base_dir / "proto" / "inbox"
        if legacy.is_dir():
            default_inbox = legacy
    inbox = Path(args.inbox) if args.inbox else default_inbox
    col = Collector(cfg)
    print(BANNER)
    print(f"inbox: {inbox}")
    print(f"输出  : {col.archiver.out / '协议端'}")
    print("-" * 60)
    stats = col.run_proto(inbox, dry_run=args.dry_run, verbose=not args.quiet)
    print("-" * 60)
    print(("【演练】" if args.dry_run else "") + stats.summary())
    col.index.close()
    return 0 if stats.failed == 0 else 2


def cmd_panel(args: argparse.Namespace) -> int:
    """启动本地 Web 控制面板（零依赖，浏览器访问）。"""
    from .panel import serve

    print(BANNER)
    host = args.host or "127.0.0.1"
    port = args.port or 8770
    serve(host, port, open_browser=not args.no_browser)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """一行看清机器人状态（不开面板也能查）。"""
    from .panel import gather_status, human_size

    s = gather_status()
    st = s.get("status") or {}
    print("机器人:", "运行中" if s["running"] else "已停止", f"(PID {s['pid']})" if s["running"] else "")
    # 运行模式：静默抓取 / 有界面（可手动转发）
    print("运行模式:", "有界面（可手动转发）" if s.get("qqUiMode") else "静默抓取中")
    print(f"输出目录: {s['outputDir']}")
    print(f"inbox    : {s['inbox']}")
    print(f"已归档   : {s['doneCount']} 个")
    print(f"待重试   : {s['pendingCount']} 个（服务端暂未下发直链，会持续重试）")
    if s.get("totalSizeText"):
        print(f"累计归集 : {s['totalSizeText']}")
    if st:
        print(f"扫描轮次 : {st.get('scans', 0)}  上次 {str(st.get('lastScan') or '-')[:19]}")
        print(f"回扫间隔 : 每 {st.get('intervalMin', 10)} 分钟（每轮内部重试 {st.get('rounds', 6)} 次）")
    return 0


def cmd_mode(args: argparse.Namespace) -> int:
    """查看 / 切换 QQ 运行模式（静默抓取 <-> 有界面手动转发）。"""
    from . import qqmode as QM
    from .panel import target_qq

    if args.action == "status":
        st = QM.read_mode()
        label = "有界面（可手动转发）" if st.get("mode") == QM.MODE_UI else "静默抓取中"
        print(f"运行模式: {label}")
        if st.get("note"):
            print(f"说明    : {st['note']}")
        print(f"切换中  : {'是' if st.get('switching') else '否'}")
        return 0

    to_ui = args.action == "ui"
    tq = target_qq()
    if not tq:
        print("[X] 未指定目标 QQ 号，无法切换。请先用「启动.cmd」选择账号。")
        return 1

    def _phase(phase: str, message: str) -> None:
        print(f"  [{phase}] {message}", flush=True)

    def _stop_bot() -> None:
        from .panel import stop_bot
        stop_bot()

    def _start_bot() -> None:
        from .panel import start_bot
        start_bot()

    ok, msg = QM.switch_mode(tq, to_ui=to_ui, stop_bot_cb=_stop_bot,
                              start_bot_cb=_start_bot, on_phase=_phase)
    print(("[OK] " if ok else "[X] ") + msg)
    return 0 if ok else 2


# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="qqvc",
        description="QQ 群视频自动归集器：把本地 QQ 缓存里的视频自动搬运到归档目录",
    )
    sub = p.add_subparsers(dest="cmd", required=False)

    sp = sub.add_parser("probe", help="探测 QQ 数据目录与缓存情况")
    sp.set_defaults(func=cmd_probe)

    sp = sub.add_parser("setup", help="生成/更新配置")
    sp.add_argument("--root", help="手动指定 Tencent Files 根目录")
    sp.add_argument("--account", help="只收集指定 QQ 号")
    sp.add_argument("--output", help="输出目录")
    sp.add_argument("--include-existing", action="store_true", help="连历史文件一起收")
    sp.add_argument("--reset", action="store_true", help="重置配置")
    sp.set_defaults(func=cmd_setup)

    sp = sub.add_parser("run", help="执行一次扫描归档")
    sp.add_argument("--all", action="store_true", help="忽略增量起点，处理全部历史文件")
    sp.add_argument("--dry-run", action="store_true", help="只显示会做什么，不实际复制")
    sp.add_argument("--group", help="把本次归集的视频都归到指定群")
    sp.add_argument("--output", help="临时指定输出目录")
    sp.add_argument("--quiet", action="store_true", help="少输出")
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("watch", help="守护模式，持续监控新视频")
    sp.add_argument("--interval", type=int, help="扫描间隔秒数")
    sp.add_argument("--once", action="store_true", help="只跑一轮后退出")
    sp.add_argument("--verbose", action="store_true", help="每次都打印状态")
    sp.add_argument("--output", help="临时指定输出目录")
    sp.set_defaults(func=cmd_watch)

    sp = sub.add_parser("auto", help="引导式归集：提示你逐个打开群，自动检测打标并归集")
    sp.add_argument("--groups", required=True, help="群名，多个用英文逗号分隔")
    sp.add_argument("--interval", type=int, default=15, help="扫描间隔秒数")
    sp.add_argument("--output", help="临时指定输出目录")
    sp.set_defaults(func=cmd_auto)

    sp = sub.add_parser("self", help="转发给自己提取：把某时间之后缓存里的视频全部抠出来")
    sp.add_argument("--after", help="时间窗起点，如 2026-10-19 08:50（只收此时间之后的）")
    sp.add_argument("--until", help="时间窗终点，如 2026-10-19 08:52（只收到此时间之前）")
    sp.add_argument("--today", action="store_true", help="收今天 0 点之后的")
    sp.add_argument("--minutes", type=int, help="收最近 N 分钟内的")
    sp.add_argument("--dry-run", action="store_true", help="只显示会做什么，不实际复制")
    sp.add_argument("--output", help="临时指定输出目录")
    sp.add_argument("--quiet", action="store_true", help="少输出")
    sp.set_defaults(func=cmd_self)

    sp = sub.add_parser("group", help="切群打标（切换群聊后执行）")
    sp.add_argument("name", nargs="?", help="群名")
    sp.add_argument("--list", action="store_true", help="查看已有打标记录")
    sp.set_defaults(func=cmd_group)

    sp = sub.add_parser("list", help="列出已归集记录")
    sp.add_argument("--status", choices=["done", "skipped", "failed"])
    sp.add_argument("--limit", type=int, default=30)
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("stats", help="查看统计")
    sp.set_defaults(func=cmd_stats)

    sp = sub.add_parser("reset-index", help="清空索引（不删文件）")
    sp.add_argument("--yes", action="store_true")
    sp.set_defaults(func=cmd_reset_index)

    sp = sub.add_parser("install-task", help="生成开机自启的计划任务命令")
    sp.set_defaults(func=cmd_init_task)

    sp = sub.add_parser("proto", help="把协议端(inbox)下载的视频归并入库（去重）")
    sp.add_argument("--inbox", help="inbox 目录（默认 <项目>/proto/inbox）")
    sp.add_argument("--dry-run", action="store_true", help="只显示会做什么，不实际复制")
    sp.add_argument("--output", help="临时指定输出目录")
    sp.add_argument("--quiet", action="store_true", help="少输出")
    sp.set_defaults(func=cmd_proto)

    sp = sub.add_parser("proto-record", help="协议端机器人下载单个文件后调用：归并并去重")
    sp.add_argument("path", help="已下载的视频文件路径")
    sp.add_argument("--group", help="所属群名")
    sp.add_argument("--date", help="日期 YYYY-MM-DD")
    sp.add_argument("--orig", help="原始视频文件名/ID")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--output", help="临时指定输出目录")
    sp.set_defaults(func=cmd_proto_record)

    sp = sub.add_parser("panel", help="启动本地 Web 控制面板（推荐日常使用）")
    sp.add_argument("--host", help="监听地址，默认 127.0.0.1；填 0.0.0.0 可用手机访问")
    sp.add_argument("--port", type=int, default=8770)
    sp.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    sp.set_defaults(func=cmd_panel)

    sp = sub.add_parser("status", help="命令行查看机器人与抓取状态")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("mode", help="查看/切换 QQ 运行模式（静默 <-> 有界面）")
    sp.add_argument("action", nargs="?", default="status",
                    choices=["status", "ui", "silent"],
                    help="status=只看当前模式；ui=切到有界面；silent=切回静默")
    sp.set_defaults(func=cmd_mode)

    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # ★ GBK 控制台/管道兜底：[OK] [X] [!] -> <-  等符号不在 GBK 字符集，
    #   子进程（bot 调 `qqvc proto-record`）经 GBK 管道输出时会抛
    #   UnicodeEncodeError 导致归并步骤崩溃。统一降级为 '?' 而非抛异常。
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(errors="replace")
        except Exception:
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "cmd", None):
        parser.print_help()
        return 0
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
