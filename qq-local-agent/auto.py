# -*- coding: utf-8 -*-
"""auto -- 一键全自动：点一次，之后自己收视频/收图，不再需要人守着点 cmd。

一条流水线，三种作业串行跑（任一时刻只有一个子进程碰 QQ 界面，避免互相抢）：
  1) 归集      每 20 秒  纯本地硬链接，把 QQ 已下载的原件搬进 output\\（不碰界面）
  2) 收转发图  每 15 分钟  花几秒点开当前会话里的转发卡片，让 QQ 下原件
  3) 巡群      每 15 分钟  逐个进群找含视频的合并转发并收下

三道闸门（都在 guard.py，可单测）：
  * 人优先：你正在动键鼠、或 QQ 在前台 → 本轮 UI 作业直接让路，只做本地归集
  * 不回头：每个群/会话有冷却与失败退避，同一张卡片只点一次，状态落盘可续跑
  * 不留痕：能把 QQ 主窗口 DWM cloak 掉就 cloak（桌面看不见、不吞点击），
            不行就退化成子进程自带的 alpha=2 隐形

明确做不到的事（不粉饰）：
  * 无法把收进托盘的 QQ 主窗口自动唤出 —— 托盘里根本没有 QQ 图标（2026-11-15
    实测只枚举到网络/音量两个系统图标），二次运行 QQ.exe 也只激活实例不弹窗。
    所以第一次需要你从托盘点开 QQ 一次；之后程序会一直替你把它藏着。
  * 无法凭空拿到没下载的原件：转发卡片必须点开一次，QQ 才会下媒体。
"""
import argparse
import ctypes
import json
import os
import re
import subprocess
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
LOG = os.path.join(BASE, "auto.log")
LOG_LIMIT = 1024 * 1024
# 开关（switch.py）与本进程的握手协议：
#   开关启动 → 本进程每几秒刷新 auto_status.json（pid/rounds/心跳）
#   开关停止 → 开关写 auto_stop.flag，本进程看到后中止子进程并收尾
STOP_FLAG = os.path.join(BASE, "auto_stop.flag")
STATUS_FILE = os.path.join(BASE, "auto_status.json")
TMPDIR = os.path.join(BASE, "_tmp")
MUTEX_NAME = "Local\\qq_local_agent_serve_v1"
# ↑ 故意和 serve.py 用同一把锁：两者都在跑 media_sink.py，而 media_sink 会写同一个
#   state.json。各用各的锁 = 两个进程同时归集、互相覆盖游标（2026-11-15 发现）。
#   共用之后，先起的那个占锁，后起的直接提示「已有一个在运行」。
ERROR_ALREADY_EXISTS = 183

sys.path.insert(0, BASE)
import guard  # noqa: E402
import procutil as _pu  # noqa: E402  子进程静默（不闪黑框）
from check_env import qq_processes  # noqa: E402
from run import load_cfg, sink_argv, resolve  # noqa: E402
from verify_ui import flagged  # noqa: E402

JOB_SINK = "sink"
JOB_FORWARD = "forward"
JOB_HUNT = "hunt"
JOB_LINKS = "links"     # 展开转发 → 提链接 → 合并进链接库（管道是纯本地，不需让路）

# 链接管道解释器与脚本：与「展开转发并提链接.cmd」完全同一条链路，只是并进常驻。
LINK_PY = r"D:\media-extract\python\python.exe"
LINK_SCRIPT = r"D:\media-extract\tools\qq_links_pipeline.py"
THREADS_DIR = os.path.join(BASE, "threads")

# 子进程返回码的含义：区分「环境没准备好」和「真的失败」。
# 前者不该累积退避，否则你把 QQ 收进托盘一晚上，退避就被顶到 6 小时。
SKIP_RC = {
    "forward": {1: "找不到 Pic 缓存目录", 2: "读不到当前会话",
                3: "QQ 窗口不可见 / 没带无障碍启动", 4: "缺少知情开关",
                6: "当前是经典模式（窄面板），需切回效率模式"},
    "hunt": {3: "QQ 未带无障碍启动 / UIA 初始化失败", 4: "没有可见的 QQ 主窗口",
             6: "当前是经典模式（窄面板），需切回效率模式"},
    "links": {3: "展开转发缺少知情开关", 4: "找不到可见的 QQ 主窗口"},
}
FAIL_RC = {
    "forward": {5: "点击或等待过程出错"},
    "hunt": {5: "点击或等待过程出错"},
    "links": {5: "展开转发过程出错"},
}


# ============================================================ 纯函数

RE_HUNT = re.compile(r"进群\s*(\d+).*?点开卡片\s*(\d+).*?收到视频\s*(\d+)")
RE_FWD = re.compile(r"收到\s*(\d+)\s*张")


def classify_rc(tool, rc):
    """把返回码翻译成 ok / skip / fail，并给出人话原因。"""
    if rc == 0:
        return "ok", "完成"
    skip = SKIP_RC.get(tool, {})
    if rc in skip:
        return "skip", skip[rc]
    fail = FAIL_RC.get(tool, {})
    if rc in fail:
        return "fail", fail[rc]
    return "fail", "返回码 %s" % rc


def parse_stats(tool, text):
    """从输出里抠统计数字；抠不到返回 {}（不编造 0）。"""
    text = text or ""
    if tool == "hunt":
        m = RE_HUNT.search(text)
        if m:
            return {"groups": int(m.group(1)), "cards": int(m.group(2)),
                    "videos": int(m.group(3))}
        return {}
    if tool == "forward":
        m = RE_FWD.search(text)
        if m:
            return {"images": int(m.group(1))}
        return {}
    if tool == "links":
        # thread_expand 输出形如：处理 6 个会话 | 收录 20 条 | 点开卡片 3 张
        m = re.search(r"处理\s*(\d+)\s*个会话.*?收录\s*(\d+)\s*条.*?点开卡片\s*(\d+)\s*张",
                      text or "")
        if m:
            return {"chats": int(m.group(1)), "rows": int(m.group(2)),
                    "cards": int(m.group(3))}
        m = re.search(r"收录\s*(\d+)\s*条", text or "")
        if m:
            return {"rows": int(m.group(1))}
        return {}
    return {}


