# -*- coding: utf-8 -*-
"""v2.0.22 回归：空闲退出兜底 + 父子目录永不互报。

覆盖点：
  1) touch() 不再抹掉 page_closed_at（关页后的在途轮询不再取消退出）；
  2) /api/hello 才会清除关闭标记（真起服务发 HTTP 验证）；
  3) pagehide 路径按 idle_min 退出；
  4) 没有 pagehide 时兜底也按 idle_min 退出，不再是固定 30 分钟；
  5) busy 期间不退出、idle_min=0 完全不启动看门狗；
  6) 默认值 3 → 5（CLI / serve / 界面静态提示）；
  7) 父子目录不会被报成"删子留父"或"删父留子"。
"""
import inspect
import json
import os
import socket
import sys
import tempfile
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))

from dedupe import server as S                       # noqa: E402
from dedupe.folders import build_folder_groups, is_under  # noqa: E402

OK = [0]
BAD = []


def check(name, cond, extra=""):
    if cond:
        OK[0] += 1
        print("  PASS %s" % name)
    else:
        BAD.append(name)
        print("  FAIL %s :: %s" % (name, extra))


def wait_until(fn, seconds):
    end = time.time() + seconds
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.05)
    return bool(fn())


class FakeSt(object):
    def __init__(self):
        self.busy = False
        self.integ_busy = False
        self.last_req = time.time()
        self.page_closed_at = time.time()
        self.idle_exit_min = 5
        self.logs = []

    def log(self, m):
        self.logs.append(m)


