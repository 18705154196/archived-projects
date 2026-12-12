# -*- coding: utf-8 -*-
"""v2.0.14 回归：单实例接管。

场景：扫描跑在实例 A 里，用户误关页面后又双击 exe。以前会起实例 B，
页面空空如也（扫描状态只在 A 的内存里），两个实例还共用同一个 db。

这里验证 acquire_instance / find_running 的逻辑：
  1. 第一次抢锁成功，第二次抢锁失败；
  2. 锁的 key 跟数据目录绑定，换目录互不影响；
  3. find_running 对着一个假服务能拿到地址，服务不在时返回 None；
  4. _probe 认数据目录：db_path 对不上就不接管（换目录的实例不该被顶掉）。
"""
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))

from dedupe import __main__ as M                             # noqa: E402

FAIL = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAIL.append(msg)


class _H(BaseHTTPRequestHandler):
    db = ""

    def do_GET(self):
        if self.path.startswith("/api/state"):
            body = json.dumps({"db_path": self.db,
                               "version": "9.9.9"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *a):
        pass


def main():
    d1 = tempfile.mkdtemp(prefix="inst_a_")
    d2 = tempfile.mkdtemp(prefix="inst_b_")

    print("[1] 同一数据目录只能有一个实例")
    first = M.acquire_instance(d1)
    second = M.acquire_instance(d1)
    check(first is True, "首次抢锁成功")
    check(second is False, "再次抢锁失败（这就是挡住第二个实例的地方）")

    print("[2] 换数据目录互不影响")
    check(M.acquire_instance(d2) is True, "另一个目录仍可启动")

    print("[3] 探测存活实例：地址文件 + /api/state 都验")
    _H.db = os.path.join(d1, "dedupe.db")
    srv = HTTPServer(("127.0.0.1", 0), _H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = "http://127.0.0.1:%d/" % port
    with open(os.path.join(d1, "界面地址.txt"), "w", encoding="utf-8") as f:
        f.write(url + "\n")
    got, ver = M.find_running(d1, tries=2, gap=0.1)
    check(got == url, "拿到运行中实例的地址：%s" % got)
    check(ver == "9.9.9", "顺带读回版本号：%s" % ver)

    print("[4] db_path 对不上就不接管（不同目录的实例不该被顶掉）")
    _H.db = os.path.join(d2, "dedupe.db")
    check(M.find_running(d1, tries=1, gap=0.1) == (None, None),
          "db_path 不匹配 => 不接管")
    _H.db = os.path.join(d1, "dedupe.db")

    print("[5] 地址文件指向死端口 => 返回 None（当没有实例）")
    srv.shutdown()
    srv.server_close()
    with open(os.path.join(d1, "界面地址.txt"), "w", encoding="utf-8") as f:
        f.write("http://127.0.0.1:%d/\n" % port)
    check(M.find_running(d1, tries=1, gap=0.05) == (None, None), "死端口 => None")

    print("[6] 地址文件不存在也不能崩")
    os.remove(os.path.join(d1, "界面地址.txt"))
    check(M.find_running(d1, tries=1, gap=0.05) == (None, None), "缺文件 => None")

    print("\nRESULT:", "PASS" if not FAIL else "FAIL(%d)" % len(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