def build_argv(tool, cfg, args):
    """拼子进程命令行。UI 作业一律带 --commit 与知情开关（由本进程对闸门负责）。"""
    if tool == "sink":
        return [PY] + sink_argv(cfg, dry_run=bool(getattr(args, "dry_run", False)))
    if tool == "forward":
        a = [PY, os.path.join(BASE, "forward_images.py"),
             "--commit", "--i-allow-ui-clicks", "--sink",
             # ★ 2026-11-21：先切到活跃会话再干活。否则一直停在最后停留的死群
             #   （实测停在「ACC次元社Z」，22 天没消息），翻 8 页也翻不出卡片。
             "--switch-live",
             "--max-age-days", str(getattr(args, "session_max_age_days", 3.0)),
             "--max-cards", str(args.max_cards),
             "--wait", str(args.card_wait)]
        # 必须允许往上翻：当前会话最新那几张卡片点过之后，更早的卡片都在可视区外，
        # 不翻页的话 forward 每轮 1.2 秒就报「屏幕外还有没处理的转发」然后退出
        # （2026-11-16 实测：一整天都是这样，cards 恒为 0）。
        try:
            fs = int(getattr(args, "fwd_scroll", 0) or 0)
        except Exception:
            fs = 0
        if fs > 0:
            a += ["--scroll", "--max-scroll", str(fs)]
        # 转发卡片里的视频不会因为「点开卡片」就下载，得点封面上的下载圆环。
        # 默认每张卡点 1 个（--forward-videos 0 可关）：视频动辄几百 MB，
        # 一次全点会把 QQ 缓存顶满，所以宁可少点、下轮再点剩下的。
        try:
            fv = int(getattr(args, "forward_videos", 0) or 0)
        except Exception:
            fv = 0
        if fv > 0:
            a += ["--videos", "--max-videos", str(fv),
                  "--video-wait", str(getattr(args, "video_wait", 90))]
        return a
    if tool == "links":
        # 新 QQ（QQNT）正文走 UIA 逐层展开，写进 threads\*.txt。
        # ★ 2026-11-21：先按「最后消息时间 / 是否已解散被移出」剔掉死群，
        #   再按会话列表顺序取前 N 个。实测 8 个会话只有 2 个还活着，
        #   以前每轮把 6 个死群也点开翻十几页，纯浪费。
        _age = str(getattr(args, "session_max_age_days", 3.0))
        a = [PY, os.path.join(BASE, "thread_expand.py"),
             "--all", "--commit", "--i-allow-ui-clicks",
             "--max-chats", str(getattr(args, "max_chats", 12)),
             "--max-cards", str(getattr(args, "max_cards", 3)),
             "--max-age-days", _age]
        # ★ 深度时段（人连续离开 >= deep_idle）：加翻页，把更早的历史卡片翻进
        #   视野再展开。浅层只读当前屏，历史卡片永远读不到（11-19 实测根因）。
        #   深度模式刻意只扫前几个会话、每个会话少点卡片：翻页+展开很重，
        #   夜里跑通比跑全更重要（剩下的下次再补）。
        if getattr(args, "deep_now", False):
            # 2026-11-20 实测放开（原来是 4 会话 / 2 卡 / 10 页）：
            #   5 轮深度平均 72 秒，收录 238 条、点开 14 张卡、链接 +20；
            #   21:29 那轮翻到第 10 页 top 还在变（-1157→-1190→-983），
            #   说明是**撞上页数上限**不是到顶 ⇒ 页数要加；
            #   而浅层本来就能扫 8 个会话，深度只扫 4 个没道理 ⇒ 会话放开到全部。
            #   实测每页基础约 1.8 秒、卡片很少（40 页只点 4 张），
            #   8 会话 × 15 页估算 ~220 秒，离 1800 秒上限仍有余量。
            a = [PY, os.path.join(BASE, "thread_expand.py"),
                 "--all", "--commit", "--i-allow-ui-clicks",
                 "--max-chats", str(min(int(getattr(args, "max_chats", 12)), 8)),
                 "--max-cards", str(int(getattr(args, "max_cards", 3))),
                 "--max-age-days", _age,
                 "--deep-scroll",
                 "--scroll-pages", str(getattr(args, "deep_pages", 15))]
        return a
    if tool == "linkpipe":
        # 纯本地：把 threads\*.txt 合并进链接库，不碰 QQ 界面。
        return [LINK_PY, "-u", LINK_SCRIPT, "--txt-dir", THREADS_DIR]
    if tool == "hunt":
        return [PY, os.path.join(BASE, "group_hunt.py"),
                "--commit", "--i-allow-ui-clicks", "--sink",
                "--max-groups", str(args.max_groups),
                "--max-cards-per-group", str(args.max_cards_per_group),
                "--max-videos", str(args.max_videos),
                "--max-age-days", str(getattr(args, "session_max_age_days", 3.0)),
                "--wait", str(args.video_wait),
                "--max-scroll", str(args.max_scroll),
                "--ghost", "--work-size", args.work_size,
                "--player-guard", "4.0"]
    raise ValueError("unknown tool %r" % tool)


def fmt_gate_wait(wait_secs):
    if wait_secs <= 0:
        return "马上"
    if wait_secs < 90:
        return "%d 秒后" % wait_secs
    return "%d 分钟后" % round(wait_secs / 60.0)


# ============================================================ 窗口 / cloak

def find_main_window(qq_pids, require_visible=True):
    """找 QQ 主窗口（标题 'QQ'、Chrome_WidgetWin_1、面积够大）。只读枚举。"""
    try:
        import win32gui
        import win32process
    except Exception:
        return 0
    best = (0, 0)

    def cb(h, _):
        nonlocal best
        try:
            if win32gui.GetClassName(h) != "Chrome_WidgetWin_1":
                return True
            if win32gui.GetWindowText(h) != "QQ":
                return True
            if require_visible and not win32gui.IsWindowVisible(h):
                return True
            _, pid = win32process.GetWindowThreadProcessId(h)
            if qq_pids and int(pid) not in qq_pids:
                return True
            l, t, r, b = win32gui.GetWindowRect(h)
            area = (r - l) * (b - t)
            if area > best[1]:
                best = (int(h), area)
        except Exception:
            pass
        return True

    win32gui.EnumWindows(cb, None)
    return best[0]


