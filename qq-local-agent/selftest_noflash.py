# -*- coding: utf-8 -*-
"""selftest_noflash -- 子进程不闪窗回归（2026-11-16 用户反馈「桌面时不时闪一下代码框」）。

三组检查，全部离线、不启动 QQ、不点窗口：

  1) procutil.hidden() 本身：必须带 CREATE_NO_WINDOW + SW_HIDE
  2) 静态扫描：根目录所有运行期 .py 里的 subprocess.run/Popen/call，
     要么走 procutil.hidden()，要么显式 CREATE_NO_WINDOW / DETACHED_PROCESS。
     只放行一处已知例外：run.py 里给人在控制台看输出的那句（子进程会挂到
     用户自己的控制台，不会新建窗口）。
  3) 活体对照：QQ 在跑时，比「ctypes 零子进程查询」与「powershell CIM」的
     pid 集合与命令行是否逐条一致（不一致就不许用 fast 通道）。
"""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import os
import re
import subprocess
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import procutil as P  # noqa: E402
import check_env as C  # noqa: E402

PASS = 0
FAIL = []

SPAWN_RE = re.compile(r"subprocess\.(?:run|Popen|call)\s*\(")
QUIET_MARKS = ("hidden()", "STARTUPINFO_HIDDEN()", "CREATE_NO_WINDOW",
               "DETACHED_PROCESS", "detached()")
# 两处「故意可见 / 天然无窗口」的例外，逐条写清理由，不许默默放行：
#  1) run.py 里给人实时看输出的那句：子进程挂到用户自己的控制台，不新建窗口。
#  2) switch.py 的前台退化模式：后台起不来时就在这个窗口里跑，本来就要看得见。
#  3) launch_qq_accessible 起的是 QQ.exe —— GUI 子系统程序，没有控制台窗口；
#     且它的 creationflags 首选 DETACHED_PROCESS，退到 0 也不会有黑框。
ALLOW = {
    ("run.py", "subprocess.run([PY] + argv, cwd=BASE)"),
    ("switch.py", 'subprocess.call([PY, "-u", AUTO], cwd=BASE)'),
    ("launch_qq_accessible.py", "subprocess.Popen(argv, cwd=cwd, close_fds=True"),
}


def check(cond, label):
    global PASS
    if cond:
        PASS += 1
    else:
        FAIL.append(label)
    return bool(cond)


def call_text(src, start):
    """从 start 处的 '(' 起做括号配对，返回整段调用文本（跳过字符串里的括号）。"""
    i = src.index("(", start)
    depth, j, quote = 0, i, None
    while j < len(src):
        ch = src[j]
        if quote:
            if ch == "\\":
                j += 2
                continue
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return src[start:j + 1]
        j += 1
    return src[start:]


def group1_hidden():
    kw = P.hidden()
    check(kw.get("creationflags") == 0x08000000, "hidden() 带 CREATE_NO_WINDOW")
    si = kw.get("startupinfo")
    check(si is not None and bool(si.dwFlags & subprocess.STARTF_USESHOWWINDOW),
          "hidden() 带 STARTF_USESHOWWINDOW")
    check(si is not None and int(si.wShowWindow) == 0, "hidden() 起始 show=SW_HIDE")
    check(P.is_quiet(kw), "is_quiet 认得自己出的参数")
    check(not P.is_quiet({}), "is_quiet 对裸参数返回 False")
    check(P.is_quiet({"creationflags": 0x00000008}), "DETACHED_PROCESS 也算静默")
    check(P.is_quiet(P.hidden(cwd=BASE)), "hidden() 可透传额外参数")


def group2_static():
    files = sorted(f for f in os.listdir(BASE) if f.endswith(".py"))
    check("procutil.py" in files, "procutil.py 在根目录")
    n_calls = 0
    for fn in files:
        if fn == "procutil.py":          # 它自己就是产参数的地方
            continue
        src = open(os.path.join(BASE, fn), encoding="utf-8", errors="ignore").read()
        for m in SPAWN_RE.finditer(src):
            n_calls += 1
            text = call_text(src, m.start())
            line = src[:m.start()].count("\n") + 1
            if any(k in text for k in QUIET_MARKS):
                check(True, "%s:%d 静默" % (fn, line))
                continue
            norm = re.sub(r"\s+", " ", text)
            if any(fn == a[0] and a[1] in norm for a in ALLOW):
                check(True, "%s:%d 已知例外（人在控制台看输出）" % (fn, line))
                continue
            check(False, "%s:%d 子进程没加静默参数：%s" % (fn, line, norm[:70]))
    check(n_calls >= 5, "扫到至少 5 处子进程调用（实际 %d）" % n_calls)
    # 反向：确认三处关键调用确实改到了
    for fn, needle in (("check_env.py", "**_pu.hidden()"),
                       ("auto.py", "**_pu.hidden()"),
                       ("group_hunt.py", "**_pu.hidden()")):
        src = open(os.path.join(BASE, fn), encoding="utf-8", errors="ignore").read()
        check(needle in src, fn + " 已改用 procutil.hidden()")


def group3_live():
    t0 = time.time()
    fast, e1 = C.qq_processes_fast()
    ms = (time.time() - t0) * 1000
    check(not e1, "fast 查询无错误：%r" % (e1 or "",))
    check(ms < 200, "fast 查询够快（%.1f ms）" % ms)
    if not fast:
        print("  （QQ 没在跑，跳过 CIM 对照，只验链路）")
        cim, e2 = C.qq_processes_cim()
        check(not cim, "QQ 没在跑时 CIM 也为空")
        return
    cim, e2 = C.qq_processes_cim()
    check(not e2, "CIM 查询无错误：%r" % (e2 or "",))
    fp = {r["pid"] for r in fast}
    cp = {int(r["pid"]) for r in cim}
    check(fp == cp, "pid 集合一致（fast %d / cim %d）" % (len(fp), len(cp)))
    ok = True
    for f in fast:
        hit = [c for c in cim if int(c["pid"]) == f["pid"]]
        if not hit or (hit[0]["cmd"] or "").strip() != (f["cmd"] or "").strip():
            ok = False
            print("  命令行不一致 pid=%s\n    fast=%r\n    cim =%r"
                  % (f["pid"], f["cmd"], hit[0]["cmd"] if hit else None))
    check(ok, "命令行逐条一致")
    main = [r for r in fast if "--type=" not in r["cmd"] and "/hosthwnd=" not in r["cmd"]]
    check(len(main) >= 1, "能认出 QQNT 主进程（%d 个）" % len(main))
    check(all(bool(r["exe"]) for r in fast), "每条都拿到 exe 路径")


def main():
    print("== 第 1 组：procutil 参数 ==")
    group1_hidden()
    print("== 第 2 组：全项目子进程静默 ==")
    group2_static()
    print("== 第 3 组：零子进程查询 vs CIM ==")
    group3_live()
    total = PASS + len(FAIL)
    print("selftest_noflash: %d/%d PASS" % (PASS, total))
    for f in FAIL:
        print("  FAIL:", f)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
