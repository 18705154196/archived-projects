#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""ollamac —— 离线大模型的极简客户端（只用标准库，可脱网复用）。

设计要点
--------
1. 全部请求只打 127.0.0.1，不碰任何外网地址。
2. 服务没起来时自动拉起 `ollama serve`（只绑回环地址，不暴露到局域网）。
3. 兼容"思考型"模型：Ollama 把推理过程放在 thinking 字段，这里一律丢弃，
   只把真正答案给用户；也支持 /api/generate raw 模式。
4. 不依赖 requests，纯 urllib，拷到任何装了 Python 3.8+ 的机器都能跑。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = os.environ.get("OFFLINE_LLM_HOST", "http://127.0.0.1:11434")
HERE = Path(__file__).resolve().parent

# ------------------------------------------------------------------
# 直连回环地址，绕开系统代理。
# 这台机器设了 HTTP_PROXY=http://127.0.0.1:11497，urllib 默认会把
# 发往 127.0.0.1:11434 的请求也交给代理，结果是 502 Bad Gateway ——
# 现象就是"模型不回复"。所以这里显式用空 ProxyHandler。
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def safe_console() -> None:
    """让 print 永不因编码崩掉。

    Windows 控制台默认 cp936(GBK)，模型输出里一旦有 ✔ → emoji 这类
    字符，print 会抛 UnicodeEncodeError 直接结束进程（看起来像"无法回复"）。
    改成 errors='replace'：编不了的字符变 ?，但程序继续。
    cmd 启动器同时会设 chcp 65001 + PYTHONIOENCODING=utf-8，正常情况下连 ? 都不会有。
    """
    for name in ("stdout", "stderr"):
        s = getattr(sys, name, None)
        if s is None:
            continue
        try:
            s.reconfigure(errors="replace")
        except Exception:
            pass


safe_console()

# 按"先快后强"排的默认模型优先级：非思考模型优先，思考型放最后
PREFERRED = [
    "qwen2.5-offline:1.5b",      # 直答、最快，本机默认
    "qwen2.5-offline:3b",        # 直答、质量档，同族更强
    "qwen2.5:1.5b-instruct",
    "qwen2.5:3b-instruct",
    "qwen3-offline:4b",          # 思考型，慢但更聪明
    "qwen3:4b",
    "qwen3-fast:latest",
]

THINKING_MODELS_HINT = ("qwen3",)


# ---------------------------------------------------------------- 服务端
def find_ollama() -> str | None:
    """找 ollama.exe：先环境变量，再 PATH，再默认安装位置。"""
    p = os.environ.get("OLLAMA_EXE")
    if p and Path(p).exists():
        return p
    for cand in (
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe",
        Path(r"C:\Program Files\Ollama\ollama.exe"),
        Path(r"D:\Ollama\app\ollama.exe"),
    ):
        if cand.exists():
            return str(cand)
    from shutil import which
    return which("ollama")


