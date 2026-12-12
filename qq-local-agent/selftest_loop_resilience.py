# -*- coding: utf-8 -*-
"""运行时自测：单轮异常不许打死常驻进程（2026-11-16 事故的直接回归）

做法：真的跑 auto.main()，但把 run_tool 换成「一定抛异常」的桩，
      9 秒后写入停止标记。期望：
        * 进程不退出，日志里连续出现「[异常] 本轮出错…继续跑」
        * 停止标记一到就正常收尾，退出码 0
        * auto_status.json 的 mode 是「已停止」而不是「异常退出」

副作用控制：2026-11-16 起 auto.log / auto_stop.flag / auto_status.json /
            guard_state.json 全部重定向到 _tmp/_selftest_loop_sandbox，
            并在收尾断言真实文件指纹未变；不启动 QQ、不碰窗口。
"""
import hashlib
import json
import os
import shutil
import sys
import threading
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import auto
import guard

# 2026-11-16：这套自测真的跑 auto.main()。旧版直接写包内的
# auto.log / auto_stop.flag / auto_status.json，后果有二：
#   1) 模拟异常被写进真实 auto.log，排查时看起来像生产故障；
#   2) 自测写的停止标记会把用户正在跑的常驻停掉（更危险）。
# 现在把整条运行时状态重定向到 _tmp 沙盘，真实文件一个都不碰。
SANDBOX = os.path.join(BASE, "_tmp", "_selftest_loop_sandbox")
os.makedirs(SANDBOX, exist_ok=True)
auto.LOG = os.path.join(SANDBOX, "auto.log")
auto.STOP_FLAG = os.path.join(SANDBOX, "auto_stop.flag")
auto.STATUS_FILE = os.path.join(SANDBOX, "auto_status.json")
auto.guard_open_mutex = lambda: (object(), True)
_g_load, _g_save = guard.load_state, guard.save_state
GSTATE_SANDBOX = os.path.join(SANDBOX, "guard_state.json")
guard.load_state = lambda path=None: _g_load(GSTATE_SANDBOX)
guard.save_state = lambda state, path=None: _g_save(state, GSTATE_SANDBOX)

STATUS = auto.STATUS_FILE
GSTATE = GSTATE_SANDBOX
BAK = os.path.join(SANDBOX, "bak")
os.makedirs(BAK, exist_ok=True)

# 真实文件快照，收尾用来证明「一个字节都没被动过」
REAL_LOG = os.path.join(BASE, "auto.log")
REAL_FLAG = os.path.join(BASE, "auto_stop.flag")


def real_fingerprint():
    blob = b""
    if os.path.exists(REAL_LOG):
        with open(REAL_LOG, "rb") as f:
            blob = f.read()
    return (len(blob), hashlib.sha256(blob).hexdigest(),
            os.path.exists(REAL_FLAG))


real_before = real_fingerprint()


def snap(path):
    if os.path.exists(path):
        dst = os.path.join(BAK, os.path.basename(path))
        shutil.copy2(path, dst)
        return dst
    return None


def restore(path, bak):
    try:
        if bak:
            shutil.copy2(bak, path)
        elif os.path.exists(path):
            os.remove(path)
    except Exception as e:
        print("  还原失败 %s: %s" % (path, e))


bak_status = snap(STATUS)
bak_gstate = snap(GSTATE)

calls = {"n": 0}
orig_run_tool = auto.run_tool


def boom(tool, cfg, args, timeout):
    calls["n"] += 1
    raise RuntimeError("模拟：子作业结果里混进编不出来的字符")


def stopper():
    time.sleep(9)
    try:
        with open(auto.STOP_FLAG, "w", encoding="utf-8") as f:
            f.write(str(time.time()))
    except Exception as e:
        print("  写停止标记失败:", e)


print("=" * 60)
print("运行时自测：单轮异常不致死")
print("=" * 60)
before = open(auto.LOG, encoding="utf-8", errors="ignore").read() if os.path.exists(auto.LOG) else ""
n_before = before.count("[异常] 本轮出错")

