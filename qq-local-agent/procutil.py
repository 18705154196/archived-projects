# -*- coding: utf-8 -*-
"""procutil -- 子进程静默启动（不闪控制台窗口）。

2026-11-16 用户反馈「桌面时不时一闪而过出现跑的代码框」。

根因：本机 python.exe / powershell.exe 都是**控制台程序**。父进程自己没有控制台时
（`switch.py` 用 DETACHED_PROCESS 起的 auto.py 就是这种情况），子进程会新建一个
控制台窗口 —— 哪怕它的 stdout 已经重定向到管道、根本没人需要看这个窗口。
auto.py 每 30 秒查一次 QQ 进程（`check_env.qq_processes` → powershell），
于是桌面上每 30 秒闪一次黑框。归集子进程当时漏在同样的地方。

修法与 NapCat 项目同源：非交互子进程一律
    creationflags=CREATE_NO_WINDOW  +  STARTUPINFO(SW_HIDE)

用法：
    import procutil
    subprocess.run(argv, capture_output=True, **procutil.hidden())
    subprocess.Popen(argv, stdout=fh, **procutil.hidden())
    # 需要额外参数时：**procutil.hidden(cwd=BASE)
"""
import subprocess
import sys

# 0x08000000：不为子进程创建控制台窗口（比 DETACHED_PROCESS 温和，保留 stdio 管道）
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
SW_HIDE = 0


def STARTUPINFO_HIDDEN():
    """单独要 STARTUPINFO 时用（自己拼 creationflags 的场合）。"""
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = SW_HIDE
    return si


def hidden(**extra):
    """返回可直接 ** 展开的静默启动参数。"""
    kw = {"creationflags": CREATE_NO_WINDOW, "startupinfo": STARTUPINFO_HIDDEN()}
    kw.update(extra)
    return kw


def detached(**extra):
    """常驻后台进程用：完全脱离控制台（比 hidden 更彻底，Ctrl+C 也传不进去）。"""
    kw = {"creationflags": DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
          "startupinfo": STARTUPINFO_HIDDEN()}
    kw.update(extra)
    return kw


def is_quiet(kwargs):
    """给自测用：判断一组 Popen 参数会不会闪窗。"""
    flags = int(kwargs.get("creationflags") or 0)
    if flags & CREATE_NO_WINDOW:
        return True
    # DETACHED_PROCESS：子进程完全不带控制台，自然没有窗口
    return bool(flags & 0x00000008)


def harden_stdio():
    """让 stdout/stderr「输出任何字符都不会抛异常」。

    ★ 2026-11-16 事故（两次，各 86 分钟 / 12 分钟）：常驻进程莫名其妙自己退出，
      而且退出时 finally 还把 QQ 从藏身屏挪回了主屏 —— 用户看到的现象就是
      「QQ 又跑回主屏了」，以为是开关自己关了。

      真实链条是**编码错位**，不是窗口逻辑：
        1. 连点 .cmd 启动时，环境里没有 PYTHONIOENCODING，子进程 stdout 用
           系统代码页 cp936(GBK) 写日志；
        2. 父进程 auto.run_tool 以前按 utf-8 + errors="ignore" 硬读那个日志，
           GBK 的 D7B4(「状」) 恰好是合法 UTF-8 序列，被读成希伯来标点 ״(U+05F4)；
        3. 父进程再把这一行 print 到 936 控制台 → UnicodeEncodeError；
        4. 异常从巡群输出循环抛出 → 跳过本轮剩余逻辑 → finally 归位并退出。
      数据侧已改（子进程强制 utf-8 + 父进程按 utf-8/gbk 双读），这里再兜一层：
      编不出来的字符显示成 ? ，绝不让一行日志打死常驻进程。

    只在各脚本自己的入口调用一次；被 import 时不生效（避免污染调用方）。
    """
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            continue
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            # 不是 TextIOWrapper（被替换成 StringIO / 已关闭）时无事可做
            pass