def uia_node_count(hwnd, cap=3000, max_depth=12):
    """数一下 UIA 子树节点（判断窗口里到底有没有内容）。失败返回 -1。"""
    try:
        import uiautomation as auto
        auto.SetGlobalSearchTimeout(1)
        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return -1
        n = 0
        stack = [(root, 0)]
        while stack and n < cap:
            ctl, d = stack.pop()
            n += 1
            if d >= max_depth:
                continue
            try:
                for c in ctl.GetChildren():
                    stack.append((c, d + 1))
            except Exception:
                pass
        return n
    except Exception:
        return -1


def try_cloak(qq_pids, log=print, keep=False):
    """尝试把主窗口 cloak 掉，检查 UIA 树有没有被弄断。返回 (ok, 模式名, 说明)。

    keep=False（默认）时只做自检，测完立刻还原，绝不留隐身状态 —— cloaked 的窗口
    DWM 不合成，留着会让用户从托盘点 QQ「点了没反应」。
    """
    hwnd = find_main_window(qq_pids, require_visible=True)
    if not hwnd:
        return False, "ghost", "主窗口当前不可见（收进托盘了），先用 alpha 隐形"
    before = uia_node_count(hwnd)
    if before <= 100:
        return False, "ghost", "主窗口 UIA 只有 %d 个节点，内容没加载，先不 cloak" % before
    try:
        hr = guard.set_cloak(hwnd, True)
        time.sleep(0.6)
        bits, _ = guard.cloak_state(hwnd)
        after = uia_node_count(hwnd)
        ok, why = guard.cloak_verdict(before, after, bits)
    finally:
        guard.set_cloak(hwnd, False)
    if ok and keep:
        guard.set_cloak(hwnd, True)
        log("[隐身] %s（hwnd=%s，已保持）" % (why, hwnd))
        return True, "cloak", why
    if ok:
        return True, "cloak", why + "（仅自检，已还原）"
    return False, "ghost", why


def uncloak_all(qq_pids, log=print):
    """退出时把 cloak 全撤掉，避免 QQ 一直「开着但看不见」。"""
    try:
        import win32gui
        import win32process
    except Exception:
        return 0
    n = 0

    def cb(h, _):
        nonlocal n
        try:
            _, pid = win32process.GetWindowThreadProcessId(h)
            if qq_pids and int(pid) not in qq_pids:
                return True
            if guard.cloak_state(h)[0]:
                guard.set_cloak(h, False)
                n += 1
        except Exception:
            pass
        return True

    win32gui.EnumWindows(cb, None)
    if n:
        log("[隐身] 已撤掉 %d 个窗口的 cloak" % n)
    return n


# ============================================================ 日志

def log(msg, echo=True):
    """写日志。**这一行 print 曾经把常驻进程打死两次**（2026-11-16）。

    崩溃链条（已实测复现）：巡群子进程按 cp936 输出 → 本进程按 utf-8 硬读成乱码
    （GBK 的 D7B4「状」正好是合法 UTF-8 → ״ U+05F4）→ print 到 936 控制台 →
    UnicodeEncodeError 从循环里抛出去 → finally 把 QQ 归位并退出。
    所以 echo 这里必须容错：宁可显示成 ?，也不能让一行日志杀死整个采集器。
    """
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    if echo:
        try:
            print(line, flush=True)
        except UnicodeEncodeError:
            try:
                enc = getattr(sys.stdout, "encoding", None) or "gbk"
                print(line.encode(enc, "replace").decode(enc, "replace"), flush=True)
            except Exception:
                pass
        except Exception:
            pass
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) >= LOG_LIMIT:
            old = LOG + ".1"
            if os.path.exists(old):
                os.remove(old)
            os.replace(LOG, old)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


# ============================================================ 状态 / 停止握手

RUNNING = True
STAT_STARTED = int(time.time())
# 崩溃原因容器（给 finally 与 auto_status.json 用）。必须是「一个元素的列表」：
# 空列表会让 CRASH[0] 直接 IndexError —— 那会在正常停止时也炸，反而更难查。
CRASH = [""]
STAT = {"rounds": 0, "new": 0, "ui_runs": 0, "skipped": 0,
        "mode": "启动中", "note": "", "next_ui": 0}


def stop_requested():
    """开关写这个文件表示「停」。每轮/每次轮询都会看，所以响应是秒级。"""
    return os.path.exists(STOP_FLAG)


def clear_stop():
    """启动时清掉上次残留的停止标记，否则刚起来就自己退出。"""
    if not os.path.exists(STOP_FLAG):
        return False
    try:
        os.remove(STOP_FLAG)
        return True
    except OSError:
        return False


def write_status(**kw):
    """给开关看的心跳。原子替换（os.replace 不产生回收站残留）。"""
    STAT.update(kw)
    data = dict(STAT)
    data.update({"pid": os.getpid(), "running": bool(RUNNING),
                 "started": STAT_STARTED, "stamp": int(time.time())})
    try:
        tmp = STATUS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, STATUS_FILE)
    except Exception:
        pass


def _kill_soft(p, grace=4.0):
    """先礼后兵：terminate，等 4 秒，还在就 kill。"""
    try:
        p.terminate()
    except Exception:
        pass
    end = time.time() + grace
    while time.time() < end:
        if p.poll() is not None:
            return "terminate"
        time.sleep(0.2)
    try:
        p.kill()
    except Exception:
        pass
    try:
        p.wait(timeout=3)
    except Exception:
        pass
    return "kill"

# ============================================================ 作业执行