def _get(path: str, timeout: float = 2.0):
    try:
        with _opener.open(BASE + path, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def server_alive(timeout: float = 1.5) -> bool:
    return _get("/api/version", timeout) is not None


def loaded_models() -> set[str]:
    """当前已加载进内存的模型名（用于判断要不要提示"首次加载较慢"）。"""
    d = _get("/api/ps", timeout=3)
    if not d:
        return set()
    return {m.get("name") for m in d.get("models") or [] if m.get("name")}


def ensure_server(verbose: bool = True, wait: float = 40.0) -> bool:
    """服务没起就拉起一个。只绑 127.0.0.1，避免暴露到局域网。"""
    if server_alive():
        return True
    exe = find_ollama()
    if not exe:
        if verbose:
            print("找不到 ollama.exe。请设置环境变量 OLLAMA_EXE 指向它。", file=sys.stderr)
        return False
    env = dict(os.environ)
    host = BASE.split("//", 1)[-1]
    env.setdefault("OLLAMA_HOST", host)
    # 只有这台机器的自定义模型目录真的存在才覆盖，换机时不会把模型目录指空
    mp = Path(r"D:\Ollama\models2\models")
    if mp.exists():
        env.setdefault("OLLAMA_MODELS", str(mp))
    env.setdefault("OLLAMA_KEEP_ALIVE", "30m")
    env.setdefault("OLLAMA_MAX_LOADED_MODELS", "1")
    if verbose:
        print(f"模型服务未运行，正在启动：{exe}", file=sys.stderr)
    try:
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        subprocess.Popen(
            [exe, "serve"], env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
    except Exception as e:
        if verbose:
            print(f"启动失败：{e}", file=sys.stderr)
        return False
    t0 = time.time()
    while time.time() - t0 < wait:
        if server_alive(1.0):
            return True
        time.sleep(0.5)
    return False


def list_models() -> list[dict]:
    d = _get("/api/tags", 4.0) or {}
    return d.get("models") or []


def pick_model(explicit: str | None = None) -> str | None:
    names = [m.get("name") for m in list_models()]
    if explicit:
        return explicit if explicit in names else explicit
    for p in PREFERRED:
        if p in names:
            return p
    return names[0] if names else None


# ---------------------------------------------------------------- 推理
def chat_stream(messages, model: str, temperature: float = 0.3,
                num_predict: int = 512, num_ctx: int | None = None,
                want_thinking: bool = False, stats: dict | None = None):
    """流式对话。yield (kind, text)，kind ∈ {'think','answer'}。

    思考型模型（qwen3）的推理文字在 thinking 字段，默认丢弃；
    want_thinking=True 时以 kind='think' 交出去，调用方可以灰显。
    stats 传入一个 dict 时，会把 eval_count / eval_duration 等统计填进去。
    """
    opts = {"temperature": temperature, "num_predict": num_predict}
    if num_ctx:
        opts["num_ctx"] = num_ctx
    body = json.dumps({
        "model": model, "messages": messages, "stream": True, "options": opts,
    }).encode("utf-8")
    req = urllib.request.Request(BASE + "/api/chat", body,
                                 {"Content-Type": "application/json"})
    with _opener.open(req, timeout=600) as resp:
        for raw in resp:
            line = raw.strip()
            if not line:
                continue
            try:
                d = json.loads(line.decode("utf-8"))
            except Exception:
                continue
            m = d.get("message") or {}
            if m.get("thinking"):
                if want_thinking:
                    yield "think", m["thinking"]
            if m.get("content"):
                yield "answer", m["content"]
            if d.get("done") and isinstance(stats, dict):
                for k in ("eval_count", "eval_duration", "prompt_eval_count",
                          "prompt_eval_duration", "total_duration", "load_duration"):
                    if d.get(k) is not None:
                        stats[k] = d[k]
            if d.get("error"):
                raise RuntimeError(d["error"])


def complete(prompt: str, model: str, system: str = "", **kw) -> str:
    msgs = []
    if system:
        msgs.append({"role": "system", "content": system})
    msgs.append({"role": "user", "content": prompt})
    return "".join(t for k, t in chat_stream(msgs, model, **kw) if k == "answer")


def stats_hint(model: str) -> str:
    return "思考型，先推理再作答，CPU 上更慢" if any(
        model.startswith(h) for h in THINKING_MODELS_HINT) else "直答型"


# 档位说明：同一家族里的 1.5b / 3b 是干净的直答模型，按「快」和「准」分工
TIERS = {
    "qwen2.5-offline:1.5b": ("速度档", "最快，日常问答、抽取、分类"),
    "qwen2.5-offline:3b": ("质量档", "慢约四成，多步指令、逐条判定更稳"),
}


def tier_of(model: str) -> tuple[str, str]:
    """返回 (档位名, 适用场景)；未知模型给通用描述。"""
    for k, v in TIERS.items():
        if model == k or model.startswith(k):
            return v
    if any(model.startswith(h) for h in THINKING_MODELS_HINT):
        return "思考档", "会先推理，最慢"
    return "其它", ""


def suggest_temp(model: str) -> float:
    """3B 在低温下明显更不容易编造（实测 0.2 会把材料里没有的结论编出来）。"""
    if model.startswith("qwen2.5-offline:3b"):
        return 0.1
    return 0.3
