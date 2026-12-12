#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
稳定下载器 v3.1 —— aria2c 封装，面向"所有下载都要快"的场景。

相比 v3 的变化（2026-12-02 修复）
    1. 域名匹配改为精确匹配：`notgithub.com` 不再被误判成 GitHub
    2. 重试次数改成有限（5 次），不再无限重试导致"卡住不动、永不退出"
    3. 探速改取文件中段并校验状态码/错误页，避开 CDN 对文件头的缓存造成的虚高
    4. 多镜像只并入"接近最快源速度"的源，慢源不再拖累 adaptive
    5. 小于 16MB 的文件跳过探速（探速本身就要花 20~40MB 流量）
    6. `--probe` 不再创建保存目录

基本用法
    python download.py <url> [-o 文件名] [-d 目录]
    python download.py <url> --multi-mirror          # 多镜像分片并发
    python download.py --batch urls.txt -d D:/out    # 批量
    python download.py <url> --probe                 # 只测速
    python download.py --mirror-test                 # 测所有镜像当前速度
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = os.path.dirname(os.path.abspath(__file__))
ARIA2C = os.path.join(BASE, "aria2c.exe")
CONF = os.path.join(BASE, "download.conf")

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0 Safari/537.36"

# ---------------------------------------------------------------- 镜像表
# 顺序只是兜底，实际会用探速结果重排
GH_MIRRORS = [
    "https://ghfast.top/",
    "https://gh-proxy.com/",
    "https://ghproxy.net/",
    "https://gh.llkk.cc/",
]

HF_ALIASES = {
    "https://huggingface.co/": "https://hf-mirror.com/",
}

GITHUB_HOSTS = (
    "github.com",
    "raw.githubusercontent.com",
    "codeload.github.com",
    "objects.githubusercontent.com",
    "gist.githubusercontent.com",
    "release-assets.githubusercontent.com",
)

# 探速参数：单段 8MB，至少读到 64KB 才算这个源活着
PROBE_BYTES = 8 * 1024 * 1024
PROBE_MIN_BYTES = 64 * 1024
# 低于这个速度视为垃圾源（探速阶段），但全部很慢时仍会退回"最快的那个"
MIN_USABLE_KBPS = 5.0
# 小于该体积不做探速：探速一次可能吃掉 20~40MB 流量，小文件得不偿失
SMALL_FILE_SKIP_PROBE = 16 * 1024 * 1024


# ---------------------------------------------------------------- 小工具
def log(msg: str = "") -> None:
    try:
        print(msg, flush=True)
    except UnicodeEncodeError:
        print(msg.encode("gbk", "replace").decode("gbk"), flush=True)


def host_of(url: str) -> str:
    m = re.match(r"https?://([^/]+)", url)
    return m.group(1).lower().split(":")[0] if m else ""


def host_match(host: str, domain: str) -> bool:
    """精确域名匹配：github.com 只匹配 github.com 与其子域，不匹配 notgithub.com。"""
    return host == domain or host.endswith("." + domain)


def is_github(url: str) -> bool:
    h = host_of(url)
    return any(host_match(h, d) for d in GITHUB_HOSTS)


def is_huggingface(url: str) -> bool:
    return host_match(host_of(url), "huggingface.co")


def size_of(url: str, timeout: float = 8.0) -> int:
    """拿文件总大小：先 HEAD，失败再用 Range 读 Content-Range；拿不到返回 -1。"""
    try:
        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            v = r.headers.get("Content-Length")
            if v and v.isdigit() and int(v) > 0:
                return int(v)
    except Exception:
        pass
    # HEAD 被拒（405/403）时用 1 字节 Range 读总长
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Range": "bytes=0-0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            cr = r.headers.get("Content-Range") or ""
            m = re.search(r"/(\d+)\s*$", cr)
            if m:
                return int(m.group(1))
            v = r.headers.get("Content-Length")
            if v and v.isdigit() and int(v) > 0:
                return int(v)
    except Exception:
        pass
    return -1