def child_env():
    """给子作业的环境：强制 UTF-8 输出。

    ★ 为什么必须显式设：连点 .cmd 时环境里没有 PYTHONIOENCODING，子进程会用
      系统代码页 cp936 写日志；本进程按 utf-8 读就会把中文拆成乱码
      （GBK D7B4「状」→ 合法 UTF-8 → ״ U+05F4），2026-11-16 就是这样把
      常驻进程打死的。设成 utf-8 后两边口径一致，中文和 emoji 都不会出事。
    """
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def read_child_log(path):
    """读子作业日志：先按 UTF-8，再退回 GBK，最后才 replace。

    绝不再用 errors="ignore"：那会把解不开的字节**静默丢掉**，表面「没报错」，
    实际中文全没了，正则抠统计（进群/卡片/视频）也跟着全部失效。
    """
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except Exception:
        return ""
    if not raw:
        return ""
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def run_tool(tool, cfg, args, timeout):
    """跑一个子作业。刻意不用 subprocess.run：它不可中断，点「停止」要干等
    到整个巡群跑完（最长 10 分钟）。这里改成 Popen + 0.4 秒轮询，看到停止
    标记立刻 terminate，并在长作业期间每 5 秒刷一次心跳。"""
    argv = build_argv(tool, cfg, args)
    t0 = time.time()
    out, rc, path = "", -1, None
    hb = 0.0
    try:
        os.makedirs(TMPDIR, exist_ok=True)
        fd, path = tempfile.mkstemp(prefix="job_%s_" % tool, suffix=".log", dir=TMPDIR)
        os.close(fd)
        fh = open(path, "wb")
        p = subprocess.Popen(argv, cwd=BASE, stdout=fh, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, env=child_env(),
                             **_pu.hidden())
        fh.close()
        deadline = t0 + timeout
        while True:
            if p.poll() is not None:
                rc = p.returncode
                break
            if stop_requested():
                log("停止标记：正在中止 %s" % tool)
                _kill_soft(p)
                rc = p.returncode if p.returncode is not None else -15
                break
            now = time.time()
            if now > deadline:
                log("%s 超过 %ss 上限，强制结束" % (tool, timeout))
                _kill_soft(p)
                rc = -9
                break
            if tool != "sink" and now - hb >= 5:
                hb = now
                write_status(mode="界面作业 %s（已 %ds）" % (tool, int(now - t0)))
            time.sleep(0.4)
    except Exception as e:
        out, rc = "%s: %s" % (type(e).__name__, e), -1
    finally:
        if path:
            try:
                out = read_child_log(path) or out
            except Exception:
                pass
            try:
                os.remove(path)
            except OSError:
                pass
    kind, why = classify_rc(tool, rc)
    return {"tool": tool, "rc": rc, "kind": kind, "why": why,
            "secs": round(time.time() - t0, 1), "out": out,
            "stats": parse_stats(tool, out), "argv": argv}



def tail(text, n=200):
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    return lines[-1][:n] if lines else "（无输出）"


