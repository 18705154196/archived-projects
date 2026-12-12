# -*- coding: utf-8 -*-
"""guard -- 全自动流程的三道闸门：别打扰人、别反复拉历史、别留痕迹。

设计目标（对应用户 2026-11-15 的三条要求）：
  1) 不要短时间反复去拉过去的聊天记录 —— 每个群/会话有冷却 + 失败指数退避 +
     当日次数上限；同一张卡片（msgid）记过一次就永不重复点。断点存盘，重启接着来。
  2) 不要影响桌面正常办公 —— 用户一动键鼠就自动让路；前台是 QQ 时绝不动它；
     操作期间窗口用 DWM cloak 抹掉（不可见、不进 Alt+Tab、不吞点击）。
  3) 一键启动后不再需要人点 —— 所有判断都变成可自测的纯函数 + 一个状态文件。

为什么单独一个模块：auto.py 只该做「排班」，闸门逻辑要能单元测试，
不能散在调度循环里靠 print 调试。
"""
import ctypes
import datetime
import json
import os
import re
import time
from ctypes import wintypes

BASE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(BASE, "guard_state.json")

DEFAULT_INTERVAL = 900      # 同一作业的常规间隔：15 分钟
DEFAULT_CAP = 21600         # 退避上限：6 小时
DEFAULT_DAILY = 12          # 向后兼容的旧日上限（auto.py 已改用动态配额）
DEFAULT_IDLE = 300          # 用户静止多少秒后才允许动 QQ（默认 5 分钟）
# ★ 2026-11-18 从 90 秒上调到 300 秒（5 分钟），依据是本机真实日志分布：
#   318 个让路采样点里，0-30s 占 82.1%、30-60s 占 8.8%、60-90s 占 8.8%，
#   90-300s 只占 0.3%。而 101 次作业启动点里有 40 次是「你只离开 90~300 秒」
#   （去倒水/上厕所/接电话的时长）——90 秒阈值会把这些短暂离开全当成人不在，
#   白白动 QQ。300 秒正好卡在分布的自然断层上：短暂离开全挡掉，真离开全保留。

# ★ 2026-11-18：把死的「每天 12 轮」改成按实际空闲动态分配。
# 旧规则凌晨一口气跑满 12 轮，白天你再离开几小时也因「今日已达上限」一轮不动。
# 新规则只累计「你确实不在电脑前」的时段（idle >= min_idle），离开越久配额越多；
# 人在电脑前时不累计、也不消耗。interval（15/30 分钟）仍是真正的限流阀。
IDLE_BUDGET_BASE = 4        # 保底轮数：哪怕只离开一小会，也够各作业跑几轮
IDLE_SEC_PER_RUN = 600      # 每累计 10 分钟有效空闲，净增 1 轮可执行额度
IDLE_BUDGET_CAP = 96        # 绝对封顶（≈24 小时每 15 分钟一轮，纯防跑飞，正常碰不到）

# ★ 2026-11-19：分级抓取。用户提出「离开 5 分钟走现在的浅层，离开 2~3 小时后
#   （夜里下班）走深度抓取，允许前台回滚翻历史」。
#   为什么必须分级：深度抓取要把 QQ 提到前台、点消息列表拿焦点、发 PageUp 翻页，
#   会短暂占用前台与键鼠（实测 11-19：连翻 6 页翻出 10 条更早历史，机制成立）。
#   这种操作绝不能在人可能回来时跑 —— 否则他一坐下就看到 QQ 在自动翻页。
#   所以只在整个时段「连续离开 ≥ deep_idle」时启用；default 2 小时（用户说 2~3 小时，
#   取下限 2 小时，既覆盖傍晚下班到夜里，又不至于刚离开一会儿就翻历史）。
DEEP_IDLE = 7200            # 连续离开 2 小时 → 进入深度抓取时段


# ============================================================ 纯函数（可单测）

def today_str(now=None):
    return time.strftime("%Y-%m-%d", time.localtime(now if now is not None else time.time()))


def backoff_seconds(fails, base=DEFAULT_INTERVAL, cap=DEFAULT_CAP):
    """连续失败 n 次后的等待秒数：base, 2base, 4base... 封顶 cap。"""
    if fails <= 0:
        return base
    step = base * (2 ** min(fails, 10))
    return int(min(step, cap))


