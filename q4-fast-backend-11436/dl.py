# -*- coding: utf-8 -*-
"""分段并行下载 GitHub release 资产（单连接被限速时用）。"""
import os, sys, time, threading, urllib.request

URL = "https://github.com/ggml-org/llama.cpp/releases/download/b12359/llama-b12359-bin-win-cpu-x64.zip"
TOTAL = 25097509
CHUNK = 512 * 1024
PARTS = 8
OUT = r"C:\本地模型区\llamacpp\llama.zip"
TDIR = r"C:\本地模型区\llamacpp\parts"

os.environ.pop("http_proxy", None); os.environ.pop("https_proxy", None)
os.environ.pop("HTTP_PROXY", None); os.environ.pop("HTTPS_PROXY", None)
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
os.makedirs(TDIR, exist_ok=True)

chunks = []
s = 0
i = 0
while s < TOTAL:
    e = min(s + CHUNK, TOTAL) - 1
    chunks.append((i, s, e))
    s = e + 1
    i += 1
todo = [c for c in chunks if not (os.path.exists(os.path.join(TDIR, f"{c[0]:03d}"))
                                 and os.path.getsize(os.path.join(TDIR, f"{c[0]:03d}")) == c[2] - c[1] + 1)]
lock = threading.Lock()
print(f"总块数 {len(chunks)}，待下 {len(todo)}", flush=True)


def fetch():
    while True:
        with lock:
            if not todo:
                return
            idx, start, end = todo.pop(0)
        path = os.path.join(TDIR, f"{idx:03d}")
        need = end - start + 1
        for attempt in range(10):
            try:
                req = urllib.request.Request(URL, headers={
                    "Range": f"bytes={start}-{end}", "User-Agent": "Mozilla/5.0"})
                with OPENER.open(req, timeout=45) as r:
                    data = r.read()
                if len(data) == need:
                    with open(path, "wb") as f:
                        f.write(data)
                    with lock:
                        left = len(todo)
                    print(f"  块{idx:03d} ok 剩{left}", flush=True)
                    break
            except Exception as e:
                time.sleep(1.5)
        else:
            with lock:
                todo.append((idx, start, end))     # 放回队尾再试
            time.sleep(3)


ths = [threading.Thread(target=fetch, daemon=True) for _ in range(PARTS)]
[t.start() for t in ths]
[t.join() for t in ths]

missing = [c[0] for c in chunks if not os.path.exists(os.path.join(TDIR, f"{c[0]:03d}"))]
if missing:
    print("缺块", missing, flush=True); sys.exit(1)
with open(OUT, "wb") as f:
    for c in chunks:
        with open(os.path.join(TDIR, f"{c[0]:03d}"), "rb") as g:
            f.write(g.read())
print("合并完成", os.path.getsize(OUT), flush=True)
