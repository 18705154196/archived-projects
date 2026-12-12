#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""从 Ollama 仓库下载 GGUF 权重（分块并发）。

为什么需要它：`ollama pull` 在本机网络上会卡死——它用单条长连接下载，
而这条连接跑到一半会被限速（实测从 2MB/s 掉到 1KB/s），且 partial 文件的
sha256 对不上时会无限重试。本脚本改成「32MB 一块 + 每块一条短连接 + 6 路并发」，
绕过单连接限速，下完自动校验 sha256。

用法
----
    python dl_gguf.py qwen2.5 3b-instruct -o D:\\tmp\\qwen.gguf
    python dl_gguf.py qwen2.5 3b-instruct            # 输出到当前目录

下完后导入：
    ollama create 名字 -f Modelfile

注意：导入完成后源 GGUF 可以删（权重已进 Ollama blob 库），
但 Modelfile 里的 FROM 路径会失效，重建模型时要重新下载。
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import sys
import time
import urllib.request

REG = "https://registry.ollama.ai/v2/library"
BLOCK = 32 * 1024 * 1024
CONC = 6


def manifest(repo: str, tag: str) -> dict:
    url = f"{REG}/{repo}/manifests/{tag}"
    with urllib.request.urlopen(urllib.request.Request(
            url, headers={"Accept": "application/vnd.docker.distribution.manifest.v2+json"}),
            timeout=30) as r:
        return json.loads(r.read().decode())


def main() -> int:
    ap = argparse.ArgumentParser(description="分块并发下载 Ollama 仓库的 GGUF")
    ap.add_argument("repo", help="如 qwen2.5")
    ap.add_argument("tag", help="如 3b-instruct")
    ap.add_argument("-o", "--out", help="输出文件路径")
    ap.add_argument("-c", "--conc", type=int, default=CONC, help=f"并发数，默认 {CONC}")
    ap.add_argument("--keep-parts", action="store_true", help="保留分块（调试用）")
    args = ap.parse_args()

    m = manifest(args.repo, args.tag)
    layer = next((l for l in m["layers"] if l["mediaType"].endswith(".model")), None)
    if not layer:
        print("清单里没有 .model 层，可能这个 tag 不是模型")
        return 2
    total = layer["size"]
    sha = layer["digest"].split(":", 1)[1]
    url = f"{REG}/{args.repo}/blobs/sha256:{sha}"
    out = args.out or f"{args.repo.replace('/', '_')}-{args.tag}.gguf"

    print(f"模型层 {total / 1073741824:.2f} GB  sha256:{sha[:16]}…")
    nblocks = (total + BLOCK - 1) // BLOCK
    parts = out + ".parts"
    os.makedirs(parts, exist_ok=True)

    def pfile(i: int) -> str:
        return os.path.join(parts, f"p{i:04d}")

    def span(i: int) -> tuple[int, int]:
        s = i * BLOCK
        return s, min(s + BLOCK, total) - 1

    def fetch(i: int, tries: int = 6):
        s, e = span(i)
        want = e - s + 1
        p = pfile(i)
        if os.path.exists(p) and os.path.getsize(p) == want:
            return i, 0, "skip"
        for t in range(tries):
            try:
                req = urllib.request.Request(url, headers={"Range": f"bytes={s}-{e}"})
                got = bytearray()
                with urllib.request.urlopen(req, timeout=60) as r:
                    while len(got) < want:
                        b = r.read(1 << 16)
                        if not b:
                            break
                        got += b
                if len(got) != want:
                    raise RuntimeError(f"只收到 {len(got)}/{want}")
                with open(p, "wb") as f:      # 顺序写，不做随机偏移写
                    f.write(got)
                return i, want, "ok"
            except Exception as ex:
                if t == tries - 1:
                    return i, 0, f"FAIL {type(ex).__name__}: {ex}"
                time.sleep(1.5 * (t + 1))
        return i, 0, "FAIL"

    todo = [i for i in range(nblocks)
            if not (os.path.exists(pfile(i))
                    and os.path.getsize(pfile(i)) == span(i)[1] - span(i)[0] + 1)]
    if todo:
        print(f"{nblocks} 块 / 每块 {BLOCK >> 20}MB，待下 {len(todo)} 块，并发 {args.conc}")
        t0, got, ok, fails = time.time(), 0, 0, 0
        with cf.ThreadPoolExecutor(args.conc) as ex:
            for i, n, st in ex.map(fetch, todo):
                if str(st).startswith("FAIL"):
                    fails += 1
                    print(f"  块 {i} {st}")
                elif st == "ok":
                    got += n
                    ok += 1
                if ok:
                    el = time.time() - t0
                    fin = nblocks - len(todo) + ok
                    print(f"  [{fin}/{nblocks}] {fin / nblocks * 100:5.1f}%  "
                          f"{got / 1048576:.0f}MB / {el:.0f}s  "
                          f"{got / 1048576 / max(el, 0.1):.1f}MB/s  "
                          f"剩余约 {el / ok * (nblocks - fin):.0f}s", flush=True)
        if fails:
            print(f"\n{fails} 块失败，重跑本命令会续传")
            return 1

    print("合并并校验…")
    h = hashlib.sha256()
    with open(out, "wb") as w:
        for i in range(nblocks):
            with open(pfile(i), "rb") as f:
                while True:
                    b = f.read(1 << 20)
                    if not b:
                        break
                    h.update(b)
                    w.write(b)
    size = os.path.getsize(out)
    print(f"  大小 {size} 字节（期望 {total}）")
    print(f"  sha256 {h.hexdigest()}")
    if size != total or h.hexdigest() != sha:
        print("!! 校验失败，不要拿去导入")
        return 1
    print("校验通过 ✔")
    if not args.keep_parts:
        for i in range(nblocks):
            try:
                os.remove(pfile(i))
            except OSError:
                pass
        try:
            os.rmdir(parts)
        except OSError:
            pass
    print(f"完成：{out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
