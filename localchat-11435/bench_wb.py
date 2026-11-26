# -*- coding: utf-8 -*-
"""端到端模拟 WorkBuddy：长 system + 历史 + 用户提问，流式，记录首字/心跳/总耗时。"""
import json, time, urllib.request

URL = "http://127.0.0.1:11435/v1/chat/completions"
TOOL_DOC = """<tool name="Read"><description>Reads a file from the local filesystem.</description>
<parameter name="file_path">绝对路径</parameter></tool>
<tool name="Bash"><description>Executes a bash command.</description>
<parameter name="command">命令</parameter></tool>
"""
RULE = ("你是一个运行在 Windows 上的编程助手，需要遵守以下规则：先分析再动手，改动要最小化；"
        "涉及文件路径必须用绝对路径；回答用简体中文；不要臆造命令输出；需要确认时先问用户。\n")


def build(n_chars):
    body = ""
    while len(body) < n_chars:
        body += TOOL_DOC + RULE
    return [{"role": "system", "content": "你是 WorkBuddy。可用工具：\n" + body},
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "你好，有什么可以帮你的？"},
            {"role": "user", "content": "用三句话说明你能做什么。"}]


def run(n_chars, max_tokens=160):
    msgs = build(n_chars)
    data = json.dumps({"model": "Qwen2.5-1.5B-Instruct", "messages": msgs,
                       "stream": True, "max_tokens": max_tokens},
                      ensure_ascii=False).encode()
    req = urllib.request.Request(URL, data=data, headers={"Content-Type": "application/json"})
    t0 = time.time()
    first = last = None
    ping = 0
    text = ""
    with urllib.request.urlopen(req, timeout=1800) as r:
        for raw in r:
            line = raw.decode("utf-8", "ignore").rstrip("\r\n")
            if not line:
                continue
            if line.startswith(":"):
                ping += 1
                continue
            if not line.startswith("data:"):
                continue
            d = line[5:].strip()
            if d == "[DONE]":
                break
            try:
                obj = json.loads(d)
                delta = obj["choices"][0]["delta"]
                c = delta.get("content") or ""
            except Exception:
                continue
            if not c:
                ping += 1                      # 空 delta = 心跳
                continue
            now = time.time()
            if first is None:
                first = now - t0
                print(f"  首字 {first:.1f}s（期间收到 {ping} 个心跳）", flush=True)
            last = now
            text += c
    total = time.time() - t0
    n = len(text)
    print(f"prompt {len(msgs[0]['content'])} 字符 | 总 {total:.1f}s | 输出 {n} 字 | "
          f"出字 {(n / (last - t0 - first)) if first and last and last > t0 + first else 0:.1f} 字/s")
    print("  回复:", text.strip()[:120].replace("\n", " "), flush=True)


if __name__ == "__main__":
    run(20000)