auto.run_tool = boom
t = threading.Thread(target=stopper, daemon=True)
t.start()
t0 = time.time()
try:
    rc = auto.main(["--no-ui", "--sink-interval", "5"])
except BaseException as e:
    rc = "EXC:%s: %s" % (type(e).__name__, e)
dur = time.time() - t0

after = open(auto.LOG, encoding="utf-8", errors="ignore").read() if os.path.exists(auto.LOG) else ""
n_after = after.count("[异常] 本轮出错")
new_lines = [ln for ln in after[len(before):].splitlines() if ln.strip()]

print("\n结果：")
print("  退出码            :", rc)
print("  run_tool 被调用   :", calls["n"], "次（每次都被桩抛异常）")
print("  「[异常] 本轮出错」:", n_after - n_before, "条")
print("  运行时长          : %.1f 秒" % dur)
print("\n本轮新增日志：")
for ln in new_lines[-12:]:
    print("   ", ln)

st = {}
try:
    st = json.load(open(STATUS, encoding="utf-8"))
except Exception:
    pass
print("\n结束状态 mode =", st.get("mode"), "| last_exit =", repr(st.get("last_exit")))

PASS, FAIL = 0, []


def ck(name, cond, extra=""):
    global PASS
    if cond:
        PASS += 1
        print("  PASS  %s" % name)
    else:
        FAIL.append(name)
        print("  FAIL  %s  %s" % (name, extra))


print()
ck("异常没有打死进程（退出码 0，不是 EXC/Traceback）", rc == 0, str(rc))
ck("确实抛了多次异常（≥2 次，说明循环在继续）", calls["n"] >= 2, calls["n"])
ck("每次都记了「[异常] 本轮出错」", n_after - n_before == calls["n"],
   "%d 条 vs %d 次" % (n_after - n_before, calls["n"]))
ck("没有走到「连续 20 次」的硬退出", "连续 20 次出错" not in after[len(before):])
ck("停止标记仍能正常收尾", "收到停止标记，收尾退出" in after[len(before):])
ck("mode 是「已停止」而不是「异常退出」", st.get("mode") == "已停止", st.get("mode"))
ck("last_exit 为空（没被误判成崩溃）", not (st.get("last_exit") or "").strip(), repr(st.get("last_exit")))
def _autopilot_active():
    """常驻开关是否正在跑——跑着时它会自己写真实 auto.log，指纹断言不适用。"""
    try:
        with open(os.path.join(BASE, "auto_status.json"), encoding="utf-8") as f:
            st = json.load(f)
        if not st.get("running"):
            return False
        pid = int(st.get("pid") or 0)
        if pid <= 0:
            return False
        import ctypes
        k32 = ctypes.WinDLL("kernel32")
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        k32.CloseHandle(h)
        return True
    except Exception:
        return False


if _autopilot_active():
    print("  SKIP  真实 auto.log 指纹（常驻正在写它，属于外部噪声，不是本自测污染）")
else:
    ck("真实 auto.log 一个字节都没被改", real_fingerprint()[:2] == real_before[:2],
       "%s -> %s" % (real_before[:2], real_fingerprint()[:2]))
ck("真实 auto_stop.flag 没被创建/删除", real_fingerprint()[2] == real_before[2],
   "%s -> %s" % (real_before[2], real_fingerprint()[2]))

# 还原环境
auto.run_tool = orig_run_tool
restore(STATUS, bak_status)
restore(GSTATE, bak_gstate)
try:
    if os.path.exists(auto.STOP_FLAG):
        os.remove(auto.STOP_FLAG)
except Exception:
    pass

print("\n" + "=" * 60)
print("通过 %d 项，失败 %d 项" % (PASS, len(FAIL)))
if FAIL:
    for f in FAIL:
        print("  -", f)
print("=" * 60)
sys.exit(1 if FAIL else 0)
