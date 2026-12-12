# -*- coding: utf-8 -*-
"""启动器纯函数离线自测：不启动 QQ、不碰进程、不联网。"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import launch_qq_accessible as L  # noqa: E402

PASS = 0
FAIL = 0


def check(name, got, want):
    global PASS, FAIL
    if got == want:
        PASS += 1
    else:
        FAIL += 1
        print("  [FAIL] %s: got=%r want=%r" % (name, got, want))


QQ = L.QQ_EXE
OLD = r"F:\Program Files (x86)\Tencent\QQ\Bin\QQ.exe"
main_plain = {"pid": 10, "exe": QQ, "cmd": '"%s"' % QQ}
main_flag = {"pid": 11, "exe": QQ, "cmd": '"%s" %s' % (QQ, L.FLAG)}
shell = {"pid": 9332, "exe": OLD,
         "cmd": '"%s" /hosthwnd=131860 /hostname=QQ_IPC_X' % OLD}

check("QQNT 主进程识别", L.is_qqnt_main(main_plain), True)
check("带开关主进程识别", L.is_qqnt_main(main_flag), True)
check("老版壳不是主进程", L.is_qqnt_main(shell), False)
check("老版壳判为 IPC 残留", L.is_stale_shell(shell), True)
check("主进程不判为残留", L.is_stale_shell(main_flag), False)
check("renderer 不判为残留",
      L.is_stale_shell({"pid": 3, "exe": QQ, "cmd": '"%s" --type=renderer' % QQ}), False)

flags = L.spawn_attempts()
check("兜底顺序共 3 级", len(flags), 3)
check("首选含脱离控制台", bool(flags[0] & L.DETACHED_PROCESS), True)
check("首选含新进程组", bool(flags[0] & L.CREATE_NEW_PROCESS_GROUP), True)
check("首选含脱离 Job", bool(flags[0] & L.CREATE_BREAKAWAY_FROM_JOB), True)
check("末级为 0 兜底", flags[-1], 0)

s = L.snapshot([main_plain, main_flag, shell])
check("snapshot 主进程 PID", s["qqnt_pids"], [10, 11])
check("snapshot 带开关 PID", s["flag_pids"], [11])
check("snapshot IPC 壳 PID", s["stale_shell_pids"], [9332])
check("snapshot 空输入", L.snapshot([]),
      {"qqnt_pids": [], "flag_pids": [], "stale_shell_pids": []})


def tl(*items):
    return [{"qqnt_pids": a, "flag_pids": b, "stale_shell_pids": c, "t": i}
            for i, (a, b, c) in enumerate(items)]


check("verdict 空时间线", L.verdict([]), "NO_SAMPLE")
check("verdict 成功", L.verdict(tl(([11], [11], []), ([11], [11], []))), "OK")
check("verdict 起来又退出",
      L.verdict(tl(([11], [11], []), ([], [], []))), "STARTED_THEN_EXITED")
check("verdict 从未起来",
      L.verdict(tl(([], [], [9332]), ([], [], [9332]))), "NEVER_STARTED")
check("verdict 缺开关",
      L.verdict(tl(([10], [], []), ([10], [], []))), "FLAG_MISSING")

seq = [[main_flag, shell], [main_flag, shell], [main_flag, shell]]
it = iter(seq)
observed = L.observe(seconds=3, interval=0, poll=lambda: next(it, []))
check("observe 采样次数", len(observed), 3)
check("observe 最后一帧带开关", observed[-1]["flag_pids"], [11])
check("observe 注入 poll 结论", L.verdict(observed), "OK")

# 进程查询不能依赖 PATH（本机系统 PATH 里连真 python 都没有）
check("PowerShell 用绝对路径", os.path.isabs(L.powershell_exe()), True)
check("PowerShell 绝对路径存在", os.path.isfile(L.powershell_exe()), True)
_src = open(os.path.join(BASE, "launch_qq_accessible.py"), encoding="utf-8").read()
check("支持 --no-spawn 链路自检", '"--no-spawn"' in _src, True)
check("no-spawn 分支写在 spawn 之前",
      _src.find("if args.no_spawn") < _src.find("proc, flags = spawn("), True)
check("no-spawn 分支确实存在", "if args.no_spawn" in _src, True)

# --- 归位：启动后不能把登录窗口留在看不见的屏上（11-16 用户提出）---
check("启动器有归位函数", callable(getattr(L, "bring_home", None)), True)
check("verdict 之后归位", _src.rfind("bring_home()") > _src.find("result = verdict("), True)
check("已在运行时也归位（用户多半就是因为看不到才来点）",
      _src.find("bring_home()") < _src.find("REFUSE"), True)
check("归位不调用 ShowWindow（11-13 红线）", "ShowWindow(" not in _src, True)
# vdisplay 不可用时必须静默返回 0：启动器不能因为归位失败而起不来
_old_vd = sys.modules.get("vdisplay")
try:
    sys.modules["vdisplay"] = None      # 让 import vdisplay 直接失败
    _msgs = []
    check("vdisplay 不可用时 bring_home 静默返回 0",
          L.bring_home(tries=1, log=_msgs.append), 0)
    check("并且给出可读提示", bool(_msgs) and "跳过" in _msgs[0], True)
finally:
    if _old_vd is None:
        sys.modules.pop("vdisplay", None)
    else:
        sys.modules["vdisplay"] = _old_vd

print("selftest_launch: %d passed, %d failed" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
