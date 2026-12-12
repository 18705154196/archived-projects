#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""一次性提问（适合脚本调用 / 批处理 / 管道）。

用法
----
    python ask.py "用一句话解释什么是哈希表"
    python ask.py --file 会议记录.txt "提取所有待办"
    type 日志.txt | python ask.py --stdin "挑出报错行"
    python ask.py --json "问题"          # 输出 {"answer":...,"model":...,"tps":...}
    python ask.py --no-stream "问题"     # 不逐字打印，答完一次输出

选项
----
    --model/-m   指定模型（默认自动选）
    --sys        系统提示
    --temp       温度（不填按模型建议：3B=0.1，其它=0.3；要稳定复现用 0）
    --ctx        上下文窗口（默认 4096）
    --max-tokens 最多生成多少 token（默认 600）
    --file       把文件内容作为资料喂进去
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ollamac  # noqa: E402


def read_text(path: str) -> str:
    p = Path(path)
    raw = p.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "utf-16"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def main() -> int:
    ap = argparse.ArgumentParser(description="一次性提问（离线）")
    ap.add_argument("prompt", nargs="*", help="问题；留空则从 stdin 读")
    ap.add_argument("-m", "--model")
    ap.add_argument("--sys", default="")
    ap.add_argument("--temp", type=float, default=None,
                    help="温度；不填按模型给建议值（3B=0.1，其它=0.3）")
    ap.add_argument("--ctx", type=int, default=4096)
    ap.add_argument("--max-tokens", type=int, default=600)
    ap.add_argument("--file", action="append", default=[])
    ap.add_argument("--stdin", action="store_true", help="把 stdin 当作资料")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-stream", action="store_true")
    ap.add_argument("--out", help="把答案写到文件")
    args = ap.parse_args()

    question = " ".join(args.prompt).strip()
    extra = []
    for f in args.file:
        extra.append(f"\n\n【资料：{Path(f).name}】\n{read_text(f)}")
    if args.stdin and not sys.stdin.isatty():
        extra.append("\n\n【资料：标准输入】\n" + sys.stdin.read())
    if not question and not extra:
        if sys.stdin.isatty():
            try:
                question = input("问什么 > ").strip()
            except (EOFError, KeyboardInterrupt):
                return 0
        if not question:
            ap.print_help()
            return 2

    # 粗略按字符裁剪：中文 ~1 字/token，留一半给回答
    budget = max(600, int(args.ctx * 1.2))
    body = (question + "".join(extra)).strip()
    truncated = False
    if len(body) > budget:
        body = body[:budget]
        truncated = True

    prompt = body if not extra else body + "\n\n请只依据上面的资料回答。"
    if not question and extra:
        prompt += "\n请概括资料要点。"

    if not ollamac.ensure_server(verbose=not args.json):
        print("模型服务不可用。", file=sys.stderr)
        return 1
    model = ollamac.pick_model(args.model)
    if not model:
        print("本机没有可用模型。", file=sys.stderr)
        return 1

    msgs = ([{"role": "system", "content": args.sys}] if args.sys else []) + \
        [{"role": "user", "content": prompt}]
    stats: dict = {}
    t0 = time.time()
    buf: list[str] = []
    eff_temp = args.temp if args.temp is not None else ollamac.suggest_temp(model)
    if model not in ollamac.loaded_models():
        # 冷启动提示走 stderr，不污染管道/JSON 输出
        print("（正在加载模型，首次约 5–20 秒…）", file=sys.stderr, flush=True)
    try:
        for kind, text in ollamac.chat_stream(
            msgs, model, temperature=eff_temp, num_ctx=args.ctx,
            num_predict=args.max_tokens, stats=stats,
        ):
            if kind == "answer":
                buf.append(text)
                if not args.no_stream and not args.json and not args.out:
                    print(text, end="", flush=True)
    except Exception as e:
        print(f"\n请求失败：{e}", file=sys.stderr)
        return 1

    answer = "".join(buf).strip()
    dt = time.time() - t0
    n = stats.get("eval_count") or 0
    dur = (stats.get("eval_duration") or 0) / 1e9
    tps = n / dur if dur > 0 else 0.0

    if args.out:
        Path(args.out).write_text(answer, encoding="utf-8")
        print(f"已写入 {args.out}", file=sys.stderr)
    elif not args.no_stream and not args.json:
        print()
    if args.json:
        print(json.dumps({
            "answer": answer, "model": model, "tokens": n,
            "seconds": round(dt, 2), "tps": round(tps, 2),
            "truncated": truncated,
        }, ensure_ascii=False))
    elif args.no_stream and not args.out:
        print(answer)
    if truncated and not args.json:
        print(f"[提示] 资料超过上下文预算，已截断到约 {budget} 字；要更完整就调大 --ctx", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
