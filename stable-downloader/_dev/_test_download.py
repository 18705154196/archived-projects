#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""download.py 回归测试。

覆盖：
  A. 纯逻辑（线程数、参数拼装、域名匹配、候选源）
  B. 探速防御（HTML 错误页 / 太小的响应 / 403 必须判死）
  C. 本地 HTTP 端到端真实下载（含小文件跳过探速）
  D. CLI 错误路径与副作用
不依赖外网，全程 127.0.0.1。
"""
import functools
import http.server
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DL = os.path.join(ROOT, "download.py")

spec = importlib.util.spec_from_file_location("download", DL)
d = importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)

FAILS = []


def check(desc, cond, detail=""):
    print(("PASS" if cond else "FAIL"), desc, detail)
    if not cond:
        FAILS.append(desc)


# ---------------------------------------------------------------- 本地服务
SERVED = tempfile.mkdtemp(prefix="_dltest_srv_")
FILE_BYTES = b"A" * (1024 * 1024)          # 1MB，< 16MB 会走"跳过探速"分支
with open(os.path.join(SERVED, "file.bin"), "wb") as f:
    f.write(FILE_BYTES)


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=SERVED, **kw)

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/html":
            body = b"<html>" + b"x" * 200000 + b"</html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/tiny":
            body = b"x" * 1024
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/forbidden":
            self.send_error(403)
            return
        return super().do_GET()


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASEURL = "http://127.0.0.1:%d" % PORT

try:
    # ------------------------------------------------------------ A 纯逻辑
    for mb in [0.1, 1, 10, 50, 200, 300, 1000, 5000, -1]:
        size = mb * 1024 * 1024 if mb >= 0 else -1
        n = d.workers_for(size)
        check("workers_for(%sMB) -x<=16" % mb,
              min(n, d.MAX_CONN_PER_SERVER) <= 16,
              "split=%d x=%d" % (n, min(n, d.MAX_CONN_PER_SERVER)))

    seen = {}

    def fake_call(cmd):
        seen["cmd"] = cmd
        return 0

    orig_log, orig_call = d.log, d.subprocess.call
    d.log = lambda *a, **k: None
    d.subprocess.call = fake_call
    try:
        d.run_aria2(["https://a/x"], "x.bin", ".", 300 * 1024 * 1024, False)
        c = seen["cmd"]
        x = int(c[c.index("-x") + 1]); s = int(c[c.index("-s") + 1])
        check("大文件单源 -x=16 -s=16", x == 16 and s == 16, "-x %d -s %d" % (x, s))

        d.run_aria2(["https://a/x", "https://b/x", "https://c/x"], "x.bin", ".",
                    300 * 1024 * 1024, True)
        c = seen["cmd"]
        x = int(c[c.index("-x") + 1]); s = int(c[c.index("-s") + 1])
        check("大文件多源 -x=16 -s=24", x == 16 and s == 24, "-x %d -s %d" % (x, s))
        check("多源 URIs 完整传入",
              all(u in c for u in ["https://a/x", "https://b/x", "https://c/x"]))

        # 回归：无限重试是"卡住不动永不退出"的根因，必须有限
        check("run_aria2 重试次数有限(5)", "--max-tries=5" in c,
              " ".join(c))
        check("run_aria2 不含 --max-tries=0", "--max-tries=0" not in c)
    finally:
        d.log, d.subprocess.call = orig_log, orig_call

    # 域名精确匹配（旧实现 endswith 会把 notgithub.com 当 GitHub）
    check("notgithub.com 不误判", not d.is_github("https://notgithub.com/a/b.zip"))
    check("evil-github.com 不误判", not d.is_github("https://evil-github.com/a.zip"))
    check("github.com.evil.com 不误判", not d.is_github("https://github.com.evil.com/a.zip"))
    check("github.com 正常识别", d.is_github("https://github.com/a/b.zip"))
    check("raw.githubusercontent.com 正常识别",
          d.is_github("https://raw.githubusercontent.com/a/b/c"))
    check("host_of 去端口", d.host_of("https://github.com:443/a") == "github.com")
    check("hf 精确匹配", d.is_huggingface("https://huggingface.co/a/b")
          and not d.is_huggingface("https://nothuggingface.co/a/b"))

    # 候选源
    check("GitHub URL 生成镜像+原站",
          len(d.candidates("https://github.com/a/b/releases/download/v1/x.zip")) == 5)
    check("已是镜像前缀不再套",
          len(d.candidates("https://ghfast.top/https://github.com/a/b/x.zip")) == 1)
    check("HF URL 生成镜像+原站",
          len(d.candidates("https://huggingface.co/a/b/resolve/main/x.bin")) == 2)
    check("普通直链原样返回", d.candidates("https://example.com/x.zip") == ["https://example.com/x.zip"])
    check("空字符串不崩溃", d.candidates("") == [""])

    # ------------------------------------------------------------ B 探速防御
    sp_html = d.speed_probe(BASEURL + "/html", seconds=2)
    check("探速: HTML 错误页判死", sp_html < 0, "got %.1f" % sp_html)
    sp_tiny = d.speed_probe(BASEURL + "/tiny", seconds=2)
    check("探速: 小于 64KB 判死", sp_tiny < 0, "got %.1f" % sp_tiny)
    sp_403 = d.speed_probe(BASEURL + "/forbidden", seconds=2)
    check("探速: 403 判死", sp_403 < 0, "got %.1f" % sp_403)
    sp_ok = d.speed_probe(BASEURL + "/file.bin", seconds=3)
    check("探速: 正常 1MB 有正值", sp_ok > 0, "got %.0f KB/s" % sp_ok)

    # 回归：探速全失败不能直接放弃——很可能只是不支持中段 Range（GitHub 直连就是）
    _keep = (d.size_of, d.rank_by_speed, d.run_aria2, d.log)
    _calls = []
    d.log = lambda *a, **k: None
    d.size_of = lambda u, **k: 300 * 1024 * 1024
    d.rank_by_speed = lambda urls, **k: [(u, -1.0) for u in urls]

    def _fake_run(uris, out, directory, size, mm):
        _calls.append(list(uris))
        return 0

    d.run_aria2 = _fake_run
    try:
        _rc = d.download_one("https://github.com/a/b/x.zip", None, ".", False, False)
    finally:
        d.size_of, d.rank_by_speed, d.run_aria2, d.log = _keep
    check("探速全失败仍会尝试下载", _rc == 0 and len(_calls) == 1,
          "rc=%s calls=%d" % (_rc, len(_calls)))

    # ------------------------------------------------------------ C 真实下载
    outdir = tempfile.mkdtemp(prefix="_dltest_out_")
    try:
        r = subprocess.run(
            [sys.executable, DL, BASEURL + "/file.bin", "-d", outdir, "-o", "got.bin"],
            capture_output=True, text=True, encoding="utf-8", timeout=180)
        got = os.path.join(outdir, "got.bin")
        ok_size = os.path.exists(got) and os.path.getsize(got) == len(FILE_BYTES)
        check("本地下载: 退出码 0", r.returncode == 0,
              "rc=%d %s" % (r.returncode, (r.stdout or "")[-120:]))
        check("本地下载: 文件大小一致", ok_size,
              "%s 字节" % (os.path.getsize(got) if os.path.exists(got) else "缺失"))
        check("本地下载: 内容一致",
              os.path.exists(got) and open(got, "rb").read() == FILE_BYTES)
        check("本地下载: 小文件走跳过探速分支", "跳过探速" in (r.stdout or ""))
    finally:
        shutil.rmtree(outdir, ignore_errors=True)

    # ------------------------------------------------------------ D CLI 路径
    r = subprocess.run([sys.executable, DL, "--batch", os.path.join(HERE, "NO_SUCH_FILE.txt")],
                       capture_output=True, text=True, encoding="utf-8", timeout=30)
    check("batch 文件不存在: 无 Traceback", "Traceback" not in (r.stderr or ""),
          "rc=%d" % r.returncode)
    check("batch 文件不存在: 退出码 2", r.returncode == 2, "rc=%d" % r.returncode)
    check("batch 文件不存在: 有中文错误提示", "批量文件无法读取" in (r.stdout or ""),
          repr((r.stdout or "")[:80]))

    empty = os.path.join(HERE, "_empty_batch.txt")
    open(empty, "w").close()
    try:
        r = subprocess.run([sys.executable, DL, "--batch", empty],
                           capture_output=True, text=True, encoding="utf-8", timeout=30)
        check("空 batch: 无 Traceback", "Traceback" not in (r.stderr or ""))
        check("空 batch: 退出码 2", r.returncode == 2, "rc=%d" % r.returncode)
    finally:
        if os.path.exists(empty):
            os.remove(empty)

    r = subprocess.run([sys.executable, DL, "--help"],
                       capture_output=True, text=True, encoding="utf-8", timeout=30)
    check("--help 显示 v3", "v3" in (r.stdout or "") and "v2" not in (r.stdout or ""))

    # --probe 不应留下空目录（旧实现无条件 makedirs）
    probe_dir = os.path.join(HERE, "_probe_should_not_exist")
    if os.path.isdir(probe_dir):
        shutil.rmtree(probe_dir, ignore_errors=True)
    r = subprocess.run([sys.executable, DL, "http://127.0.0.1:1/x.bin",
                        "--probe", "-d", probe_dir],
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    check("--probe 不创建目录", not os.path.isdir(probe_dir),
          "exists=%s" % os.path.isdir(probe_dir))
    check("--probe 全源失败退出码 1", r.returncode == 1, "rc=%d" % r.returncode)

    # 配置文件与脚本的重试策略必须一致（防止只改一边）
    conf_txt = open(os.path.join(ROOT, "download.conf"), encoding="utf-8", errors="replace").read()
    conf_lines = [ln.strip() for ln in conf_txt.splitlines() if ln.strip() and not ln.startswith("#")]
    check("conf: max-tries=5", "max-tries=5" in conf_lines)
    check("conf: 无 max-tries=0", "max-tries=0" not in conf_lines)
    check("conf: lowest-speed-limit=1K", "lowest-speed-limit=1K" in conf_lines)
    check("conf: continue=true", "continue=true" in conf_lines)

finally:
    srv.shutdown()
    srv.server_close()
    shutil.rmtree(SERVED, ignore_errors=True)

print("\n结果：%d 项失败" % len(FAILS))
if FAILS:
    print("失败项：", FAILS)
sys.exit(1 if FAILS else 0)
