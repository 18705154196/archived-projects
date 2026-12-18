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

from core import classify, common, chatdb, creds as creds_mod, pipeline as pipeline_mod, report, scanner, typer, wechat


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
    chat = cfg.setdefault("chat", {})
    for name in ("imei", "uin", "db_key"):
        val = str(getattr(args, f"chat_{name}", "") or "").strip()
        if val:
            chat[name] = val
    if getattr(args, "workers", None):
        cfg.setdefault("app", {})["workers"] = int(args.workers)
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
        if cat is None:
            # 与 pipeline 保持一致：V0 单字节 XOR 的老 .dat 不用钥匙就能看，
            # 不该在统计里被算成「加密待解」。
            from core import wechat as _wx
            pr = _wx.probe_dat(item.path)
            cat = (classify.decide(pr[1], path=item.path, name=item.name, cfg=cfg, judge=judge)
                   if pr and pr[0] == "v0_xor" and pr[1] else None)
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
        counters = p.run(tid, mode=args.mode, workers=getattr(args, "workers", None))
        chat_info = {}
        if getattr(p, "chat_enabled", True):
            chat_info = p.collect_chatdb(tid)
            chat_info["index"] = p.build_chat_index(tid).get("index", "")
            chat_info["profile"] = p.chat_summary(tid)["accounts"]
        creds_info = p.collect_creds(tid) if getattr(args, "creds", False) else None
        out = {"task_id": tid, "out_root": p.out_root, "counters": counters,
               "chat": chat_info, "creds": creds_info}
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


def cmd_chat(args: argparse.Namespace) -> int:
    """只看聊天数据：账号画像 + 消息库状态 + 生成索引页。"""
    with _pipeline(args) as p:
        tid = _resolve_task(p, args)
        if not tid:
            _say("错误：没有任务可看")
            return 2
        summ = p.chat_summary(tid)
        db = p.collect_chatdb(tid)
        idx = p.build_chat_index(tid).get("index", "")
        _emit({"task_id": tid, "accounts": summ["accounts"], "files": summ["files"],
               "bytes": summ["bytes"], "db": db, "index": idx}, args.json)
        if not args.json:
            _say(f"任务 {tid}：识别到 {summ['accounts_n']} 个聊天账号目录、"
                 f"{summ['files']} 个文件、{common.human_size(summ['bytes'])}")
            for key, node in sorted(summ["accounts"].items()):
                areas = "；".join(f"{v['label']} {v['n']}" for _, v in
                                  sorted(node["areas"].items(), key=lambda x: -x[1]["n"]))
                _say(f"  {key}: {areas}")
            _say(f"  消息库：发现 {db['found']}，解密 {db['decrypted']}，等密钥 {db['waiting']}，"
                 f"缺组件 {db['tool_missing']}，失败 {db['failed']}，导出消息 {db['messages']} 条")
            if idx:
                _say(f"  索引页：{idx}")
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


def cmd_fix_ts(args: argparse.Namespace) -> int:
    """整理 .ts：HLS 分片按源目录合成长视频、伪图片改名、加密缓存归堆。"""
    from core import tsfix
    tid = int(getattr(args, "task", 0) or 0)
    if not tid:
        _say("错误：要指定 --task")
        return 2
    return tsfix.run(tid, db=args.db, apply=bool(args.apply), keep=bool(args.keep), log=_say)


def cmd_voice_fix(args: argparse.Namespace) -> int:
    """聊天语音（SILK_V3）→ MP3，输出到 音频\\语音\\<账号>\\ 并生成索引。"""
    from core import voice
    tid = int(getattr(args, "task", 0) or 0)
    if not tid:
        _say("错误：要指定 --task")
        return 2
    return voice.run(tid, db_path=args.db, apply=bool(args.apply),
                     jobs=int(getattr(args, "jobs", 8) or 8), log=_say)


def cmd_content_scan(args: argparse.Namespace) -> int:
    """按画面内容筛查（龟/鱼之类）：先出清单，确认后再删或挪。"""
    from core import content_filter
    tid = int(getattr(args, "task", 0) or 0)
    if not tid:
        _say("错误：要指定 --task")
        return 2
    return content_filter.run(tid, db_path=args.db, rules_path=args.rules,
                              action=str(getattr(args, "action", "list") or "list"),
                              apply=bool(args.apply), limit=int(getattr(args, "limit", 0) or 0),
                              classes=[c for c in (str(getattr(args, "classes", "") or "").split(",") if getattr(args, "classes", "") else []) if c],
                              out_dir=str(getattr(args, "out_dir", "") or ""), log=_say)


