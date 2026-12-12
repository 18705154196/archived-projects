#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""离线对话客户端（终端版）。

用法
----
    python chat.py                       # 自动选模型
    python chat.py --model qwen2.5:1.5b-instruct
    python chat.py --sys "你是校对助手" --temp 0.2

会话内命令
----------
    /help        看帮助
    /models      看本机有哪些模型（带档位）
    /fast        切速度档（1.5B，最快）
    /quality     切质量档（3B，多步指令更稳）
    /model 名字   指定任一模型
    /sys 文本     设置/清空(空)系统提示
    /temp 0.7    温度
    /ctx 4096    上下文窗口
    /think       显示/隐藏思考过程（思考型模型才有）
    /clear       清空对话历史（保留设置）
    /save        把本次对话存成 md
    /exit        退出

全程只连 127.0.0.1，断网可用。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ollamac  # noqa: E402

HERE = Path(__file__).resolve().parent


def say(s: str = "") -> None:
    print(s, flush=True)


def trim(history: list[dict], budget_chars: int) -> list[dict]:
    """按字符预算保留最近的若干轮（中文约 1 字≈1 token，够用）。"""
    total, keep = 0, []
    for m in reversed(history):
        total += len(m.get("content") or "")
        if total > budget_chars:
            break
        keep.append(m)
    return list(reversed(keep))


