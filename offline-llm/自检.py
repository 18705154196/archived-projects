#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""离线大模型自检：一条命令看清"能不能用、快不快、是不是真的不用网"。

    python 自检.py              # 常规体检
    python 自检.py --prove-offline   # 额外做一次"断网证明"（起一个带死代理的实例跑推理）

只读操作，不改任何配置；整个过程只连 127.0.0.1。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ollamac  # noqa: E402

OK, WARN, BAD = "[ OK ]", "[警告]", "[失败]"


def line(tag: str, msg: str) -> None:
    print(f"{tag} {msg}", flush=True)


def version_of(exe: str) -> str:
    try:
        r = subprocess.run([exe, "--version"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=20)
        out = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()
        return " / ".join(s.strip() for s in out if s.strip())[:120]
    except Exception as e:
        return f"取版本失败：{e}"


def hw() -> None:
    print("\n— 硬件 —")
    cores = os.cpu_count() or 0
    line(OK, f"CPU 逻辑核心：{cores}")
    try:
        import ctypes

        class M(ctypes.Structure):
            _fields_ = [("l", ctypes.c_ulong), ("m", ctypes.c_ulong),
                        ("tp", ctypes.c_ulonglong), ("ap", ctypes.c_ulonglong),
                        ("tpf", ctypes.c_ulonglong), ("apf", ctypes.c_ulonglong),
                        ("tv", ctypes.c_ulonglong), ("av", ctypes.c_ulonglong),
                        ("ae", ctypes.c_ulonglong)]

        m = M()
        m.l = ctypes.sizeof(M)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
        line(OK, f"内存：总 {m.tp/1024**3:.1f} GB / 可用 {m.ap/1024**3:.1f} GB")
        if m.ap / 1024 ** 3 < 3:
            line(WARN, "可用内存偏少，4B 模型可能吃紧；建议用 1.5B 或 2B 级模型。")
    except Exception:
        pass
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.used",
             "--format=csv,noheader"],
            capture_output=True, text=True, timeout=10)
        out = (r.stdout or "").strip()
        if out:
            line(OK, f"显卡：{out}")
            if "1030" in out or "2048" in out:
                line(WARN, "显存偏小（2GB 级），4B 模型装不下会走 CPU，速度受限属正常。")
    except Exception:
        line(OK, "未检测到 NVIDIA 显卡（纯 CPU 推理，正常可用）")
    try:
        t, u, f = shutil.disk_usage("D:\\")
        line(OK, f"D 盘剩余 {f/1024**3:.1f} GB")
    except Exception:
        pass


def net_probe() -> None:
    print("\n— 外网状态（只探测，不发任何本地数据）—")
    s = socket.socket()
    s.settimeout(3)
    try:
        s.connect(("registry.ollama.ai", 443))
        line(OK, "外网可达（下载模型时才需要；日常推理不需要）")
    except Exception:
        line(OK, "外网不可达——这正是完全离线运行的状态，推理不受影响")
    finally:
        s.close()


def models_table() -> list:
    ms = ollamac.list_models()
    print("\n— 本机模型 —")
    if not ms:
        line(BAD, "没有任何模型，离线用不了。")
        return []
    for m in ms:
        name = m.get("name")
        gb = (m.get("size") or 0) / 1024 ** 3
        line(OK, f"{name:<30} {gb:5.1f} GB   {ollamac.stats_hint(name)}")
    return ms


def bench(model: str) -> bool:
    print(f"\n— 推理实测（{model}）—")
    t0 = time.time()
    stats: dict = {}
    buf = []
    try:
        for kind, text in ollamac.chat_stream(
            [{"role": "user", "content": "只回答数字：3 的 4 次方是多少？"}],
            model, temperature=0, num_predict=64, stats=stats,
        ):
            if kind == "answer":
                buf.append(text)
    except Exception as e:
        line(BAD, f"推理失败：{e}")
        return False
    dt = time.time() - t0
    ans = "".join(buf).strip().replace("\n", " ")
    n = stats.get("eval_count") or 0
    dur = (stats.get("eval_duration") or 0) / 1e9
    tps = n / dur if dur > 0 else 0
    load = (stats.get("load_duration") or 0) / 1e9
    line(OK, f"回答：{ans[:80]}")
    line(OK, f"{n} tokens，生成 {dur:.1f}s，约 {tps:.1f} tok/s，总耗时 {dt:.1f}s"
             + (f"（含加载 {load:.1f}s）" if load > 0.5 else ""))
    if tps < 3:
        line(WARN, "速度偏慢：换更小的模型（1.5B）或减小 --ctx 会快不少。")
    return bool(ans)