def new_job(now=None):
    return {"last": 0, "fails": 0, "next": 0, "day": today_str(now), "runs_today": 0}


def roll_day(rec, now=None):
    """跨天把当日计数清零（就地改，返回 True 表示发生了跨天）。"""
    d = today_str(now)
    if rec.get("day") != d:
        rec["day"] = d
        rec["runs_today"] = 0
        return True
    return False


def job_due(rec, now=None, interval=DEFAULT_INTERVAL, daily=DEFAULT_DAILY):
    """返回 (是否该跑, 还要等多少秒, 原因)。原因用于日志，便于解释「为什么没干活」。"""
    now = time.time() if now is None else now
    rec = rec or new_job(now)
    if rec.get("day") != today_str(now):
        # 跨天视为全新配额，但仍受 next（退避）约束
        runs = 0
    else:
        runs = int(rec.get("runs_today") or 0)
    if runs >= daily:
        return False, 0, "今日已达上限(%d 轮)" % daily
    nxt = float(rec.get("next") or 0)
    if nxt > now:
        return False, int(nxt - now), "冷却中(退避)"
    last = float(rec.get("last") or 0)
    if last and (now - last) < interval:
        return False, int(interval - (now - last)), "未到间隔"
    return True, 0, "到期"


def bump(rec, ok, now=None, interval=DEFAULT_INTERVAL,
         base=DEFAULT_INTERVAL, cap=DEFAULT_CAP):
    """记一次执行结果：成功清退避、失败翻倍。返回改动后的记录。"""
    now = time.time() if now is None else now
    rec = dict(rec or new_job(now))
    roll_day(rec, now)
    rec["last"] = int(now)
    rec["runs_today"] = int(rec.get("runs_today") or 0) + 1
    if ok:
        rec["fails"] = 0
        rec["next"] = int(now + interval)
        rec["last_error"] = ""
    else:
        rec["fails"] = int(rec.get("fails") or 0) + 1
        wait = backoff_seconds(rec["fails"], base=base, cap=cap)
        rec["next"] = int(now + wait)
        rec["last_error"] = "第 %d 次失败，退避 %d 秒" % (rec["fails"], wait)
    return rec