def main() -> int:
    ap = argparse.ArgumentParser(description="离线对话客户端")
    ap.add_argument("--model")
    ap.add_argument("--sys", default="")
    ap.add_argument("--temp", type=float, default=None,
                    help="温度；不填则按模型给建议值（3B=0.1，其它=0.3）")
    ap.add_argument("--ctx", type=int, default=4096)
    ap.add_argument("--max-tokens", type=int, default=800)
    ap.add_argument("--show-think", action="store_true", help="显示思考过程")
    args = ap.parse_args()

    if not ollamac.ensure_server():
        say("模型服务起不来，先跑一次 `python 自检.py` 看是哪一步坏了。")
        return 1

    model = ollamac.pick_model(args.model)
    if not model:
        say("本机没有任何可用模型。")
        return 1

    system = args.sys
    temp = args.temp if args.temp is not None else ollamac.suggest_temp(model)
    temp_manual = args.temp is not None
    ctx = args.ctx
    show_think = args.show_think
    history: list[dict] = []
    transcript: list[str] = []

    tier, usage = ollamac.tier_of(model)
    say("=" * 58)
    say("  离线对话  ·  本地推理，不联网")
    say(f"  模型：{model}")
    say(f"  档位：{tier}（{usage}）  {ollamac.stats_hint(model)}")
    say(f"  上下文：{ctx}   温度：{temp}")
    say("  /fast 切速度档 · /quality 切质量档 · /help 看全部命令")
    say("=" * 58)

    while True:
        try:
            line = input("\n你 > ").strip()
        except (EOFError, KeyboardInterrupt):
            say("\n再见。")
            break
        if not line:
            continue

        # ---- 命令
        if line.startswith("/"):
            cmd, _, rest = line[1:].partition(" ")
            rest = rest.strip()
            if cmd in ("exit", "quit", "q"):
                break
            elif cmd == "help":
                say(__doc__.split("会话内命令")[1].strip())
            elif cmd == "models":
                for m in ollamac.list_models():
                    name = m.get("name")
                    star = "*" if name == model else " "
                    gb = (m.get("size") or 0) / 1024 ** 3
                    tier, usage = ollamac.tier_of(name or "")
                    say(f"{star} {name:<30} {gb:4.1f} GB  [{tier}] {usage}")
            elif cmd in ("model", "fast", "quality"):
                if cmd == "fast":
                    rest = "qwen2.5-offline:1.5b"
                elif cmd == "quality":
                    rest = "qwen2.5-offline:3b"
                elif not rest:
                    say(f"当前：{model}（{ollamac.tier_of(model)[0]}）")
                    rest = ""
                if rest:
                    names = [m.get("name") for m in ollamac.list_models()]
                    if rest not in names:
                        say(f"本机没有 {rest}，/models 看有哪些。")
                    else:
                        model = rest
                        tier, usage = ollamac.tier_of(model)
                        if not temp_manual:
                            temp = ollamac.suggest_temp(model)
                        say(f"已切换：{model}［{tier}］{usage}")
                        say(f"温度 {temp}（/temp 可改）")
            elif cmd == "sys":
                system = rest
                say("系统提示已清空。" if not rest else f"系统提示已设置：{rest[:60]}…")
            elif cmd == "temp":
                try:
                    temp = float(rest)
                    temp_manual = True
                    say(f"温度 = {temp}")
                except ValueError:
                    say("用法：/temp 0.7")
            elif cmd == "ctx":
                try:
                    ctx = int(rest)
                    say(f"上下文 = {ctx}")
                except ValueError:
                    say("用法：/ctx 4096")
            elif cmd == "think":
                show_think = not show_think
                say(f"思考过程显示：{'开' if show_think else '关'}")
            elif cmd == "clear":
                history.clear()
                say("历史已清空。")
            elif cmd == "save":
                p = save(transcript)
                say(f"已保存：{p}")
            else:
                say("未知命令，/help 看列表。")
            continue

        # ---- 正常提问
        history.append({"role": "user", "content": line})
        msgs = ([{"role": "system", "content": system}] if system else []) + \
            trim(history, max(800, ctx * 2))

        stats: dict = {}
        buf: list[str] = []
        thinking_shown = False
        hint_shown = False
        t0 = time.time()
        # 冷启动要给个说法，否则用户盯着一行空白会以为卡死了
        if model not in ollamac.loaded_models():
            say("（正在加载模型，首次约 5–20 秒，之后会很快…）")
        print("\n模型 > ", end="", flush=True)
        try:
            for kind, text in ollamac.chat_stream(
                msgs, model, temperature=temp, num_ctx=ctx,
                num_predict=args.max_tokens, want_thinking=show_think,
                stats=stats,
            ):
                if kind == "think":
                    if show_think:
                        if not thinking_shown:
                            print("[思考] ", end="", flush=True)
                            thinking_shown = True
                        print(text, end="", flush=True)
                    elif not buf and not hint_shown:
                        # 思考型模型在闷头推理，给个提示，别让人以为卡死
                        print("（思考中…）", end="", flush=True)
                        hint_shown = True
                else:
                    if hint_shown and not buf:
                        # 答案要开始了，用回车把提示擦掉
                        print("\r" + " " * 10 + "\r", end="", flush=True)
                    print(text, end="", flush=True)
                    buf.append(text)
        except KeyboardInterrupt:
            say("\n（已中断）")
            history.pop()
            continue
        except Exception as e:
            say(f"\n请求失败：{e}")
            history.pop()
            continue

        answer = "".join(buf).strip()
        dt = time.time() - t0
        n = stats.get("eval_count") or 0
        dur = (stats.get("eval_duration") or 0) / 1e9
        tps = n / dur if dur > 0 else 0
        say()
        say(f"— {n} tokens / {dt:.1f}s（{tps:.1f} tok/s）")
        if not answer:
            say("（空回答，可能是 token 上限被思考过程吃完了：/temp 无关，试试调大 --max-tokens）")
        history.append({"role": "assistant", "content": answer})
        transcript.append(f"**你**：{line}\n\n**模型**：{answer}\n")

    if transcript:
        p = save(transcript)
        say(f"本次对话已存：{p}")
    return 0


def save(transcript: list[str]) -> Path:
    d = HERE / "sessions"
    d.mkdir(exist_ok=True)
    p = d / f"{datetime.now():%Y%m%d-%H%M%S}.md"
    head = f"# 离线对话 {datetime.now():%Y-%m-%d %H:%M}\n\n"
    p.write_text(head + "\n".join(transcript), encoding="utf-8")
    return p


if __name__ == "__main__":
    raise SystemExit(main())