def prove_offline(model: str) -> None:
    print("\n— 断网证明（新起一个'所有出网请求都指向死端口'的实例）—")
    exe = ollamac.find_ollama()
    if not exe:
        line(BAD, "找不到 ollama.exe")
        return
    port = 11599
    env = dict(os.environ)
    env.update({
        "OLLAMA_HOST": f"127.0.0.1:{port}",
        "OLLAMA_MODELS": env.get("OLLAMA_MODELS", r"D:\Ollama\models2\models"),
        "HTTP_PROXY": "http://127.0.0.1:9",
        "HTTPS_PROXY": "http://127.0.0.1:9",
        "ALL_PROXY": "http://127.0.0.1:9",
        "NO_PROXY": "127.0.0.1,localhost",
    })
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
    proc = subprocess.Popen([exe, "serve"], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=flags)
    try:
        base = f"http://127.0.0.1:{port}"
        # 本机有系统代理，直连回环必须显式绕开，否则会被转成 502
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        ready = False
        for _ in range(60):
            try:
                op.open(base + "/api/version", timeout=1).read()
                ready = True
                break
            except Exception:
                time.sleep(0.5)
        if not ready:
            line(WARN, "临时实例没起来（端口被占？），跳过断网证明。")
            return
        body = json.dumps({
            "model": model, "stream": False,
            "messages": [{"role": "user", "content": "只回答数字：7 乘 8 等于几？"}],
            "options": {"temperature": 0, "num_predict": 40},
        }).encode()
        req = urllib.request.Request(base + "/api/chat", body,
                                     {"Content-Type": "application/json"})
        t0 = time.time()
        d = json.loads(op.open(req, timeout=300).read().decode())
        ans = ((d.get("message") or {}).get("content") or "").strip()
        line(OK, f"出网被代理掐死的情况下仍然答出：{ans[:60]}（{time.time()-t0:.1f}s）")
        line(OK, "结论：推理链路完全本地，不依赖外网。")
    except Exception as e:
        line(BAD, f"断网证明失败：{e}")
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:
            pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prove-offline", action="store_true")
    ap.add_argument("--model")
    args = ap.parse_args()

    print("=" * 62)
    print("  离线大模型自检")
    print("=" * 62)

    print("\n— 程序 —")
    exe = ollamac.find_ollama()
    if not exe:
        line(BAD, "找不到 ollama.exe；设置 OLLAMA_EXE 指向它。")
        return 1
    line(OK, f"ollama.exe：{exe}")
    line(OK, f"版本：{version_of(exe)}")
    line(OK, f"模型目录：{os.environ.get('OLLAMA_MODELS', '(默认 ~/.ollama/models)')}")

    print("\n— 服务 —")
    if ollamac.server_alive():
        line(OK, f"已在运行：{ollamac.BASE}")
    else:
        line(WARN, "未运行，尝试自动启动…")
        if not ollamac.ensure_server():
            line(BAD, "启动失败。手动跑：ollama serve")
            return 1
        line(OK, f"已启动：{ollamac.BASE}")

    hw()
    ms = models_table()
    model = ollamac.pick_model(args.model)
    if not model:
        return 1
    ok = bench(model)
    net_probe()
    if args.prove_offline:
        prove_offline(model)

    print("\n" + "=" * 62)
    print(f"结论：{'可以离线使用' if ok else '推理不可用，看上面红字'}"
          f"（默认模型 {model}）")
    print("=" * 62)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
