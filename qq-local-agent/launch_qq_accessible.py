# -*- coding: utf-8 -*-
"""launch_qq_accessible -- 用无障碍开关启动官方 QQ，并**确认它真的活着**。

2026-11-14 23:30 故障复盘（用户：双击后黑框一闪、按任意键没有任何 QQ 界面）：
  QQ 侧日志证明启动确实发生过 ——
    CompatibilityCheck.log 23:30:55 `checkandrepair F:\\Program Files\\QQ.exe`
    updater.log            23:30:56 `setLauncherCounts suc 0`
    versions/setting.json  23:30:56 写成 {"launcherCounts": 0}
    Partitions/qqnt_<UIN> 的 Cache / Session Storage 同期被写入
  但此后没有任何 QQNT 主进程留下。两个可修原因：
    1) 旧实现 Popen 继承父控制台：用户关掉 cmd 黑框时，QQ 可能收到
       CTRL_CLOSE_EVENT 被连带结束。改为 DETACHED_PROCESS + CREATE_NEW_PROCESS_GROUP
       （并尝试 CREATE_BREAKAWAY_FROM_JOB），stdio 全部 DEVNULL。
    2) QQNT 单实例 IPC 可能被 11-10 起就残留的孤儿兼容壳
       `F:\\Program Files (x86)\\Tencent\\QQ\\Bin\\QQ.exe /hosthwnd=... /hostname=QQ_IPC_...`
       占着，新实例把「唤起」请求转过去后自己退出。启动器现在单独报告它，
       并支持 --drop-stale-ipc 精确结束这类进程（只按精确 PID，绝不批量杀）。

红线不变：绝不代用户退出/登录 QQ、不注入、不改 QQ 数据目录、不碰 NapCat、
不加载 UIA、不做窗口消息。本脚本只读进程命令行 + 只读枚举窗口。
"""
import argparse
import json
import os
import subprocess
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
QQ_EXE = r"F:\Program Files\QQ.exe"
FLAG = "--force-renderer-accessibility"
LOG_PATH = os.path.join(BASE, "launch.log")

try:  # 子进程静默参数（本机的 powershell 也是控制台程序，不加会闪一下黑框）
    import procutil as _pu
except Exception:  # pragma: no cover
    class _pu(object):
        @staticmethod
        def hidden(**kw):
            kw["creationflags"] = 0x08000000
            return kw

# Windows 进程创建标志：脱离控制台 / 新进程组 / 尝试脱离 Job
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def powershell_exe():
    """纯函数：优先用绝对路径，绝不依赖系统 PATH 里能解析到 powershell。"""
    p = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32",
                     "WindowsPowerShell", "v1.0", "powershell.exe")
    return p if os.path.isfile(p) else "powershell"


def ps(cmd, timeout=25):
    try:
        r = subprocess.run([powershell_exe(), "-NoProfile", "-Command", cmd],
                           capture_output=True, text=True, timeout=timeout,
                           errors="ignore", **_pu.hidden())
        return (r.stdout or "").strip()
    except Exception as e:
        print("[错误] PowerShell 查询失败:", e)
        return ""


def running_main_qq():
    q = ("Get-CimInstance Win32_Process -Filter \"Name='QQ.exe'\" | "
         "Where-Object { $_.CommandLine -notlike '*--type=*' } | "
         "ForEach-Object { \"$($_.ProcessId)|$($_.ExecutablePath)|$($_.CommandLine)\" }")
    out = ps(q)
    rows = []
    for line in out.splitlines():
        parts = line.split("|", 2)
        if len(parts) >= 3 and parts[0].strip().isdigit():
            rows.append({"pid": int(parts[0].strip()), "exe": parts[1].strip(),
                         "cmd": parts[2].strip()})
    return rows


def is_qqnt_main(row):
    """只把 F:\\Program Files\\QQ.exe 当成 QQNT 主进程（纯函数，可离线自测）。"""
    cmd = row.get("cmd") or ""
    exe = row.get("exe") or ""
    if "--type=" in cmd or "/hosthwnd=" in cmd:
        return False
    if exe:
        try:
            if os.path.normcase(os.path.abspath(exe)) == os.path.normcase(os.path.abspath(QQ_EXE)):
                return True
        except Exception:
            pass
    s = cmd.strip()
    return s.startswith('"%s"' % QQ_EXE) or s.startswith(QQ_EXE)


def is_stale_shell(row):
    """纯函数：老版 QQ 的 IPC 兼容壳（带 /hosthwnd=），不是 QQNT 主进程。"""
    return "/hosthwnd=" in (row.get("cmd") or "") and not is_qqnt_main(row)


def spawn_attempts():
    """纯函数：creationflags 兜底顺序。BREAKAWAY 在受限 Job 里会失败，逐级回退。"""
    return [
        DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB,
        DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
        0,
    ]


