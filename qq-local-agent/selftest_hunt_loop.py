# -*- coding: utf-8 -*-
"""hunt_loop 纯函数自测：不启动 QQ、不调用子进程、不联网。"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import sys

import hunt_loop as H

PASS = 0
FAIL = 0


def check(name, got, want):
    global PASS, FAIL
    if got == want:
        PASS += 1
    else:
        FAIL += 1
        print("  [FAIL] %s: got=%r want=%r" % (name, got, want))


print("== 汇总行解析 ==")
check("正常解析到 2 个视频",
      H.parse_summary("[汇总] 进群 6 个 | 点开卡片 3 张 | 收到视频 2 个 | 累计已处理卡片 3"), 2)
check("0 个视频", H.parse_summary("[汇总] 收到视频 0 个"), 0)
check("多位数", H.parse_summary("收到视频 12 个"), 12)
check("没有该字段返回 -1", H.parse_summary("[汇总] 进群 1 个"), -1)
check("空串返回 -1", H.parse_summary(""), -1)
check("None 不崩", H.parse_summary(None), -1)

print("== 会话数解析 ==")
check("正常 7 项", H.parse_sessions("[会话] 列表读到 7 项"), 7)
check("0 项（要跳过本轮）", H.parse_sessions("[会话] 列表读到 0 项"), 0)
check("缺失返回 -1", H.parse_sessions("[窗口] 主窗口"), -1)
check("空串返回 -1", H.parse_sessions(""), -1)

print("== 子进程参数 ==")
dry = H.hunt_argv(True)
real = H.hunt_argv(False)
check("dry 带 group_hunt.py", any("group_hunt.py" in x for x in dry), True)
check("dry 不带 --commit", "--commit" in dry, False)
check("real 带 --commit", "--commit" in real, True)
check("real 带知情开关", "--i-allow-ui-clicks" in real, True)
check("real 带隐形", "--ghost" in real, True)
check("real 带归集", "--sink" in real, True)
check("real 带播放器保护", "--player-guard" in real, True)

print("== 互斥体名与其他模块不冲突 ==")
import serve
check("互斥体名唯一", H.MUTEX_NAME != serve.MUTEX_NAME, True)

print("selftest_hunt_loop: %d passed, %d failed" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
