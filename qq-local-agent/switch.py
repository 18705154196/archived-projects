# -*- coding: utf-8 -*-
"""switch -- 一键启停开关（双击 自动收集-开关.cmd 用它）

双击开关：在跑就停，没跑就起，只此一个按钮。
  * 探活  共用 auto.py 的单实例互斥体 + auto_status.json 里的 pid
  * 启动  后台无窗口运行 auto.py；auto.log 是主日志，auto_console.log 存原始输出
  * 停止  写 auto_stop.flag → auto.py 秒级看到，中止正在跑的巡群/收图，
          收尾时把 QQ 窗口还原、关掉误弹的播放器；30 秒没退干净才按 pid 强杀

命令行（远程或测试用，不影响双击的用法）：
  python switch.py            切换
  python switch.py start      只启动
  python switch.py stop       只停止
  python switch.py status     只看状态，什么也不动
"""
import argparse
import ctypes
import json
import os
import subprocess
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
sys.path.insert(0, BASE)
import procutil  # noqa: E402  子进程静默（本机没有系统级 python，也要保证不闪黑框）
STATUS = os.path.join(BASE, "auto_status.json")
STOP_FLAG = os.path.join(BASE, "auto_stop.flag")
AUTO = os.path.join(BASE, "auto.py")
LOG = os.path.join(BASE, "auto.log")
CONSOLE_LOG = os.path.join(BASE, "auto_console.log")
MUTEX_NAME = "Local\\qq_local_agent_serve_v1"

ERROR_ALREADY_EXISTS = 183
STILL_ACTIVE = 259
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_TERMINATE = 0x0001
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
# 若父进程在 job object 里（终端/沙箱会话结束会连带清理子进程），加这个才能真正脱离。
# job 不允许 breakaway 时 CreateProcess 会报 ERROR_ACCESS_DENIED，退回普通方式即可。
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

START_TIMEOUT = 15
STOP_TIMEOUT = 45
CONSOLE_LIMIT = 256 * 1024


# ============================================================ 底层探针

def _k32():
    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    dll.CreateMutexW.restype = ctypes.c_void_p
    dll.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    dll.OpenProcess.restype = ctypes.c_void_p
    dll.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    dll.CloseHandle.argtypes = [ctypes.c_void_p]
    return dll


def mutex_taken(name=MUTEX_NAME):
    """那把锁被占着吗？auto.py 与 serve.py 共用这把锁，所以「被占」= 有常驻在跑。

    只查询不持有：CreateMutexW(initial owner=0) 后马上 CloseHandle。
    """
    try:
        k32 = _k32()
        h = k32.CreateMutexW(None, 0, name)
        err = ctypes.get_last_error()
        if not h:
            return False
        k32.CloseHandle(ctypes.c_void_p(h))
        return err == ERROR_ALREADY_EXISTS
    except Exception:
        return False


def pid_alive(pid):
    """OpenProcess 探活。绝不用 os.kill(pid, 0) —— 在 Windows 上它会 TerminateProcess。"""
    if not pid:
        return False
    try:
        k32 = _k32()
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        code = ctypes.c_ulong(0)
        ok = k32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code))
        k32.CloseHandle(ctypes.c_void_p(h))
        return bool(ok) and code.value == STILL_ACTIVE
    except Exception:
        return False


def force_kill(pid):
    try:
        k32 = _k32()
        h = k32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
        if not h:
            return False
        ok = k32.TerminateProcess(ctypes.c_void_p(h), 1)
        k32.CloseHandle(ctypes.c_void_p(h))
        return bool(ok)
    except Exception:
        return False


# ============================================================ 状态