def spawn(argv, cwd):
    """返回 (Popen, 实际生效的 creationflags)；全部失败时抛出最后一个 OSError。"""
    last = None
    for flags in spawn_attempts():
        try:
            p = subprocess.Popen(argv, cwd=cwd, close_fds=True,
                                 creationflags=flags,
                                 stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
            return p, flags
        except OSError as e:
            last = e
    raise last or OSError("无法启动 QQ")


def snapshot(rows):
    """纯函数：把一次进程采样压成可判定、可写日志的结构。"""
    qqnt = [r for r in rows if is_qqnt_main(r)]
    flagged = [r for r in qqnt if FLAG in (r.get("cmd") or "")]
    return {
        "qqnt_pids": [r["pid"] for r in qqnt],
        "flag_pids": [r["pid"] for r in flagged],
        "stale_shell_pids": [r["pid"] for r in rows if is_stale_shell(r)],
    }


def verdict(timeline):
    """纯函数：由观察时间线给出确定结论，避免「已发起启动」这种假成功。"""
    if not timeline:
        return "NO_SAMPLE"
    last = timeline[-1]
    if last["flag_pids"]:
        return "OK"
    ever_qqnt = any(s["qqnt_pids"] for s in timeline)
    if ever_qqnt and not last["qqnt_pids"]:
        return "STARTED_THEN_EXITED"
    if ever_qqnt:
        return "FLAG_MISSING"
    return "NEVER_STARTED"


def observe(seconds=12, interval=2, poll=None):
    """启动后持续采样，返回时间线。poll 可注入，便于离线自测。"""
    poll = poll or running_main_qq
    timeline = []
    rounds = max(1, int(seconds // max(1, interval)))
    for i in range(rounds):
        s = snapshot(poll())
        s["t"] = round(i * interval, 1)
        timeline.append(s)
        if i + 1 < rounds:
            time.sleep(interval)
    return timeline


def write_log(lines):
    """写 launch.log：黑框关掉后仍能查到这次启动到底发生了什么。"""
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"),
                                   " | ".join(str(x) for x in lines)))
    except OSError:
        pass


def drop_stale_shells(rows):
    """只按精确 PID 结束老版 IPC 兼容壳。绝不按进程名批量结束。"""
    targets = [r for r in rows if is_stale_shell(r)]
    if not targets:
        return 0
    for r in targets:
        pid = int(r["pid"])
        cmd = ("Stop-Process -Id %d -Force -ErrorAction SilentlyContinue" % pid)
        ps(cmd)
        print("[清理] 已结束孤儿 IPC 兼容壳 PID %d（不是 QQNT 主进程、不含登录态）" % pid)
        write_log(["drop_stale_shell", pid])
    return len(targets)


def bring_home(tries=3, gap=2, log=print):
    """把跑到屏幕外的 QQ 窗口拉回主屏；本来就在主屏的不动。

    为什么启动器要管这件事（2026-11-16）：
      自动收集会把 QQ 挪到「藏身屏」（虚拟显示器）上。QQ 自己会记住窗口坐标，
      万一上次是被强杀/断电结束的，下次启动就可能把登录窗口开在看不见的那块屏上，
      用户会以为「QQ 没起来」。所以启动后主动归位一次，把这条不确定性掐掉。

    只做 SetWindowPos，不 ShowWindow、不注入、不发消息。
    """
    try:
        import vdisplay
    except Exception as e:
        log("[归位] 跳过：vdisplay 不可用（%s）" % type(e).__name__)
        return 0
    if vdisplay.choose(vdisplay.monitors()) is None:
        return 0          # 只有一块屏，本来就不可能跑到屏幕外
    for i in range(max(1, tries)):
        try:
            moved, tot, fails = vdisplay.home_all()
        except Exception as e:
            log("[归位] 失败：%s: %s" % (type(e).__name__, e))
            return 0
        if tot:
            log("[归位] 屏幕外 %d 个窗口，已挪回主屏 %d 个" % (tot, moved))
            return moved
        if i + 1 < tries:
            time.sleep(gap)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="带无障碍开关启动官方 QQ 并确认存活")
    ap.add_argument("--wait", type=int, default=12, help="启动后观察秒数，默认 12")
    ap.add_argument("--interval", type=int, default=2, help="采样间隔秒，默认 2")
    ap.add_argument("--drop-stale-ipc", action="store_true",
                    help="按精确 PID 结束残留的老版 IPC 兼容壳（默认不启用）")
    ap.add_argument("--no-spawn", action="store_true",
                    help="只做环境判定与命令预览，绝不启动 QQ（验证 .cmd 链路用）")
    args = ap.parse_args(argv)

    if not os.path.isfile(QQ_EXE):
        print("[错误] 找不到", QQ_EXE)
        write_log(["ERROR", "QQ.exe 不存在"])
        return 2

    rows = running_main_qq()
    qqnt = [r for r in rows if is_qqnt_main(r)]
    shells = [r for r in rows if is_stale_shell(r)]
    write_log(["BEGIN", "qqnt=%d" % len(qqnt), "shells=%d" % len(shells)])

    if qqnt:
        print("[拒绝启动] 已有官方 QQNT 主进程在运行：")
        for r in qqnt[:6]:
            print("   PID", r["pid"], "|", r["cmd"][:110])
        print("\n为避免重复登录（风控最敏感动作），本脚本不会叠加启动第二个实例。")
        if any(FLAG in r["cmd"] for r in qqnt):
            print("[提示] 当前实例已经带了无障碍开关，可直接双击 体检.cmd 看状态。")
        else:
            print("[提示] 当前实例没带开关。正常退出 QQ 后再双击本启动器。")
        # 已经在跑：顺手确认窗口没留在看不见的屏上（用户多半就是因为看不到才来点这个）
        bring_home()
        write_log(["REFUSE", "qqnt_pids", [r["pid"] for r in qqnt]])
        return 1

    if shells:
        print("[提示] 检测到 %d 个残留的老版 IPC 兼容壳（含 /hosthwnd=，父进程可能已退出）："
              % len(shells))
        for r in shells[:4]:
            print("   PID", r["pid"], "|", r["cmd"][:100])
        print("       它可能占着 QQ 的单实例 IPC 通道，导致新实例把请求转发后自己退出。")
    if args.drop_stale_ipc:
        drop_stale_shells(rows)
    elif shells:
        print("       本脚本不擅自结束进程；确认要清理时加 --drop-stale-ipc。")

    if args.no_spawn:
        print("[自检] --no-spawn：只验证 .cmd → Python → 本脚本链路，不启动 QQ、不产生登录尝试。")
        print("[自检] 解释器     : %s" % sys.executable)
        print("[自检] 将要执行   : %s %s" % (QQ_EXE, FLAG))
        print("[自检] QQNT 主进程: %d 个 | IPC 残留壳: %d 个"
              % (len(qqnt), len(shells)))
        print("[自检] 链路正常。真正启动请直接双击 启动QQ-无障碍.cmd（不带本参数）。")
        write_log(["SELFTEST", "no-spawn", "python=%s" % sys.executable])
        return 0

    print("[启动] %s %s" % (QQ_EXE, FLAG))
    try:
        proc, flags = spawn([QQ_EXE, FLAG], os.path.dirname(QQ_EXE))
    except Exception as e:
        print("[错误] 启动失败：%s: %s" % (type(e).__name__, e))
        write_log(["SPAWN_FAIL", type(e).__name__, str(e)[:120]])
        return 3
    print("[启动] 已脱离控制台（creationflags=0x%X，引导进程 PID %d）" % (flags, proc.pid))
    write_log(["SPAWN", "pid=%d" % proc.pid, "flags=0x%X" % flags])

    print("[观察] 持续确认 QQNT 主进程是否真的留下（%d 秒，每 %d 秒采样）..."
          % (args.wait, args.interval))
    timeline = observe(args.wait, args.interval)
    for s in timeline:
        print("   t=%-4s QQNT主进程=%-14s 带开关=%-14s IPC壳=%s"
              % (s["t"], s["qqnt_pids"] or "-", s["flag_pids"] or "-",
                 s["stale_shell_pids"] or "-"))
        write_log(["OBSERVE", "t=%s" % s["t"], "qqnt=%s" % s["qqnt_pids"],
                   "flag=%s" % s["flag_pids"]])

    result = verdict(timeline)
    write_log(["VERDICT", result])
    # 归位放在 verdict 之后：此时 QQ 主窗口通常已经建好，能直接把位置拉回主屏。
    # 这不会影响 verdict 的判定（判定只看进程与命令行）。
    bring_home()
    print("")
    if result == "OK":
        print("[成功] QQNT 主进程已带 --force-renderer-accessibility 持续运行。")
        print("       现在去 QQ 里登录，登录完双击 自动收集-开关.cmd 即可。")
        print("       关闭本黑框不会影响 QQ（已脱离控制台）。")
        return 0
    if result == "STARTED_THEN_EXITED":
        print("[失败] QQ 起来了但又退出了。QQ 侧日志显示启动器做过兼容性检查/更新计数，")
        print("       常见原因：热更新待应用（versions 目录里 9.9.37 已就绪）或 IPC 残留壳。")
    elif result == "FLAG_MISSING":
        print("[失败] QQ 主进程在跑，但没带无障碍开关（参数没传进主进程）。")
    else:
        print("[失败] 观察期内没有出现 QQNT 主进程：QQ.exe 启动后自行退出。")
        print("       QQ 侧证据：CompatibilityCheck.log / updater.log / versions\\setting.json。")
    print("")
    print("下一步（按顺序，只做一次）：")
    print("  1. 关掉本黑框；确认托盘里没有 QQ 图标。")
    print("  2. 再双击 启动QQ-无障碍.cmd（已脱离控制台，这次关黑框不会带走 QQ）。")
    print("  3. 仍不起 → 用 --drop-stale-ipc 精确清掉孤儿 IPC 壳后重试；")
    print("     详细过程已写入 launch.log，可直接查。")
    return 4


if __name__ == "__main__":
    import procutil as _pu          # 输出编码兜底：启动失败信息里带路径时不许崩
    _pu.harden_stdio()
    sys.exit(main())
