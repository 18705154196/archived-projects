# -*- coding: utf-8 -*-
"""guard / auto 纯函数自测：不启动 QQ、不调用子进程、不联网、不碰窗口。"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import os
import re
import sys
import tempfile
import time

import auto as A
import guard as G

PASS = 0
FAIL = 0


def check(name, got, want):
    global PASS, FAIL
    if got == want:
        PASS += 1
    else:
        FAIL += 1
        print("  [FAIL] %s: got=%r want=%r" % (name, got, want))


def check_true(name, cond):
    check(name, bool(cond), True)


print("== 退避 ==")
check("0 次失败 = 常规间隔", G.backoff_seconds(0), 900)
check("1 次 = 2x", G.backoff_seconds(1), 1800)
check("2 次 = 4x", G.backoff_seconds(2), 3600)
check("3 次 = 8x", G.backoff_seconds(3), 7200)
check("封顶 6 小时", G.backoff_seconds(50), 21600)
check("负数是 0 次", G.backoff_seconds(-3), 900)
check("自定义 base/cap", G.backoff_seconds(2, base=60, cap=180), 180)

print("== 当日配额 ==")
now = time.mktime((2026, 11, 15, 12, 0, 0, 0, 0, -1))
rec = G.new_job(now)
check("新记录 runs_today=0", rec["runs_today"], 0)
check("新记录 day 正确", rec["day"], "2026-11-15")
rec["runs_today"] = 5
check("同日不重置", G.roll_day(rec, now), False)
check("同日保持 5", rec["runs_today"], 5)
tomorrow = now + 86400
check("跨天返回 True", G.roll_day(rec, tomorrow), True)
check("跨天清零", rec["runs_today"], 0)

print("== 动态空闲配额（2026-11-18：替代死的 daily=12） ==")
st = {}
# 首帧：基准校准，不累计；保底 4 轮
cap, idle = G.accrue_idle_budget(st, now, idle_seconds=200, min_idle=90)
check("首帧不累计", idle, 0.0)
check("保底轮数", cap, G.IDLE_BUDGET_BASE)
# 第二次采样：距上次 30 秒、人仍不在（idle=200>=90）→ 累计 30 秒
cap, idle = G.accrue_idle_budget(st, now + 30, idle_seconds=230, min_idle=90)
check("采样间隔 30 秒计入", idle, 30.0)
check("不足 10 分钟仍是保底", cap, G.IDLE_BUDGET_BASE)
# 人在电脑前：idle<90，这段 600 秒不累计
cap, idle = G.accrue_idle_budget(st, now + 630, idle_seconds=20, min_idle=90)
check("人在时不累计", idle, 30.0)
check("人在时上限不变", cap, G.IDLE_BUDGET_BASE)
# 累计到 600 秒 → +1 轮
cap, idle = G.accrue_idle_budget(st, now + 1230, idle_seconds=620, min_idle=90)
check("累计满 10 分钟", idle, 630.0)
check("满 10 分钟 +1 轮", cap, G.IDLE_BUDGET_BASE + 1)
# 超级长空闲 → 封顶
for i in range(1, 200):
    G.accrue_idle_budget(st, now + 1230 + i * 600, idle_seconds=700, min_idle=90)
cap, idle = G.accrue_idle_budget(st, now + 1230 + 200 * 600, idle_seconds=700, min_idle=90)
check("长空闲封顶", cap, G.IDLE_BUDGET_CAP)
# 跨天清零（用户离开到第二天仍在）
st2 = {}
G.accrue_idle_budget(st2, now, idle_seconds=200, min_idle=90)
G.accrue_idle_budget(st2, now + 30, idle_seconds=230, min_idle=90)
cap2, idle2 = G.accrue_idle_budget(st2, tomorrow, idle_seconds=999, min_idle=90)
check("跨天预算清零", idle2, 0.0)
check("跨天回保底", cap2, G.IDLE_BUDGET_BASE)
# 首帧 dt 异常（上次时间戳为 0）不累计巨值
st3 = {"idle_day": G.today_str(now), "idle_idle_sec": 0.0, "idle_last_ts": 0}
cap3, idle3 = G.accrue_idle_budget(st3, now, idle_seconds=5000, min_idle=90)
check("异常时间戳不累计", idle3, 0.0)
# 取不到 idle（None）时保守不累计
st4 = {}
G.accrue_idle_budget(st4, now, idle_seconds=200, min_idle=90)
cap4, idle4 = G.accrue_idle_budget(st4, now + 30, idle_seconds=None, min_idle=90)
check("取不到空闲不累计", idle4, 0.0)
# ★ 关键回归：今天已经跑过很多轮（凌晨旧进程跑满 12），也不能卡死白天
st5 = {"jobs": {"hunt": {"runs_today": 12}, "forward": {"runs_today": 11}}}
cap5, _ = G.accrue_idle_budget(st5, now, idle_seconds=200, min_idle=90)
check("已跑12轮仍不达上限", cap5 > 12, True)
check("额度=保底+已跑", cap5, G.IDLE_BUDGET_BASE + 12)
r5j = G.new_job(now); r5j["runs_today"] = 12; r5j["last"] = int(now - 10000)
check("已跑12轮仍到期可跑", G.job_due(r5j, now, 900, cap5)[0], True)
# 绝对封顶才停
st6 = {"jobs": {"hunt": {"runs_today": G.IDLE_BUDGET_CAP}}}
cap6, _ = G.accrue_idle_budget(st6, now, idle_seconds=200, min_idle=90)
check("已跑达绝对封顶才挡", G.job_due(
    {"day": G.today_str(now), "runs_today": G.IDLE_BUDGET_CAP, "last": int(now - 10000)},
    now, 900, cap6)[0], False)

print("== 到期判断 ==")
r = G.new_job(now)
ok, wait, why = G.job_due(r, now, 900, 12)
check("从没跑过就是到期", ok, True)
r["last"] = int(now - 100)
ok, wait, why = G.job_due(r, now, 900, 12)
check("刚跑过不到间隔", ok, False)
check("等 800 秒", wait, 800)
check("原因是未到间隔", why, "未到间隔")
r["last"] = int(now - 1000)
check("超过间隔就到期", G.job_due(r, now, 900, 12)[0], True)
r["last"] = int(now - 1000)
r["next"] = int(now + 500)
ok, wait, why = G.job_due(r, now, 900, 12)
check("退避未到不能跑", ok, False)
check("退避原因是冷却中", "冷却" in why, True)
check("退避还等 500 秒", wait, 500)
r2 = G.new_job(now)
r2["last"] = int(now - 10000)
r2["runs_today"] = 12
ok, wait, why = G.job_due(r2, now, 900, 12)
check("今日上限挡住", ok, False)
check("上限原因可读", "上限" in why, True)

print("== 记录一次执行 ==")
r3 = G.new_job(now)
r3["fails"] = 3
r3 = G.bump(r3, True, now, 900)
check("成功清掉失败计数", r3["fails"], 0)
check("成功排下次时间", r3["next"], int(now + 900))
check("成功 runs+1", r3["runs_today"], 1)
r4 = G.new_job(now)
r4 = G.bump(r4, False, now, 900)
check("失败计数 +1", r4["fails"], 1)
check("失败退避 1800", r4["next"], int(now + 1800))
check("失败有原因", "失败" in r4["last_error"], True)
r5 = G.bump(r4, False, now, 900)
check("连续失败翻倍", r5["next"], int(now + 3600))

print("== 让路规则 ==")
check("QQ 在前台让路", G.should_skip_for_user(9999, True, 90)[0], True)
check("QQ 前台原因可读", "QQ" in G.should_skip_for_user(9999, True, 90)[1], True)
check("藏身屏激活时前台 QQ 不再让路",
      G.should_skip_for_user(9999, True, 90, park_active=True)[0], False)
check("藏身屏激活但仍动键鼠 → 照样让路",
      G.should_skip_for_user(10, True, 90, park_active=True)[0], True)
check("藏身屏激活 + 人不在 → 干活（开关语义）",
      G.should_skip_for_user(300, True, 90, park_active=True)[0], False)
check("force 仍可无视前台", G.should_skip_for_user(9999, True, 90,
                                              allow_when_qq_front=True)[0], False)
check("刚动过键鼠让路", G.should_skip_for_user(10, False, 90)[0], True)
check("静止够久就干活", G.should_skip_for_user(200, False, 90)[0], False)
check("取不到空闲时间也干活", G.should_skip_for_user(None, False, 90)[0], False)
check("边界 90 秒刚好干活", G.should_skip_for_user(90, False, 90)[0], False)

print("== 空闲口径纯函数（2026-11-19，藏身已改常驻，此函数仅保留供让路语义） ==")
check("人在（空闲 0s）→ 判为人在", G.keep_on_primary(0, 300), True)
check("空闲 299s → 仍判为人在", G.keep_on_primary(299, 300), True)
check("空闲 300s → 判为人不在", G.keep_on_primary(300, 300), False)
check("空闲 999s → 判为人不在", G.keep_on_primary(999, 300), False)
check("取不到空闲 → 保守判为人在", G.keep_on_primary(None, 300), True)
check("空闲口径与让路一致：人在时两者都拦",
      G.keep_on_primary(200, 300) and G.should_skip_for_user(200, False, 300)[0], True)
check("空闲口径与让路一致：离开时两者都放行",
      (not G.keep_on_primary(300, 300)) and
      (not G.should_skip_for_user(300, False, 300)[0]), True)

print("== 作业输入污染隔离（2026-11-19 真 bug） ==")
g = G.InputIdleGate()
check("未锚定时原样透传", g.feed(10), 10)
g.arm(324, 300)
check("作业前 idle 不足阈值不锚定", G.InputIdleGate().arm(120, 300) or True, True)
g2 = G.InputIdleGate()
g2.arm(120, 300)
check("idle 不足时保持未锚定", g2.armed, False)
check("不足锚定后透传原值", g2.feed(5), 5)

# 复现生产序列：作业前 324s → 翻页按键归零 → 14→44→74 单调爬升
g3 = G.InputIdleGate()
g3.arm(324, 300)
check("作业后首次采样（脚本残留14s）被压住", g3.feed(14) >= 300, True)
check("爬升到44s 仍压住（没人在动）", g3.feed(44) >= 300, True)
check("爬升到74s 仍压住", g3.feed(74) >= 300, True)
check("全程未误判人回来（仍锚定中）", g3.armed, True)
check("真人动键鼠归零 → 立刻放行", g3.feed(0), 0)
check("放行后解除锚定", g3.armed, False)
check("解除后如实透传", g3.feed(30), 30)

# 小幅抖动不算下降（采样噪声）
g4 = G.InputIdleGate()
g4.arm(400, 300)
g4.feed(30)
check("1 秒抖动不误判", g4.feed(29) >= 300, True)
check("抖动后仍锚定", g4.armed, True)
check("3 秒下降才判真人", g4.feed(26) == 26, True)
check("下降后解除", g4.armed, False)

# 作业后真人立刻回来（残留峰值较低的场景）
g5 = G.InputIdleGate()
g5.arm(500, 300)
g5.feed(8)
check("残留基线后真人归零", g5.feed(0), 0)
check("解除锚定", g5.armed, False)
g5.disarm()
check("disarm 可重复调用", g5.armed, False)

print("== 让路阈值默认值（2026-11-18：90 秒 → 5 分钟） ==")
check("默认阈值 = 300 秒（5 分钟）", G.DEFAULT_IDLE, 300)
check("默认阈值下 4 分钟仍让路",
      G.should_skip_for_user(240, False, G.DEFAULT_IDLE)[0], True)
check("默认阈值下 5 分钟放行",
      G.should_skip_for_user(300, False, G.DEFAULT_IDLE)[0], False)
check("默认阈值下 1 分钟让路",
      G.should_skip_for_user(60, False, G.DEFAULT_IDLE)[0], True)
check("默认阈值 + 藏身屏：人不在才放行",
      G.should_skip_for_user(300, True, G.DEFAULT_IDLE, park_active=True)[0], False)
check("默认阈值 + 藏身屏：人在就让路",
      G.should_skip_for_user(60, True, G.DEFAULT_IDLE, park_active=True)[0], True)
# auto.py 的 --idle 默认值必须与 guard 的默认一致，否则两处口径会打架。
# 直接读源码断言（不 import auto.py，避免执行它的模块级副作用）。
_auto_src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "auto.py")
with open(_auto_src, encoding="utf-8") as _f:
    _txt = _f.read()
_m = re.search(r'--idle"\s*,\s*type=int\s*,\s*default=(\d+)', _txt)
check("auto.py --idle 默认 = 300", int(_m.group(1)) if _m else -1, 300)
check("auto.py 让路传的是 args.idle", "min_idle=args.idle" in _txt, True)

print("== 深度抓取分级（2026-11-19：离开 2 小时才允许前台翻页） ==")
check("默认深度阈值 = 7200 秒（2 小时）", G.DEEP_IDLE, 7200)
check("1 小时不算深度", G.is_deep_window(3600), False)
check("2 小时刚好进深度", G.is_deep_window(7200), True)
check("3 小时在深度时段", G.is_deep_window(10800), True)
check("取不到空闲不进深度（保守）", G.is_deep_window(None), False)
check("0 秒不进深度", G.is_deep_window(0), False)
check("自定义阈值生效", G.is_deep_window(600, deep_idle=600), True)
check("自定义阈值以下", G.is_deep_window(599, deep_idle=600), False)

# ---- 连续离开追踪（11-19 23:30 修复整夜不触发的根因）----
check("首次采样按空闲反推起点",
      G.track_away({}, 1000.0, 400), {"since": 600.0, "low": None})
check("已有起点时不被覆盖",
      G.track_away({"since": 600.0, "low": None}, 2000.0, 400),
      {"since": 600.0, "low": None})
check("低读数开始计时（不清起点）",
      G.track_away({"since": 600.0, "low": None}, 2000.0, 50),
      {"since": 600.0, "low": 2000.0})
check("低读数 300 秒内不算人回来（爬升期）",
      G.track_away({"since": 600.0, "low": 1900.0}, 2200.0, 50),
      {"since": 600.0, "low": 1900.0})
check("低读数持续 360 秒判定人回来",
      G.track_away({"since": 600.0, "low": 1900.0}, 2260.0, 50),
      {"since": None, "low": None})
check("回到阈值以上清掉低读数计时",
      G.track_away({"since": 600.0, "low": 2000.0}, 2100.0, 350),
      {"since": 600.0, "low": None})
check("取不到空闲保持原状态",
      G.track_away({"since": 600.0, "low": None}, 2000.0, None),
      {"since": 600.0, "low": None})
check("空状态也能安全处理",
      G.track_away(None, 2000.0, 10), {"since": None, "low": 2000.0})
check("away_seconds 人在时为 0", G.away_seconds(None, 1000.0), 0.0)
check("away_seconds 正常计算", G.away_seconds(600.0, 1000.0), 400.0)
check("away_seconds 时钟倒退不返回负数", G.away_seconds(1000.0, 600.0), 0.0)
check("is_deep_away 刚好到阈值", G.is_deep_away(7200, 7200), True)
check("is_deep_away 差 1 秒不算", G.is_deep_away(7199, 7200), False)
check("is_deep_away None 安全", G.is_deep_away(None, 7200), False)

# ★ 回归：复现 11-19 整晚的真实时序 —— forward 每 15 分钟翻页一次，
#   每次把空闲时钟打回 0，之后要爬 300 秒才回到阈值。
#   旧口径拿「当前空闲」比 7200 → 永远为假（= 整夜 0 次触发的真实原因）；
#   新口径拿「连续离开时长」→ 2 小时后正常触发。
_st = {}
_old_hits = _new_hits = _max_raw = 0
_CYCLE, _WORK = 900, 16          # forward 间隔 15 分钟、本身占 16 秒
for _step in range(0, 6 * 3600, 30):
    _now = 1795070000.0 + _step
    _in = _step % _CYCLE
    if _step > 0 and _in < _WORK:
        _raw = 5.0                       # 作业自己的按键刚把时钟打回个位数
    else:
        _raw = float(max(0, _in - _WORK))
    _max_raw = max(_max_raw, _raw)
    _st = G.track_away(_st, _now, _raw, min_idle=300)
    _sec = G.away_seconds(_st.get("since"), _now)
    if G.is_deep_window(_raw, 7200):
        _old_hits += 1
    if G.is_deep_away(_sec, 7200):
        _new_hits += 1
check("回归：当前空闲最高只到 <900 秒（证明旧口径必假）", _max_raw < 900, True)
check("回归：旧口径整夜 0 次触发", _old_hits, 0)
check("回归：新口径能触发深度", _new_hits > 0, True)
check("回归：6 小时后连续离开 > 5.9 小时", _sec > 5.9 * 3600, True)

# auto.py 必须以 args.deep_now 决定 links 是否加 --deep-scroll
check("auto.py 有 --deep-idle 参数", "--deep-idle" in _txt, True)
check("auto.py 用连续离开时长判深度", "guard.is_deep_away" in _txt, True)
check("auto.py 追踪离开状态", "guard.track_away" in _txt, True)
check("auto.py 不再用当前空闲判深度（防回退）",
      "guard.is_deep_window(idle, args.deep_idle)" in _txt, False)
check("auto.py 初始化 away 状态", 'args.away = {"since": None, "low": None}' in _txt, True)
check("auto.py 深度时加 --deep-scroll", '"--deep-scroll"' in _txt, True)
# 11-21 复盘：原文案只有「[深度] 深度抓取时段」，按「进入」grep 找不到，
# 一度误判成整夜没触发。文案必须显式带「进入」，这是唯一的人工核对入口。
check("深度触发日志含「进入」二字", '"进入" if args.deep_now' in _txt, True)
check("auto.py 深度 links 超时放宽", "1800" in _txt, True)
# thread_expand 必须真的实现翻页三件套
_th_src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "thread_expand.py")
with open(_th_src, encoding="utf-8") as _f:
    _th = _f.read()
check("thread_expand 有 --deep-scroll", '"--deep-scroll"' in _th, True)
check("thread_expand 有 --scroll-pages", '"--scroll-pages"' in _th, True)
check("thread_expand 用 VK_PRIOR 翻页", "VK_PRIOR" in _th, True)
check("thread_expand 翻不动就停（防死循环）", "没有翻动" in _th, True)
check("thread_expand 结束回底", "def page_end" in _th, True)
check("thread_expand 还原前台", "restore_front" in _th, True)

print("== 排班 ==")
jobs = {"forward": G.new_job(now), "hunt": G.new_job(now)}
jobs["forward"]["last"] = int(now - 5000)
jobs["hunt"]["last"] = int(now - 2000)
jobs["forward"]["next"] = 0
jobs["hunt"]["next"] = 0
name, _ = G.pick_next(jobs, now)
check("等得最久的先跑", name, "forward")
jobs["forward"]["next"] = int(now + 999)
name, reasons = G.pick_next(jobs, now)
check("一个在退避时选另一个", name, "hunt")
check("冷却原因有记录", bool(reasons), True)
jobs["hunt"]["next"] = int(now + 999)
name, _ = G.pick_next(jobs, now)
check("都在冷却返回 None", name, None)
check("空字典不崩", G.pick_next({}, now)[0], None)
jobs2 = {"x": G.new_job(now)}
jobs2["x"]["interval"] = 60
jobs2["x"]["last"] = int(now - 100)
check("记录里的 interval 生效", G.pick_next(jobs2, now)[0], "x")

print("== 状态文件 ==")
tmp = os.path.join(tempfile.gettempdir(), "_selftest_guard_%d.json" % os.getpid())
try:
    st = G.load_state(tmp)
    check("缺文件时给默认结构", st["version"], 1)
    check("缺文件时 jobs 是空字典", st["jobs"], {})
    st["jobs"]["hunt"] = G.new_job(now)
    st["stats"]["ui_runs"] = 3
    G.save_state(st, tmp)
    st2 = G.load_state(tmp)
    check("往返保住 jobs", "hunt" in st2["jobs"], True)
    check("往返保住统计", st2["stats"]["ui_runs"], 3)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("{坏 json")
    check("坏了也不崩", G.load_state(tmp)["version"], 1)
finally:
    for p in (tmp, tmp + ".tmp"):
        try:
            os.remove(p)
        except OSError:
            pass

print("== cloak 结论 ==")
ok, why = G.cloak_verdict(500, 500, 0)
check("没生效就是不可用", ok, False)
ok, why = G.cloak_verdict(25, 25, 1)
check("窗口没内容不可用", ok, False)
check("说明里点出节点少", "节点" in why, True)
ok, why = G.cloak_verdict(500, 100, 1)
check("cloak 弄断 UIA 不可用", ok, False)
ok, why = G.cloak_verdict(500, 490, 1)
check("掉 2% 仍算可用", ok, True)
check("可用原因含节点变化", "500" in why and "490" in why, True)

print("== 返回码归类 ==")
check("0 是成功", A.classify_rc("hunt", 0)[0], "ok")
check("hunt 4 是环境跳过", A.classify_rc("hunt", 4)[0], "skip")
check("hunt 3 是环境跳过", A.classify_rc("hunt", 3)[0], "skip")
check("hunt 5 是失败", A.classify_rc("hunt", 5)[0], "fail")
check("forward 2 是环境跳过", A.classify_rc("forward", 2)[0], "skip")
check("未知码是失败", A.classify_rc("forward", 99)[0], "fail")
check("跳过原因是人话", "主窗口" in A.classify_rc("hunt", 4)[1], True)

print("== 输出解析 ==")
s = A.parse_stats("hunt", "[汇总] 进群 6 个 | 点开卡片 3 张 | 收到视频 2 个")
check("巡群统计-进群", s["groups"], 6)
check("巡群统计-卡片", s["cards"], 3)
check("巡群统计-视频", s["videos"], 2)
check("巡群没有汇总行返回空", A.parse_stats("hunt", "别的东西"), {})
check("巡群 None 不崩", A.parse_stats("hunt", None), {})
s2 = A.parse_stats("forward", "本次收到 46 张图片")
check("转发图统计", s2["images"], 46)
check("转发图无匹配返回空", A.parse_stats("forward", "无"), {})
check("sink 不解析", A.parse_stats("sink", "新增 3"), {})

print("== 命令行拼装 ==")
cfg = {"data_root": "D:/x", "uin": "123", "out": "D:/o", "state": "s.json",
       "sessions": "ss.jsonl", "manifest": "m.jsonl", "video_only": False, "emoji": False}


class Args:
    max_cards = 3
    card_wait = 12.0
    max_groups = 6
    max_cards_per_group = 2
    max_videos = 4
    video_wait = 90
    max_scroll = 3
    work_size = "1180x940"
    dry_run = False


argv_sink = A.build_argv("sink", cfg, Args)
check("sink 用 --commit", "--commit" in argv_sink, True)
check("sink 带 --all-categories", "--all-categories" in argv_sink, True)
check("sink 不带 --with-emoji", "--with-emoji" in argv_sink, False)
argv_hunt = A.build_argv("hunt", cfg, Args)
check("巡群带脚本名", any(x.endswith("group_hunt.py") for x in argv_hunt), True)
check("巡群带 --i-allow-ui-clicks", "--i-allow-ui-clicks" in argv_hunt, True)
check("巡群带 --ghost", "--ghost" in argv_hunt, True)
check("巡群带 --sink", "--sink" in argv_hunt, True)
check("巡群限翻页次数", argv_hunt[argv_hunt.index("--max-scroll") + 1], "3")
argv_fwd = A.build_argv("forward", cfg, Args)
check("转发图带脚本名", any(x.endswith("forward_images.py") for x in argv_fwd), True)
check("转发图带 --commit", "--commit" in argv_fwd, True)
check("老参数对象（没有 forward_videos）默认不点视频", "--videos" in argv_fwd, False)

argv_links = A.build_argv("links", cfg, Args)
check("links 带展开脚本", any(x.endswith("thread_expand.py") for x in argv_links), True)
check("links 全量会话", "--all" in argv_links, True)
check("links 带知情开关", "--i-allow-ui-clicks" in argv_links, True)
check("links 带 --commit", "--commit" in argv_links, True)
check("浅层 links 不翻页（默认 deep_now=False）",
      "--deep-scroll" in argv_links, False)


class ArgsDeep(Args):
    deep_now = True
    deep_pages = 8
    max_chats = 12


argv_deep = A.build_argv("links", cfg, ArgsDeep)
check("深度 links 带 --deep-scroll", "--deep-scroll" in argv_deep, True)
check("深度 links 带 --scroll-pages",
      argv_deep[argv_deep.index("--scroll-pages") + 1], "8")
check("深度 links 限会话数 <= 8", 
      int(argv_deep[argv_deep.index("--max-chats") + 1]) <= 8, True)
check("深度 links 每页限卡片 <= 3",
      int(argv_deep[argv_deep.index("--max-cards") + 1]) <= 3, True)
# 2026-11-20 实测：21:29 那轮翻到第 10 页 top 还在变 = 撞页数上限，不是到顶
_m = re.search(r'"--deep-pages",\s*type=int,\s*default=(\d+)', _txt)
check("auto.py --deep-pages 默认 >= 15（实测 10 页不够）",
      int(_m.group(1)) if _m else -1, 15)
_m2 = re.search(r'"--fwd-scroll",\s*type=int,\s*default=(\d+)', _txt)
check("auto.py --fwd-scroll 默认 >= 8（4 页够不到卡片）",
      int(_m2.group(1)) if _m2 else -1, 8)
check("auto.py 子进程日志保留 20 行（6 行会截掉翻页明细）",
      'splitlines()[-20:]' in _txt, True)

argv_pipe = A.build_argv("linkpipe", cfg, Args)
check("linkpipe 带 --txt-dir", "--txt-dir" in argv_pipe, True)
check("linkpipe 指向 threads 目录", any("threads" in str(x) for x in argv_pipe), True)
check("links 统计解析",
      A.parse_stats("links", "[结果] 处理 6 个会话 | 收录 20 条 | 点开卡片 3 张 | 点不开 0 | 跳过 0"),
      {"chats": 6, "rows": 20, "cards": 3})


class ArgsV2(Args):
    forward_videos = 2


argv_v2 = A.build_argv("forward", cfg, ArgsV2)
check("--forward-videos 2 → 带 --videos", "--videos" in argv_v2, True)
check("点几个原样传下去", argv_v2[argv_v2.index("--max-videos") + 1], "2")
check("视频等待沿用 --video-wait", argv_v2[argv_v2.index("--video-wait") + 1], "90")


class ArgsV0(Args):
    forward_videos = 0


check("--forward-videos 0 → 不点视频",
      "--videos" in A.build_argv("forward", cfg, ArgsV0), False)


class ArgsS4(Args):
    fwd_scroll = 4


argv_s4 = A.build_argv("forward", cfg, ArgsS4)
check("默认要翻页找更早的卡片", "--scroll" in argv_s4, True)
check("翻页页数原样透传", argv_s4[argv_s4.index("--max-scroll") + 1], "4")
check("老参数对象（没有 fwd_scroll）不翻页", "--scroll" in argv_fwd, False)
try:
    A.build_argv("nope", cfg, Args)
    check("未知工具要报错", False, True)
except ValueError:
    check("未知工具要报错", True, True)


class ArgsDry(Args):
    dry_run = True


dry_argv = A.build_argv("sink", cfg, ArgsDry)
check("试运行时 sink 用 --dry-run", "--dry-run" in dry_argv, True)
check("试运行时 sink 不带 --commit", "--commit" in dry_argv, False)

print("== 杂项 ==")
check("0 秒是马上", A.fmt_gate_wait(0), "马上")
check("60 秒", A.fmt_gate_wait(60), "60 秒后")
check("600 秒是 10 分钟", A.fmt_gate_wait(600), "10 分钟后")
check("空输出不崩", A.tail(""), "（无输出）")
check("取最后一行", A.tail("a\nb\n\nc\n"), "c")
check("超长截断", len(A.tail("x" * 500, 50)), 50)

print("== 界面模式识别（经典模式 vs 效率模式，用户 11-15 提问） ==")
check("效率模式宽屏", G.window_mode(1180), "效率模式")
check("效率模式下限", G.window_mode(560), "效率模式")
check("经典模式实测尺寸 320", G.window_mode(320), "经典模式")
check("经典模式 559 也算窄", G.window_mode(559), "经典模式")
check("太窄算未知", G.window_mode(120), "未知")
check("非数字不崩", G.window_mode(None), "未知")
check("字符串数字也能判", G.window_mode("900"), "效率模式")

print("== 界面作业的环境跳过码 ==")
k, why6 = A.classify_rc("hunt", 6)
check("巡群 6 = 跳过而不是失败", k, "skip")
check_true("巡群 6 的原因提到经典模式", "经典" in why6)
k2, _ = A.classify_rc("forward", 6)
check("收图 6 也是跳过", k2, "skip")
k3, _ = A.classify_rc("hunt", 4)
check("巡群 4 仍是跳过（托盘/无窗口）", k3, "skip")

print("== 托盘号解析（两号并存时认号） ==")
import tray as T
check("格式1：纯号", T.parse_uin("QQ: <UIN>\n声音: 开启"), "<UIN>")
check("格式2：昵称,(号)", T.parse_uin("QQ: .紸角.頹廢,(<UIN2>)\r\n声音: 开启"), "<UIN2>")
check("半角括号也认", T.parse_uin("QQ: 张三,(12345678)"), "12345678")
check("非 QQ 图标返回空", T.parse_uin("网络\nInternet 访问"), "")
check("空名不崩", T.parse_uin(""), "")
check_true("QQ 图标识别（小写 qq）", len(T.match_qq([{"name": "qq: 123456", "where": "常驻区"}])) == 1)
check_true("非 QQ 图标不误判",
           len(T.match_qq([{"name": "微信", "where": "溢出区"},
                           {"name": "网络", "where": "常驻区"}])) == 0)
hits = T.match_qq([{"name": "QQ: 1", "where": "溢出区"},
                   {"name": "QQ: 2", "where": "常驻区"}])
check("常驻区优先（能直接点到）", hits[0]["where"], "常驻区")

print("== 账号存活探测（托盘读不到时靠目录写入判断） ==")
import tempfile
_tmp_root = tempfile.mkdtemp(prefix="qla_alive_")


def _age_all(root, ts):
    """把整棵子树（含目录）的 mtime 统一改老——新建目录的 mtime 天生是「刚创建」。"""
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        for n in filenames:
            os.utime(os.path.join(dirpath, n), (ts, ts))
        os.utime(dirpath, (ts, ts))


try:
    check("号目录不存在 → False",
          T.recent_write(_tmp_root, "11111111"), False)
    deep = os.path.join(_tmp_root, "22222222", "nt_qq", "nt_data", "Pic", "2026-11")
    os.makedirs(os.path.join(deep, "Ori"), exist_ok=True)
    _age_all(os.path.join(_tmp_root, "22222222"), time.time() - 7200)
    check("整棵子树都很久没动 → False",
          T.recent_write(_tmp_root, "22222222", minutes=30), False)
    f = os.path.join(deep, "Ori", "x.jpg")
    with open(f, "wb") as fh:
        fh.write(b"\xff\xd8\xff\xe0test")
    check_true("三层深处新落一个文件 → True（新版布局 nt_qq/nt_data/Pic/月/Ori）",
               T.recent_write(_tmp_root, "22222222", minutes=30))
    # 老版布局：<uin>/Video/x.mp4 只在第一层
    lv = os.path.join(_tmp_root, "333333333", "Video")
    os.makedirs(lv, exist_ok=True)
    with open(os.path.join(lv, "x.mp4"), "wb") as fh:
        fh.write(b"\x00\x00\x00\x18ftypmp42")
    check_true("老号布局也认（<uin>/Video/x.mp4）",
               T.recent_write(_tmp_root, "333333333", minutes=30))
    _age_all(os.path.join(_tmp_root, "333333333"), time.time() - 7200)
    check("老号文件改老之后 → False",
          T.recent_write(_tmp_root, "333333333", minutes=30), False)
finally:
    import shutil
    shutil.rmtree(_tmp_root, ignore_errors=True)

print("== 会话活没活：死群 / 沉寂群不点（2026-11-21 用户要求） ==")
import datetime as _dt

_NOW = _dt.datetime(2026, 11, 21, 16, 42).timestamp()   # 周六


def _age_days(txt):
    ts = G.parse_session_time(txt, _NOW)
    return None if ts is None else round((_NOW - ts) / 86400.0, 1)


check("HH:MM 认成今天（16:34 差 8 分钟）",
      round((_NOW - G.parse_session_time("16:34", _NOW)) / 60), 8)
check("「昨天15:31」差约 25 小时",
      round((_NOW - G.parse_session_time("昨天15:31", _NOW)) / 3600), 25)
check("「星期三」在周六看是 3.2 天前", _age_days("星期三"), 3.2)
check("「11/13」是 8.2 天前", _age_days("11/13"), 8.2)
check("「2025/11/13」跨年 373.2 天", _age_days("2025/11/13"), 373.2)
check("未来时刻（23:50）归到昨天",
      round((_NOW - G.parse_session_time("23:50", _NOW)) / 3600), 17)
check("不是时间就返回 None", G.parse_session_time("免打扰", _NOW), None)
check("空串返回 None", G.parse_session_time("", _NOW), None)
check("群名里的数字不会被当时间", G.parse_session_time("交流10群", _NOW), None)

check("死群：已被移出", G.dead_session_reason({"summary": "你已被移出群聊"}), "你已被移出群聊")
check("死群：已被群主解散", G.dead_session_reason({"summary": "该群已被群主解散"}), "该群已被群主解散")
check("死群标记也可能落在 texts",
      G.dead_session_reason({"summary": "", "texts": ["某群", "11/13", "你已退出该群"]}),
      "你已退出该群")
check("正常会话没有死群标记", G.dead_session_reason({"summary": "我爱看： 材质"}), "")

check("系统会话（QQ游戏中心）跳过",
      G.session_is_live({"name": "QQ游戏中心", "texts": ["QQ游戏中心", "昨天15:31"],
                         "summary": "推广"}, now=_NOW), (False, "系统会话(QQ游戏中心)"))
check("死群直接跳过，不看时间",
      G.session_is_live({"name": "德洛克", "texts": ["德洛克", "16:34", "你已被移出群聊"],
                         "summary": "你已被移出群聊"}, now=_NOW)[0], False)
check("22 天没消息 → 跳过",
      G.session_is_live({"name": "ACC次元社Z", "texts": ["ACC次元社Z", "10/30"],
                         "summary": "一 加入了群聊。"}, now=_NOW)[0], False)
check("刚有消息 → 处理",
      G.session_is_live({"name": "某群", "texts": ["某群", "16:34"],
                         "summary": "聊天"}, now=_NOW)[0], True)
check("读不到时间 → 保守处理（不能漏活跃群）",
      G.session_is_live({"name": "某群", "texts": ["某群"], "summary": ""},
                        now=_NOW)[0], True)
check("max_age_days=0 表示不按时间过滤",
      G.session_is_live({"name": "ACC次元社Z", "texts": ["ACC次元社Z", "10/30"],
                         "summary": ""}, now=_NOW, max_age_days=0)[0], True)

# ★ 回归：2026-11-21 16:42 真机读到的 8 个会话，应只剩 2 个值得点
_REAL = [
    ("王者荣耀秋名山战队交流10群", ["王者荣耀秋名山战队交流10群", "16:34", "1条未读"], "我爱看： 材质"),
    (".紸角.頹廢,", [".紸角.頹廢,", "16:03", "[聊天记录]"], "[聊天记录]"),
    ("QQ游戏中心", ["QQ游戏中心", "昨天15:31", "推广"], "推广"),
    ("灵狐者", ["灵狐者", "星期三", "免打扰"], "tt： @全体成员"),
    ("德洛克", ["德洛克", "星期一", "你已被移出群聊"], "你已被移出群聊"),
    ("王者荣耀秋名山战队交流14裙",
     ["王者荣耀秋名山战队交流14裙", "11/13", "你已被移出群聊"], "你已被移出群聊"),
    ("许愿成为兵马俑因为守嬴政的很爽",
     ["许愿成为兵马俑因为守嬴政的很爽", "11/08", "该群已被群主解散"], "该群已被群主解散"),
    ("ACC次元社Z", ["ACC次元社Z", "10/30"], "一 加入了群聊。"),
]
_live_names = [n for n, tx, sm in _REAL
               if G.session_is_live({"name": n, "texts": tx, "summary": sm},
                                    now=_NOW, max_age_days=3)[0]]
check("回归：8 个真实会话只剩 2 个活跃", len(_live_names), 2)
check("回归：活的是秋名山和紸角", _live_names,
      ["王者荣耀秋名山战队交流10群", ".紸角.頹廢,"])

# 命令行必须把阈值透给子进程（防回退）
_argv_links = A.build_argv("links", {}, type("X", (), {
    "max_chats": 12, "max_cards": 3, "deep_now": False,
    "session_max_age_days": 3.0})())
check("links 带 --max-age-days", "--max-age-days" in _argv_links, True)
_argv_deep = A.build_argv("links", {}, type("X", (), {
    "max_chats": 12, "max_cards": 3, "deep_now": True, "deep_pages": 15,
    "session_max_age_days": 3.0})())
check("深度 links 也带 --max-age-days", "--max-age-days" in _argv_deep, True)
_argv_hunt = A.build_argv("hunt", {}, type("X", (), {
    "max_groups": 8, "max_cards_per_group": 2, "max_videos": 4,
    "video_wait": 90, "max_scroll": 4, "work_size": "1180x940",
    "session_max_age_days": 3.0})())
check("hunt 带 --max-age-days", "--max-age-days" in _argv_hunt, True)
# forward 只认「当前会话」，而 QQ 常停在死群（实测停 ACC次元社Z 22 天）→ 必须先切活群
_argv_fwd = A.build_argv("forward", {}, type("X", (), {
    "max_cards": 3, "card_wait": 12.0, "fwd_scroll": 8,
    "forward_videos": 1, "video_wait": 90,
    "session_max_age_days": 3.0})())
check("forward 先切到活跃会话", "--switch-live" in _argv_fwd, True)
check("forward 也带 --max-age-days", "--max-age-days" in _argv_fwd, True)
_fwd_src = open(os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "forward_images.py"), encoding="utf-8").read()
check("forward 用 session_is_live 选会话", "session_is_live" in _fwd_src, True)

print("\n%d 项通过, %d 项失败" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
