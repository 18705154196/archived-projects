#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""收转发里的图：把当前会话里每一张「合并转发」卡片点开一次，让 QQ 把里面的图落盘。

为什么需要这一步（2026-11-15 实测）：
  用户把一组图转发到私聊，缓存里**一个字节都没有** —— 转发动作本身不下载媒体。
  只有「点开那张转发卡片」时，QQ 才会把内层图片下载到
  <nt_data>/Pic/<月>/Ori/（原件，带 Exif 的 JPEG，不是 720 预览）。
  实测点开一张含 46 张图的转发：6 秒内 46 个原件全部落盘。

所以这个脚本干三件事：
  1) 点开每张转发卡片（UIA DoDefaultAction，不抢前台）；
  2) 让弹出的「XX的聊天记录」窗口隐形（alpha=2），桌面上看不到；
  3) 盯 Ori/Thumb 增长，等稳定后关窗 → 交归集器 --commit。

加 `--videos` 再多干一件（2026-11-16 接上）：
  点开卡片只会让 QQ 下**图片**，视频停在封面不动。要点封面正中那个下载圆环
  （`circle-progress`）才会真正开始下载（video_click.py 2026-11-15 真机验证，
  落盘 111.4 MB mp4）。以前这一步是独立脚本、要人手单独跑，现在可以挂在
  同一次开卡里做完，`--max-videos` 限每张卡片点几个。
  默认 **不开**：视频动辄几百 MB，一次全点会把缓存顶满；要就显式给 --videos。