def cmd_ocr_check(args: argparse.Namespace) -> int:
    """自检证件 OCR：能不能用、读得快不快、认不认得出证件。打包后也能跑。"""
    from core import idcard_ocr
    import os as _os
    import time as _t
    ok = idcard_ocr.available()
    _say("OCR 可用：%s" % ("是" if ok else "否（证件退回按关键词判定）"))
    if not ok:
        return 1
    img = args.image
    if not img:
        base = _os.path.dirname(_os.path.abspath(__file__))
        img = _os.path.join(base, "tools", "_测试身份证.jpg")
    if not _os.path.isfile(img):
        _say("没有测试图，跳过读字测试（可用 --image 指定一张证件照）")
        return 0
    t0 = _t.time()
    txt = idcard_ocr.ocr_text(img)
    cost = _t.time() - t0
    hit, ev = idcard_ocr.judge_text(txt)
    _say("读字用时 %.2f 秒，识别 %d 字" % (cost, len(txt)))
    _say("判定为证件：%s  证据 %s" % ("是" if hit else "否", ev))
    _say("前 80 字：%s" % txt[:80])
    return 0 if hit else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="cli.py", description="MediaHub 媒体归集台命令行")
    ap.add_argument("--version", action="version",
                    version="重要信息提取器 v" + common.APP_VERSION)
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
    sp.add_argument("--workers", type=int, default=0, help="并发线程数（0=用配置，默认 4）")
    sp.add_argument("--chat-imei", dest="chat_imei", default="", help="旧手机 IMEI（派生聊天库密钥）")
    sp.add_argument("--chat-uin", dest="chat_uin", default="", help="账号 UIN/QQ 号（派生聊天库密钥）")
    sp.add_argument("--chat-db-key", dest="chat_db_key", default="", help="直接给聊天库密钥（7 位派生串）")
    sp.add_argument("--creds", action="store_true", help="同时解析凭证（需谨慎）")
    sp.set_defaults(func=cmd_run)
    sp = sub.add_parser("chat", help="查看聊天数据画像 / 消息库状态 / 生成索引")
    add_common(sp, roots=False)
    sp.add_argument("--task", type=int, default=0)
    sp.add_argument("--chat-imei", dest="chat_imei", default="")
    sp.add_argument("--chat-uin", dest="chat_uin", default="")
    sp.add_argument("--chat-db-key", dest="chat_db_key", default="")
    sp.set_defaults(func=cmd_chat)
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
    sp = sub.add_parser("ocr-check", help="自检证件读字（OCR）能不能用")
    add_common(sp, roots=False)
    sp.add_argument("--image", default="", help="拿一张证件照试试")
    sp.set_defaults(func=cmd_ocr_check)
    sp = sub.add_parser("fix-ts", help="合并 HLS 分片、给伪装成 .ts 的图片改名、清走打不开的缓存")
    add_common(sp, roots=False)
    sp.add_argument("--task", type=int, required=True)
    sp.add_argument("--apply", action="store_true", help="真做；不加只列计划")
    sp.add_argument("--keep", action="store_true", help="合并后保留原分片（默认挪到 视频\\TS原片）")
    sp.set_defaults(func=cmd_fix_ts)
    sp = sub.add_parser("voice-fix", help="把聊天语音（SILK）转成能直接播放的 MP3 并按账号/日期命名")
    add_common(sp, roots=False)
    sp.add_argument("--task", type=int, required=True)
    sp.add_argument("--apply", action="store_true", help="真做；不加只列计划")
    sp.add_argument("--jobs", type=int, default=8, help="并行线程数，默认 8")
    sp.set_defaults(func=cmd_voice_fix)
    sp = sub.add_parser("content-scan", help="按画面内容筛查（龟/鱼等）：先出清单，确认后再删/挪")
    add_common(sp, roots=False)
    sp.add_argument("--task", type=int, required=True)
    sp.add_argument("--rules", default="", help="规则文件（JSON，默认用内置示例：乌龟/鱼）")
    sp.add_argument("--action", default="list", choices=["list", "move", "delete"])
    sp.add_argument("--apply", action="store_true", help="真删/真挪；不加只出清单")
    sp.add_argument("--limit", type=int, default=0, help="最多筛查多少个（调试用）")
    sp.add_argument("--classes", default="", help="只筛这几类，逗号分隔")
    sp.add_argument("--out-dir", default="", help="清单与挑出文件的目录（默认 out\\_筛查）")
    sp.set_defaults(func=cmd_content_scan)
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