def accrue_idle_budget(state, now=None, idle_seconds=None, min_idle=DEFAULT_IDLE,
                       base=IDLE_BUDGET_BASE, per_run=IDLE_SEC_PER_RUN,
                       cap=IDLE_BUDGET_CAP):
    """按「今天实际空闲了多久」动态算出界面作业的轮数上限。

    2026-11-18 替代固定的 DEFAULT_DAILY=12：
      旧规则凌晨空闲一口气跑满 12 轮，白天你再离开几小时也一轮不动 —— 不合理。
      新规则只累计你**确实不在电脑前**的秒数（idle >= min_idle 的时段才计入），
      每满 per_run 秒多给 1 轮，保底 base、封顶 cap。你离开越久、能跑越多；
      人在电脑前时既不累计也不消耗，interval（15/30 分钟）仍是真正的限流阀。

    就地更新 state 的 idle_day / idle_idle_sec / idle_last_ts，
    返回 (今日动态上限, 今日累计空闲秒数)。
    —— 刻意不在本函数里 save_state，由调用方（auto.py）统一存盘。
    """
    now = time.time() if now is None else now
    state = state if isinstance(state, dict) else {}
    day = today_str(now)
    if state.get("idle_day") != day:
        # 跨天：空闲预算清零，重新累计；采样基准设为当前，避免首帧 dt 巨大
        state["idle_day"] = day
        state["idle_idle_sec"] = 0.0
        state["idle_last_ts"] = now
    idle_sec = float(state.get("idle_idle_sec") or 0.0)
    last_ts = float(state.get("idle_last_ts") or 0.0)
    dt = float(now) - last_ts
    # 首帧 / 上次时间异常（比如改过系统时钟）：这一次只校准基准，不累计
    if last_ts <= 0 or dt < 0 or dt > 3600:
        dt = 0.0
    # 只累计「这段采样间隔里人确实不在」的时长（当前空闲已过阈值才算）。
    # 用采样间隔 dt 而非 idle 快照，避免每 30 秒把同一段空闲重复累加。
    if idle_seconds is not None and idle_seconds >= min_idle:
        idle_sec += dt
    state["idle_idle_sec"] = idle_sec
    state["idle_last_ts"] = now
    # ★ 关键：把「今天已经跑过的轮数」也算进额度基数。否则凌晨旧进程跑满 12 轮后，
    #   新进程的动态上限（保底 4）反而低于已跑数，白天要离开 80 分钟才解冻 —— 卡死。
    #   净效果：每离开 per_run 秒，额度就比已跑数多 1 轮，随时离开随时能接着干；
    #   只有连续离开到绝对封顶（正常碰不到）才停，interval 仍是真正的限流阀。
    runs = 0
    for rec in (state.get("jobs") or {}).values():
        if isinstance(rec, dict):
            runs = max(runs, int(rec.get("runs_today") or 0))
    allowance = base + runs + int(idle_sec // per_run)
    allowed = int(min(cap, allowance))
    return allowed, idle_sec


def window_mode(width):
    """按 QQ 主窗口宽度判断界面模式（纯函数）。

    2026-11-15 真机实测：
      经典模式（竖排窄面板）= 320x659，会话列表能读到，但**聊天窗口是独立的**，
      点会话项不弹窗、消息项 ml-item 一个都读不到 → 自动化全程空转；
      而且经典模式的「贴边自动隐藏」会把窗口挪出屏幕边缘，实测那种状态
      Chromium 直接丢弃投递与真实按键（同 03:40 的结论）。
      效率模式（宽屏）= 900 以上，全部功能已验证可用。
    所以宁可停下来说清楚，也不要在经典模式里乱点。
    """
    try:
        w = int(width)
    except Exception:
        return "未知"
    if w >= 560:
        return "效率模式"
    if w >= 200:
        return "经典模式"
    return "未知"


class InputIdleGate:
    """隔离「作业自己的合成输入」对空闲时钟的污染（2026-11-19 实测 bug）。

    背景：界面作业里的 `scroll_page`（真实 keybd_event）和视频补点
    （真实 mouse_event）会重置 Windows 的 GetLastInputInfo —— 也就是键盘鼠标
    空闲时钟。人明明不在，作业自己按了一下 PageUp，时钟归零，主循环立刻误判
    「你回来了」→ QQ 提前归位主屏、后续 links 作业一直让路。
    日志实证：09:18:53 forward 翻页后，空闲 14s→44s→74s 单调增长（没人在动），
    但 09:19:07 就已经按「人在」处理了。

    原理：作业开始前先锚定一次「人确实不在」（anchor_idle >= min_idle）。
    作业期间主循环阻塞在 run_tool 里、不采样；作业结束后重新采样，此时
    作业进程已退出、不可能再有合成输入。于是：
      · idle 单调增长 → 仍是作业残留，维持「人不在」；
      · idle 比上次采样**明显下降** → 只可能是真人动了键鼠 → 判定人回来。
    这样既不让脚本误伤，又保证你真回来时能第一时间归位。

    用法：作业启动前调用 arm()；之后每次拿 idle 都过一遍 feed()。
    """
    DROP_TOL = 2.0   # 下降超过 2 秒才算真人输入，避免采样抖动

    def __init__(self):
        self.armed = False
        self.peak = None    # 作业结束后见过的最大 idle（爬升基线）
        self.min_idle = DEFAULT_IDLE

    def arm(self, idle_seconds, min_idle=DEFAULT_IDLE):
        """作业启动前锚定「人不在」；idle 未知时不锚定（退回普通判定）。"""
        if idle_seconds is None or idle_seconds < min_idle:
            self.disarm()
            return
        self.armed = True
        self.peak = None       # 等作业结束后第一次采样重置基线
        self.min_idle = min_idle

    def feed(self, idle_seconds):
        """返回修正后的 idle。未锚定则原样返回。"""
        if not self.armed or idle_seconds is None:
            return idle_seconds
        cur = float(idle_seconds)
        if self.peak is None:
            # 作业结束后第一次采样：这是脚本残留的低读数，只作基线，不判下降。
            self.peak = cur
            return max(cur, self.min_idle)
        if cur < self.peak - self.DROP_TOL:
            # 曾爬升过、现在明显回落 → 真人动了键鼠 → 解除隔离，如实上报。
            self.disarm()
            return cur
        if cur > self.peak:
            self.peak = cur
        return max(cur, self.min_idle)   # 继续压住「人不在」

    def disarm(self):
        """停止/异常收尾时清状态。"""
        self.armed = False
        self.peak = None


def keep_on_primary(idle_seconds, min_idle=DEFAULT_IDLE):
    """空闲不足阈值（或取不到空闲）→ 判定为「人在电脑前」。

    ★ 2026-11-19：用户最终改回「开关开着就一直在藏身屏」，藏身位置不再由
    本函数决定（auto.py 的 park_tick 已无条件 park_all）。此函数保留仅用于
    让路语义的纯函数表达与自测，不影响实际藏身行为。
    """
    return idle_seconds is None or idle_seconds < min_idle


def should_skip_for_user(idle_seconds, foreground_is_qq, min_idle=DEFAULT_IDLE,
                         allow_when_qq_front=False, park_active=False):
    """要不要为「用户正在用电脑」让路。返回 (是否让路, 原因)。

    规则刻意简单：前台是 QQ —— 人在聊天，一定让路（否则会抢走他的输入焦点）；
    否则只要最近 min_idle 秒内动过键鼠，也让路。

    ★ 2026-11-17 藏身屏例外：开关开着时，auto.py 会把 QQ 的所有窗口挪到
    那块看不见的虚拟屏上。此时**前台窗口恒为 QQ**（Windows 只认前台不认屏幕），
    但用户根本看不见、也碰不到它 —— 这条「QQ 在前台」信号变成永远为真的
    假告警，实测让它整夜空转 93 次、一次界面作业都没跑。
    所以藏身屏激活（park_active=True）时，前台判据失效，只按
    **键鼠空闲时间**判断：人动了就让路，人没动就干活。这正是开关的语义
    —— 「点了开关 + 人不在电脑前 = 开始工作」。
    """
    if (foreground_is_qq and not allow_when_qq_front and not park_active):
        return True, "QQ 在前台（你可能正在用）"
    if idle_seconds is not None and idle_seconds < min_idle:
        return True, "你刚才还在操作（空闲 %.0fs < %.0fs）" % (idle_seconds, min_idle)
    return False, ""


def is_deep_window(idle_seconds, deep_idle=DEEP_IDLE):
    """当前是否处于「深度抓取时段」——用户已连续离开 >= deep_idle 秒。

    ★ 2026-11-19 晚实测：**不要用这个函数直接判深度**，改用 track_away +
    away_seconds + is_deep_away。原因见 track_away 的注释：
    空闲秒数的物理上限是「两次界面作业的间隔」，永远到不了 2 小时。

    保留此函数供「单次快照」场景使用（比如手工调试）。
    取不到空闲（None）一律判 False：宁可少抓，也不在不确定时抢前台。
    """
    if idle_seconds is None:
        return False
    return float(idle_seconds) >= float(deep_idle)


def track_away(st, now, idle_seconds, min_idle=DEFAULT_IDLE, low_limit=360.0):
    """追踪「连续离开」，返回新的状态 dict（{"since": 起点, "low": 低读数起始}）。

    ★ 为什么不能直接拿 idle_seconds 比 deep_idle（2026-11-19 23:30 定位）：
      界面作业每次翻页 / 点卡片 / 点视频都用真实 keybd_event / mouse_event，
      会把 Windows 空闲时钟打回 0。于是「当前空闲」的物理上限只有两次作业的
      间隔（forward 每 15 分钟一次，实测读数在 0~884 之间循环），永远到不了
      7200 秒 —— 11-19 整晚无人 4.7 小时，日志里一条 [深度] 都没有。
      铁证：links 作业开始时的空闲读数 739→710→685→623→591→559→499→472
      单调递减，每次都等于「上次 forward 结束后过了多久」。

    ★ 为什么还要 low（低读数计时）而不是只看 keep_alive：
      作业结束后空闲从 0 爬回 min_idle 要 **300 秒**，这段 raw < 阈值但人一直
      不在。若在此期间就判「人回来了」，起点会被反复清空，仍到不了 2 小时
      （自测 got=854 就是这么暴露的）。所以只有低读数**持续超过 low_limit**
      （> 爬升时间）才认定是真人回来了 —— 真人在用，时钟就一直上不去。

    参数：
      st            {"since": 连续离开起点墙钟 或 None, "low": 低读数起始 或 None}
      now           当前墙钟
      idle_seconds  **原始**空闲秒数（不能传 gate 修正后的值）
      low_limit     低读数持续多久算人回来（默认 360 秒，须 > 300 秒爬升期）
    返回新的 st（dict）。
    """
    st = dict(st) if isinstance(st, dict) else {}
    st.setdefault("since", None)
    st.setdefault("low", None)
    if idle_seconds is None:
        return st                      # 取不到就保守沿用，不擅自清空
    cur = float(idle_seconds)
    if cur >= float(min_idle):
        # 时钟没被打断：cur 就是准确的连续离开时长，反推起点最准
        if st["since"] is None:
            st["since"] = float(now) - cur
        st["low"] = None               # 回到阈值以上，低读数计时清零
        return st
    # 低读数：可能只是脚本点击后的爬升期，也可能是人回来了
    if st["low"] is None:
        st["low"] = float(now)
    if float(now) - float(st["low"]) >= float(low_limit):
        st["since"] = None             # 持续低头 = 真人在用电脑
        st["low"] = None
    return st


def away_seconds(away_since, now):
    """连续离开多少秒；None（人在电脑前）返回 0。纯函数。"""
    if away_since is None:
        return 0.0
    return max(0.0, float(now) - float(away_since))


def is_deep_away(away_sec, deep_idle=DEEP_IDLE):
    """连续离开时长是否达到深度阈值。纯函数。"""
    return float(away_sec or 0.0) >= float(deep_idle)


# ==================================================== 这个会话值得点开吗
# 2026-11-21 用户指出：新 QQ 上真正活跃的群只剩一两个，其余是禁言 / 已解散 /
# 已被移出，但 links 每轮仍把会话列表前 8 个全部点开、每个翻 9~15 页，
# 七成时间花在死群上。会话项本身带这两个信号，不用猜、也不用维护群名单：
#   · 最后消息时间（实测 texts 里写作 16:34 / 昨天15:31 / 星期三 / 11/13 / 2025/11/13）
#   · 死群摘要明写「你已被移出群聊」「该群已被群主解散」

DEAD_SESSION_MARKERS = (
    "你已被移出群聊", "你已被群主移出", "你已退出该群",
    "该群已被群主解散", "该群已解散", "该群已被解散",
    "本群已解散", "群聊已解散",
)

_WEEKDAY_CN = {"一": 0, "二": 1, "三": 2, "四": 3,
               "五": 4, "六": 5, "日": 6, "天": 6}

# 不是群、也不是私聊的系统会话：点开只有推广/通知，翻页拿不到任何东西。
# 只列实测见过的固定名称（2026-11-21 会话列表里出现过 QQ游戏中心），不靠猜测。
SYSTEM_SESSION_NAMES = ("QQ游戏中心", "QQ团队", "QQ邮箱提醒", "QQ安全中心",
                        "腾讯新闻", "订阅号", "服务号", "QQ会员", "QQ钱包")


def parse_session_time(text, now=None):
    """会话列表里的时间文本 → epoch 秒；认不出返回 None。纯函数。

    只认实测见过的写法，其它一律返回 None，由调用方保守处理：
        16:34       今天
        昨天15:31   昨天
        星期三      本周内最近的那个（含今天）
        11/13       今年；算出来晚于今天则视为去年
        2025/11/13  明确年份
    """
    if not text:
        return None
    t = str(text).strip().replace(" ", "").replace("\u3000", "")
    if not t:
        return None
    now = time.time() if now is None else float(now)
    cur = datetime.datetime.fromtimestamp(now)

    m = re.match(r"^(\d{1,2}):(\d{2})$", t)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        if hh > 23 or mm > 59:
            return None
        cand = cur.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand.timestamp() > now + 120:     # QQ 不显示未来时间，那是昨天的
            cand -= datetime.timedelta(days=1)
        return cand.timestamp()

    m = re.match(r"^昨天(\d{1,2}):(\d{2})$", t)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        if hh > 23 or mm > 59:
            return None
        cand = cur.replace(hour=hh, minute=mm, second=0, microsecond=0)
        return (cand - datetime.timedelta(days=1)).timestamp()

    m = re.match(r"^星期([一二三四五六日天])$", t)
    if m:
        back = (cur.weekday() - _WEEKDAY_CN[m.group(1)]) % 7
        cand = (cur - datetime.timedelta(days=back)).replace(
            hour=12, minute=0, second=0, microsecond=0)
        return cand.timestamp()

    m = re.match(r"^(\d{4})[/-](\d{1,2})[/-](\d{1,2})$", t)
    if m:
        try:
            return datetime.datetime(int(m.group(1)), int(m.group(2)),
                                     int(m.group(3)), 12).timestamp()
        except ValueError:
            return None

    m = re.match(r"^(\d{1,2})/(\d{1,2})$", t)
    if m:
        mm, dd = int(m.group(1)), int(m.group(2))
        try:
            cand = datetime.datetime(cur.year, mm, dd, 12)
        except ValueError:
            return None
        if cand.timestamp() > now + 86400:   # 年内不该晚于今天 → 是去年
            try:
                cand = datetime.datetime(cur.year - 1, mm, dd, 12)
            except ValueError:
                return None
        return cand.timestamp()
    return None


def session_last_active(row, now=None):
    """从会话项里取「最后消息时间」（第一个能解析的时间文本）。纯函数。"""
    for t in (row or {}).get("texts") or []:
        ts = parse_session_time(t, now)
        if ts is not None:
            return ts
    return None


def dead_session_reason(row):
    """摘要/文本里明写已解散或被移出时返回该标记词，否则返回空串。纯函数。"""
    s = str((row or {}).get("summary") or "")
    for k in DEAD_SESSION_MARKERS:
        if k in s:
            return k
    for t in (row or {}).get("texts") or []:
        for k in DEAD_SESSION_MARKERS:
            if k in str(t):
                return k
    return ""


def session_is_live(row, now=None, max_age_days=3):
    """这个会话值不值得点开/翻页。返回 (bool, 原因)。纯函数。

    只判两条，都不猜：
      1) 摘要明写已解散 / 已被移出 → 不值得（死群再怎么点也不会有新消息）
      2) 最后消息时间超过 max_age_days 天 → 不值得（禁言群、沉寂群）
    max_age_days <= 0 表示不按时间过滤。读不出时间时**照旧处理**：
    宁可多点一次，也不能漏掉真正活跃的群。系统会话（QQ游戏中心等）直接跳过。
    """
    name = str((row or {}).get("name") or "").strip()
    if name.rstrip(",") in SYSTEM_SESSION_NAMES:
        return False, "系统会话(%s)" % name
    why = dead_session_reason(row)
    if why:
        return False, "已失效(%s)" % why
    ts = session_last_active(row, now)
    if ts is None:
        return True, "读不到时间，保守处理"
    now = time.time() if now is None else float(now)
    age_days = max(0.0, (now - ts) / 86400.0)
    if max_age_days and float(max_age_days) > 0 and age_days > float(max_age_days):
        return False, "最后消息 %.1f 天前（阈值 %g 天）" % (age_days, max_age_days)
    return True, "%.1f 天内有消息" % age_days


def pick_next(jobs, now=None, daily=DEFAULT_DAILY, default_interval=DEFAULT_INTERVAL):
    """从 {名字: 记录} 里挑最该跑的一个。返回 (名字 或 None, 原因字典)。

    优先级：等得最久的先跑（last 最小），这样不会某个作业永远饿死。
    每个作业的间隔可以写在记录里的 interval 字段，没写就用 default_interval。
    """
    ready = []
    reasons = {}
    for name, rec in (jobs or {}).items():
        iv = int((rec or {}).get("interval") or default_interval)
        ok, wait, why = job_due(rec, now, iv, daily)
        reasons[name] = why
        if ok:
            ready.append((float((rec or {}).get("last") or 0), name))
    if not ready:
        return None, reasons
    ready.sort()
    return ready[0][1], reasons


# ============================================================ 状态文件

def load_state(path=STATE):
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            raise ValueError("root not dict")
    except (OSError, ValueError):
        d = {}
    d.setdefault("version", 1)
    d.setdefault("jobs", {})
    d.setdefault("stats", {"rounds": 0, "ui_runs": 0, "skipped": 0})
    return d


def save_state(state, path=STATE):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ============================================================ 用户活动检测

class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def user_idle_seconds(u32=None, k32=None):
    """距最后一次键鼠输入的秒数。取不到返回 None（调用方按「未知」处理）。"""
    try:
        u32 = u32 or ctypes.WinDLL("user32", use_last_error=True)
        k32 = k32 or ctypes.WinDLL("kernel32", use_last_error=True)
        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not u32.GetLastInputInfo(ctypes.byref(info)):
            return None
        tick = k32.GetTickCount()
        return max(0.0, (tick - info.dwTime) / 1000.0)
    except Exception:
        return None


def foreground_pid(u32=None):
    try:
        u32 = u32 or ctypes.WinDLL("user32", use_last_error=True)
        h = u32.GetForegroundWindow()
        if not h:
            return 0
        pid = wintypes.DWORD()
        u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


def foreground_is_qq(qq_pids, u32=None):
    """前台窗口是不是 QQ（含子进程，因为聊天区在 renderer 里）。"""
    pid = foreground_pid(u32)
    return bool(pid) and int(pid) in {int(p) for p in (qq_pids or ())}


# ============================================================ DWM cloak

DWMWA_CLOAK = 13
DWMWA_CLOAKED = 14


def _dwm():
    return ctypes.WinDLL("dwmapi", use_last_error=True)


def set_cloak(hwnd, on, dwm=None):
    """把窗口交给 DWM「不合成」：肉眼消失、不进 Alt+Tab、不接收点击。

    与 11-13 事故的区别：不改 WS_VISIBLE、不改窗口尺寸/位置、不 ShowWindow，
    Windows 虚拟桌面切换窗口时用的就是这一位，属官方机制。返回 hr（0=成功）。
    """
    try:
        dwm = dwm or _dwm()
        v = wintypes.DWORD(1 if on else 0)
        return dwm.DwmSetWindowAttribute(wintypes.HWND(int(hwnd)), DWMWA_CLOAK,
                                        ctypes.byref(v), ctypes.sizeof(v)) & 0xFFFFFFFF
    except Exception:
        return 0xFFFFFFFF


def cloak_state(hwnd, dwm=None):
    """返回 (cloaked_bits, hr)。bits&1 = 应用层 cloak 生效。"""
    try:
        dwm = dwm or _dwm()
        v = wintypes.DWORD(0)
        hr = dwm.DwmGetWindowAttribute(wintypes.HWND(int(hwnd)), DWMWA_CLOAKED,
                                       ctypes.byref(v), ctypes.sizeof(v))
        return v.value, hr & 0xFFFFFFFF
    except Exception:
        return 0, 0xFFFFFFFF


def cloak_verdict(before_nodes, cloaked_nodes, cloak_bits, node_ratio=0.95):
    """cloak 自检结论：既生效、又没把 UIA 树弄断，才算可用。

    返回 (可用?, 说明)。node_ratio 留 5% 余量（节点数会因懒加载轻微浮动）。
    """
    if not cloak_bits:
        return False, "DWM 拒绝 cloak（可能窗口当前不可见，或系统不支持）"
    if before_nodes <= 100:
        return False, "窗口本身没内容（UIA 只有 %d 个节点，可能不在可见状态）" % before_nodes
    if cloaked_nodes < before_nodes * node_ratio:
        return False, "cloak 后 UIA 节点从 %d 掉到 %d，会断掉点击链路" % (before_nodes, cloaked_nodes)
    return True, "cloak 生效且 UIA 完好（%d → %d 节点）" % (before_nodes, cloaked_nodes)