默认只读（只报告会点哪几张）；真点需要 --commit --i-allow-ui-clicks。
"""
import argparse
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import video_click as V
import watch_ui
import group_hunt as G
import thread_expand as T   # 只为「翻页前把焦点点进消息列表」这两件小事
import procutil as _pu  # 子进程静默（不闪黑框）

BASE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(BASE, "forward_state.json")

MSG_ITEM = re.compile(r"ml-item", re.I)


# ------------------------------------------------------------------ 纯函数
def card_key(session, mid):
    """卡片去重键：会话名 + 消息 ID（ml-item 的 AutomationId，跨轮稳定）。"""
    return "%s|%s" % (str(session or "").strip(), str(mid or "").strip())


def pick_next(cards, done, win_rect, seen=()):
    """挑下一张要点的卡片：可视区内、没点过、没在本轮试过；优先最下面（最新）。"""
    out = []
    for c in cards:
        k = c.get("key")
        if k in done or k in seen:
            continue
        if not V.point_in_rect(c.get("center"), win_rect):
            continue
        out.append(c)
    out.sort(key=lambda c: c.get("rect", (0, 0, 0, 0))[1], reverse=True)
    return out[0] if out else None


def has_offscreen(cards, done, win_rect):
    """还有没点过、但在可视区外的卡片吗？（决定要不要翻页）"""
    for c in cards:
        if c.get("key") in done:
            continue
        if not V.point_in_rect(c.get("center"), win_rect):
            return True
    return False


def fit_viewport(hwnd, log=print, force=False):
    """把窗口贴到它所在显示器的左上角并铺满，让视口最大化。

    为什么需要这一步（2026-11-16 22:58 实测，三步对照）：
      · 820x580 的会话窗口只渲染 1 张卡片，其中一张在 y=-1085（视口上方 255px 外）；
      · UIA 对屏幕外卡片调 DoDefaultAction 返回成功但**不会开窗**（窗口数 42→42）；
      · 翻页三种办法全无效：投递 WM_KEYDOWN 被渲染进程忽略、点空白再用合成
        按键会被用户当前前台窗口吃掉、UIA SetFocus 拿到的是左侧会话列表
        （q-scroll-view recent-contact-list），不是消息区。
      · 换成「贴顶铺满 1920x1080」后，视口内直接多渲染出一张卡片
        （…21777320，y=-1625，原来根本没被枚举到），原卡片也落进视野，
        pick_next 选中、open_card 立刻生效。

    只调 SetWindowPos 的坐标与尺寸，**不碰可见性**（11-13 假死事故是强制
    ShowWindow 引起的），也不抢焦点（SWP_NOACTIVATE）。
    """
    try:
        import win32api
        import win32gui
    except Exception as e:
        log("        [放大] 不可用：%s" % type(e).__name__)
        return False
    try:
        mon = win32api.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
        ml, mt, mr, mb = win32api.GetMonitorInfo(mon)["Monitor"]
        l, t, r, b = V.window_rect(hwnd)
        # 放大到 1180x940 而不是铺满整屏：铺满会切 QQ 的宽屏布局（实测照样点不开，
        # 还多出一堆布局重排）；1180x940 是巡群作业验证过能点开卡片的尺寸。
        want_w, want_h = 1180, 940
        want_w = min(want_w, mr - ml)
        want_h = min(want_h, mb - mt)
        if not force and (r - l) >= want_w and (b - t) >= want_h:
            return False
        win32gui.SetWindowPos(hwnd, None, ml, mt, want_w, want_h,
                              0x0004 | 0x0010)  # SWP_NOZORDER | SWP_NOACTIVATE
        time.sleep(1.2)
        nl, nt, nr, nb = V.window_rect(hwnd)
        log("        [放大] 视口 %dx%d -> %dx%d（贴 %s 左上角）"
            % (r - l, b - t, nr - nl, nb - nt, (ml, mt)))
        return True
    except Exception as e:
        log("        [放大] 失败：%s: %s" % (type(e).__name__, e))
        return False


def growth_report(before, after):
    """比对两次快照，返回新增/变大文件列表。"""
    out = []
    for fp, sz in (after or {}).items():
        old = (before or {}).get(fp)
        if old is None:
            out.append({"path": fp, "size": sz, "kind": "new"})
        elif sz != old:
            out.append({"path": fp, "size": sz, "kind": "grew"})
    return out


def pick_rotated(lives, state):
    """按轮转游标挑一个活跃会话，并**就地推进** state["rr"]。

    2026-11-21：原来固定取 lives[0]，只要它头上一直有没处理完的卡片，
    其余活跃会话就永远轮不到。改成游标轮转后，len(lives) 轮覆盖一遍。
    返回 (会话, 本轮下标)；lives 为空时返回 (None, -1)。
    """
    if not lives:
        return None, -1
    try:
        i = int(state.get("rr") or 0) % len(lives)
    except Exception:
        i = 0
    state["rr"] = (i + 1) % len(lives)
    return lives[i], i


def load_state(path=STATE):
    if not os.path.isfile(path):
        return {"done": []}
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return {"done": []}
        d.setdefault("done", [])
        return d
    except Exception:
        return {"done": []}


def save_state(state, path=STATE):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    return True


def pic_dirs(data_root, uin):
    """要盯的图片目录：Pic/<月>/Ori 与 Thumb。"""
    base = os.path.join(data_root, str(uin), "nt_qq", "nt_data", "Pic")
    out = []
    if not os.path.isdir(base):
        return out
    for month in sorted(os.listdir(base)):
        d = os.path.join(base, month)
        if not os.path.isdir(d):
            continue
        for sub in ("Ori", "Thumb"):
            p = os.path.join(d, sub)
            if os.path.isdir(p):
                out.append(p)
    return out


def snapshot(dirs):
    out = {}
    for d in dirs:
        try:
            for fn in os.listdir(d):
                fp = os.path.join(d, fn)
                try:
                    out[fp] = os.path.getsize(fp)
                except OSError:
                    pass
        except OSError:
            continue
    return out


# ------------------------------------------------------------------ 真机部分
def collect_cards(adapter, session):
    """把当前会话里所有含 forward-msg 的消息项找出来。"""
    out = []
    root = adapter.root
    for ctl, _ in adapter.walk(root, max_depth=40):
        cls = str(adapter.attr(ctl, "ClassName") or "")
        if not MSG_ITEM.search(cls):
            continue
        mid = str(adapter.attr(ctl, "AutomationId") or "")
        fwd = None
        try:
            for sub, _ in adapter.walk(ctl, max_depth=6):
                if "forward-msg" in str(adapter.attr(sub, "ClassName") or ""):
                    fwd = sub
                    break
        except Exception:
            pass
        if fwd is None:
            continue
        rect = G.rect_of(fwd)
        if not rect:
            continue
        center = ((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2)
        out.append({"key": card_key(session, mid or "rect%s" % (rect,)),
                    "mid": mid, "rect": rect, "center": center,
                    "control": fwd})
    return out


def qq_windows_all(qq_pids):
    """枚举 QQ 的全部顶层窗口，**含隐藏窗口**，返回 {hwnd: (title, visible)}。

    为什么不能用 G.visible_titles（2026-11-16 23:0x 实测）：
    聊天记录窗口被 QQ 创建出来时 `IsWindowVisible` 往往是 0（它跟着主窗口
    一起处在「隐藏」状态）。只数可见窗口会同时踩两个坑 ——
      · 看不见上次残留的记录窗 → 不关它 → QQ 复用旧窗口、不新建 →
        "等新窗口"永远等不到 → 卡片被记进 done 却什么都没收到；
      · 新开的记录窗本身 vis=False → 即使建出来了也认不出。
    """
    import win32gui
    import win32process

    out = {}

    def cb(h, _):
        try:
            _, pid = win32process.GetWindowThreadProcessId(h)
            if qq_pids and int(pid) not in qq_pids:
                return True
            out[int(h)] = (win32gui.GetWindowText(h),
                           bool(win32gui.IsWindowVisible(h)))
        except Exception:
            pass
        return True

    win32gui.EnumWindows(cb, None)
    return out


def record_windows_all(qq_pids):
    """当前所有「聊天记录」窗口（含隐藏），{hwnd: title}。"""
    return {h: t for h, (t, _v) in qq_windows_all(qq_pids).items()
            if G.is_chat_record_window(t)}


def close_windows(hwnds):
    """WM_CLOSE 掉一批窗口（只用于我们自己点开的聊天记录窗）。

    不用 ShowWindow：11-13 假死事故就是强制改可见性引起的。
    """
    import ctypes
    n = 0
    for h in list(hwnds or ()):
        try:
            ctypes.windll.user32.PostMessageW(int(h), 0x0010, 0, 0)
            n += 1
        except Exception:
            pass
    return n


def open_card_window(adapter_holder, qq_pids, before_records, timeout=12.0):
    """点开卡片后等聊天记录窗口出现；返回 (hwnd, title)。

    ★ before_records 是「点击前已有的聊天记录窗 hwnd 集合」，不是所有窗口！
    2026-11-16 23:4x 实测：QQ 点开卡片时**会复用旧 hwnd**（清残留后旧窗的
    title 被清空、点击后重新填上「XX的聊天记录」），此时它不算"新 hwnd"，
    若按"hwnd 不在点击前所有窗口里"来判定，就会被 continue 跳过 → 永远报
    "没开窗"，卡片被记进 fails 反复重试却一条都收不到。探针
    (probe_card_effect.py) 用 rec_now and not rec_before 判定，所以一直能成功。
    因此这里改成：点击后只要是聊天记录窗、且不在「点击前的聊天记录窗」里，
    就算点开成功（哪怕 hwnd 复用自别的窗口）。枚举含隐藏窗口。
    """
    before_records = set(before_records or ())
    t_end = time.time() + timeout
    while time.time() < t_end:
        time.sleep(0.4)
        now = record_windows_all(qq_pids) or {}
        for h, title in now.items():
            if h in before_records:
                continue
            if G.is_chat_record_window(title):
                return int(h), title
    return 0, ""


def wait_images(dirs, before, seconds=10.0, poll=1.2, settle=2, log=print):
    """等图片落盘：有新增且连续 settle 轮不再增长就算完。"""
    prev = dict(before)
    allnew = {}
    quiet = 0
    t_end = time.time() + seconds
    while time.time() < t_end:
        time.sleep(poll)
        now = snapshot(dirs)
        grown = growth_report(prev, now)
        if grown:
            quiet = 0
            for g in grown:
                allnew[g["path"]] = g["size"]
        else:
            quiet += 1
            if allnew and quiet >= settle:
                break
        prev = now
    total = sum(allnew.values())
    if allnew:
        log("        [落盘] %d 个文件，合计 %.1f MB" % (len(allnew), total / 1048576.0))
    else:
        log("        [落盘] 没有新文件（可能早就下过，或这张转发里没有图/视频）")
    return allnew


def click_videos(adapter, hwnd, max_n, log=print):
    """在已点开的「XX的聊天记录」窗口里，点视频封面上的下载圆环，逼客户端把 mp4 落盘。

    为什么必须单独点：点开转发卡片只会让 QQ 下图片，视频停在封面上（只有 Thumb）。
    真机结构（video_click.py 文件头有完整链路）：
        容器 msg-preview msg-preview--video video-element
          └ circle-progress（56×56，圆心与封面几何中心重合）= 下载按钮

    两条不回退的规矩：
      * **坐标每次现取**。复用几十秒前的 rect 必偏 —— 窗口滚过之后内容坐标就变了，
        11-15 00:52 的「点不动」就是这么来的。
      * **同一个圆环只点一次**。下载完成后同一位置会变成播放按钮，补点会弹出播放器
        窗口（用户 11-15 明确不要这个），所以用 (hwnd, ring rect) 去重、绝不重试。
    """
    if not hwnd:
        return 0
    clicked, seen = 0, set()
    limit = max(0, int(max_n))
    while clicked < limit:
        try:
            btns = [b for b in V.collect_buttons(adapter)
                    if int(b.get("hwnd") or 0) == int(hwnd)]
        except Exception as e:
            log("        [视频] 遍历失败：%s: %s" % (type(e).__name__, e))
            return clicked
        cand = None
        for b in btns:
            if not b.get("ring"):                       # 没有圆环 = 只是封面或已是播放态
                continue
            key = tuple(b["ring"])
            if key in seen:
                continue
            if not V.point_in_rect(b.get("point"), b.get("win_rect")):
                continue                                # 窗口可视区外，点了会落到桌面上
            cand = (key, b)
            break
        if cand is None:
            return clicked                              # 可视区内的视频都点过了
        key, b = cand
        seen.add(key)
        how = "error"
        try:
            how = V.bg_click(hwnd, b["point"][0], b["point"][1])
        except Exception as e:
            log("        [视频] 点击异常：%s: %s" % (type(e).__name__, e))
        if how == "posted":
            clicked += 1
            log("        [视频] 点第 %d 个封面（圆环 %s）" % (clicked, list(key)))
        else:
            log("        [视频] 这一下没投出去（%s），跳过这个封面" % how)
        time.sleep(1.0)
    return clicked


def main(argv=None):
    ap = argparse.ArgumentParser(description="点开当前会话里的合并转发，让 QQ 把图落盘并归集")
    ap.add_argument("--commit", action="store_true", help="真的点（默认只报告）")
    ap.add_argument("--i-allow-ui-clicks", action="store_true",
                    help="知情开关：确认允许脚本操作 QQ 界面")
    ap.add_argument("--max-cards", type=int, default=5, help="最多点开几张卡片（默认 5）")
    ap.add_argument("--scroll", action="store_true",
                    help="允许往上翻页找更早的转发（会短暂把 QQ 提到前台，默认不翻）")
    ap.add_argument("--max-scroll", type=int, default=6,
                    help="配合 --scroll：最多翻几页（默认 6）")
    ap.add_argument("--wait", type=float, default=10.0, help="每张卡片点开后最多等几秒（默认 10）")
    ap.add_argument("--videos", action="store_true",
                    help="顺带点卡片内视频封面的下载圆环（默认不开：视频动辄几百 MB）")
    ap.add_argument("--max-videos", type=int, default=3,
                    help="配合 --videos：每张卡片最多点几个视频（默认 3）")
    ap.add_argument("--video-wait", type=float, default=60.0,
                    help="配合 --videos：点过视频后这张卡片最多再等几秒（默认 60）")
    ap.add_argument("--no-ghost", action="store_true", help="不把聊天记录窗口隐形（调试用）")
    # ★ 2026-11-21 用户指出「别去点那些没用的群」后发现：forward 只处理当前打开的
    #   会话，而 QQ 最后停留的往往是死群（实测停在 ACC次元社Z，22 天没消息），
    #   于是每晚翻 8 页也翻不出一张卡片，「累计已处理」十天不动。默认先切活群。
    ap.add_argument("--switch-live", action="store_true",
                    help="先切到会话列表里第一个活跃会话（跳过死群/沉寂群）")
    ap.add_argument("--max-age-days", type=float, default=3.0,
                    help="配合 --switch-live：只认可最近 N 天有新消息的会话")
    ap.add_argument("--sink", action="store_true", help="收完立刻归集进 output\\")
    ap.add_argument("--reset", action="store_true", help="清空「点过哪些卡片」的记录")
    ap.add_argument("--data-root", default=r"D:\Documents\Tencent Files")
    ap.add_argument("--uin", default="<UIN>")
    args = ap.parse_args(argv)

    state = {"done": [], "rr": 0} if args.reset else load_state()
    done = set(state.get("done") or [])
    fails = dict(state.get("fails") or {})

    dirs = pic_dirs(args.data_root, args.uin)
    if not dirs:
        print("[失败] 没找到 Pic 缓存目录：%s" % args.data_root)
        return 1
    # --videos：额外盯 Video/<月>/Ori，点完圆环后 mp4 直接写在这里
    vdirs = V.video_dirs(args.data_root, args.uin) if args.videos else []
    if args.videos and not vdirs:
        print("[提示] 没找到 Video/<月>/Ori，--videos 只能点、没法确认落盘")

    adapter = watch_ui.UIAAdapter()
    try:
        adapter.setup(allow_any_visible=True)
    except Exception as e:
        # 窗口收在托盘时 UIA 只剩空壳节点，setup 会失败。先试着点托盘图标把它唤出来
        # （2026-11-15：用户把图标拖到常驻区后这条路可用），唤不出来才算环境未就绪。
        first = "%s: %s" % (type(e).__name__, e)
        try:
            import tray
            okw, why = tray.wake(timeout=6.0)
            print("[唤出] %s：%s" % ("成功" if okw else "失败", why))
        except Exception as e2:
            okw, why = False, "%s: %s" % (type(e2).__name__, e2)
            print("[唤出] 不可用：%s" % why)
        if okw:
            adapter = watch_ui.UIAAdapter()
            try:
                adapter.setup(allow_any_visible=True)
            except Exception as e3:
                print("[停止] 唤出后 UIA 仍不可用：%s: %s" % (type(e3).__name__, e3))
                return 3
        else:
            # 环境未就绪 → 返回 3，让上层调度（auto.py）记为「跳过」而不是「失败」，不累积退避。
            print("[停止] UIA 用不了：%s" % first)
            print("       先从托盘点开 QQ 主窗口（程序不会替你强制显示，那是 11-13 假死的起因）")
            return 3

    # 有「藏身屏」（虚拟显示器/副屏）就把面板挪过去：窗口仍然可见可操作，
    # 但你面前的物理屏上不会有东西闪一下。只有一块屏时静默跳过。
    try:
        import vdisplay
        okp, whyp = vdisplay.park(adapter.hwnd)
        print("[挪屏] %s：%s" % ("成功" if okp else "跳过", whyp))
    except Exception as e:
        print("[挪屏] 不可用：%s: %s" % (type(e).__name__, e))

    # 经典模式（竖排窄面板）下聊天窗口是独立的，在这里读不到转发卡片，
    # 硬跑只会说「0 张卡片」误导人，所以直接说清楚（返回 6，调度层按「跳过」）。
    try:
        import guard as _guard
        _r = V.window_rect(adapter.hwnd)
        mode = _guard.window_mode(_r[2] - _r[0]) if len(_r) >= 4 else "未知"
    except Exception:
        mode = "未知"
    if mode == "经典模式":
        print("[停止] 当前是经典模式（窄面板）：聊天窗口是独立的，读不到转发卡片。")
        print("       请在 QQ 主面板右上角点「切换为效率模式」，再重跑。")
        return 6
    # ★ 2026-11-21：先切到活跃会话再做后面的一切。理由见 --switch-live 的注释。
    if args.switch_live:
        try:
            import guard as _g
            _rows = [r for r in adapter.sessions()
                     if str(r.get("name") or "").strip()]
            _lives = []
            for _r in _rows:
                _ok, _why = _g.session_is_live(_r, max_age_days=args.max_age_days)
                if _ok:
                    _lives.append(_r)
                else:
                    print("[跳过] %s：%s" % (str(_r.get("name"))[:20], _why))
            if not _lives:
                print("[结束] 会话列表里没有活跃会话，本轮不处理")
                return 0
            # ★ 2026-11-21：改成轮转，不再固定取第一个。
            #   原来永远切活跃会话里的第 1 个 —— 只要它头上有没处理完的卡片，
            #   其余活跃会话就一辈子轮不上（每轮都切回同一个）。
            #   用 state["rr"] 当游标，第 N 轮从第 N 个开始，几个会话就几轮覆盖一遍。
            #   游标必须**当场落盘**：本轮一张卡片都没有时后面不会走 save_state，
            #   否则游标不动、还是卡在同一个会话上。
            _tgt, _rr = pick_rotated(_lives, state)
            try:
                save_state(state)
            except Exception:
                pass
            if len(_lives) > 1:
                print("[轮转] 活跃会话 %d 个，本轮从第 %d 个开始（%s）"
                      % (len(_lives), _rr + 1, str(_tgt.get("name"))[:20]))
            _name = str(_tgt.get("name") or "").strip()
            _cur = str(adapter.current_chat() or "")
            if _name and _name != _cur:
                if not args.commit:
                    print("[试运行] 将切到「%s」（未执行，试运行不碰界面）" % _name[:20])
                elif adapter.do_default(_tgt["control"], climb=6):
                    time.sleep(0.9)
                    print("[切会话] %s → %s" % (_cur or "（未知）", _name))
                else:
                    print("[警告] 切到「%s」失败，继续用当前会话" % _name[:20])
        except Exception as _e:
            print("[警告] 选活跃会话失败（继续用当前会话）：%s: %s"
                  % (type(_e).__name__, _e))

    session = str(adapter.current_chat() or "")
    is_group = bool(adapter.is_group())
    kind = "群聊" if is_group else "私聊"
    print("[会话] %s（%s）" % (session or "（读不到）", kind))
    if not session:
        print("[失败] 读不到当前打开的会话，先把要收的聊天打开再跑")
        return 2

    win = V.window_rect(adapter.hwnd)
    if len(win) < 4:
        print("[失败] 读不到 QQ 主窗口位置")
        return 3

    cards = collect_cards(adapter, session)
    todo = [c for c in cards if c["key"] not in done]
    print("[卡片] 本会话 %d 张转发，未处理 %d 张" % (len(cards), len(todo)))
    for c in cards:
        mark = "已处理" if c["key"] in done else "待处理"
        inside = "可见" if V.point_in_rect(c["center"], win) else "屏幕外"
        print("   %-6s %-6s rect=%s" % (mark, inside, c["rect"]))

    if not args.commit:
        print("\n[只读] 没有点任何东西。确认无误后加 --commit --i-allow-ui-clicks 真跑")
        if todo:
            print("[提示] 真跑会对上面 %d 张卡片各点开一次（每张约 %d 秒）"
                  % (min(len(todo), args.max_cards), int(args.wait) + 3))
        return 0
    if not args.i_allow_ui_clicks:
        print("[拒绝] 真点需要同时加 --i-allow-ui-clicks（知情开关）")
        return 4

    from check_env import qq_processes
    rows, _ = qq_processes()
    qq_pids = {int(r["pid"]) for r in rows}
    V.unghost_all(qq_pids)

    before_all = snapshot(dirs)
    base_bytes = sum(before_all.values())
    print("[基线] Pic 现有 %d 个文件 / %.1f MB"
          % (len(before_all), base_bytes / 1048576.0))

    clicked = 0
    got_total = 0
    got_bytes = 0
    tried = set()
    scrolls = 0
    fitted = False
    # ★ 2026-11-21 实测：`ml.SetFocus()` 在这版 QQNT 上返回成功但**拿不到消息列表
    #   焦点**（PageUp 仍被输入框吞掉）。forward 8 次翻页 top 全部停在 -1831 不动，
    #   而 thread_expand 的 deep 模式靠「翻不动就改点击」能正常翻 —— 结论一致：
    #   只有点击有效。一旦确认要点，后续翻页直接点，省掉一次必然无效的 SetFocus。
    force_click = False
    # ★ 清残留必须在 collect_cards **之前**做（2026-11-16 23:1x 实测）。
    #   两个理由：
    #   1) QQ 会复用上次没关掉的聊天记录窗，于是「等新窗口」永远等不到，
    #      卡片被记进 done 却一条内容都没收到；
    #   2) 关窗会让 QQ 重排一次 UI，之前枚举出来的元素句柄全部失效 ——
    #      此时对旧句柄调 DoDefaultAction 会**返回成功但什么都不发生**
    #      （探针在关窗后重新枚举就能点开，forward 没重新枚举就点不开，
    #       两者唯一的差别就在这里）。
    stash = record_windows_all(qq_pids)
    if stash:
        n = close_windows(stash.keys())
        print("[清残留] 关掉 %d 个聊天记录窗（否则 QQ 会复用旧窗）" % n)
        time.sleep(1.5)
    # 关窗后强制重排一次：QQ 会自己把窗口挪回记忆位置，重排能刷新元素的可交互层。
    # （探针每次点击前都做过 SetWindowPos 并成功，forward 不做就点不开，
    #   这是两条路径唯一没对齐的变量。）
    if fit_viewport(adapter.hwnd, force=True):
        # 与探针（probe_card_effect.py --size 1180x940）完全对齐：SetWindowPos 后
        # 等 2.5 秒，且不重建根控件。探针从不重建 root 却能稳定点开卡片；
        # 之前基于「COM 句柄复用」推测加的 ControlFromHandle 是多余的，已去掉。
        # 不能等更久：QQ 会把窗口挪回记忆位置，UIA 元素几何却停在刚摆好的位置，
        # 两边对不上点击就被吞（实测 4.7 秒必失败、2.5 秒必成功）。
        time.sleep(1.3)   # 加 fit_viewport 内部 1.2 秒 = 2.5 秒
        win = V.window_rect(adapter.hwnd)
    try:
        while clicked < args.max_cards:
            # ★ 与探针完全对齐：先把 UIA 树焐热（node_count + collect_cards），
            #   焐热本身会触发 QQ 重排；焐热之后才枚举卡片、选 target，
            #   这样点开用的句柄就是重排后新拿的，不会拿着旧句柄点空。
            for _ in range(2):
                try:
                    adapter.node_count(limit=3000, max_depth=12)
                except Exception:
                    pass
                try:
                    collect_cards(adapter, session)
                except Exception:
                    pass
            cards = collect_cards(adapter, session)
            target = pick_next(cards, done, win, seen=tried)
            if target is None:
                # ① 视口太小 → 卡片落在视野外，甚至压根没被渲染出来。
                #    先把窗口贴到所在显示器铺满，重新枚举一次（实测最可靠）。
                if not fitted and has_offscreen(cards, done, win):
                    if fit_viewport(adapter.hwnd):
                        fitted = True
                        win = V.window_rect(adapter.hwnd)
                        time.sleep(0.8)
                        continue
                # ② 放大后仍够不到：才考虑翻页（需显式 --scroll）
                if not args.scroll or scrolls >= args.max_scroll:
                    if has_offscreen(cards, done, win):
                        print("[结束] 屏幕外还有没处理的转发（视口已放到最大）")
                    else:
                        print("[结束] 可视区内的转发都处理完了")
                    break
                if not has_offscreen(cards, done, win):
                    print("[结束] 没有待处理的转发了")
                    break
                scrolls += 1
                print("[翻页] 往上找更早的转发（第 %d 次）" % scrolls)
                # 投递按键在窗口不是前台时会被 Chromium 丢弃（2026-11-15 实测）。
                # 只有 --scroll 才短暂提前台用真实按键，翻完立刻还原前台。
                prev_fg = None
                try:
                    import win32gui
                    prev_fg = win32gui.GetForegroundWindow()
                except Exception:
                    pass
                V.ensure_front(adapter.hwnd)
                time.sleep(0.4)
                # ★ 2026-11-19 实测：焦点还停在输入框时，PageUp/PageDown 会被
                #   输入框吞掉，画面一动不动（整晚 62 次「翻页」全是空转，
                #   所以 forward 一直喊「屏幕外还有没处理的转发」却点开 0 张）。
                #   必须先把焦点点进 ml-list 内部，按键才落到消息列表上。
                _ml = None
                _top_before = _top_after = None
                try:
                    _ml = T.ml_list_control(adapter)
                    if _ml is not None:
                        if force_click:
                            T.click_message_list(adapter, _ml)
                        else:
                            T.focus_message_list(adapter, _ml)
                        time.sleep(0.2)
                        _top_before = T.first_item_top(adapter, _ml)
                except Exception as _e:
                    print("[翻页] 取焦点失败（继续尝试按键）：%s" % _e)
                V.scroll_page(adapter.hwnd, direction=-1)
                # 翻完立刻量一次首条位置：这是「到底翻动了没有」的硬指标，
                # 比肉眼看日志可靠（11-20 之前没有任何翻页有效性记录）。
                try:
                    _ml2 = T.ml_list_control(adapter)
                    if _ml2 is not None:
                        _top_after = T.first_item_top(adapter, _ml2)
                except Exception:
                    pass
                # ★ 2026-11-21：SetFocus 是「假成功」，光靠它翻不动（实测 8/8 失败）。
                #   翻不动就点一次 ml-list 右侧留白再翻 —— 与 deep 模式的 refocus
                #   同一条已验证路径；成功一次后本轮后续翻页直接点，不再空试 SetFocus。
                if (_ml is not None and _top_before is not None
                        and _top_after == _top_before):
                    try:
                        if T.click_message_list(adapter, _ml):
                            time.sleep(0.2)
                            V.scroll_page(adapter.hwnd, direction=-1)
                            _retry_top = T.first_item_top(adapter, _ml)
                            print("[翻页] SetFocus 没翻动 → 点击重试：top %s -> %s %s"
                                  % (_top_before, _retry_top,
                                     "（有效）" if _retry_top != _top_before
                                     else "（★点完仍没翻动）"))
                            if _retry_top is not None:
                                _top_after = _retry_top
                            if _retry_top != _top_before:
                                force_click = True
                        else:
                            # ★ 点击重试本身没成功（消息列表矩形不可用）也要留痕：
                            #   否则日志只剩「★没翻动」，看不出是焦点问题还是列表不可点。
                            print("[翻页] 点击取焦点没成功（消息列表不可点），本轮只剩按键可试")
                    except Exception as _e:
                        print("[翻页] 点击重试失败：%s" % _e)
                if _top_before is not None and _top_after is not None:
                    print("[翻页] 首条 top %s -> %s %s"
                          % (_top_before, _top_after,
                             "（有效）" if _top_after != _top_before
                             else "（★没翻动，焦点可能没拿到）"))
                V.restore_front(prev_fg)
                time.sleep(0.6)
                continue

            clicked += 1
            tried.add(target["key"])
            print("\n[点开] 第 %d 张 rect=%s" % (clicked, target["rect"]))
            # 基准 = 点击前已有的「聊天记录窗」（此时应已被清残留逻辑关空）。
            # 不能传所有窗口：QQ 会复用旧 hwnd，那样新开的窗会被误判成"旧窗"。
            tiltle_before = set(record_windows_all(qq_pids).keys())
            # 先记会话：归集器按「点开时刻」把落盘的东西算到这个会话名下
            G.mark_session(session, kind)
            # 不提前台：探针（能稳定点开）从不抢前台，而 forward 加了这一步后
            # 窗口会被 QQ 挪回记忆位置、点击随即失效。保留变量以便回退排查。
            prev_fg = None
            how = G.open_card(target["control"])
            print("        触发方式 = %s" % (how or "失败"))
            V.restore_front(prev_fg)
            if not how:
                print("        [跳过] 这张卡片点不动")
                continue

            hwnd, title = open_card_window(adapter, qq_pids, tiltle_before, timeout=7.0)
            if not hwnd:
                # 第一次没开窗：往上爬祖先再触发一次（thread_expand 用 climb=8 能点开，
                # 说明 forward-msg 这一层并非总能触发），之后再等一轮。
                # 实测这一步比「调长第一次超时」有效得多 —— 后者只是干等。
                print("        [重试] 没开窗，改用祖先触发再点一次")
                try:
                    if adapter.do_default(target["control"], climb=8):
                        time.sleep(0.4)
                        hwnd, title = open_card_window(adapter, qq_pids,
                                                       tiltle_before, timeout=8.0)
                except Exception as e:
                    print("        祖先触发异常：%s" % type(e).__name__)
            ghost = None
            if hwnd:
                print("        新窗口 = %r" % (title or ""))
                # ★ 聊天记录窗的 UIA 树是惰性构建的：title 刚出现时内部往往只有
                #   十几个空壳节点，视频封面要 1.5~2.5 秒后才建出来。这里必须等，
                #   否则 click_videos 一查就是 0，明明有视频却报"没有可点封面"。
                #   （probe_msg_tree.py 实测：首次 12 节点、2 秒后 56 节点。）
                if args.videos:
                    time.sleep(2.5)
                # 聊天记录窗口是独立顶层窗口，先统一挪到藏身屏（没有藏身屏就挪不动，计数为 0）
                parked = 0
                try:
                    import vdisplay as _vd
                    _ok, _tot, _f = _vd.park_all()
                    parked = _ok
                    if _tot:
                        print("        [挪屏] %d/%d 个 QQ 窗口已挪到藏身屏" % (_ok, _tot))
                except Exception as e:
                    print("        [挪屏] 不可用：%s: %s" % (type(e).__name__, e))
                if not args.no_ghost and not parked:
                    ghost = V.ghost_on(hwnd, alpha=2, pos=(0, 0))
            else:
                print("        [提示] 没等到新窗口，直接盯缓存")

            # 卡片开好之后再点视频：视频停在封面上，不点圆环不会下载（图是开卡就下）
            vclicked = 0
            if args.videos:
                if hwnd:
                    vclicked = click_videos(adapter, hwnd, args.max_videos)
                    if not vclicked:
                        print("        [视频] 这张卡片里没有可点的封面（或都点过了）")
                else:
                    print("        [视频] 没拿到聊天记录窗口，跳过（点不到里面的封面）")

            watch = dirs + vdirs if vclicked else dirs
            snap_now = snapshot(watch)
            wait_s = max(args.wait, args.video_wait) if vclicked else args.wait
            newf = wait_images(watch, snap_now, seconds=wait_s)
            got_total += len(newf)
            got_bytes += sum(newf.values())

            if ghost:
                V.ghost_off(hwnd, ghost)
            if hwnd:
                V._post(hwnd, 0x0010, 0, 0)  # WM_CLOSE
                time.sleep(0.4)

            if hwnd:
                done.add(target["key"])
                fails.pop("fail:%s" % target["key"], None)
                print("        [记账] 已处理（拿到窗口 %r）" % (title or ""))
            else:
                # ★ 不能无条件记 done（2026-11-16 23:1x 发现的严重缺陷）：
                #   原来点完不管有没有拿到窗口都写进 done，于是「点不开」的卡片
                #   被永久跳过 —— 实测就这样静默丢了一整天的转发内容。
                #   改成记失败次数，连续 3 次打不开才放弃，中间每轮都会重试。
                fk = "fail:%s" % target["key"]
                fails[fk] = int(fails.get(fk) or 0) + 1
                if fails[fk] >= 3:
                    done.add(target["key"])
                    print("        [放弃] 连续 %d 次没打开，记为已处理" % fails[fk])
                else:
                    print("        [待重试] 第 %d 次没打开，下一轮再试" % fails[fk])
            state["done"] = sorted(done)
            state["fails"] = fails
            save_state(state)
    finally:
        V.unghost_all(qq_pids)
        # ★ close_players 返回的是「关掉了几个」（int），不是列表。
        #   2026-11-21 17:41 用 len() 读它 → TypeError，而且崩在 finally 里，
        #   把后面的 [汇总]/[归集] 全吃掉了（卡片其实已经处理完，只是看起来失败）。
        #   这里再包一层 try：收尾动作绝不能拖垮主流程。
        try:
            n_closed = V.close_players(qq_pids)
        except Exception as e:
            n_closed = 0
            print("[收尾] 关播放器时出错（忽略）：%s" % e)
        if n_closed:
            print("[收尾] 关掉 %d 个残留播放器窗口" % n_closed)

    after_all = snapshot(dirs)
    print("\n[汇总] 点开 %d 张卡片 | 新增图片 %d 个 / %.1f MB | 累计已处理 %d 张"
          % (clicked, got_total, got_bytes / 1048576.0, len(done)))
    print("[缓存] Pic 现在 %d 个文件 / %.1f MB"
          % (len(after_all), sum(after_all.values()) / 1048576.0))

    if args.sink and got_total:
        print("\n[归集] 交给 media_sink --commit …")
        import subprocess
        rc = subprocess.call([sys.executable, os.path.join(BASE, "media_sink.py"),
                              "--commit", "--data-root", args.data_root,
                              "--uin", args.uin], **_pu.hidden())
        print("[归集] 退出码 %d" % rc)
    elif args.sink:
        print("\n[归集] 这次没有新图，跳过归集")
    return 0


if __name__ == "__main__":
    import procutil as _pu          # 输出编码兜底：会话名带 emoji / 怪字符时不许崩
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