def probe_offset(size: int):
    """探速取样位置：大文件取中段，避开 CDN 对文件头的缓存。"""
    if size and size > PROBE_BYTES * 4:
        return (size // 2) // PROBE_BYTES * PROBE_BYTES
    return None


def speed_probe(url: str, seconds: float = 4.0, offset: int | None = None) -> float:
    """限时拉取一段字节，返回 KB/s；失败或响应异常返回 -1。

    三个防虚高的措施：
      - offset 指定取文件中段（文件头常被 CDN 缓存，测出来是假快）
      - 校验 HTTP 状态码必须是 200/206，HTML 错误页直接判死
      - 至少读到 PROBE_MIN_BYTES 才认为有真实吞吐
    """
    if offset is None:
        rng = "bytes=0-%d" % (PROBE_BYTES - 1)
    else:
        rng = "bytes=%d-%d" % (offset, offset + PROBE_BYTES - 1)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Range": rng})
    start = time.time()
    got = 0
    try:
        with urllib.request.urlopen(req, timeout=seconds + 4) as r:
            status = getattr(r, "status", None) or r.getcode()
            if status not in (200, 206):
                return -1.0
            ctype = (r.headers.get("Content-Type") or "").lower()
            if "text/html" in ctype:
                return -1.0
            while time.time() - start < seconds:
                chunk = r.read(65536)
                if not chunk:
                    break
                got += len(chunk)
                if got >= PROBE_BYTES:
                    break
    except Exception:
        pass
    elapsed = max(time.time() - start, 0.001)
    if got < PROBE_MIN_BYTES:
        return -1.0
    return got / 1024 / elapsed


def candidates(url: str) -> list:
    """生成该 URL 的候选源（已镜像化），首个是镜像，末尾是原始地址兜底。"""
    out = []
    if is_github(url):
        for m in GH_MIRRORS:
            out.append(m + url)
    elif is_huggingface(url):
        for src, dst in HF_ALIASES.items():
            if url.startswith(src):
                out.append(dst + url[len(src):])
    out.append(url)  # 原始地址永远兜底
    return out


def rank_by_speed(urls: list, probe_seconds: float = 4.0, offset: int | None = None) -> list:
    """并发探速，返回按速度降序的 (url, KB/s)。失败的排最后。"""
    with ThreadPoolExecutor(max_workers=min(8, len(urls))) as ex:
        speeds = list(ex.map(lambda u: speed_probe(u, probe_seconds, offset), urls))
    pairs = list(zip(urls, speeds))
    return sorted(pairs, key=lambda p: (p[1] < 0, -p[1]))


# aria2 硬限制：--max-connection-per-server (-x) 只能 1-16，超了直接报错退出。
# --split (-s) 无上限，可以开大做多源并行。两者必须分开算，否则大文件必失败。
MAX_CONN_PER_SERVER = 16
# 有限重试：0 是无限重试，连接被挂住时表现为"进度一直 0、永不退出"
MAX_TRIES = 5


def workers_for(size: int) -> int:
    """按文件大小决定并发分片数（= --split），避免小文件开一堆连接反而更慢。

    注意：这里返回的是 split 数，不受 aria2 的 -x 上限约束；
    -x 在 run_aria2 里单独 clamp 到 MAX_CONN_PER_SERVER。
    """
    if size < 0:
        return 8
    mb = size / 1024 / 1024
    if mb < 4:
        return 2
    if mb < 16:
        return 6
    if mb < 64:
        return 10
    if mb < 256:
        return 16
    return 24


# ---------------------------------------------------------------- 下载
def run_aria2(uris: list, out, directory: str, size: int, multi_mirror: bool) -> int:
    n = workers_for(size)
    # 关键修复：split(-s) 可以大于 16，但每服务器连接数(-x) 硬上限就是 16。
    # 单源时 -s 再大也只会有 16 条连接（aria2 自身限制），所以 -s 也一并 clamp，
    # 免得日志显示 24 线程、实际只有 16，误导排查。多源模式另算。
    x = min(n, MAX_CONN_PER_SERVER)
    split = n if multi_mirror and len(uris) > 1 else x
    cmd = [
        ARIA2C,
        "--conf-path", CONF,
        "--dir", directory,
        "-x", str(x),
        "-s", str(split),
        "-k", "1M",
        "--max-tries=%d" % MAX_TRIES,
        "--retry-wait=3",
        "--summary-interval=5",
        "--console-log-level=warn",
    ]
    if out:
        cmd += ["-o", out]
    if multi_mirror and len(uris) > 1:
        # 关键：adaptive 让 aria2 在多个镜像间动态挑最快的分片来源
        cmd += ["--uri-selector=adaptive"]
        cmd += uris
    else:
        cmd.append(uris[0])

    log("    线程 %d（每源上限 %d）  源 %s" % (
        split, x, "多镜像并行" if multi_mirror and len(uris) > 1 else "单源"))
    try:
        return subprocess.call(cmd)
    except KeyboardInterrupt:
        log("\n[中断] 下次同 URL 会自动续传")
        sys.exit(130)


def download_one(url: str, out, directory: str,
                 multi_mirror: bool = False, probe: bool = False) -> int:
    cands = candidates(url)
    log("\n[目标] %s" % url)

    size = size_of(url)
    if size > 0:
        log("[大小] %.1f MB" % (size / 1024 / 1024))
    else:
        log("[大小] 未知，按中等体积处理")

    skip_probe = 0 < size <= SMALL_FILE_SKIP_PROBE
    if skip_probe:
        log("[小文件] %.1f MB 跳过探速（探速本身就耗 20~40MB 流量），按源顺序尝试"
            % (size / 1024 / 1024))
        usable = [(u, -1.0) for u in cands]
        dead = []
        probe_ok = True   # 小文件没测速，不据此判失败
    else:
        log("[候选] %d 个源，开始探速（取文件中段，避开头部缓存）..." % len(cands))
        ranked = rank_by_speed(cands, offset=probe_offset(size))
        for u, sp in ranked:
            tag = "%8.0f KB/s" % sp if sp >= 0 else "      失败"
            log("   %s  %s" % (tag, u))
        good = [(u, sp) for u, sp in ranked if sp > MIN_USABLE_KBPS]
        slow = [(u, sp) for u, sp in ranked if 0 < sp <= MIN_USABLE_KBPS]
        # 探速失败 != 源不可用：很可能只是不支持中段 Range（比如 GitHub 直连）。
        # 这类源必须留作最后兜底，否则镜像全挂时会误报"所有源都连不上"。
        dead = [(u, sp) for u, sp in ranked if sp < 0]
        usable = good + slow
        probe_ok = bool(good or slow)
        if slow:
            log("[注意] %d 个源很慢（<%.0f KB/s），排在可用源之后" % (len(slow), MIN_USABLE_KBPS))
        if not usable:
            if not dead:
                log("[失败] 所有源都连不上，检查网络或换时间再试")
                return 1
            log("[注意] 全部探速失败，仍按源顺序硬试（可能只是不支持分段探测）")
            usable = list(dead)

    if probe:
        # 只测速时，探速全失败就该返回失败；dead 兜底只属于真正下载的路径
        return 0 if probe_ok else 1

    best = usable[0][0]
    if size <= 0:
        size = size_of(best)

    # 多镜像模式：只并入速度接近最快源的那些，慢源进去只会拖累 adaptive
    if multi_mirror and len(usable) > 1:
        if skip_probe:
            uris = [u for u, _ in usable[:3]]
        else:
            fastest = usable[0][1]
            floor = max(fastest * 0.25, MIN_USABLE_KBPS)
            uris = [u for u, sp in usable[:3] if sp >= floor]
            if not uris:
                uris = [best]
        if len(uris) > 1:
            log("[选源] 并入 %d 个速度相近的源（已排除明显拖后腿的）" % len(uris))
    else:
        uris = [best]

    rc = run_aria2(uris, out, directory, size, len(uris) > 1)
    if rc == 0:
        log("[成功] 已保存到 %s" % directory)
        return 0

    # 逐个换源：优先正常的源，最后再试"探速失败但可能可下"的源
    log("[重试] 主源退出码 %d，逐个换源..." % rc)
    tried = set(uris)
    for u, _ in usable + dead:
        if u in tried:
            continue
        tried.add(u)
        log("[换源] %s" % u)
        rc = run_aria2([u], out, directory, size, False)
        if rc == 0:
            log("[成功] 已保存到 %s" % directory)
            return 0
    log("[失败] 所有源均失败")
    return 1


def mirror_test() -> int:
    """测所有 GitHub 镜像当前对同一探针文件的速度。"""
    probe_url = "https://github.com/git-for-windows/git/releases/download/v2.47.1.windows.1/Git-2.47.1-64-bit.exe"
    log("探针文件：Git for Windows (~65MB)，4 秒限时测速（取 16MB 偏移处，避开头部缓存）\n")
    urls = [m + probe_url for m in GH_MIRRORS] + [probe_url]
    ranked = rank_by_speed(urls, offset=16 * 1024 * 1024)
    for u, sp in ranked:
        tag = "%8.0f KB/s" % sp if sp >= 0 else "  不可用"
        log("%s  %s" % (tag, u))
    live = [(u, sp) for u, sp in ranked if sp > 0.5 and u != probe_url]
    if live:
        log("\n可用镜像顺序建议（按当前速度）：")
        for i, (u, sp) in enumerate(live, 1):
            log("  %d. %s  (%.0f KB/s)" % (i, u, sp))
    return 0


# ---------------------------------------------------------------- 入口
def main() -> int:
    ap = argparse.ArgumentParser(description="稳定下载器 v3.1（aria2c + 多镜像探速）")
    ap.add_argument("url", nargs="?", help="下载链接")
    ap.add_argument("--out", "-o", help="保存文件名")
    ap.add_argument("--dir", "-d", default=".", help="保存目录")
    ap.add_argument("--batch", "-b", help="批量：每行一个 URL 的文本文件")
    ap.add_argument("--multi-mirror", "-M", action="store_true",
                    help="多镜像分片并行（aria2 adaptive），大文件提速明显")
    ap.add_argument("--probe", "-p", action="store_true", help="只测速不下载")
    ap.add_argument("--mirror-test", action="store_true", help="测试所有 GitHub 镜像当前速度")
    args = ap.parse_args()

    if not os.path.isfile(ARIA2C):
        log("[错误] 找不到 aria2c.exe：%s" % ARIA2C)
        return 2

    if args.mirror_test:
        return mirror_test()

    directory = os.path.abspath(args.dir)
    # --probe 只测速，不该留下空目录这个副作用
    if not args.probe:
        os.makedirs(directory, exist_ok=True)

    if args.batch:
        # 批量文件不存在/不可读时给清晰错误，不要甩 Traceback 给用户
        try:
            with open(args.batch, encoding="utf-8-sig") as f:
                urls = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
        except OSError as e:
            log("[错误] 批量文件无法读取：%s（%s）" % (args.batch, e))
            return 2
        if not urls:
            log("[错误] 批量文件里没有有效 URL：%s" % args.batch)
            return 2
        log("[批量] %d 个任务" % len(urls))
        fail = 0
        for i, u in enumerate(urls, 1):
            log("\n===== %d/%d =====" % (i, len(urls)))
            if download_one(u, None, directory, args.multi_mirror, args.probe) != 0:
                fail += 1
        log("\n[汇总] 成功 %d / %d" % (len(urls) - fail, len(urls)))
        return 0 if fail == 0 else 1

    if not args.url:
        ap.print_help()
        return 2

    return download_one(args.url, args.out, directory, args.multi_mirror, args.probe)


if __name__ == "__main__":
    sys.exit(main())
