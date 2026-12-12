# -*- coding: utf-8 -*-
"""group_hunt -- 自己在群里巡一遍：进群 → 找含视频的合并转发 → 点开 → 收视频 → 关窗。

用户 2026-11-15 10:46 的原话：「你自己去群里找啊，就是要你盯着群里有没有人转发的么」。
所以这个模块不再等用户手动打开某条转发记录，而是自己做这三步：

  1. 逐个进群（UIA `SelectionItemPattern.Select()` 切会话，不抢前台、不发消息）；
  2. 在该群最近的消息里找 `ml-item` 里**预览含 [视频]** 的 `forward-msg` 卡片；
  3. 用 UIA 原生 `DoDefaultAction` 点开卡片 → 在弹出的聊天记录窗口里
     点下载圆环（复用 video_click 的实时取坐标）→ 下完就 `WM_CLOSE` 关窗。

安全边界（与 video_click / probe_drill 一致，不回退）：
  * 未带 --force-renderer-accessibility 一律拒绝，且不加载 UIA；
  * 默认只报告（列出「哪个群、哪张卡片、点它会不会有视频」），真动要
    --commit --i-allow-ui-clicks；
  * 不 ShowWindow 强制显示隐藏窗口（11-13 假死事故），主窗口在托盘就停下来提示；
  * 不发任何消息、不点会话列表以外的地方、卡片一律用 UIA 原生动作点；
  * 去重：按「群名 + 消息 AutomationId」记账，同一张卡片不会反复点。
"""
import argparse
import json
import os
import re
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

from check_env import qq_processes  # noqa: E402
from verify_ui import flagged  # noqa: E402
import procutil as _pu  # noqa: E402  子进程静默（不闪黑框）
# ★ 必须用别名：本文件里有个局部函数就叫 guard()（关误弹播放器），
#   直接用 `import guard` 会被函数定义覆盖，运行时 AttributeError
#   （2026-11-21 16:47 实跑踩到：'function' object has no attribute 'session_is_live'）。
import guard as _live  # noqa: E402  会话活没活（死群别白跑）

MSG_ITEM = re.compile(r"\bml-item\b")
VIDEO_TAG = "[视频]"
STATE = os.path.join(BASE, "group_state.json")


# ----------------------------------------------------------------- 纯函数（可自测）
def is_chat_record_window(title):
    """纯函数：是不是「XX的聊天记录」这类转发窗口。"""
    t = str(title or "")
    return ("聊天记录" in t) or ("转发" in t)


def card_key(group, msg_id):
    """纯函数：一张卡片的去重键。"""
    return "%s|%s" % (str(group or "").strip(), str(msg_id or "").strip())


def load_state(path=STATE):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_state(state, path=STATE):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
        return True
    except OSError:
        return False


def pick_cards(rows, done, limit=3):
    """纯函数：从候选卡片里取还没处理过的前 N 张（按屏幕位置从上到下）。"""
    out = []
    for r in sorted(rows, key=lambda x: (x.get("rect") or [0, 0])[1]):
        k = card_key(r.get("group"), r.get("id"))
        if k in done:
            continue
        out.append(r)
        if len(out) >= limit:
            break
    return out


def rect_of(control):
    try:
        r = control.BoundingRectangle
        return [int(r.left), int(r.top), int(r.right), int(r.bottom)]
    except Exception:
        return []


# ----------------------------------------------------------------- UIA 动作
def try_legacy(ctl):
    try:
        p = ctl.GetLegacyIAccessiblePattern()
        if p:
            p.DoDefaultAction()
            return True
    except Exception:
        pass
    return False


def try_invoke(ctl):
    try:
        p = ctl.GetInvokePattern()
        if p:
            p.Invoke()
            return True
    except Exception:
        pass
    return False


SELECT_ERR = []   # try_select 失败时逐条记原因，供日志/自显使用（原来全被吞了）


