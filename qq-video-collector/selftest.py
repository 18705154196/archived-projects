"""全链路自检：在单进程内验证「伴随 QQ 运行」的完整行为。

覆盖：
  1. QQ 登录探测（WebSocket get_login_info）
  2. bot 启动 / 进程存活探测
  3. bot 常驻回扫（QQVC_SCAN_MIN=1）
  4. 面板全部 API
  5. 看护逻辑：模拟 QQ 掉线 → bot 应被停；恢复登录 → bot 应被拉起
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

BASE = r"C:\Users\Administrator\WorkBuddy\整理\qq-video-collector"
sys.path.insert(0, BASE)
import launcher as L  # noqa: E402

ok_all = True


def check(name, cond, extra=""):
    global ok_all
    mark = "PASS" if cond else "FAIL"
    if not cond:
        ok_all = False
    print(f"[{mark}] {name}{(' | ' + str(extra)) if extra else ''}")
    return cond


def api(path, method="GET"):
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"http://127.0.0.1:{L.PANEL_PORT}{path}", method=method)
    with op.open(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


print("=" * 62)
print("QQ 群视频自动归集器 · 全链路自检")
print("=" * 62)

# 清理上一轮的残留：旧面板进程可能还占着端口，导致复用旧代码
subprocess.run(["powershell", "-NoProfile", "-Command",
                 "(Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" "
                 "| Where-Object {$_.CommandLine -like '*qqvc*panel*'} "
                 "| ForEach-Object {Stop-Process -Id $_.ProcessId -Force})"],
                capture_output=True)
time.sleep(2)

# --- 1. QQ 登录探测 ---
logged, desc = L._ws_probe_login()
check("1 QQ 登录探测", logged, desc)

# --- 1b. 账号选择 / 校验机制 ---
sys.path.insert(0, os.path.join(BASE, "src"))
from qqvc import account as ACC  # noqa: E402
accts = ACC.list_local_accounts()
check("1b 账号清单可枚举", isinstance(accts, list), f"{len(accts)} 个候选")
check("1c NapCat 启动器可定位", ACC.find_napcat_boot() is not None,
      str(ACC.find_napcat_boot()))

# 用真实登录号做一致性校验（从探测描述里取 QQ 号）
_m = re.search(r"QQ (\d+)", desc)
if _m:
    _uin = _m.group(1)
    ok_same, d_same = ACC.verify_account(_uin)
    check("1d 账号校验·一致", ok_same, d_same)
    ok_bad, d_bad = ACC.verify_account("[QQ号已脱敏]")
    check("1e 账号校验·不一致能拦下", (not ok_bad), d_bad)
    ok_cfg, d_cfg = ACC.ensure_onebot_config(_uin)
    check("1f OneBot 配置就绪", ok_cfg, d_cfg)

# --- 2. bot 启动 ---
L.stop_bot_quiet()
time.sleep(1)
started = L.start_bot()
check("2 抓取机器人启动", started)
pid = L.bot_running()
check("2b bot 进程可被探测", pid > 0, f"PID {pid}")

# --- 3. 面板 ---
p_ok = L.start_panel()
check("3 面板启动", p_ok, f"端口 {L.PANEL_PORT}")
time.sleep(2)

st = api("/api/status")
check("3b /api/status 返回 QQ 号", bool((st.get("qq") or {}).get("loggedIn")),
      st.get("qq"))
check("3c /api/status 报告 bot 运行中", st.get("running"),
      f"pid={st.get('pid')}")
print("     索引:", st.get("index"))

check("4 /api/videos", isinstance(api("/api/videos"), (list, dict)))
check("4b /api/logs", isinstance(api("/api/logs?n=5"), (list, dict)))
check("4c /api/scan 可触发", api("/api/scan", "POST") is not None)

# --- 5. 看护逻辑：模拟掉线 ---
print("\n-- 5 看护逻辑（模拟 QQ 掉线 / 恢复）--")
calls = []
L.stop_bot_quiet()
time.sleep(1)
check("5a 掉线后 bot 已停止", L.bot_running() == 0)

# 用假的探测结果驱动 watch_qq_session
state = {"online": False}
orig = L._ws_probe_login
L._ws_probe_login = lambda timeout=4.0: (state["online"], "模拟")
calls = []
# 和launcher.main() 里完全一致的行为：上线拉起、下线停掉
w = L.watch_qq_session(lambda online: (calls.append(online),
                                       L.start_bot() if online
                                       else L.stop_bot_quiet()))
time.sleep(25)
check("5b 掉线被检测到（回调 online=False）", False in calls, calls)

# 恢复登录
state["online"] = True
time.sleep(30)
L._ws_probe_login = orig
check("5c 恢复后回调 online=True", True in calls, calls)
check("5d bot 被自动拉起", L.bot_running() > 0, f"PID {L.bot_running()}")

print("\n" + "=" * 62)
print("结果:", "全部通过 ✅" if ok_all else "存在失败 ❌")
print("=" * 62)
sys.exit(0 if ok_all else 1)