def read_status():
    try:
        with open(STATUS, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def fmt_dur(sec):
    sec = int(max(0, sec))
    if sec < 60:
        return "%d 秒" % sec
    if sec < 3600:
        return "%d 分钟" % (sec // 60)
    return "%d 小时 %d 分钟" % (sec // 3600, (sec % 3600) // 60)


def snapshot():
    """一眼判断现在是「谁」在跑。"""
    st = read_status() or {}
    pid = int(st.get("pid") or 0)
    alive = pid_alive(pid)
    taken = mutex_taken()
    st_alive = bool(st.get("running")) and alive and (
        time.time() - int(st.get("stamp") or 0) < 600)
    if alive and (taken or st_alive):
        who = "auto"
    elif taken and not alive:
        who = "other"          # 锁被占但没有活着的 auto 进程 = 旧版 serve.py
    else:
        who = ""
    return {"st": st, "pid": pid, "alive": alive, "taken": taken, "who": who}


def print_snapshot(snap, title="QQ 自动收集"):
    st = snap["st"]
    print("-" * 60)
    print(" %s" % title)
    print("-" * 60)
    if snap["who"] == "auto":
        up = time.time() - int(st.get("started") or time.time())
        print(" 状态     : 正在运行（已跑 %s）" % fmt_dur(up))
        print(" 进程     : pid %s" % snap["pid"])
        print(" 本地归集 : %s 轮，累计新增 %s 个文件"
              % (st.get("rounds", 0), st.get("new", 0)))
        print(" 界面作业 : 收图/巡群共 %s 次，让路 %s 次"
              % (st.get("ui_runs", 0), st.get("skipped", 0)))
        nxt = int(st.get("next_ui") or 0)
        if nxt:
            wait = nxt - time.time()
            print(" 下次动QQ : %s" % ("已到期，等你静止" if wait <= 0
                                      else "约 %s后" % fmt_dur(wait)))
        print(" 当前动作 : %s" % (st.get("mode") or "?"))
        note = (st.get("note") or "").strip()
        if note:
            print(" 最近提示 : %s" % note[:70])
        stamp = int(st.get("stamp") or 0)
        print(" 心跳     : %s前" % fmt_dur(time.time() - stamp))
    elif snap["who"] == "other":
        print(" 状态     : 锁被别的常驻占着（多半是以前开的「开始自动归集」窗口）")
        print(" 建议     : 去那个黑窗口按 Ctrl+C 关掉，再用本开关启动")
    else:
        print(" 状态     : 已停止（没有在跑）")
        if st and st.get("rounds"):
            print(" 上次统计 : 归集 %s 轮 / 累计新增 %s 个 / 界面作业 %s 次"
                  % (st.get("rounds", 0), st.get("new", 0), st.get("ui_runs", 0)))
            stop_at = int(st.get("stamp") or 0)
            if stop_at:
                print(" 停在     : %s" % time.strftime("%m-%d %H:%M", time.localtime(stop_at)))
        # ★ 2026-11-16：它自己崩掉时，以前这里和「你按了停止」长得一模一样，
        #   用户只会看到「QQ 突然跑回主屏」，根本不知道是程序死了。现在把原因摊开。
        last_exit = (st.get("last_exit") or "").strip()
        if last_exit:
            print(" 上次退出 : ★异常（不是你自己关的）—— %s" % last_exit[:90])
            print(" 怎么办   : 再双击开关即可重开；反复出现就把 auto.log 末尾 20 行发我")
    print(" 输出目录 : %s" % os.path.join(BASE, "output"))
    print(" 主日志   : %s" % LOG)
    _vl = qq_visibility_line()
    if _vl:
        print(_vl)
    print("-" * 60)


def qq_visibility_line():
    """一行说清「QQ 现在看得见吗」。

    这是用户「关掉开关却找不到 QQ」时的第一现场，所以在 status 里常驻一行。
    只读：不改任何窗口状态。
    """
    try:
        import vdisplay
        ms = vdisplay.monitors()
        if len(ms) <= 1:
            return None
        prim = next((m for m in ms if m["primary"]), None)
        if not prim:
            return None
        wins = vdisplay.qq_windows()
        if not wins:
            return " QQ 窗口  : 没有可见窗口（大概在托盘里，点一下托盘图标）"
        out = [h for h in wins if not vdisplay.center_in(h, prim["rect"])]
        if out:
            return (" QQ 窗口  : ★%d 个在藏身屏上（你看不见）；"
                    "双击 启动QQ-无障碍.cmd 会自动拉回主屏" % len(out))
        return " QQ 窗口  : 在主屏，看得见"
    except Exception:
        return None


def tail_console(n=8):
    try:
        with open(CONSOLE_LOG, "r", encoding="utf-8", errors="ignore") as f:
            lines = [l.rstrip() for l in f if l.strip()]
        return lines[-n:]
    except Exception:
        return []


# ============================================================ 启动 / 停止

def _trim_console():
    try:
        if os.path.exists(CONSOLE_LOG) and os.path.getsize(CONSOLE_LOG) > CONSOLE_LIMIT:
            os.replace(CONSOLE_LOG, CONSOLE_LOG + ".1")
    except Exception:
        pass


def spawn(fh):
    """后台起 auto.py。先试着从 job 里脱离，不行再退回普通 DETACHED。"""
    argv = [PY, "-u", AUTO]
    base = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    last = None
    for flags in (base | CREATE_BREAKAWAY_FROM_JOB, base):
        try:
            return subprocess.Popen(
                argv, cwd=BASE, stdin=subprocess.DEVNULL,
                stdout=fh, stderr=subprocess.STDOUT,
                close_fds=True,
                creationflags=flags, startupinfo=procutil.STARTUPINFO_HIDDEN())
        except OSError as e:
            last = e
    raise last


def start():
    print("[启动] 正在拉起后台自动收集 ...")
    _trim_console()
    try:
        fh = open(CONSOLE_LOG, "ab")
    except Exception:
        fh = subprocess.DEVNULL
    try:
        p = spawn(fh)
    except Exception as e:
        print("[失败] 起不来：%s" % e)
        return 2
    finally:
        try:
            fh.close()
        except Exception:
            pass

    t0 = time.time()
    confirmed = False
    while time.time() - t0 < START_TIMEOUT:
        time.sleep(0.3)
        if p.poll() is not None:
            break
        st = read_status() or {}
        if int(st.get("pid") or 0) == p.pid and int(st.get("stamp") or 0) >= int(t0) + 1:
            confirmed = True
            break

    if confirmed and pid_alive(p.pid):
        print("[已启动] pid %s，后台运行中（这个窗口现在就可以关掉）" % p.pid)
        print("         它每 20 秒收一次本地缓存的图/视频/语音，")
        print("         每 15 分钟挑空闲时点开转发卡片和群里的视频，")
        print("         每 30 分钟展开转发把新 QQ 的链接并进链接库。")
        print("         开关开着 QQ 就一直在藏身屏上（不管你在不在、有没有在收集）。")
        print("         想看 QQ 就再双击一次这个开关关掉，会自动归位主屏；看完再点开。")
        print("         你动过键鼠时只做本地归集，离开 5 分钟后才点群聊、收视频、提链接。")
        print("         连续离开满 2 小时（夜里下班后）进入深度抓取：会自动往上翻页，")
        print("         把更早的历史转发卡片翻出来再提链接（全程在藏身屏，你看不到）。")
        print("         只处理最近 3 天有新消息的群：已解散、已被移出、沉寂群和系统号")
        print("         一律跳过，不再每天白点一遍。")
        print("         每天轮数按你当天实际离开时长动态给，离开越久干得越多，")
        print("         白天再离开也能接着干，不会因「凌晨跑满」而停。")
        print("         要停就再双击一次这个开关。")
        # 只有真的有藏身屏才说这句，单屏机器上说了等于误导。
        try:
            import vdisplay as _vd
            if _vd.choose(_vd.monitors()) is not None:
                print("         开关开着期间，QQ 会一直待在那块你看不见的屏上；")
                print("         关掉的时候才全部挪回主屏。")
        except Exception:
            pass
        return 0

    # 后台没起来（典型原因：被当前终端/沙箱会话连带清理，或启动即报错）。
    # 不再让你对着一个「失败」发呆 —— 直接在这个窗口前台跑，关窗口即停。
    print("[提示] 后台进程没能独立存活（退出码 %s）" % p.poll())
    tail = tail_console()
    if tail:
        print("       它的最后几行输出：")
        for line in tail[-6:]:
            print("       " + line[:150])
    print("[改为前台] 就在这个窗口里跑：日志会一直往下滚，")
    print("           关掉窗口或按 Ctrl+C 就是停止（会先把 QQ 窗口还原）。")
    print("-" * 60)
    sys.stdout.flush()
    try:
        return subprocess.call([PY, "-u", AUTO], cwd=BASE)
    except KeyboardInterrupt:
        return 0


def ensure_home(tag="[归位]"):
    """停止之后兜底把 QQ 拉回主屏。

    正常情况下 auto.py 退出时自己会归位；但它要是被强杀、或上次是断电结束的，
    就没机会跑 finally。这里是第二道：用户最不希望看到的就是
    「关掉自动收集，QQ 反而不见了」。
    """
    try:
        import vdisplay
        if vdisplay.choose(vdisplay.monitors()) is None:
            return 0
        moved, outside, fails = vdisplay.home_all()
        if outside:
            print("%s 屏幕外 %d 个 QQ 窗口，已挪回主屏 %d 个" % (tag, outside, moved))
        return moved
    except Exception:
        return 0


def stop(snap):
    rc = _stop_wait(snap)
    ensure_home()
    return rc


def _stop_wait(snap):
    pid = snap["pid"] if snap["who"] == "auto" else 0
    print("[停止] 通知它收尾（会把 QQ 窗口还原、关掉误弹的播放器）...")
    try:
        with open(STOP_FLAG, "w", encoding="utf-8") as f:
            f.write(str(time.time()))
    except Exception as e:
        print("[失败] 写不了停止标记：%s" % e)
        return 2

    t0 = time.time()
    while time.time() - t0 < STOP_TIMEOUT:
        if pid and not pid_alive(pid):
            print("[已停止] 用时 %s，干净退出" % fmt_dur(time.time() - t0))
            return 0
        if not pid and not mutex_taken():
            print("[已停止] 用时 %s" % fmt_dur(time.time() - t0))
            return 0
        time.sleep(0.4)

    if pid and force_kill(pid):
        print("[已停止] 等了 %s 还没退，已按 pid 强制结束（%s）"
              % (fmt_dur(time.time() - t0), pid))
        print("         下次启动会自动清掉残留的停止标记。")
        return 0
    print("[未停止] 等了 %s 还没退，也没权限强杀（pid %s）" % (fmt_dur(time.time() - t0), pid or "?"))
    print("         去任务管理器结束那个 python 进程，或重启电脑。")
    return 3


# ============================================================ 入口

def main(argv=None):
    # 这个窗口的代码页是 936；状态行里有群名/路径时不许因为编码抛异常。
    procutil.harden_stdio()
    ap = argparse.ArgumentParser(description="QQ 自动收集 启停开关")
    ap.add_argument("action", nargs="?", default="toggle",
                    choices=["toggle", "start", "stop", "status"])
    args = ap.parse_args(argv)

    snap = snapshot()
    print_snapshot(snap, "QQ 自动收集 - 开关")
    act = args.action

    if act == "status":
        return 0

    if act == "toggle":
        act = "stop" if snap["who"] == "auto" else "start"

    if act == "start":
        if snap["who"] == "auto":
            print("[已在运行] pid %s —— 什么也不用做，要停就再双击一次。" % snap["pid"])
            return 0
        if snap["who"] == "other":
            print("[拒绝] 旧版常驻归集还占着，两套一起跑会互相踩游标。")
            print("       去那个黑窗口按 Ctrl+C，再回来双击本开关。")
            return 3
        return start()

    # stop
    if snap["who"] == "other":
        print("[拒绝] 占着锁的是旧版常驻归集，它不认停止标记。")
        print("       去那个黑窗口按 Ctrl+C 关掉即可。")
        return 3
    if snap["who"] != "auto":
        # 可能是强杀后留下的假运行状态，顺手清掉标记，免得下次启动被它挡
        try:
            if os.path.exists(STOP_FLAG):
                os.remove(STOP_FLAG)
        except OSError:
            pass
        print("[无需停止] 本来就没有在跑。")
        return 0
    return stop(snap)


if __name__ == "__main__":
    sys.exit(main())