def try_select(ctl):
    """会话列表项：优先 SelectionItemPattern.Select()（切换会话但不抢焦点）。

    失败原因不再是黑盒：每条原因追加到 SELECT_ERR，调用方打印出来。
    2026-11-15 20:14 真机踩过：日志只写「不支持 UIA 切换」，实际是
    GetSelectionItemPattern 抛异常、legacy 又恰好那时不可用，肉眼无从判断。
    """
    del SELECT_ERR[:]
    try:
        p = ctl.GetSelectionItemPattern()
        if p:
            try:
                p.Select()
                return "selection"
            except Exception as e:
                SELECT_ERR.append("Select失败:%s" % type(e).__name__)
        else:
            SELECT_ERR.append("无SelectionItemPattern")
    except Exception as e:
        SELECT_ERR.append("取Selection失败:%s" % type(e).__name__)
    try:
        lp = ctl.GetLegacyIAccessiblePattern()
        if lp:
            try:
                lp.DoDefaultAction()
                return "legacy"
            except Exception as e:
                SELECT_ERR.append("DoDefaultAction失败:%s" % type(e).__name__)
        else:
            SELECT_ERR.append("无LegacyIAccessible")
    except Exception as e:
        SELECT_ERR.append("取Legacy失败:%s" % type(e).__name__)
    try:
        ip = ctl.GetInvokePattern()
        if ip:
            try:
                ip.Invoke()
                return "invoke"
            except Exception as e:
                SELECT_ERR.append("Invoke失败:%s" % type(e).__name__)
        else:
            SELECT_ERR.append("无Invoke")
    except Exception as e:
        SELECT_ERR.append("取Invoke失败:%s" % type(e).__name__)
    return ""


def open_card(ctl):
    """点开转发卡片：只用 UIA 原生触发（坐标点击会抢前台、误点别的消息）。"""
    if try_legacy(ctl):
        return "DoDefaultAction"
    if try_invoke(ctl):
        return "Invoke"
    return ""


# ----------------------------------------------------------------- 窗口与遍历
def main_window(qq_pids):
    """找 QQ 主窗口：标题正好 'QQ'、可见、面积够大。找不到返回 0（不强行唤起）。"""
    import win32gui
    import win32process

    best = (0, 0)
    def cb(h, _):
        nonlocal best
        try:
            if win32gui.GetClassName(h) != "Chrome_WidgetWin_1":
                return True
            if win32gui.GetWindowText(h) != "QQ":
                return True
            if not win32gui.IsWindowVisible(h):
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


def visible_titles(qq_pids):
    """当前 QQ 所有可见顶层窗口 {hwnd: title}，用于识别「点开卡片后新冒出来的窗口」。"""
    import win32gui
    import win32process

    out = {}
    def cb(h, _):
        try:
            if not win32gui.IsWindowVisible(h):
                return True
            _, pid = win32process.GetWindowThreadProcessId(h)
            if qq_pids and int(pid) not in qq_pids:
                return True
            title = win32gui.GetWindowText(h)
            l, t, r, b = win32gui.GetWindowRect(h)
            if (r - l) < 200 or (b - t) < 150:
                return True
            out[int(h)] = title
        except Exception:
            pass
        return True

    win32gui.EnumWindows(cb, None)
    return out


def group_video_cards(adapter, root, group, max_depth=40):
    """在一个窗口里找工作区消息列表中含 [视频] 的转发卡片。

    返回 [{"id","group","control","rect"}]。id 取 ml-item 的 AutomationId
    （真机是真实消息 ID，跨轮稳定），取不到时退回卡片 rect 的字符串。
    """
    out = []
    for ctl, _ in adapter.walk(root, max_depth=max_depth):
        cls = str(adapter.attr(ctl, "ClassName") or "")
        if not MSG_ITEM.search(cls):
            continue
        mid = str(adapter.attr(ctl, "AutomationId") or "")
        has_video, fwd = False, None
        try:
            children = list(adapter.walk(ctl, max_depth=6))
        except Exception:
            children = []
        for sub, _ in children:
            nm = str(adapter.attr(sub, "Name") or "")
            scl = str(adapter.attr(sub, "ClassName") or "")
            if VIDEO_TAG in nm:
                has_video = True
            if "forward-msg" in scl and fwd is None:
                fwd = sub
        if has_video and fwd is not None:
            rect = rect_of(fwd)
            if not rect:
                continue
            out.append({"id": mid or ("rect%s" % rect), "group": group,
                        "control": fwd, "rect": rect})
    return out


