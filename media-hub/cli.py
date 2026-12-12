# -*- coding: utf-8 -*-
"""cli.py —— 命令行入口（T13）。

子命令：``scan`` / ``dry-run`` / ``run`` / ``verify`` / ``decrypt`` / ``creds`` / ``report``。
退出码：``0`` 成功；``1`` 有未处理/失败；``2`` 参数错误（argparse 默认 2）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, List, Optional

from core import classify, common, creds as creds_mod, pipeline as pipeline_mod, report, scanner, typer, wechat


def _say(text: str = "") -> None:
    """控制台输出：UTF-8 优先，GBK 控制台自动降级，绝不因编码崩掉。"""
    try:
        print(text)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "gbk"
        print(text.encode(enc, "replace").decode(enc, "replace"))


def _emit(obj: Any, as_json: bool) -> None:
    _say(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _build_cfg(args: argparse.Namespace) -> Dict[str, Any]:
    cfg = common.load_config()
    if getattr(args, "key_hex", ""):
        cfg.setdefault("wechat", {})["aes_key_hex"] = str(args.key_hex).strip()
    if getattr(args, "key_file", ""):
        cfg.setdefault("wechat", {})["aes_key_file"] = os.path.abspath(args.key_file)
    if getattr(args, "creds", False):
        cfg.setdefault("creds", {})["enabled"] = True
    return cfg


def _pipeline(args: argparse.Namespace) -> pipeline_mod.Pipeline:
    return pipeline_mod.Pipeline(_build_cfg(args), db_path=(getattr(args, "db", "") or None))


def _latest_task(p: pipeline_mod.Pipeline) -> Optional[int]:
    tasks = p.store.list_tasks(1)
    return int(tasks[0]["id"]) if tasks else None


def _resolve_task(p: pipeline_mod.Pipeline, args: argparse.Namespace) -> Optional[int]:
    tid = int(getattr(args, "task", 0) or 0)
    return tid or _latest_task(p)


def cmd_scan(args: argparse.Namespace) -> int:
    """只枚举 + 嗅探统计，不建任务、不落盘。"""
    cfg = _build_cfg(args)
    sc = scanner.Scanner(cfg)
    judge = classify.IdCardJudge(cfg)
    kinds: Dict[str, int] = {}
    cats: Dict[str, int] = {}
    total = size_sum = 0
    for item in sc.scan_many(args.root or []):
        res = typer.sniff(item.path)
        kind = res.kind if res.kind not in ("wechat_dat",) else "wechat_dat"
        kinds[kind] = kinds.get(kind, 0) + 1
        cat = classify.decide_from_sniff(res, item.path, cfg=cfg, judge=judge)
        name = (cat or common.Category.ENC_PENDING).value
        cats[name] = cats.get(name, 0) + 1
        total += 1
        size_sum += max(0, item.size)
    out = {"files": total, "bytes": size_sum, "by_kind": kinds, "by_category": cats,
           "scanner": sc.stats, "dry_run": True}
    _emit(out, args.json)
    if not args.json:
        _say(f"扫描 {total} 个文件，{common.human_size(size_sum)}")
        for cat, n in sorted(cats.items(), key=lambda x: -x[1]):
            _say(f"  {cat:8s} {n}")
    return 0


def cmd_dry_run(args: argparse.Namespace) -> int:
    """建任务 + 扫描 + 分卷预分配，**不落盘**。"""
    if not args.root:
        _say("错误：至少给一个 --root")
        return 2
    import tempfile
    tmpdir = tempfile.mkdtemp(prefix="mh-dry-")
    try:
        cfg = _build_cfg(args)
        with pipeline_mod.Pipeline(cfg, db_path=os.path.join(tmpdir, "dry.db")) as p:
            tid = p.create_task("dry-run", args.root, args.out or "")
            counters = p.scan(tid)
            volumes: Dict[str, int] = {}
            for r in p.store.iter_files(tid):
                if r.get("volume"):
                    volumes[str(r["volume"])] = volumes.get(str(r["volume"]), 0) + 1
            out = {"task_id": tid, "out_root": p.out_root, "counters": counters,
                   "volumes": volumes, "dry_run": True,
                   "history": "dry-run 使用临时任务库，不占用主任务号"}
            _emit(out, args.json)
            if not args.json:
                _say(f"预扫描完成：{counters.get('scanned', 0)} 条（未落盘；未写入主任务库）")
                for cat, n in sorted((counters.get("by_category") or {}).items(), key=lambda x: -x[1]):
                    _say(f"  {cat:8s} {n}")
                _say(f"分卷：{len(volumes)} 个")
    finally:
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    """扫描 + 执行落盘（copy/link/move）。"""
    if not args.root:
        _say("错误：至少给一个 --root")
        return 2
    with _pipeline(args) as p:
        tid = p.create_task("run", args.root, args.out or "")
        p.scan(tid)
        counters = p.run(tid, mode=args.mode)
        creds_info = p.collect_creds(tid) if getattr(args, "creds", False) else None
        out = {"task_id": tid, "out_root": p.out_root, "counters": counters, "creds": creds_info}
        _emit(out, args.json)
        if not args.json:
            _say(f"执行完成：任务 {tid}，输出 {p.out_root}")
            _say(f"  {json.dumps(counters.get('by_state', {}), ensure_ascii=False)}")
            _say(f"  未处理错误：{counters.get('unhandled', 0)}；等式闭合：{counters.get('closed')}")
            if creds_info:
                _say(f"  凭证：{creds_info.get('records', 0)} 条"
                     f"{'（未开启）' if creds_info.get('disabled') else ''}")
        by = counters.get("by_state") or {}
        bad = (int(counters.get("unhandled") or 0) > 0 or not counters.get("closed")
               or any(by.get(k) for k in ("pending", "failed", "skipped", "enc_pending", "pulled")))
        return 1 if bad else 0


def cmd_verify(args: argparse.Namespace) -> int:
    with _pipeline(args) as p:
        tid = _resolve_task(p, args)
        if not tid:
            _say("错误：没有任务可核对")
            return 2
        con = report.close_equations(p.store, tid)
        eq = con["equations"]
        eq["conclusion"] = {"closed": con["closed"], "can_format": con["can_format"],
                            "reasons": con["reasons"]}
        _emit({"task_id": tid, "equations": eq, "conclusion": eq["conclusion"]}, args.json)
        if not args.json:
            by = eq.get("by_state") or {}
            _say(f"任务 {tid}：总数 {eq.get('total')}，已记账 {eq.get('settled')}，"
                 f"闭合={eq.get('closed')}，未处理={eq.get('unhandled')}")
            _say(f"  状态分布：{json.dumps(by, ensure_ascii=False)}")
            con = eq.get("conclusion") or {}
            _say(f"  结论：{'可以格式化' if con.get('can_format') else '不可格式化'}")
        con = eq.get("conclusion") or {}
        return 0 if con.get("can_format") else 1


def cmd_decrypt(args: argparse.Namespace) -> int:
    """单独解 .dat（只读，不解库、不改源）。"""
    cfg = _build_cfg(args)
    paths: List[str] = []
    for p in args.paths:
        if os.path.isdir(common.lp(p)):
            for dirpath, _ds, fs in os.walk(common.lp(p)):
                paths.extend(os.path.join(dirpath, f) for f in fs if f.lower().endswith(".dat"))
        elif os.path.isfile(common.lp(p)):
            paths.append(p)
    if not paths:
        _say("错误：没有找到 .dat 文件")
        return 2
    out_dir = os.path.abspath(args.out or os.path.join(common.project_root(), "out", "decrypted"))
    os.makedirs(common.lp(out_dir), exist_ok=True)
    key = wechat.load_key(cfg)
    ok_n = bad_n = 0
    results = []
    for src in paths:
        dr = wechat.decrypt_file(src, key, cfg=cfg)
        item = {"src": common.redact_path(src), "ok": dr.ok, "method": dr.method,
                "errcode": dr.errcode, "reason": dr.reason, "kind": dr.kind}
        if dr.ok:
            name = common.safe_name(os.path.splitext(os.path.basename(src))[0] + (dr.ext or ".bin"))
            dst = os.path.join(out_dir, name)
            try:
                with open(common.lp(dst), "wb") as fh:
                    fh.write(dr.data)
                item["dst"] = common.redact_path(dst)
                ok_n += 1
            except OSError:
                item["ok"] = False
                item["reason"] = "写出失败"
                bad_n += 1
        else:
            bad_n += 1
        results.append(item)
    _emit({"ok": ok_n, "failed": bad_n, "out_dir": out_dir, "items": results}, args.json)
    if not args.json:
        _say(f"解密完成：成功 {ok_n}，失败 {bad_n}，输出 {out_dir}")
        for it in results:
            _say(f"  {it['src']} → {it['kind'] or '-'} [{it['errcode']}] {it['reason']}")
    return 1 if bad_n else 0


def cmd_creds(args: argparse.Namespace) -> int:
    """单独解析凭证（默认仍受 creds.enabled 控制；``--creds`` 强制开启）。"""
    cfg = _build_cfg(args)
    if not args.creds:
        _say("提示：凭证收集默认关闭，需同时加 --creds")
    outcome = creds_mod.collect(args.paths, cfg=cfg, temp_root=os.path.join(
        common.project_root(), "work", "temp", "cli-cred"))
    masked = [{"source": r.source, "kind": r.kind, "url": r.url,
               "user": common.redact(r.user) if r.user else "",
               "secret": "***" if r.secret else "", "state": r.secret_state,
               "file": common.redact_path(r.file_path)} for r in outcome.records]
    _emit({"disabled": outcome.disabled, "records": masked, "errcodes": outcome.errcodes,
           "notes": outcome.notes}, args.json)
    if not args.json:
        _say(f"凭证解析：{len(outcome.records)} 条"
             f"{'（未开启）' if outcome.disabled else ''}；错误码 {outcome.errcodes}")
        for m in masked:
            _say(f"  [{m['kind']}] {m['user'] or '-'} @ {m['url'][:60] or '-'} ({m['state']})")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    with _pipeline(args) as p:
        tid = _resolve_task(p, args)
        if not tid:
            _say("错误：没有任务可出报告")
            return 2
        res = report.build_report(tid, st=p.store, cfg=p.cfg)
        _emit(res, args.json)
        if not args.json:
            _say(f"报告已生成：{res['html']}")
            _say(f"  CSV：{res['csv']}")
            _say(f"  XLSX：{res['xlsx'] or '（vendor 缺失，已跳过）'}")
            _say(f"  结论：{res['conclusion']}")
            for reason in res["reasons"]:
                _say(f"    - {reason}")
        return 0 if res["can_format"] else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="cli.py", description="MediaHub 媒体归集台命令行")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add_common(sp: argparse.ArgumentParser, roots: bool = True) -> None:
        if roots:
            sp.add_argument("--root", action="append", default=[], help="来源目录，可多次")
        sp.add_argument("--out", default="", help="输出根目录")
        sp.add_argument("--db", default="", help="任务库路径（默认 data/taskhub.db）")
        sp.add_argument("--json", action="store_true", help="以 JSON 输出")
        sp.add_argument("--key-hex", default="", help="微信 4.x key（32 位 hex）")
        sp.add_argument("--key-file", default="", help="微信 key 文件（hex 或 16 字节二进制）")

    sp = sub.add_parser("scan", help="只枚举/嗅探统计（不建任务）")
    add_common(sp)
    sp.set_defaults(func=cmd_scan)
    sp = sub.add_parser("dry-run", help="建任务+扫描+分卷（不落盘）")
    add_common(sp)
    sp.set_defaults(func=cmd_dry_run)
    sp = sub.add_parser("run", help="扫描并执行落盘")
    add_common(sp)
    sp.add_argument("--mode", choices=["copy", "link", "move"], default="copy")
    sp.add_argument("--creds", action="store_true", help="同时解析凭证（需谨慎）")
    sp.set_defaults(func=cmd_run)
    sp = sub.add_parser("verify", help="核对等式闭合")
    add_common(sp, roots=False)
    sp.add_argument("--task", type=int, default=0)
    sp.set_defaults(func=cmd_verify)
    sp = sub.add_parser("decrypt", help="单独解密微信 .dat")
    add_common(sp, roots=False)
    sp.add_argument("paths", nargs="+", help=".dat 文件或目录")
    sp.set_defaults(func=cmd_decrypt)
    sp = sub.add_parser("creds", help="解析凭证（默认关闭）")
    add_common(sp, roots=False)
    sp.add_argument("--creds", action="store_true")
    sp.add_argument("paths", nargs="+")
    sp.set_defaults(func=cmd_creds)
    sp = sub.add_parser("report", help="生成报告")
    add_common(sp, roots=False)
    sp.add_argument("--task", type=int, default=0)
    sp.set_defaults(func=cmd_report)
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if not hasattr(args, "json"):
        args.json = False
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        _say("已中断")
        return 1
    except ValueError as exc:
        _say(f"错误：{exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
