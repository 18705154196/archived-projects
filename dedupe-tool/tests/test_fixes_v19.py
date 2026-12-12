# -*- coding: utf-8 -*-
"""v1.9 修复项的回归测试。

对应的问题：打包成无控制台 exe 后，页面上只有「停止」（=中断扫描任务），
进程本身没有任何关闭入口；关掉浏览器就变成孤儿进程，只能去任务管理器杀。

本版加了两条出路：
  1. 界面「退出工具」按钮 → POST /api/quit（可 force 强退）
  2. 关掉页面后由看门狗自动退出（默认 3 分钟，且要求当时没有任务在跑）

测试不真的退出进程：把 server._graceful_exit 换成记录器再断言。
    python tests/test_fixes_v19.py
"""
import json
import os
import shutil
import sys
import threading
import time
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "src"))

from dedupe import server as S           # noqa: E402

ROOT = r"C:\存储测试区\_t19"
ok = True


def check(name, cond, extra=""):
    global ok
    print(("  [PASS] " if cond else "  [FAIL] ") + name + (" | " + extra if extra else ""))
    if not cond:
        ok = False


# ---------------------------------------------------------------- 替身
hits = []


def fake_exit(st, delay=0.35):
    hits.append(("exit", time.time()))


S._graceful_exit = fake_exit


def wait_until(fn, timeout):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if fn():
            return True
        time.sleep(0.05)
    return False


# ================================================================ 1. touch 语义
print("[1] touch / pagehide 时间戳")
st = S.AppState(ROOT + r"\d1")
st.touch()
check("touch 后 last_req 是新的", time.time() - st.last_req < 1.0)
st.page_closed_at = time.time()
st.touch()
# v2.0.22：关页后的在途轮询不能再抹掉关闭标记，否则看门狗永不触发。
# 只有 /api/hello 明确表示"人回来了"才清（见 test_v2022.py）。
check("在途请求不会抹掉关页标记", st.page_closed_at > 0.0)

# ================================================================ 2. 看门狗
print("[2] 关页面后自动退出")
hits.clear()
st = S.AppState(ROOT + r"\d2")
st.idle_exit_min = 0.05                      # 3 秒
st.page_closed_at = time.time()
S.start_watchdog(st, 0.05, tick=0.2)
check("刚关页面不会立刻退", not wait_until(lambda: hits, 1.0))
check("超时后触发退出", wait_until(lambda: hits, 6.0))

print("[3] 有任务在跑时不退")
hits.clear()
st = S.AppState(ROOT + r"\d3")
st.busy = True
st.page_closed_at = time.time() - 3600       # 早就该退了
S.start_watchdog(st, 0.05, tick=0.2)
check("busy=True 时不动", not wait_until(lambda: hits, 2.0))
st.busy = False
check("任务结束且页面已关 → 退出", wait_until(lambda: hits, 6.0))

print("[4] 兜底：页面没发 pagehide 也不会永远挂着")
hits.clear()
st = S.AppState(ROOT + r"\d4")
st.idle_exit_min = 0.002                     # 0.12 秒
S.start_watchdog(st, 0.002, tick=0.2)
# v2.0.22：兜底从 30 分钟改成和 idle_min 一样（默认 5 分钟），
# 这里 0.12 秒就应触发；旧版写死 30 分钟等于"关页后基本不会退"。
check("兜底按 idle_min 而不是固定 30 分钟", wait_until(lambda: hits, 6.0))

print("[5] idle-exit=0 完全不自动退")
hits.clear()
st = S.AppState(ROOT + r"\d5")
st.page_closed_at = time.time() - 3600
S.start_watchdog(st, 0, tick=0.2)
check("idle_min=0 时看门狗不启动", not wait_until(lambda: hits, 1.2))

# ================================================================ 3. HTTP 接口
print("[6] /api/quit 与 /api/hello /api/pagehide")
os.makedirs(ROOT + r"\d6", exist_ok=True)
S.STATE = S.AppState(ROOT + r"\d6")
S.STATE.idle_exit_min = 3
httpd = S.ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
port = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()
B = "http://127.0.0.1:%d" % port


def call(path, obj=None):
    if obj is None:
        req = urllib.request.Request(B + path)
    else:
        req = urllib.request.Request(
            B + path, data=json.dumps(obj).encode(),
            # v2.0.1 起危险接口要求自定义头（挡跨站伪造请求），模拟界面行为
            headers={"Content-Type": "application/json",
                     "X-Requested-With": "dedupe"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


code, d = call("/api/hello", {})
check("hello 返回版本", code == 200 and d.get("version") == S.VERSION,
      "%s %s" % (code, d))

code, d = call("/api/pagehide", {})
check("pagehide 被记录", code == 200 and S.STATE.page_closed_at > 0)

code, d = call("/api/state")
check("state 里带 version / idle_exit",
      d.get("version") == S.VERSION and d.get("idle_exit") == 3)

# 有任务在跑 + 不带 force → 拒绝
hits.clear()
S.STATE.busy = True
code, d = call("/api/quit", {})
check("busy 且无 force → 409 不退出", code == 409 and not hits, "%s %s" % (code, d))

S.STATE.busy = False
code, d = call("/api/quit", {"force": True})
check("force 退出 → 200", code == 200 and d.get("ok"), "%s %s" % (code, d))
check("退出动作只触发一次", wait_until(lambda: hits, 3.0) and len(hits) == 1,
      "命中 %d 次" % len(hits))

code, d = call("/api/quit", {"force": True})
check("重复请求幂等（不再重复退出）", code == 200 and d.get("already") and len(hits) == 1)

httpd.shutdown()

# ================================================================ 4. 界面元素
print("[7] 界面上的退出入口")
ui = open(os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "src", "dedupe", "ui.html"), encoding="utf-8").read()
check("有「退出工具」按钮", 'onclick="quitApp()"' in ui)
check("有 quitApp 实现", "async function quitApp()" in ui)
check("页面卸载时上报 pagehide", 'sendBeacon("/api/pagehide"' in ui)
check("载入/恢复时上报 hello", 'fetch("/api/hello"' in ui)
check("旧版本 404 有兜底提示", "没有退出接口" in ui)
check("文档里说明了停止≠退出", "不会</b>退出工具" in ui or "不会" in ui)

shutil.rmtree(ROOT, ignore_errors=True)
print("\n结果:", "全部通过" if ok else "有失败项")
sys.exit(0 if ok else 1)