def session_name(row):
    return str((row or {}).get("name") or "").strip()


def mark_session(name, chat="群聊", path=None):
    """把「正在看哪个群」写进 sessions.jsonl，供 media_sink 做时间窗归因。

    不写的话归集出来全是「未归因」（2026-11-15 实测 sessions.jsonl 0 条），
    用户要的「转发内图 / 私聊图分开收」就没法落到 <群名> 目录里。
    """
    path = path or os.path.join(BASE, "sessions.jsonl")
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": round(time.time(), 3), "name": name,
                                "chat": chat}, ensure_ascii=False) + "\n")
        return True
    except OSError:
        return False


# ----------------------------------------------------------------- 主流程
def main(argv=None):
    ap = argparse.ArgumentParser(description="自动巡群，找含视频的合并转发并收视频（默认只报告）")
    ap.add_argument("--max-groups", type=int, default=8, help="本轮最多进几个群")
    # ★ 2026-11-21：已解散/已被移出/十几天没消息的会话不再进去（同 thread_expand 口径）。
    ap.add_argument("--max-age-days", type=float, default=3.0,
                    help="只进最近 N 天有新消息的群（0=不限；默认 3）")
    ap.add_argument("--include-dead", action="store_true",
                    help="连「已解散 / 已被移出」的死群也进去（默认跳过）")
    ap.add_argument("--max-cards-per-group", type=int, default=3, help="每个群最多点几张卡片")
    ap.add_argument("--max-videos", type=int, default=6, help="本轮最多收几个视频")
    ap.add_argument("--card-max-videos", type=int, default=3,
                    help="单张卡片最多收几个视频（默认 3）")
    ap.add_argument("--no-early-stop", action="store_true",
                    help="不因「连续 2 个封面已下载/点不动」提前收工，逐个点完（验证用，更慢）")
    ap.add_argument("--keep-open", action="store_true",
                    help="跑完不把 QQ 面板收回托盘（默认会收，免得占你桌面）")
    ap.add_argument("--no-park", action="store_true",
                    help="不把 QQ 挪到藏身屏（虚拟显示器）；默认有藏身屏就挪")
    ap.add_argument("--wait", type=int, default=90, help="每个视频最多等多少秒")
    ap.add_argument("--probe-wait", type=int, default=10, help="投递点击后观察窗（秒）")
    ap.add_argument("--player-guard", type=float, default=4.0,
                    help="每次点击后盯多少秒，误弹出的播放器立刻关掉")
    ap.add_argument("--allow-no-ring", action="store_true",
                    help="没有下载圆环的封面也点（默认不点：会命中封面本体、弹出播放器）")
    ap.add_argument("--keep-players", action="store_true",
                    help="不动运行前就存在的播放器窗口（默认先清掉桌面上的残留）")
    ap.add_argument("--ghost", action="store_true",
                    help="把聊天记录窗口设成隐形（alpha=2）再操作，桌面看不到")
    ap.add_argument("--no-wake", action="store_true",
                    help="主窗口在托盘时不尝试点托盘图标唤出（默认会唤出）")
    ap.add_argument("--work-size", default="1180x940",
                    help="隐形期间把聊天记录窗口放大到 WxH（默认 1180x940，少翻页）")
    ap.add_argument("--max-scroll", type=int, default=12,
                    help="一屏看不到封面时最多翻几页（默认 12）")
    ap.add_argument("--with-private", action="store_true",
                    help="没有转发的私聊也进去翻（默认只巡群 + 有转发的私聊）")
    ap.add_argument("--reset", action="store_true", help="忽略已处理记录，重新扫")
    ap.add_argument("--sink", action="store_true", help="收完立刻归集进 output\\")
    ap.add_argument("--commit", action="store_true", help="真点（还需 --i-allow-ui-clicks）")
    ap.add_argument("--i-allow-ui-clicks", action="store_true",
                    help="知情开关：确认已带无障碍启动 QQ，且允许自动切会话/点卡片")
    args = ap.parse_args(argv)

    rows, err = qq_processes()
    if err or not flagged(rows):
        print("[拒绝] 当前 QQ 未带 --force-renderer-accessibility，或无法核实启动参数。")
        print("[拒绝] 未加载 UIA、未向 QQ 发任何消息。先双击 启动QQ-无障碍.cmd。")
        return 3

    qq_pids = {int(r["pid"]) for r in rows}
    hwnd = main_window(qq_pids)
    # 记下「跑之前窗口是不是本来就在桌面上」：不是的话跑完负责把它收回托盘，
    # 不把 QQ 面板留在用户桌面上（用户 20:15 就因为这个提过一次）。
    was_up = bool(hwnd)
    if not hwnd and not args.no_wake:
        # 收进托盘时 vis=0，UIA 只剩空壳节点，读不到任何内容。
        # 2026-11-15 用户把 QQ 图标拖到任务栏常驻区后，可以点托盘图标把它唤出来
        # （只点图标，不 ShowWindow、不重启、不重登）。
        try:
            import tray
            okw, why = tray.wake(timeout=6.0)
            print("[唤出] %s：%s" % ("成功" if okw else "失败", why))
        except Exception as e:
            print("[唤出] 不可用：%s: %s" % (type(e).__name__, e))
        hwnd = main_window(qq_pids)
    if not hwnd:
        print("[停止] 没找到可见的 QQ 主窗口（大概收进托盘了）。")
        print("       请从托盘把 QQ 主窗口点开（不要用程序强制显示，那是 11-13 假死的起因），再重跑。")
        return 4

    # 有「藏身屏」（虚拟显示器/副屏）就把面板挪过去：窗口仍是正常可见窗口，
    # UIA 照常可用，但你面前的物理屏上不会出现 QQ。只有一块屏时静默跳过。
    if not getattr(args, "no_park", False):
        try:
            import vdisplay
            okp, whyp = vdisplay.park(hwnd)
            print("[挪屏] %s：%s" % ("成功" if okp else "跳过", whyp))
        except Exception as e:
            print("[挪屏] 不可用：%s: %s" % (type(e).__name__, e))

    # 经典模式（竖排窄面板）下聊天窗口是独立的：点会话项不弹窗、ml-item 一条都读不到，
    # 硬跑只会空转甚至误点，所以直接停下来说清楚（返回 6，调度层按「跳过」处理）。
    try:
        import win32gui
        import guard as _guard
        _l, _t, _r, _b = win32gui.GetWindowRect(hwnd)
        mode = _guard.window_mode(_r - _l)
        msize = (_r - _l, _b - _t)
    except Exception:
        mode, msize = "未知", (0, 0)
    if mode == "经典模式":
        print("[停止] 当前是经典模式（窄面板 %dx%d）：聊天窗口是独立的，"
              "程序读不到消息列表。" % msize)
        print("       请在 QQ 主面板右上角点「切换为效率模式」，再重跑。")
        return 6

    import watch_ui
    import video_click as V

    adapter = watch_ui.UIAAdapter()
    try:
        info = adapter.setup(allow_any_visible=True)
    except Exception as e:
        print("[失败] UIA 初始化失败：%s: %s" % (type(e).__name__, e))
        return 3
    print("[窗口] 主窗口 hwnd=%s 面积=%s" % (hwnd, info.get("area")))

    sessions = adapter.sessions()
    print("[会话] 列表读到 %d 项" % len(sessions))
    if not sessions:
        print("[停止] 会话列表没读到内容（QQ 可能还在加载，或界面不在主窗口）。")
        return 4

    if not args.commit:
        print("[试运行] 下面只列候选，不切会话、不点任何卡片。")
    elif not args.i_allow_ui_clicks:
        print("[拒绝] 真跑必须显式加 --i-allow-ui-clicks。")
        return 2

    state = load_state()
    if args.reset:
        # 只清「处理过的卡片」，保留「点过的封面」：清点过的封面等于把已经下过的
        # 视频再弹一遍播放器，没意义。
        state["done"] = []
    done = set(state.get("done") or [])
    covers = set(state.get("covers") or [])  # 「某张转发记录的第 N 个封面点过了」
    ori_dirs = V.video_dirs(r"D:\Documents\Tencent Files", "<UIN>")
    try:
        cfg_data = json.load(open(os.path.join(BASE, "config.json"), encoding="utf-8"))
        ori_dirs = V.video_dirs(cfg_data.get("data_root") or r"D:\Documents\Tencent Files",
                                cfg_data.get("uin") or "<UIN>")
    except Exception:
        pass
    before = V.all_snapshots(ori_dirs)
    stray = V.player_windows(qq_pids)
    if stray and not args.keep_players:
        print("[播放器] 桌面上有 %d 个残留播放器窗口，先清掉（不抢焦点）" % len(stray))
        V.close_players(qq_pids)
        time.sleep(0.4)
    known_players = {h for h, _, _ in V.player_windows(qq_pids)}

    # 无论正常结束还是半路抛异常，退出前都把「本次点出来的播放器」关掉
    # （11:11 实测：一次 NameError 崩溃就把一个播放器留在桌面上，正是用户不想要的）
    import atexit

    def _cleanup_players():
        try:
            if args.player_guard > 0:
                V.close_players(qq_pids, keep=known_players)
        except Exception:
            pass

    atexit.register(_cleanup_players)

    groups_tried = 0
    videos = 0
    opened = 0
    report = []

    def guard():
        for h, _, _ in V.player_windows(qq_pids):
            if h not in known_players and V._post(h, 0x0010, 0, 0):
                known_players.add(h)
                print("        [播放器] 点出来的播放器已立即关闭")

    for row in sessions:
        if groups_tried >= args.max_groups or videos >= args.max_videos:
            break
        name = session_name(row)
        if not name:
            continue
        # ★ 2026-11-21 用户要求：死群 / 沉寂群不要白跑。
        #   判据见 guard.session_is_live（摘要写「已被移出/已解散」、最后消息超 N 天）。
        if not args.include_dead:
            _live_ok, _why = _live.session_is_live(row, max_age_days=args.max_age_days)
            if not _live_ok:
                print("[跳过] %s：%s" % (name[:20], _why))
                continue
        ctl = row.get("control")
        if ctl is None:
            continue
        if not args.commit:
            continue
        how = try_select(ctl)
        if not how:
            print("[跳过] 会话「%s」不支持 UIA 切换（不坐标点击，避免误点）原因：%s"
                  % (name[:20], "；".join(SELECT_ERR) or "未知"))
            continue
        time.sleep(0.9)
        cur = adapter.current_chat()
        if cur and name and cur not in name and name not in cur:
            print("[跳过] 点了「%s」但当前会话是「%s」" % (name[:16], cur[:16]))
            continue
        if not adapter.is_group():
            # 用户 11-15：「私聊图可以收」。私聊里同样会有合并转发（摘要就显示 [聊天记录]），
            # 所以有转发的私聊也巡；没有转发的私聊跳过，不去翻（那些图归集器按 Pic 目录收）。
            if "[聊天记录]" not in (row.get("summary") or "") and not args.with_private:
                print("[私聊] %s —— 没有转发，跳过（私聊图由归集器按 Pic 目录收）" % name[:20])
                continue
            kind = "私聊"
        else:
            kind = "群聊"
        groups_tried += 1
        print("\n=== %s %d/%d：%s ===" % (kind, groups_tried, args.max_groups, name[:30]))
        mark_session(name, kind)  # 之后落盘的东西能归到这个会话名下

        cards = group_video_cards(adapter, adapter.root, name)
        print("   含 [视频] 的转发卡片 %d 张（历史已处理 %d 条）" % (len(cards), len(done)))
        todo = pick_cards(cards, done, args.max_cards_per_group)
        if not todo:
            print("   本轮没有新卡片")
            continue

        for card in todo:
            if videos >= args.max_videos:
                break
            key = card_key(card["group"], card["id"])
            print("   [卡片] msg=%s rect=%s" % (str(card["id"])[:14], card["rect"]))
            prev_wins = visible_titles(qq_pids)
            how2 = open_card(card["control"])
            if not how2:
                print("        这张卡片不支持 UIA 原生触发，跳过（不坐标点击）")
                done.add(key)
                continue
            opened += 1
            # 等新窗口（聊天记录）出现
            new_hwnd = 0
            for _ in range(12):
                time.sleep(0.35)
                now = visible_titles(qq_pids)
                fresh = [h for h in now if h not in prev_wins and h != hwnd]
                for h in fresh:
                    if is_chat_record_window(now[h]) or not now[h]:
                        new_hwnd = h
                        break
                if new_hwnd:
                    break
            if not new_hwnd:
                print("        点开了但没等到聊天记录窗口（可能卡片里没有视频，或窗口还没渲染）")
                done.add(key)
                continue
            print("        [开窗] hwnd=%s 标题=%r" % (new_hwnd, visible_titles(qq_pids).get(new_hwnd)))

            # 新开出来的「聊天记录」窗口是独立顶层窗口，会绕开主面板直接出现在物理屏上。
            # 先把所有 QQ 窗口统一挪到藏身屏，再决定要不要 ghost。
            parked = 0
            try:
                import vdisplay as _vd
                _ok, _tot, _fails = _vd.park_all()
                parked = _ok
                if _tot:
                    print("        [挪屏] %d/%d 个 QQ 窗口已挪到藏身屏" % (_ok, _tot))
                    for _h, _why in _fails[:3]:
                        print("               未挪动 hwnd=%s：%s" % (_h, _why))
            except Exception as e:
                print("        [挪屏] 不可用：%s: %s" % (type(e).__name__, e))

            ghost_state = None
            if args.ghost and not parked:
                ghost_state = V.ghost_on(new_hwnd, alpha=2, pos=(0, 0),
                                         size=V.parse_size(args.work_size, None))
            try:
                got = click_videos_in_window(adapter, V, new_hwnd, ori_dirs, before,
                                             qq_pids, args, guard,
                                             cover_ns=card_key(name, card["id"]),
                                             covers=covers, players=known_players)
                videos += got["videos"]
                if got["after"]:
                    before = got["after"]
            finally:
                if ghost_state:
                    V.ghost_off(new_hwnd, ghost_state)
                V._post(new_hwnd, 0x0010, 0, 0)  # 关掉聊天记录窗口
                time.sleep(0.5)
            done.add(key)
            report.append({"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "group": name,
                           "msg": card["id"], "videos": got["videos"],
                           "detail": got["log"]})
            state["done"] = sorted(done)
            state["covers"] = sorted(covers)[-5000:]
            save_state(state)

    state["done"] = sorted(done)
    state["covers"] = sorted(covers)[-5000:]
    save_state(state)
    print("\n[汇总] 进群 %d 个 | 点开卡片 %d 张 | 收到视频 %d 个 | 累计已处理卡片 %d"
          % (groups_tried, opened, videos, len(done)))

    if args.sink:
        print("\n===== 归集 =====")
        import subprocess
        exe = os.path.join(BASE, "runtime", "python", "python.exe")
        if not os.path.isfile(exe):
            exe = sys.executable
        r = subprocess.run([exe, os.path.join(BASE, "media_sink.py"), "--commit"],
                           cwd=BASE, capture_output=True, text=True, errors="ignore",
                           timeout=900, **_pu.hidden())
        print((r.stdout or "").strip()[-1200:])

    # 跑完把面板收回托盘（只在「是我们唤出来的」时候做）。
    # 实测 UIA WindowPattern.Close() 0.4s 生效，QQ 进程与登录态都保留。
    if not was_up and not getattr(args, "keep_open", False):
        try:
            import tray
            okh, whyh = tray.hide(timeout=6.0)
            print("[收回] %s：%s" % ("成功" if okh else "失败", whyh))
        except Exception as e:
            print("[收回] 不可用：%s: %s" % (type(e).__name__, e))
    return 0