def main(argv=None):
    global RUNNING, STAT_STARTED
    # 出口编码兜底：连点 .cmd 时控制台是 936，日志里一旦出现编不出来的字符
    # （群名带 emoji / 上游乱码），默认会抛 UnicodeEncodeError 打死本进程。
    _pu.harden_stdio()
    ap = argparse.ArgumentParser(description="QQ 媒体全自动归集（一键常驻）")
    ap.add_argument("--config", default=os.path.join(BASE, "config.json"))
    ap.add_argument("--sink-interval", type=int, default=20, help="本地归集间隔秒")
    ap.add_argument("--forward-interval", type=int, default=900, help="收转发图的间隔秒")
    ap.add_argument("--hunt-interval", type=int, default=900, help="巡群间隔秒")
    ap.add_argument("--links-interval", type=int, default=1800,
                    help="展开转发并提链接的间隔秒（较重，默认 30 分钟）")
    ap.add_argument("--no-links", action="store_true",
                    help="不让常驻做链接提取（只收媒体）")
    ap.add_argument("--idle", type=int, default=300,
                    help="你静止多少秒后才动 QQ（默认 300 秒 = 5 分钟）")
    ap.add_argument("--deep-idle", type=int, default=None,
                    help="连续静止多少秒后开启「深度抓取（翻历史页）」。"
                         "默认 7200 秒 = 2 小时（夜里下班后）。0=禁用深度抓取")
    ap.add_argument("--deep-pages", type=int, default=15,
                    help="深度抓取每个会话最多翻几页（默认 15）")
    ap.add_argument("--force", action="store_true",
                    help="忽略「你正在用电脑」的让路规则（测试/无人值守时用）")
    ap.add_argument("--max-groups", type=int, default=8,
                    help="巡群每轮看几个会话（默认 8 = 会话列表全部；原来 6 会漏 2 个）")
    # ★ 2026-11-21 用户要求：只处理还活着的会话。实测 8 个会话里 6 个是
    #   「已被移出 / 已被解散 / 十几天没消息」，以前每轮都白点一遍。
    ap.add_argument("--session-max-age-days", type=float, default=3.0,
                    help="只处理最近 N 天有新消息的会话（0=不过滤；默认 3）")
    ap.add_argument("--max-cards-per-group", type=int, default=2)
    ap.add_argument("--max-cards", type=int, default=3)
    ap.add_argument("--max-videos", type=int, default=4)
    ap.add_argument("--forward-videos", type=int, default=1,
                    help="转发卡片里顺带点几个视频（0=不点，默认 1）")
    ap.add_argument("--fwd-scroll", type=int, default=8,
                    help="转发作业往上翻几页找更早的卡片（0=不翻，默认 8）")
    ap.add_argument("--card-wait", type=float, default=12.0)
    ap.add_argument("--video-wait", type=int, default=90)
    ap.add_argument("--max-scroll", type=int, default=3,
                    help="巡群时最多翻几页（默认 3，刻意保守：不回头拉历史）")
    ap.add_argument("--work-size", default="1180x940")
    ap.add_argument("--probe-cloak", action="store_true",
                    help="只做一次 cloak 自检（UIA 是否仍可用）后立刻还原，不留状态")
    ap.add_argument("--no-ui", action="store_true", help="只做本地归集，不碰 QQ 界面")
    ap.add_argument("--rounds", type=int, default=0, help="跑几轮本地归集后退出，0=一直跑")
    ap.add_argument("--dry-run", action="store_true", help="不落盘、不点击，只报告")
    args = ap.parse_args(argv)
    if args.dry_run:
        args.no_ui = True          # 试运行绝不碰界面
    # 深度抓取阈值：None → 用 guard 的默认（2 小时）；0 → 明确禁用。
    if args.deep_idle is None:
        args.deep_idle = int(guard.DEEP_IDLE)
    args.deep_now = False          # 每轮按实时空闲刷新，build_argv 读它
    # ★ 「连续离开」状态。不能用当前空闲比阈值：界面作业自己的翻页/点击
    #   会把空闲时钟打回 0，读数上限只是两次作业的间隔（实测 0~884），
    #   永远到不了 2 小时 —— 这是 11-19 整夜 0 次触发深度的根因。
    #   详见 guard.track_away 的注释。
    args.away = {"since": None, "low": None}

    handle, first = guard_open_mutex()
    if not first:
        print("[拒绝启动] 已经有一个在跑了（全自动或旧版常驻归集）。")
        print("           两套会抢写同一个 state.json，所以只允许一个。")
        print("           去那个窗口按 Ctrl+C 关掉，或者直接用它。")
        return 4

    # 上次被停止按钮关掉时会留一个标记，不清掉的话刚起来就自己退出。
    if clear_stop():
        log("清掉了上次残留的停止标记，正常启动")
    STAT_STARTED = int(time.time())
    RUNNING = True
    write_status(mode="启动中", rounds=0, new=0, ui_runs=0, skipped=0)

    cfg = load_cfg(args.config)
    paths = resolve(cfg)
    state = guard.load_state()
    jobs = state["jobs"]
    ui_names = [JOB_FORWARD, JOB_HUNT] + ([] if args.no_links else [JOB_LINKS])
    for name in ui_names:
        jobs.setdefault(name, guard.new_job())
    intervals = [(JOB_FORWARD, args.forward_interval), (JOB_HUNT, args.hunt_interval)]
    if not args.no_links:
        intervals.append((JOB_LINKS, args.links_interval))
    for name, iv in intervals:
        # 取「现存间隔」和「命令行间隔」里更大的那个：早期试跑留下的 60 秒不能被
        # 沿用到常驻 —— 那等于每分种去拉一次群，正是要避免的封号动作。
        old = int(jobs[name].get("interval") or 0)
        jobs[name]["interval"] = max(old, iv)
    guard.save_state(state)      # 立刻落盘：别等到第一次界面作业才写

    print("=" * 66)
    print(" QQ 媒体全自动（一键常驻）")
    print("=" * 66)
    print(" 输出目录 :", paths["out"])
    print(" 归集账号 : %s（主号 %s 落 output/，其余落 output/_号<uin>/）"
          % ("、".join(paths["uins"]), paths["uin"]))
    try:
        import tray
        li = tray.logged_in()
        if li:
            print(" 当前登录 : %s" % "、".join(
                "%s%s" % (u, "" if v else "(在溢出区)") for u, v in li.items()))
            missing = [u for u in paths["uins"] if u not in li]
            if missing:
                # 托盘读不到 ≠ 没登录：图标会躲进溢出区折叠里。再看数据目录有没有在写。
                alive = [u for u in missing
                         if tray.recent_write(paths["data_root"], u)]
                gone = [u for u in missing if u not in alive]
                if alive:
                    print("          : %s 托盘里没读到图标，但数据目录还在写 → 归集照收"
                          "（界面作业对它们无效）" % "、".join(alive))
                if gone:
                    print("          : 配置里有 %s 但没在跑，归集会跳过" % "、".join(gone))
            extra = [u for u in li if u not in paths["uins"]]
            if extra:
                print("          : 登录着 %s 但不在配置里（要收它的缓存就把号加进 config.json 的 uins）"
                      % "、".join(extra))
    except Exception:
        pass
    print(" 归集间隔 : %s 秒（纯本地，不碰界面）" % max(5, args.sink_interval))
    print(" 收转发图 : 每 %s 分钟 | 巡群: 每 %s 分钟 | 提链接: 每 %s 分钟" %
          (args.forward_interval // 60, args.hunt_interval // 60,
           args.links_interval // 60))
    print(" 藏身规则 : 开关开着 QQ 就一直在藏身屏，想看就再点一次开关关掉（会归位主屏）")
    print(" 会话过滤 : 只处理最近 %g 天有新消息的会话；已解散 / 已被移出 / 系统号直接跳过"
          % (args.session_max_age_days or 0))
    print(" 让路规则 : 你 %s 秒（%.1f 分钟）内动过键鼠 → 本轮只做本地归集（不点 QQ 界面）"
          % (args.idle, args.idle / 60.0))
    if args.deep_idle and args.deep_idle > 0:
        print(" 分级抓取 : 离开 %s 分钟后进入深度（links 自动翻页翻历史卡片，每会话最多 %d 页）"
              % (args.deep_idle // 60, args.deep_pages))
    else:
        print(" 分级抓取 : 已关闭（links 只读当前屏，不翻历史）")
    print(" 轮数配额 : 按今天实际空闲动态给——保底 %d 轮，每空闲 %d 分钟 +1 轮，封顶 %d 轮"
          "（人一回来就停，不再有「凌晨跑满白天歇菜」）"
          % (guard.IDLE_BUDGET_BASE, guard.IDLE_SEC_PER_RUN // 60,
             guard.IDLE_BUDGET_CAP))
    print(" 停止方式 : Ctrl+C，或关掉本窗口（会清掉残留的隐形状态、关掉误弹的播放器）")
    print("=" * 66)

    # 隐身策略：默认交给子进程（ghost_on：alpha=2 + 鼠标穿透，实测可用）。
    # 不在这里长期 cloak 主窗口 —— cloaked 窗口 DWM 不合成，你从托盘点 QQ 会「点了
    # 没反应」，体验上等于 QQ 坏了。要验证 cloak 到底行不行，用 --probe-cloak
    # （做一次自检后立刻还原，不留状态）。
    if not args.no_ui:
        rows, err = qq_processes()
        if err or not flagged(rows):
            log("[注意] QQ 没带 --force-renderer-accessibility 启动，界面作业会全部跳过。")
            log("       需要时先双击 启动QQ-无障碍.cmd（会重新登录一次，不必扫码）。")
        elif args.probe_cloak:
            pids = {int(r["pid"]) for r in rows}
            ok, mode, why = try_cloak(pids, log=log, keep=False)
            log("[自检] cloak %s：%s" % ("可用" if ok else "不可用", why))

    total_new = 0
    rounds = 0
    ui_local = 0        # 本次会话（开关启动至今）跑的界面作业次数
    skip_local = 0      # 本次会话让它路的次数
    next_sink = 0.0
    next_ui_check = 0.0
    started = time.time()
    last_msg = ""
    last_defer_at = 0.0
    last_hb = 0.0
    busy = False
    next_park = 0.0
    idle_today = 0.0        # 今日累计有效空闲秒数（动态配额依据）
    dyn_daily = guard.IDLE_BUDGET_BASE  # 当前动态轮数上限
    # 作业自己的真实按键/点击会重置系统空闲时钟 → 误判「人回来了」。
    # 这个门在作业启动前锚定「人不在」，作业后靠 idle 下降沿识别真人回来。
    idle_gate = guard.InputIdleGate()

    # ---------- 藏身屏：开关开着就一直藏在藏身屏（2026-11-19 用户最终改回） ----------
    # ★ 用户最终定：点开自动收集后 QQ 一直在藏身屏上，不管人在不在、有没有在
    #   收集。想看 QQ 就手动关一次开关（关时会归位主屏）。这样最安全——绝不把
    #   QQ 摆到用户眼前，也不会出现「作业做到一半 QQ 跑回主屏自己乱点」。
    #   中途试过「人在就显示、离开才藏」，实测有问题，已回退。
    # ★ 让路判定（何时跑界面作业）仍走 idle / InputIdleGate，与藏身位置无关，保留。
    park_state = {"count": -1, "logged": "", "fail_sig": (), "active": False}

    def park_tick(force=False):
        """把新出现的 QQ 窗口挪到藏身屏；单屏机器上什么都不做。"""
        try:
            import vdisplay as _vd
        except Exception as e:
            if park_state["logged"] != "noimport":
                log("[挪屏] 不可用：%s: %s" % (type(e).__name__, e))
                park_state["logged"] = "noimport"
            return
        # 仅用于喂 idle_gate（让路判定靠它识别真人回来），藏身本身不看空闲。
        idle_gate.feed(guard.user_idle_seconds())
        try:
            tgt = _vd.choose(_vd.monitors())
            if tgt is None:
                park_state["active"] = False
                if park_state["logged"] != "single":
                    log("[挪屏] 只有一块屏，跳过藏身（QQ 会正常显示在你面前）")
                    park_state["logged"] = "single"
                return
            park_state["active"] = True
            # 先看有没有窗口「不在这块屏上」（新弹出的聊天窗、或 QQ 自己把窗口
            # 摆回主屏了）。限流 2 分钟一条，避免巡群开一堆窗口刷屏。
            try:
                strays = [h for h in _vd.qq_windows() if not _vd.center_in(h, tgt["rect"])]
            except Exception:
                strays = []
            if strays and time.time() - park_state.get("stray_at", 0.0) > 120:
                park_state["stray_at"] = time.time()
                log("[挪屏] %d 个窗口不在藏身屏上（新弹出的窗口，或 QQ 自己摆回了主屏），正在挪回"
                    % len(strays))
            okn, tot, fails = _vd.park_all()
        except Exception as e:
            if park_state["logged"] != "err":
                log("[挪屏] 出错：%s: %s" % (type(e).__name__, e))
                park_state["logged"] = "err"
            return
        # 只在「窗口数量变了 / 挪不走的那个变了 / 强制」时记一条，
        # 否则每 5 秒刷一行会把日志淹掉。
        # ★ 挪不走的必须单独说明：以前只看数量，1 个窗口「挪成功」和「挪不走」
        #   数量都是 1，日志长得一模一样 —— 于是「QQ 就在主屏上、程序却一声不吭」
        #   这种情况查不出原因（2026-11-16 用户追问东窗事发时的场景）。
        sig = tuple(sorted((int(h), str(w)) for h, w in fails))
        if force or tot != park_state["count"] or sig != park_state.get("fail_sig"):
            if tot == 0:
                log("[挪屏] 还没有可见的 QQ 窗口（可能在托盘里），它一出现就挪过去")
            else:
                log("[挪屏] %d/%d 个 QQ 窗口在藏身屏 %s%s"
                    % (okn, tot, tgt["device"],
                       ("，%d 个没挪动" % len(fails)) if fails else ""))
            park_state["count"] = tot
            park_state["fail_sig"] = sig
            for h, why in fails[:3]:
                log("[挪屏] 有个窗口挪不走（hwnd=%s）：%s" % (h, why))
                if "最大化" in str(why):
                    log("       把那个 QQ 窗口取消最大化，5 秒内它会自己挪回藏身屏。")
        park_state["logged"] = ""

    # 单轮异常不许打死常驻进程：2026-11-16 就是一行 GBK 乱码日志
    # 从巡群输出循环里抛出去，连带 finally 把 QQ 挪回主屏、进程退出。
    exc_streak = 0
    last_exc_at = 0.0
    try:
        while True:
            try:
                now = time.time()

                # ---------- 0) 停止按钮：秒级响应，不等界面作业跑完 ----------
                if stop_requested():
                    log("收到停止标记，收尾退出")
                    break

                # ---------- 0.5) 持续维持藏身：开关开着就一直让 QQ 待在藏身屏 ----------
                # 每 5 秒扫一次新窗口。新弹出的聊天记录/播放器窗口撑不到下次作业前，
                # 必须在这里补挪，否则它们会照旧弹在你的物理屏上。
                # 作业开始前还会 force 确认一次，保证全程不弹到你眼前。
                if now >= next_park:
                    next_park = now + 5.0
                    park_tick()

                # ---------- 1) 本地归集（最高频、无副作用、不需要让路） ----------
                # 注意：这里刻意不 continue —— 否则归集间隔一短（默认 20 秒），
                # 界面作业会被永远饿死（2026-11-15 试跑就是这个坑：跑了 3 轮归集，
                # 一次界面作业都没轮到）。
                if now >= next_sink:
                    r = run_tool("sink", cfg, args, timeout=180)
                    rounds += 1
                    m = re.search(r"新增\s*(\d+)", r["out"] or "")
                    new = int(m.group(1)) if m else 0
                    if r["kind"] == "ok":
                        if new and args.dry_run:
                            log("试运行：有 %s 个新原件可归集（未落盘）" % new)
                        elif new:
                            total_new += new
                            log("归集 +%s 个文件（累计 %s）" % (new, total_new))
                    else:
                        log("归集异常 rc=%s %s" % (r["rc"], tail(r["out"], 80)))
                    next_sink = time.time() + max(5, args.sink_interval)
                    state["stats"]["rounds"] = state["stats"].get("rounds", 0) + 1

                # ---------- 2) 界面作业（挑一个到期且允许跑的） ----------
                if not args.no_ui and now >= next_ui_check:
                    next_ui_check = now + 30
                    ui_jobs = {k: v for k, v in jobs.items() if k in ui_names}
                    # ★ 按「今天实际空闲了多久」动态算轮数上限（2026-11-18）：
                    #   每个检查周期累计一次「你不在电脑前」的时长。离开越久配额越多，
                    #   替代原来死的 daily=12（凌晨跑满、白天再离开也不动的漏洞）。
                    # 每个周期只采样一次空闲，accrue 与深度判定共用同一份读数。
                    raw_idle = guard.user_idle_seconds()
                    idle = idle_gate.feed(raw_idle)
                    dyn_daily, idle_today = guard.accrue_idle_budget(
                        state, now, idle, min_idle=args.idle)
                    # ★ 分级（2026-11-19 用户方案）：连续离开 >= deep_idle 才允许
                    #   links 翻历史页（会提前台+发按键）。浅层时段永不翻页。
                    # ★ 判定用「连续离开时长」而不是「当前空闲秒数」：作业自己的
                    #   点击会重置空闲时钟，当前空闲的上限只有作业间隔（≤30 分钟），
                    #   用它比 2 小时永远为假（11-19 整夜 0 次触发的根因）。
                    args.away = guard.track_away(
                        args.away, now, raw_idle, min_idle=args.idle)
                    away_sec = guard.away_seconds(args.away.get("since"), now)
                    deep_was = args.deep_now
                    args.deep_now = (bool(args.deep_idle)
                                     and guard.is_deep_away(away_sec, args.deep_idle))
                    if args.deep_now != deep_was:
                        # 文案必须带「进入」二字：11-21 复盘时按「进入」grep 找不到，
                        # 一度误判成「深度整夜没触发」，实际是原文案没有这个词。
                        log("[深度] %s深度抓取时段（已连续离开 %.0f 分钟，阈值 %.0f 分钟）"
                            % ("进入" if args.deep_now else "退出",
                               away_sec / 60.0, args.deep_idle / 60.0))
                    name, reasons = guard.pick_next(ui_jobs, now, daily=dyn_daily)
                    if name:
                        iv = int(jobs[name].get("interval") or guard.DEFAULT_INTERVAL)
                        rows, err = qq_processes()
                        pids = {int(r["pid"]) for r in rows} if not err else set()
                        qq_front = guard.foreground_is_qq(pids)
                        skip, why_skip = guard.should_skip_for_user(
                            idle, qq_front, min_idle=args.idle,
                            allow_when_qq_front=getattr(args, "force", False),
                            park_active=park_state["active"])
                        if getattr(args, "force", False) and skip:
                            skip, why_skip = False, ""
                        if skip:
                            state["stats"]["skipped"] = state["stats"].get("skipped", 0) + 1
                            skip_local += 1
                            msg = "[让路] %s 推迟：%s" % (name, why_skip)
                            # 你在电脑前时这个判定每 30 秒一次；同一理由最多 10 分钟记一条，
                            # 否则一晚上能刷几百行，把真正有用的记录埋掉。
                            if msg != last_msg or now - last_defer_at >= 600:
                                log(msg)
                                last_msg, last_defer_at = msg, now
                        else:
                            log("[开始] %s（你已静止 %.0fs）" % (name, idle if idle else -1))
                            last_msg = ""
                            # ★ 作业要发真实按键/点击（翻页、补点视频），会重置系统空闲
                            #   时钟。先锚定「此刻人不在」，作业后的采样由 idle_gate 过滤，
                            #   免得脚本自己的输入被当成「你回来了」→ 提前归位+让路。
                            idle_gate.arm(idle, args.idle)
                            # 作业开始前再确认一次（平时每 5 秒也会自动确认）：
                            # 保证作业全程窗口都在藏身屏上，不会在你屏上跳出来。
                            park_tick(force=True)
                            to = 600 if name == JOB_HUNT else 300
                            if name == JOB_LINKS and args.deep_now:
                                # 深度翻页要逐页展开，给足时间（夜里无人，慢一点不碍事）
                                to = 1800
                            busy = True
                            r = run_tool(name, cfg, args, timeout=to)
                            busy = False
                            # ★ 这里刻意**不归位**：开关还开着，QQ 就该继续待在藏身屏。
                            #   归位统一由 finally / switch stop / 启动器负责。
                            # 保留更多行：[-6:] 会把 forward 的 [翻页]、深度各页明细
                            # 全截掉，11-20 排查时只能看到结尾 5 行，误判成「没翻页」。
                            for line in (r["out"] or "").splitlines()[-20:]:
                                if line.strip():
                                    log("   " + line.strip()[:150])
                            if r["kind"] == "ok":
                                log("[完成] %s 用时 %ss %s" % (name, r["secs"],
                                                           json.dumps(r["stats"], ensure_ascii=False)))
                                jobs[name] = guard.bump(jobs[name], True, time.time(), iv)
                                state["stats"]["ui_runs"] = state["stats"].get("ui_runs", 0) + 1
                                ui_local += 1
                                # links 只是把转发展开成 txt；紧接着跑纯本地管道合并进链接库。
                                # 管道不碰 QQ、不需要让路；失败也只记一条，不打断媒体归集。
                                if name == JOB_LINKS:
                                    pr = run_tool("linkpipe", cfg, args, timeout=300)
                                    for line in (pr["out"] or "").splitlines()[-8:]:
                                        if line.strip():
                                            log("   [提链接] " + line.strip()[:150])
                                    if pr["kind"] == "ok":
                                        log("[完成] 提链接合并进库（threads\\*.txt → 链接库）")
                                    else:
                                        log("[警告] 提链接管道 rc=%s %s（txt 已保留，下轮会再试）"
                                            % (pr["rc"], pr["why"]))
                            elif r["kind"] == "skip":
                                # 环境没准备好（比如你把 QQ 收进托盘了）：不记失败，
                                # 只推后 2 分钟再看，避免把退避顶到上限。
                                # 但「经典模式」要人来切，2 分钟一次纯属空转 → 推后 30 分钟。
                                delay = 1800 if r.get("rc") == 6 else 120
                                jobs[name]["last"] = int(time.time())
                                jobs[name]["next"] = int(time.time() + delay)
                                jobs[name]["last_error"] = r["why"]
                                log("[跳过] %s：%s" % (name, r["why"]))
                                if delay > 300:
                                    log("       这需要你手动切一下界面，%s 内不再试"
                                        % fmt_gate_wait(int(delay)))
                            else:
                                jobs[name] = guard.bump(jobs[name], False, time.time(), iv)
                                log("[失败] %s：%s | %s" % (name, r["why"], tail(r["out"], 120)))
                                log("       下次 %s" % fmt_gate_wait(
                                    int(jobs[name]["next"] - time.time())))
                            guard.save_state(state)
                    else:
                        msg = "[空闲] 界面作业都在冷却：" + json.dumps(reasons, ensure_ascii=False)
                        if msg != last_msg:
                            log(msg)
                            last_msg = msg

                # ---------- 睡眠到下一个事件 ----------
                if args.rounds and rounds >= args.rounds:
                    break
                nxt = min(next_sink, next_ui_check if not args.no_ui else next_sink)
                if time.time() - last_hb >= 3:
                    last_hb = time.time()
                    write_status(
                        rounds=rounds, new=total_new,
                        ui_runs=ui_local, skipped=skip_local,
                        next_ui=min([int(j.get("next") or 0) for j in jobs.values()] or [0]),
                        idle_sec=int(idle_today), daily_cap=dyn_daily,
                        mode="界面作业中" if busy else "待命", note=last_msg)
                time.sleep(max(0.5, min(5.0, nxt - time.time())))
            except (KeyboardInterrupt, SystemExit):
                raise
            except Exception as e:
                now2 = time.time()
                if now2 - last_exc_at > 120:
                    exc_streak = 0
                exc_streak += 1
                last_exc_at = now2
                log("[异常] 本轮出错（连续第 %d 次），继续跑：%s: %s"
                    % (exc_streak, type(e).__name__, e))
                if exc_streak >= 20:
                    log("[异常] 连续 %d 次出错，不再硬撑，收尾退出" % exc_streak)
                    raise
                time.sleep(3)
    except KeyboardInterrupt:
        log("收到 Ctrl+C，准备退出")
    except BaseException as e:
        # BaseException：SystemExit 之外的任何东西（含 MemoryError 之类）
        # 都要留下「为什么死的」，否则用户只会看到 QQ 又跑回主屏了。
        CRASH[0] = "%s: %s" % (type(e).__name__, e)
        log("[崩溃] 未预期异常，正在收尾：%s" % CRASH[0])
        raise
    finally:
        RUNNING = False
        rows, err = qq_processes()
        pids = {int(r["pid"]) for r in rows} if not err else set()
        if pids:
            uncloak_all(pids, log=log)
            try:
                import video_click as V
                V.close_players(pids, log=log)
            except Exception as e:
                log("关播放器失败：%s" % e)
        guard.save_state(state)
        # 自己退出时把停止标记清掉：这个标记是给「停止」用的，
        # 留着会让下次启动第一条日志永远是「清掉了上次残留的停止标记」。
        if clear_stop():
            log("[清理] 已清掉触发本次停止的标记")
        # 停的时候别把 QQ 留在一块看不见的屏上：全部挪回主屏。
        # 用 home_all 而不是单一窗口：作业过程中点开的聊天记录窗、播放器、
        # 以及被旧版本误挪走的经典版老 QQ，都一并带回来。
        try:
            import vdisplay
            if vdisplay.choose(vdisplay.monitors()) is not None:
                nmv, tot, fails = vdisplay.home_all()
                log("[挪屏] 归位：屏幕外 %d 个，挪回 %d 个%s"
                    % (tot, nmv, ("，未挪 %d 个" % len(fails)) if fails else ""))
        except Exception as e:
            log("[挪屏] 归位不可用：%s: %s" % (type(e).__name__, e))
        log("停止：归集 %s 轮 | 累计新增 %s | 界面作业 %s 次 | 让路 %s 次 | 运行 %s 分钟" % (
            rounds, total_new, ui_local, skip_local,
            int((time.time() - started) / 60)))
        write_status(mode=("异常退出" if CRASH[0] else "已停止"), next_ui=0,
                     note=(CRASH[0] or ""), last_exit=(CRASH[0] or ""))
        _ = handle
    return 0


def guard_open_mutex(name=MUTEX_NAME, dll=None):
    """复用 serve 的单实例逻辑，避免两套常驻互相踩 state.json。"""
    k32 = dll or ctypes.WinDLL("kernel32", use_last_error=True)
    try:
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    except (AttributeError, TypeError):
        pass
    h = k32.CreateMutexW(None, 1, name)
    err = ctypes.get_last_error()
    if not h:
        return 0, True
    return h, err != ERROR_ALREADY_EXISTS


if __name__ == "__main__":
    sys.exit(main())