def main():
    print("=" * 64)
    print("v2.0.22 空闲退出 / 父子目录回归")
    print("=" * 64)

    hits = []
    real_exit = S._graceful_exit

    def fake_exit(st, delay=0.35):
        hits.append(time.time())
        st.busy = True          # 让看门狗停手，避免重复触发

    S._graceful_exit = fake_exit
    try:
        # ------------------------------------------------ 1 touch 语义
        print("\n[1] 在途请求不再抹掉关页标记")
        d = tempfile.mkdtemp(prefix="d22_")
        st = S.AppState(d)
        t = time.time()
        st.page_closed_at = t
        st.touch()
        check("touch 后关闭标记还在", st.page_closed_at == t,
              st.page_closed_at)
        check("touch 更新了 last_req", st.last_req >= t)

        # ------------------------------------------------ 2 /api/hello
        print("\n[2] /api/hello 清除关闭标记（真 HTTP）")
        httpd, url = S.serve(0, data_dir=tempfile.mkdtemp(prefix="d22s_"),
                             idle_exit=0)
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        port = httpd.server_address[1]
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        base = "http://127.0.0.1:%d" % port
        try:
            for _ in range(100):
                try:
                    socket.create_connection(("127.0.0.1", port), 0.2).close()
                    break
                except OSError:
                    time.sleep(0.05)
            def post(path):
                r = urllib.request.Request(
                    base + path, data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST")
                return json.loads(op.open(r, timeout=5).read().decode("utf-8"))

            h1 = post("/api/pagehide")
            check("pagehide 接口返回 ok", h1.get("ok") is True, h1)
            check("pagehide 打上关闭标记", S.STATE.page_closed_at > 0)
            # 再打一次普通 GET（模拟晚到的在途轮询）
            op.open(base + "/api/progress", timeout=5).read()
            check("在途 GET 后标记仍在", S.STATE.page_closed_at > 0)
            h2 = post("/api/hello")
            check("hello 接口返回 ok", h2.get("ok") is True, h2)
            check("hello 清掉关闭标记", S.STATE.page_closed_at == 0.0,
                  S.STATE.page_closed_at)
            check("hello 回报默认 5 分钟(显式 0 时为 0)",
                  h2.get("idle_exit") == 0, h2.get("idle_exit"))
        finally:
            httpd.shutdown()
            httpd.server_close()

        # ------------------------------------------------ 3 pagehide 路径
        print("\n[3] pagehide 后按 idle_min 退出")
        hits[:] = []
        st = FakeSt()
        S.start_watchdog(st, 0.02, tick=0.1)
        check("刚关页不退", not wait_until(lambda: hits, 0.8))
        check("超时后退出", wait_until(lambda: hits, 5.0))

        # ------------------------------------------------ 4 兜底
        print("\n[4] 没有 pagehide 时兜底也按 idle_min 退出")
        hits[:] = []
        st = FakeSt()
        st.page_closed_at = 0.0          # beacon 丢了
        st.last_req = time.time() - 10   # 很久没活动
        S.start_watchdog(st, 0.02, tick=0.1)
        check("兜底按 idle_min 触发（旧版固定 30 分钟不会触发）",
              wait_until(lambda: hits, 5.0))

        # ------------------------------------------------ 5 busy / 关闭
        print("\n[5] busy 期间与 idle_min=0")
        hits[:] = []
        st = FakeSt()
        st.busy = True
        st.page_closed_at = time.time() - 3600
        S.start_watchdog(st, 0.02, tick=0.1)
        check("busy 时不退", not wait_until(lambda: hits, 0.8))
        st.busy = False
        check("任务结束后退", wait_until(lambda: hits, 5.0))

        hits[:] = []
        st = FakeSt()
        st.page_closed_at = time.time() - 3600
        S.start_watchdog(st, 0, tick=0.1)
        check("idle_min=0 不启动", not wait_until(lambda: hits, 0.8))

        # ------------------------------------------------ 6 默认值
        print("\n[6] 默认值 3 → 5")
        sig = inspect.signature(S.serve)
        check("serve 默认 5", sig.parameters["idle_exit"].default == 5,
              sig.parameters["idle_exit"].default)
        sig2 = inspect.signature(S.start_watchdog)
        check("watchdog 默认 5", sig2.parameters["idle_min"].default == 5,
              sig2.parameters["idle_min"].default)
        main_src = open(os.path.join(ROOT, "src", "dedupe", "__main__.py"),
                        encoding="utf-8").read()
        check("CLI --idle-exit 默认 5",
              'add_argument("--idle-exit", type=int, default=5' in main_src)
        ui = open(os.path.join(ROOT, "src", "dedupe", "ui.html"),
                  encoding="utf-8").read()
        check("界面静态提示是 5 分钟", "关闭界面 5 分钟后" in ui)
        check("界面动态提示缺省 5", "===undefined)?5:s.idle_exit" in ui)

        # ------------------------------------------------ 7 父子目录
        print("\n[7] 父子目录永不互报")
        class R(object):
            __slots__ = ("path", "size", "full", "sample")
            def __init__(self, p, s, h):
                self.path, self.size, self.full, self.sample = p, s, h, ""

        # 子目录内容完全被父目录包含（父子结构天然如此）
        recs = [R(r"X:\root\sub\%d.mp4" % i, 100, "h%d" % i) for i in range(4)]
        recs += [R(r"X:\root\%d.mp4" % i, 100, "h%d" % i) for i in range(9)]
        gs = build_folder_groups(recs, min_files=2)
        bad = [(g["drop"], g["keep"]) for g in gs
               if is_under(g["drop"], g["keep"])
               or is_under(g["keep"], g["drop"])]
        check("父子目录没有互报", not bad, str(bad))

        # 父目录只有一个子目录时，内容多重集相同，也绝不能互报
        recs2 = [R(r"Y:\only\%d.mp4" % i, 100, "h%d" % i) for i in range(6)]
        recs2 += [R(r"Y:\only\child\%d.mp4" % i, 100, "h%d" % i)
                  for i in range(6)]
        gs2 = build_folder_groups(recs2, min_files=2)
        bad2 = [(g["drop"], g["keep"]) for g in gs2
                if is_under(g["drop"], g["keep"])
                or is_under(g["keep"], g["drop"])]
        check("独占子目录也不互报", not bad2, str(bad2))
    finally:
        S._graceful_exit = real_exit

    print("\n" + "=" * 64)
    print("PASS %d   FAIL %d" % (OK[0], len(BAD)))
    for b in BAD:
        print("  ✗", b)
    print("=" * 64)
    return 1 if BAD else 0


if __name__ == "__main__":
    sys.exit(main())