def click_videos_in_window(adapter, V, hwnd, ori_dirs, before, qq_pids, args, guard,
                           cover_ns="", covers=None, players=None):
    """在一个聊天记录窗口里点下载圆环，直到没有可点的封面。

    返回 {"videos": 成功个数, "after": 最新快照, "log": [...]}。
    规则与 video_click 一致：没有下载圆环的封面**不点**（点了会弹播放器）；
    点之前重取实时坐标；投递优先、无动静再真实补点。

    `covers`：跨轮记忆「这张转发记录的第 N 个封面点过了」。同一张卡片再次打开时，
    内容顺序不变，所以按 y 升序的序号是稳定的 —— 已点过的直接跳过，
    不然每次巡群都要把几十个下过的封面重新点一遍（实测一轮 8 分钟全在空转）。
    """
    covers = covers if covers is not None else set()
    players = players if players is not None else set()  # 已知播放器句柄（闭包变量的显式副本）
    got = {"videos": 0, "after": before, "log": []}
    seen = set()
    tries = 0
    scroll = 0
    idle_streak = 0
    # 「连续 N 个点不动就收工」是省时间的启发式，但它假设同一张卡片里的已下载项是扎堆的。
    # 一旦前两个碰巧下过、后面还有没下的，就会漏。--no-early-stop 关掉它做穷举验证。
    stop_after = 0 if getattr(args, "no_early_stop", False) else 2
    card_cap = int(getattr(args, "card_max_videos", 3) or 3)
    max_tries = 40 if getattr(args, "no_early_stop", False) else 14
    while got["videos"] < card_cap and tries < max_tries:
        tries += 1
        buttons = [b for b in V.collect_buttons(adapter) if b.get("hwnd") == hwnd]
        ordered = sorted(buttons, key=lambda b: b["rect"][1])
        idx_of = {tuple(b["rect"]): i for i, b in enumerate(ordered)}
        fresh = [b for b in buttons if tuple(b["rect"]) not in seen]
        inwin = [b for b in fresh if V.point_in_rect(b["point"], b.get("win_rect"))]
        cand = []
        for b in inwin:
            if not (b.get("has_ring") or args.allow_no_ring):
                continue
            k = "%s|%d" % (cover_ns, idx_of.get(tuple(b["rect"]), -1))
            if k in covers:
                seen.add(tuple(b["rect"]))
                continue
            cand.append(b)
            b["_cover_key"] = k
        if not cand:
            # 封面都在可视区外（实测打开一条长记录时 y 能到 2705，而窗口只有 539 高）：
            # 用 PageDown / PageUp 翻页把它滚进可视区，最多翻 --max-scroll 次。
            if scroll >= args.max_scroll:
                got["log"].append("翻页 %d 次仍未露出可点封面" % scroll)
                break
            action, _ = V.next_action(fresh, screen=None)
            direction = 1 if action != "scroll_up" else -1
            V.ensure_front(hwnd)
            time.sleep(0.3)
            V.bg_key(hwnd, 0x22 if direction > 0 else 0x21)  # VK_NEXT / VK_PRIOR
            time.sleep(0.9)
            scroll += 1
            continue
        cand.sort(key=lambda b: -b.get("area", 0))
        b = cand[0]
        seen.add(tuple(b["rect"]))
        x, y = b["point"]
        prev_fg = None
        try:
            import win32gui
            prev_fg = win32gui.GetForegroundWindow()
        except Exception:
            pass
        V.ensure_front(hwnd)
        time.sleep(0.3)
        res = V.bg_click(hwnd, x, y)
        V.restore_front(prev_fg)
        print("        [点击] (%d,%d) → %s" % (x, y, res))
        if res != "posted":
            got["log"].append("投递失败:%s" % res)
            continue
        # 点完 1.5 秒内看有没有弹出播放器：弹出来 = 这个圆环其实是**播放按钮**，
        # 也就是这个视频早就下载过了。此时不补点、不空等，关掉就换下一个。
        popped = V.player_popped(qq_pids, players, seconds=1.5)
        if popped:
            if b.get("_cover_key"):
                covers.add(b["_cover_key"])
            idle_streak += 1
            got["log"].append("已下载(点开播放器)")
            if stop_after and idle_streak >= stop_after:
                print("        连续 %d 个封面都是已下载状态，提前收工" % idle_streak)
                got["log"].append("连续已下载提前结束")
                break
            continue
        if guard:
            guard()
        verdict, after, nbytes = V.wait_download(
            ori_dirs, before, timeout=args.probe_wait, start_timeout=args.probe_wait,
            on_tick=guard)
        if verdict == "idle":
            # 投递没触发：真实补点一次（窗口可能已隐形）
            prev2 = None
            try:
                import win32gui
                prev2 = win32gui.GetForegroundWindow()
            except Exception:
                pass
            V.ensure_front(hwnd)
            time.sleep(0.25)
            # 隐形窗口加了鼠标穿透，直接点会 not-qq。传 target_hwnd 让它
            # 临时撤穿透 → 点 → 立刻恢复，既不失效也不会点到外面的桌面。
            r2 = V.click_at(x, y, qq_pids, target_hwnd=hwnd)
            V.restore_front(prev2)
            print("        [补点] (%d,%d) → %s" % (x, y, r2))
            if guard:
                guard()
            verdict, after, nbytes = V.wait_download(ori_dirs, before, timeout=args.wait,
                                                     on_tick=guard)
        if verdict == "done":
            got["videos"] += 1
            before = after
            idle_streak = 0
            if b.get("_cover_key"):
                covers.add(b["_cover_key"])
            got["log"].append("落盘 %.1fMB" % (nbytes / 1048576.0))
            print("        [成功] 视频已落盘，增量 %.1f MB" % (nbytes / 1048576.0))
        else:
            # 点过就记账（不管有没有下到），下一轮巡群不再重复点这张封面：
            # 实测一轮 8 分钟里有 6 分半是在把早就下过的封面重新点一遍。
            if b.get("_cover_key"):
                covers.add(b["_cover_key"])
            idle_streak += 1
            got["log"].append("无下载:%s" % verdict)
            print("        [跳过] 没有触发下载（%s）" % verdict)
            if stop_after and idle_streak >= stop_after:
                print("        连续 %d 个封面都点不动（这条记录基本都下过了），提前收工"
                      % idle_streak)
                got["log"].append("连续 idle 提前结束")
                break
    got["after"] = before
    return got


if __name__ == "__main__":
    import procutil as _pu          # 输出编码兜底：群名带 emoji / 怪字符时不许崩
    _pu.harden_stdio()
    _rc = main()
    # 单独跑（不经总开关）时把 QQ 送回主屏。经开关跑则保持藏身——
    # 总开关的语义是「开着就一直藏着」，归位由它统一负责。
    try:
        import vdisplay as _vd
        _moved, _why = _vd.leave_hidden_if_standalone()
        if _moved:
            print("[藏身屏] %s" % _why)
    except Exception:
        pass
    sys.exit(_rc)
