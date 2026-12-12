r"""本地只读进度服务（离线、纯标准库、只绑定 127.0.0.1）。

双击 打开进度窗口.cmd 启动，浏览器打开进度面板，面板每 15 秒重读
logs/*.jsonl 得到真实进度；双击 停止进度窗口.cmd 可优雅停止。

安全边界：只提供进度面板 HTML、logs 下的日志、cache 下的 json，
不列目录、不提供写接口、不暴露 passwords/ 与其它源码目录。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

BASE = Path(__file__).resolve().parent
SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
OUT = SRC / "_unpacked_20261112"
HOST, PORT = "127.0.0.1", 8773
PAGE = "进度面板_20261112.html"
URL = f"http://{HOST}:{PORT}/" + quote(PAGE)
LOG = BASE / "logs" / "progress_server.log"
STATS_TTL = 120.0
_stats_lock = threading.Lock()
_stats_cache: dict = {"ts": 0.0, "body": b"{}"}


def out_stats() -> bytes:
    """输出目录统计（目录数 / 文件数 / 字节数），120 秒缓存。

    12 万文件全量 walk 约 1~2 秒，面板每 15 秒刷一次，不缓存会顶满 IO。
    """
    now = time.time()
    with _stats_lock:
        if now - _stats_cache["ts"] < STATS_TTL:
            return _stats_cache["body"]
        # 整个 walk 都在锁内：面板多标签页会并发打进来，逐个计算会同时跑 3~4 次全量遍历
        n = size = 0
        dirs = 0
        if OUT.is_dir():
            for d in OUT.iterdir():
                if not d.is_dir():
                    continue
                dirs += 1
                for dp, _dn, fn in os.walk(d):
                    for f in fn:
                        n += 1
                        try:
                            size += os.path.getsize(os.path.join(dp, f))
                        except OSError:
                            pass
        body = json.dumps({"dirs": dirs, "files": n, "bytes": size,
                           "ts": time.strftime("%F %T")}, ensure_ascii=False).encode()
        _stats_cache.update(ts=time.time(), body=body)
    return body

OK_SUFFIX = {".jsonl": "application/json; charset=utf-8",
             ".log": "text/plain; charset=utf-8",
             ".json": "application/json; charset=utf-8",
             ".html": "text/html; charset=utf-8"}


def note(msg: str) -> None:
    line = time.strftime("%F %T ") + msg
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    print(line, flush=True)


_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def alive() -> bool:
    """本机服务探测必须绕过系统代理（本机 HTTP_PROXY 会让 127.0.0.1 走代理返回 502）。"""
    try:
        with _NO_PROXY.open(f"http://{HOST}:{PORT}/__ping", timeout=1) as r:
            return r.status == 200
    except Exception:
        return False


def stop() -> None:
    try:
        _NO_PROXY.open(f"http://{HOST}:{PORT}/__stop", timeout=3).read()
        print("进度服务已停止")
    except Exception as e:
        print("进度服务未运行或已停止：", e)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ProgressServer/1.0"

    def log_message(self, fmt: str, *args) -> None:
        note("REQ " + (fmt % args))

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _deny(self) -> None:
        self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_GET(self) -> None:
        path = unquote(urlparse(self.path).path).lstrip("/").replace("\\", "/")
        if path in ("", "/"):
            path = PAGE
        if path == "__ping":
            self._send(200, b"ok", "text/plain; charset=utf-8")
            return
        if path == "__stats":
            self._send(200, out_stats(), "application/json; charset=utf-8")
            return
        if path == "__stop":
            self._send(200, b"stopping", "text/plain; charset=utf-8")
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if path != PAGE and not (path.startswith("logs/") or path.startswith("cache/")):
            self._deny()
            return
        if Path(path).suffix.lower() not in OK_SUFFIX:
            self._deny()
            return
        target = (BASE / path).resolve()
        try:
            target.relative_to(BASE.resolve())
        except ValueError:
            self._deny()
            return
        if not target.is_file():
            self._deny()
            return
        try:
            body = target.read_bytes()
        except OSError:
            self._deny()
            return
        self._send(200, body, OK_SUFFIX[Path(path).suffix.lower()])


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> None:
    if "--stop" in sys.argv:
        stop()
        return
    if "--check" in sys.argv:
        print("running" if alive() else "stopped")
        return
    headless = "--daemon" in sys.argv
    if alive():
        note("服务已在运行 " + URL)
        if not headless:
            webbrowser.open(URL)
        return
    srv = Server((HOST, PORT), Handler)
    note("服务启动 " + URL)
    if not headless:
        webbrowser.open(URL)
    try:
        srv.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        note("服务已退出")


if __name__ == "__main__":
    main()
