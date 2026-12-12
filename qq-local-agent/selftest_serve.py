# -*- coding: utf-8 -*-
"""selftest_serve -- serve.py / run.py 纯函数与门禁的离线自测。

全程只碰临时文件与模拟进程列表，绝不连 QQ、绝不加载 UIA、绝不发窗口消息。
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import ctypes
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import serve  # noqa: E402
import run  # noqa: E402

PASS = [0]
FAIL = [0]


def check(name, cond, extra=""):
    if cond:
        PASS[0] += 1
        print("  ok  ", name)
    else:
        FAIL[0] += 1
        print("  FAIL", name, extra)


def eq(name, got, want):
    check(name, got == want, f"(got={got!r} want={want!r})")


print("== 第 1 组：新增数解析 ==")
eq("标准输出", serve.parse_new_count("[结果] 新增 3 | 已处理跳过 50"), 3)
eq("零新增", serve.parse_new_count("[结果] 新增 0 | 已处理跳过 50"), 0)
eq("多行取首个", serve.parse_new_count("blah\n新增 12 | 太小跳过 2\n新增 99"), 12)
eq("找不到返回 -1", serve.parse_new_count("完全没有结果行"), -1)
eq("空串返回 -1", serve.parse_new_count(""), -1)
eq("None 返回 -1", serve.parse_new_count(None), -1)
eq("大数字", serve.parse_new_count("新增 12345"), 12345)
eq("中文冒号不误判", serve.parse_new_count("新增数：未知"), -1)

print("== 第 2 组：轮次控制 ==")
check("无限模式第 1 轮继续", serve.should_continue(1, 0))
check("无限模式第 999 轮继续", serve.should_continue(999, 0))
check("负数也当无限", serve.should_continue(5, -1))
check("2 轮制第 1 轮继续", serve.should_continue(1, 2))
check("2 轮制第 2 轮停止", not serve.should_continue(2, 2))
check("1 轮制第 1 轮停止", not serve.should_continue(1, 1))
check("超轮数仍停止", not serve.should_continue(7, 3))

print("== 第 3 组：日志滚动判定 ==")
with tempfile.TemporaryDirectory() as td:
    p = os.path.join(td, "x.log")
    eq("不存在不算超限", serve.log_rotate_needed(p, 100), False)
    with open(p, "wb") as f:
        f.write(b"a" * 99)
    eq("刚好差 1 字节不滚", serve.log_rotate_needed(p, 100), False)
    with open(p, "ab") as f:
        f.write(b"a")
    eq("达到阈值滚动", serve.log_rotate_needed(p, 100), True)

print("== 第 4 组：汇总格式 ==")
s = serve.fmt_summary(3, 7, __import__("time").time() - 12)
check("含轮数", "共 3 轮" in s)
check("含新增数", "累计新增 7" in s)
check("含运行秒数", "运行 1" in s or "运行 0" in s or "运行 2" in s)

print("== 第 5 组：单实例互斥体 ==")
h1, first1 = serve.acquire_single_instance("Local\\qq_local_agent_selftest_v1")
h2, first2 = serve.acquire_single_instance("Local\\qq_local_agent_selftest_v1")
check("首次取得独占", first1, f"(handle={h1})")
check("同进程第二次被拒", not first2, f"(handle={h2}, first={first2})")

print("== 第 6 组：假 DLL 验证门禁分支 ==")
class FakeDLL:
    def __init__(self, handle=1, err=0):
        self._h = handle
        self._err = err

    def CreateMutexW(self, a, b, c):
        ctypes.set_last_error(self._err)
        return self._h


exe = getattr(ctypes, "WinDLL")  # 仅用于还原
h, ok = serve.acquire_single_instance("x", dll=FakeDLL(1, 0))
check("无 ALREADY_EXISTS 视为首个", ok)
h, ok = serve.acquire_single_instance("x", dll=FakeDLL(1, 183))
check("ERROR_ALREADY_EXISTS 被识别", not ok)
h, ok = serve.acquire_single_instance("x", dll=FakeDLL(0, 0))
check("创建失败时 handle=0 不谎报独占成功但仍可用", ok)

print("== 第 7 组：run.py 不碰 UIA 的判定 ==")
src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "run.py"),
           encoding="utf-8").read()
check("ui_ready 不再调用 watch_ui --probe", "watch_ui.py\"), \"--probe" not in src)
check("ui_ready 走 CIM 命令行", "qq_processes" in src)
check("--probe 改走 check_env 只读体检", '["界面体检"' not in src and "check_env.py" in src)
check("保留自动降级", "--strict-watch" in src and "自动降级" in src)

print("== 第 8 组：门禁确实写进看守层 ==")
wsrc = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "watch_ui.py"),
            encoding="utf-8").read()
check("watch_ui 有 flag 门禁", "--allow-unflagged" in wsrc and "qq_processes" in wsrc)
check("门禁默认拦截 UIA", "if not args.allow_unflagged" in wsrc)
psrc = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "probe_access.py"),
            encoding="utf-8").read()
check("probe_access 默认只读", "--i-understand-this-may-freeze-qq" in psrc)
check("probe_access 记录假死结论", "假死" in psrc)

print("== 第 9 组：sink_argv 编排一致性 ==")
cfg = {"uin": "123", "data_root": r"X:\data", "output": r"X:\out"}
a = run.sink_argv(cfg, dry_run=True, since="2026-11-01")
check("试运行参数", "--dry-run" in a and "--commit" not in a)
check("since 生效", "2026-11-01" in a)
check("uin 生效", "123" in a)
check("data_root 生效", r"X:\data" in a)
b = run.sink_argv(cfg, dry_run=False)
check("落盘参数", "--commit" in b and "--dry-run" not in b)
check("state 默认路径", os.path.join(run.BASE, "state.json") in b)
check("resolve 返回完整键",
      set(run.resolve(cfg)) == {"uin", "uins", "data_root", "out", "state",
                                "sessions", "manifest"})
check("单号配置也有 uins 列表", run.resolve({"uin": "12345678"})["uins"], ["12345678"])
check("多号配置原样返回",
      run.resolve({"uins": ["111111", "222222"]})["uins"], ["111111", "222222"])
check("主号取 uins 第一个", run.resolve({"uin": "999", "uins": ["111111", "222222"]})["uin"],
      "111111")
multi = run.sink_argv({"uins": ["111111", "222222"]})
check("多号拼成逗号串传给归集器", "111111,222222" in multi)
check("多号保留主号在前", multi[multi.index("--uin") + 1], "111111,222222")
iso = dict(cfg, state=r"X:\iso\state.json", sessions=r"X:\iso\sessions.jsonl",
           manifest=r"X:\iso\manifest.jsonl")
c = run.sink_argv(iso, dry_run=False)
check("state 可隔离覆盖", r"X:\iso\state.json" in c
      and os.path.join(run.BASE, "state.json") not in c)
check("sessions 可隔离覆盖", r"X:\iso\sessions.jsonl" in c)
check("manifest 可隔离覆盖", r"X:\iso\manifest.jsonl" in c)
check("默认配置未被污染", os.path.join(run.BASE, "state.json") in b)

print("\n结果：%s/%s 通过" % (PASS[0], PASS[0] + FAIL[0]))
sys.exit(0 if FAIL[0] == 0 else 1)
