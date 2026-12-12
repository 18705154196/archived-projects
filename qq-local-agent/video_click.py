# -*- coding: utf-8 -*-
"""video_click -- 点开合并转发内层「视频消息」封面上的下载按钮，逼客户端把 mp4 写进本地缓存。

为什么必须单独一层（硬事实，见 media_sink.py 文件头）：
  视频 mp4 需要客户端**真正开始下载/播放**才落 `Video/<月>/Ori/`；只点开转发卡片
  通常只有封面 `Thumb`。watch_ui.py 的 run_once 只逐层点开转发卡片，不碰视频节点。

2026-11-15 01:05 真机定论（推翻 00:52 那版「点不动」的结论）：
  * 内层视频消息的真实控件：class=`msg-preview msg-preview--video video-element`（Group，封面大小）；
  * 封面正中央那个向下箭头的圆圈 = 下载按钮，对应子节点
    `circle-progress file-progress`（56×56，中心与封面几何中心完全重合）；
  * **点它就会开始下载**（用户手工点过一次，落盘 116,826,657 字节 / 111.4 MB 的 mp4）；
    下载中再点**不会暂停**，所以重复点击是安全的；
  * 之前点空的原因是坐标**取自几十秒前导出的旧 rect**：窗口滚过之后硬编码坐标已经偏了。
    所以本模块的铁律是「点击前一刻从实时控件重取 rect」，绝不复用 dump 里的坐标。

安全默认（11-13 事故复盘后定下，不回退）：
  * 未带 --force-renderer-accessibility 一律拒绝，且**不加载 UIA**（纯 CIM 命令行判断）；
  * 默认只读：只报「会点哪里」，一个控件都不点；
  * 真点必须同时给 --commit 和 --i-allow-ui-clicks，每轮限量、每次点击留痕到 jsonl；
  * 点击前用 WindowFromPoint 复核落点归属 QQ 进程，不是就直接跳过，绝不盲点别的窗口；
  * 点完把鼠标指针还回原位；不发消息、不输入、不改窗口状态、不 ShowWindow / SetFocus。

2026-11-15 03:05 新增「把操作挪到桌面外」（用户要求）：
  * `--bg-click`：鼠标消息直接 PostMessage 给 QQ 的 `Chrome_RenderWidgetHostHWND`，
    **不移动光标、不抢前台**，窗口被压住也能点；
  * `--offdesk`：先把这个转发窗口整块移到屏幕左侧之外（只调位置，不动可见性），
    再用后台投递点击 —— 桌面上完全看不到在干什么，用户照常干活；
  * 两种模式都保留实时取坐标、留痕 jsonl、只认 QQ 窗口；结束时窗口位置自动还原。
"""
import argparse
import json
import os
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

from check_env import qq_processes  # noqa: E402
from verify_ui import flagged  # noqa: E402
import procutil as _pu  # noqa: E402  子进程静默（不闪黑框）

# 内层视频容器的 class 片段（真机读数，别删）
VIDEO_CONTAINER = "msg-preview"
VIDEO_MARK = "video"
# 下载按钮：圆环 + 文件名进度。只认 `circle-progress` 本体，
# 不认 `circle-progress__svg` / `circle-progress__content`（它们只是内部图形）。
RING_CLASS = "circle-progress"
RING_SUB = "__"
# 封面小到这样就不当成视频（头像、表情、引用缩略图）
MIN_SIDE = 120


def is_video_container(cls):
    """纯函数：这个 class 是不是内层视频消息容器。"""
    s = str(cls or "").lower()
    return VIDEO_CONTAINER in s and VIDEO_MARK in s


def is_download_ring(cls):
    """纯函数：这个 class 是不是封面正中的下载按钮本体。"""
    s = str(cls or "").lower()
    return RING_CLASS in s and RING_SUB not in s


def rect_ok(rect, min_side=MIN_SIDE):
    """纯函数：矩形有效且够大。"""
    if not rect or len(rect) != 4:
        return False
    w = int(rect[2]) - int(rect[0])
    h = int(rect[3]) - int(rect[1])
    return w >= min_side and h >= min_side


def button_point(container_rect, ring_rect=None):
    """纯函数：算出该点哪里。

    优先用下载按钮自身 rect 的中心（滚动后也不会偏）；没有按钮 rect 时退回
    封面几何中心 —— 真机读数里两者完全重合（如封面 [534,415,822,703]，
    按钮 [650,531,706,587]，中心都是 (678,559)）。
    """
    use = ring_rect if (ring_rect and len(ring_rect) == 4
                        and rect_ok(ring_rect, min_side=20)) else container_rect
    if not use or len(use) != 4:
        return None
    if int(use[2]) - int(use[0]) <= 0 or int(use[3]) - int(use[1]) <= 0:
        return None
    return ((int(use[0]) + int(use[2])) // 2, (int(use[1]) + int(use[3])) // 2)


def point_in_rect(pt, rect):
    """纯函数：点是否落在矩形内（含左/上边界，不含右/下边界）。"""
    if not pt or len(pt) != 2 or not rect or len(rect) != 4:
        return False
    return (int(rect[0]) <= int(pt[0]) < int(rect[2]) and
            int(rect[1]) <= int(pt[1]) < int(rect[3]))


def point_on_screen(pt, screen):
    """纯函数：坐标是否落在屏幕内（屏幕外点不到，WindowFromPoint 会返回空）。"""
    if not pt or len(pt) != 2 or not screen:
        return True
    w, h = int(screen[0]), int(screen[1])
    return 0 <= int(pt[0]) < w and 0 <= int(pt[1]) < h


def plan_clicks(buttons, seen=None, max_n=6, screen=None):
    """纯函数：窗口内 > 屏幕内 > 其余；同级按面积降序。

    2026-11-15 01:30 真机教训：UIA 报的是**内容坐标**，封面可以报到 y=2703，
    而窗口本身只有 480×539。只看「在屏幕内」会把窗口外的点也当成可点，
    点下去落到了桌面上。所以必须先判「在窗口可视矩形内」。
    """
    seen = set(seen or ())
    out = []
    for b in buttons:
        key = (b.get("hwnd"), tuple(b.get("rect") or ()), tuple(b.get("point") or ()))
        if key in seen:
            continue
        inside = point_in_rect(b.get("point"), b.get("win_rect"))
        out.append(dict(b, key=key, in_window=inside,
                        on_screen=point_on_screen(b.get("point"), screen)))
    out.sort(key=lambda x: (0 if x["in_window"] else 1,
                            0 if x["on_screen"] else 1,
                            -x.get("area", 0)))
    return out[:max(0, max_n)]


def pick_fresh(buttons, target):
    """纯函数：在最新一帧里按 rect 完全一致找回同一个封面。

    刻意**不做**「取中心最近的那个」：一个转发窗口里相邻封面只隔约 322px，
    滚动后相邻封面很容易落进容差里，那样就会点错视频。找不到就返回 None，
    由调用方退回刚刚读到的坐标（那份读数最多晚 1 秒，比点错安全）。
    """
    want = tuple(target.get("rect") or ())
    if len(want) != 4:
        return None
    for b in buttons:
        if tuple(b.get("rect") or ()) == want:
            return b
    return None


def snapshot(ori_dir):
    """纯函数：给视频原件目录拍快照 {文件名: 字节数}，用于判断下载是否真的开始。"""
    snap = {}
    try:
        for name in os.listdir(ori_dir):
            p = os.path.join(ori_dir, name)
            try:
                if os.path.isfile(p):
                    snap[name] = os.path.getsize(p)
            except OSError:
                continue
    except OSError:
        pass
    return snap


def growth(before, after):
    """纯函数：对比前后快照，返回新增 / 变大 / 是否有进展。"""
    new = [n for n in after if n not in before]
    grown = [n for n in after if n in before and after[n] > before[n]]
    return {"new": new, "grown": grown,
            "bytes": sum(after[n] for n in new) + sum(after[n] - before[n] for n in grown),
            "progress": bool(new or grown)}


def wait_download(ori_dirs, before, timeout=180, poll=3.0, log=print, stable=2,
                  start_timeout=25, on_tick=None):
    """轮询等待 mp4 落盘。

    start_timeout：多少秒内连「文件开始出现」都没有，就判定这次点击没触发下载
    （封面早就下过了 / 源文件过期），立刻返回 idle —— 不要白等满 timeout。
    on_tick：每轮轮询时回调一次（用于「等待下载期间顺手关掉误弹出的播放器」，
    否则播放器会在桌面上停留几十秒，正是用户 11-15 抱怨的现象）。
    """
    t0 = time.time()
    prev = None
    quiet = 0
    started = False
    while time.time() - t0 < timeout:
        time.sleep(poll)
        if on_tick:
            try:
                on_tick()
            except Exception:
                pass
        now = all_snapshots(ori_dirs)
        g = growth(before, now)
        if g["progress"]:
            started = True
            quiet = quiet + 1 if now == prev else 0
            log("  [下载中] 新增 %d / 变化 %d，累计 %.1f MB"
                % (len(g["new"]), len(g["grown"]), g["bytes"] / 1048576.0))
            if quiet >= stable:
                return "done", now, g["bytes"]
        elif not started and time.time() - t0 >= start_timeout:
            return "idle", prev or before, 0
        prev = now
    g = growth(before, prev or before)
    if started or g["progress"]:
        # 确实开始下了但没在期限内稳定下来 —— 交给调用方补点
        return "timeout", (prev or before), g["bytes"]
    # 全程一点动静都没有：这是「没触发下载」，不是「下到一半断了」
    # （原写法一律返回 timeout，会误报成「下载开始过但没写完」，2026-11-15 03:35 修）
    return "idle", (prev or before), 0


def find_ring_rect(container, adapter, max_depth=3):
    """在视频容器内部找下载按钮（`circle-progress`），返回它的屏幕 rect。

    真机结构：容器 → image / file-status-mask → circle-progress（第 3 层），
    所以必须往下钻，只看直接子节点永远找不到。找不到就返回 None，
    由 button_point 退回封面中心（两者中心本来就重合）。
    """
    stack = [(container, 0)]
    while stack:
        ctl, depth = stack.pop()
        if depth >= max_depth:
            continue
        try:
            children = ctl.GetChildren()
        except Exception:
            continue
        for sub in children:
            if is_download_ring(adapter.attr(sub, "ClassName")):
                try:
                    r = sub.BoundingRectangle
                    rect = (int(r.left), int(r.top), int(r.right), int(r.bottom))
                except Exception:
                    continue
                if rect_ok(rect, min_side=20):
                    return rect
            stack.append((sub, depth + 1))
    return None


def next_action(buttons, screen=None):
    """纯函数：决定这一轮干什么。

    'click'       —— 有落在窗口可视区内的封面，点它；
    'scroll_down' —— 封面全在可视区**下方**（内容还在后面），往下翻；
    'scroll_up'   —— 封面全在可视区**上方**（已经翻过头了），往上翻；
    'done'        —— 一个封面都没有，收工。

    2026-11-15 02:10 实测教训：PageDown 翻一页约 890px，很容易一次翻过头，
    把剩下的封面甩到可视区上方（y 变成负数）。所以必须能反向翻。
    """
    ts = plan_clicks(buttons, max_n=1, screen=screen)
    if ts and ts[0]["in_window"]:
        return "click", ts[0]
    if not buttons:
        return "done", None
    wr = buttons[0].get("win_rect") or ()
    ys = [b["point"][1] for b in buttons if b.get("point")]
    if len(wr) == 4 and ys:
        if max(ys) < wr[1]:
            return "scroll_up", None
        if min(ys) > wr[3]:
            return "scroll_down", None
    return "scroll_down", None


def fit_window(hwnd, margin=6, log=print):
    """把窗口临时放大到接近整屏，返回原 rect（用于还原）；不需要放大时返回 None。

    为什么需要：QQ 的转发记录窗口默认只有约 480×539 或 1138×668，而聊天内容有 2300+
    像素高。三种程序化滚动（UIA ScrollPattern / ScrollItemPattern.ScrollIntoView /
    合成与投递滚轮）在本机实测**全部无效**（Chromium 层不实现）。
    把窗口放大是唯一有效且可逆的办法：只调尺寸与位置，不动可见性、不激活窗口。
    """
    try:
        import win32api
        import win32con
        import win32gui
    except Exception:
        return None
    if not hwnd or not win32gui.IsWindow(hwnd) or not win32gui.IsWindowVisible(hwnd):
        return None
    sw, sh = win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1)
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    if (r - l) >= sw * 0.8 and (b - t) >= sh * 0.8:
        return None  # 已经够大
    try:
        win32gui.SetWindowPos(hwnd, None, margin, margin, sw - 2 * margin, sh - 2 * margin,
                              win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE)
        time.sleep(0.6)
        log("[放大] 窗口 %dx%d → %dx%d，一屏能多放几个视频" % (r - l, b - t, sw, sh))
    except Exception as e:
        log("[放大] 失败 %s" % type(e).__name__)
        return None
    return (l, t, r, b)


def restore_size(hwnd, rect):
    """还原窗口原始位置与尺寸。"""
    if not hwnd or not rect:
        return
    try:
        import win32con
        import win32gui
        l, t, r, b = rect
        win32gui.SetWindowPos(hwnd, None, l, t, r - l, b - t,
                              win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE)
    except Exception:
        pass


def render_child(hwnd):
    """找 Chromium 的渲染子窗口（`Chrome_RenderWidgetHostHWND`）。

    后台点击必须投给它：投给最外层 `Chrome_WidgetWin_1` 壳子，鼠标消息不一定被
    转交到渲染层。找不到就返回 0，由调用方退回顶层窗口。
    """
    if not hwnd:
        return 0
    try:
        import win32gui
    except Exception:
        return 0
    hits = []

    def cb(h, _):
        try:
            cls = win32gui.GetClassName(h) or ""
        except Exception:
            return True
        if "RenderWidgetHost" in cls:
            hits.append(h)
        return True

    try:
        win32gui.EnumChildWindows(hwnd, cb, None)
    except Exception:
        return 0
    return hits[0] if hits else 0


def scr_to_client(hwnd, x, y):
    """屏幕坐标 → 该窗口客户区坐标（WM_*BUTTON* 的 lParam 只认客户区坐标）。"""
    if not hwnd:
        return None
    try:
        import win32gui
        cx, cy = win32gui.ScreenToClient(hwnd, (int(x), int(y)))
        return int(cx), int(cy)
    except Exception:
        return None


def _post(hwnd, msg, wparam, lparam):
    """ctypes 直连 PostMessageW：真返回 0/1。

    不能用 `win32gui.PostMessage` 的返回值判成败 —— pywin32 这一版成功也返回 None，
    会把「投递成功」误判成 post-failed（2026-11-15 03:20 实测）。
    """
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.WinDLL("user32", use_last_error=True)
        u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                   wintypes.WPARAM, wintypes.LPARAM]
        u.PostMessageW.restype = wintypes.BOOL
        return bool(u.PostMessageW(int(hwnd), int(msg), int(wparam), int(lparam)))
    except Exception:
        return False


def bg_click(hwnd, x, y, log=print):
    """后台点击：PostMessage 投递鼠标消息，**不移动鼠标、不抢前台、窗口可以不在屏幕上**。

    这是「把操作挪到桌面外」的关键：真实点击必须让光标跑到落点上（会打断用户），
    投递点击只认窗口客户区坐标，跟光标/前台/可见位置都无关。
    坐标仍按**屏幕坐标**传进来，内部转客户区，这样和前台模式共用同一套 rect。
    返回 'posted' / 'no-hwnd' / 'error:xxx'。
    """
    try:
        import win32con
    except Exception:
        return "error:no-win32"
    target = render_child(hwnd) or hwnd
    if not target:
        return "no-hwnd"
    cp = scr_to_client(target, x, y)
    if not cp:
        return "no-client"
    lp = (int(cp[1]) << 16) | (int(cp[0]) & 0xFFFF)  # MAKELONG(cx, cy)
    try:
        # 先移动再按下：Chromium 命中测试依赖上一次鼠标位置，直接按下可能被判为
        # 「按在了窗口外」。
        if not _post(target, win32con.WM_MOUSEMOVE, 0, lp):
            return "error:move"
        time.sleep(0.06)
        if not _post(target, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lp):
            return "error:down"
        time.sleep(0.08)
        if not _post(target, win32con.WM_LBUTTONUP, 0, lp):
            return "error:up"
        time.sleep(0.2)
        return "posted"
    except Exception as e:
        return "error:%s" % type(e).__name__


def bg_key(hwnd, vk, log=print):
    """后台按键（投递 WM_KEYDOWN/UP），用于无人值守翻页。返回 True/False。"""
    target = render_child(hwnd) or hwnd
    if not target:
        return False
    try:
        import win32con
        if not _post(target, win32con.WM_KEYDOWN, vk, 0x00510001):
            return False
        time.sleep(0.05)
        return _post(target, win32con.WM_KEYUP, vk, 0xC0510001)
    except Exception:
        return False


def move_offdesk(hwnd, size=None, log=print):
    """把窗口整块挪到屏幕左侧之外（看不到但**没有隐藏**），返回原 rect 用于还原。

    只调位置，不动可见性/Z 序/激活状态（11-13 假死事故是强制显示隐藏窗口）。
    挪出屏幕后桌面完全不受打扰，点击靠 bg_click 投递。
    `size=(w,h)` 顺手放大窗口：反正在屏幕外，放大用户也看不到，却能一次显示更多封面，
    免得 539 高的窗口配 446px 的翻页步长永远够不到中间的封面。
    """
    try:
        import win32api
        import win32con
        import win32gui
    except Exception:
        return None
    if not hwnd or not win32gui.IsWindow(hwnd):
        return None
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    w, h = r - l, b - t
    if w <= 0 or h <= 0:
        return None
    sw = win32api.GetSystemMetrics(0)
    nw, nh = (int(size[0]), int(size[1])) if size else (w, h)
    x = -(nw + 80)  # 整块落在左边框外
    try:
        win32gui.SetWindowPos(hwnd, None, x, t, nw, nh,
                              win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE)
        time.sleep(0.6)
        nl, nt, nr, nb = win32gui.GetWindowRect(hwnd)
        log("[离屏] 窗口 %dx%d 已挪到 (%d,%d) 并放大到 %dx%d，屏幕 %d 宽内看不到它"
            % (w, h, nl, nt, nr - nl, nb - nt, sw))
    except Exception as e:
        log("[离屏] 挪窗口失败 %s" % type(e).__name__)
        return None
    return (l, t, r, b)


def parse_size(text, screen=None):
    """纯函数：把 '1280x1000' 解析成 (1280,1000)；不合法时回退屏幕尺寸。"""
    try:
        w, h = str(text or "").lower().replace("*", "x").split("x")
        w, h = int(w), int(h)
        if w >= 400 and h >= 300:
            return w, h
    except Exception:
        pass
    if screen:
        return int(screen[0]), int(screen[1])
    return 1280, 1000


def unghost_all(pids, log=print):
    """把 QQ 窗口上残留的「隐形」状态清掉（上次被强杀时没走 finally 的兜底）。

    只处理 **带 WS_EX_LAYERED 或 WS_EX_TRANSPARENT** 的窗口，正常窗口一概不碰。
    ★ 穿透位必须一起清：只清 LAYERED 会留下一个「看不见但吞点击」的窗口，
      用户点 QQ 点不动，而且完全看不出原因（2026-11-15 加）。
    返回清理个数。
    """
    try:
        import win32con
        import win32gui
        import win32process
    except Exception:
        return 0
    fixed = []

    def cb(h, _):
        try:
            if not win32gui.IsWindowVisible(h):
                return True
            _, pid = win32process.GetWindowThreadProcessId(h)
            if pids and int(pid) not in pids:
                return True
            ex = win32gui.GetWindowLong(h, win32con.GWL_EXSTYLE)
            if not (ex & (win32con.WS_EX_LAYERED | win32con.WS_EX_TRANSPARENT)):
                return True
            if ex & win32con.WS_EX_LAYERED:
                win32gui.SetLayeredWindowAttributes(h, 0, 255, win32con.LWA_ALPHA)
            win32gui.SetWindowLong(
                h, win32con.GWL_EXSTYLE,
                ex & ~win32con.WS_EX_LAYERED & ~win32con.WS_EX_TRANSPARENT)
            win32gui.SetWindowPos(h, None, 0, 0, 0, 0,
                                  win32con.SWP_NOMOVE | win32con.SWP_NOSIZE |
                                  win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE |
                                  win32con.SWP_FRAMECHANGED)
            fixed.append(h)
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(cb, None)
    except Exception:
        return 0
    if fixed and log:
        log("[清理] 发现上次残留的隐形窗口 %d 个，已恢复不透明" % len(fixed))
    return len(fixed)


def ghost_on(hwnd, alpha=0, pos=None, size=None, log=print, click_through=True):
    """把窗口变成「隐形」（WS_EX_LAYERED + 全透明 [+ 鼠标穿透]），可选挪位置/放大。

    为什么这条路能走通（2026-11-15 03:40 真机实测）：
      * 完全移出屏幕的窗口，Chromium 认为被遮挡 —— 投递消息和真实按键**都不处理**，
        所以「挪到桌面外」在应用层就被堵死了（PageDown 与点击全无反应）；
      * 改成「还在屏幕内、但整窗 alpha=0」后，真按键立刻又能翻页（实测 446px 位移），
        说明窗口对系统仍算可见，输入照收 —— 用户眼睛看不到，等于操作不在桌面上。

    ★ 2026-11-15 13:40 补：隐形**不等于**不挡路。alpha=0 才算穿透；alpha=2（肉眼
      同样看不见）仍然会命中测试，你把鼠标点到那块空白处，点就被这个看不见的窗口
      吃掉了（用户的「影响办公」多半是这一条）。所以默认再加 WS_EX_TRANSPARENT，
      让点击落到下面的窗口上。代价：坐标点击（click_at + WindowFromPoint 安全闸门）
      在穿透状态下会判成 not-qq，只有投递点击（bg_click）/ UIA 触发才不受影响。

    只改扩展样式与分层透明度，不动可见性（11-13 事故是强制显示隐藏窗口）。
    返回还原用的 dict；失败返回 None。
    """
    try:
        import win32con
        import win32gui
    except Exception:
        return None
    if not hwnd or not win32gui.IsWindow(hwnd):
        return None
    try:
        l, t, r, b = win32gui.GetWindowRect(hwnd)
        ex = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        state = {"rect": (l, t, r, b), "ex": ex, "click_through": bool(click_through)}
        new_ex = ex | win32con.WS_EX_LAYERED
        if click_through:
            new_ex |= win32con.WS_EX_TRANSPARENT
        win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE, new_ex)
        win32gui.SetLayeredWindowAttributes(hwnd, 0, int(alpha), win32con.LWA_ALPHA)
        # 扩展样式改动要过一次 SWP_FRAMECHANGED，命中测试才立刻按新样式算
        win32gui.SetWindowPos(hwnd, None, 0, 0, 0, 0,
                              win32con.SWP_NOMOVE | win32con.SWP_NOSIZE |
                              win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE |
                              win32con.SWP_FRAMECHANGED)
        time.sleep(0.3)
        if pos or size:
            nw = int(size[0]) if size else (r - l)
            nh = int(size[1]) if size else (b - t)
            nx = int(pos[0]) if pos else l
            ny = int(pos[1]) if pos else t
            win32gui.SetWindowPos(hwnd, None, nx, ny, nw, nh,
                                  win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE)
            time.sleep(0.5)
        log("[隐形] 窗口 %dx%d → 透明度 %.1f%%%s，位置 %s（桌面上看不到它）"
            % (win32gui.GetWindowRect(hwnd)[2] - win32gui.GetWindowRect(hwnd)[0],
               win32gui.GetWindowRect(hwnd)[3] - win32gui.GetWindowRect(hwnd)[1],
               int(alpha) * 100.0 / 255,
               "，鼠标可穿透" if (int(alpha) == 0 or click_through) else "，鼠标仍会被它挡住",
               pos or "原位"))
        return state
    except Exception as e:
        log("[隐形] 失败 %s" % type(e).__name__)
        return None


def ghost_off(hwnd, state, log=print):
    """还原隐形前的透明度、扩展样式、位置与尺寸。"""
    if not hwnd or not state:
        return
    try:
        import win32con
        import win32gui
        rect = state.get("rect")
        if rect:
            l, t, r, b = rect
            win32gui.SetWindowPos(hwnd, None, l, t, r - l, b - t,
                                  win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE)
        win32gui.SetLayeredWindowAttributes(hwnd, 0, 255, win32con.LWA_ALPHA)
        win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE, state.get("ex", 0))
        log("[还原] 透明度/位置/尺寸已还原")
    except Exception:
        pass


def scroll_page(hwnd, times=1, settle=0.7, log=print, direction=1):
    """用 PageDown 翻页。

    2026-11-15 02:05 实测结论（四种办法挨个试过）：
      ✗ UIA ScrollPattern      —— QQ 的 Chromium 不暴露可滚动控件（VerticallyScrollable=False）
      ✗ ScrollItem.ScrollIntoView —— 调用不报错但列表纹丝不动
      ✗ 合成滚轮 / 投递 WM_MOUSEWHEEL —— 被渲染进程忽略
      ✓ 合成 PageDown          —— 坐标整体位移约 890px，真实翻页
    说明合成按键与合成点击走的是同一条输入通道，QQ 认；滚轮那条它不认。
    PageDown 在消息列表里不会输入任何文字，最坏情况是选中一条消息。
    """
    try:
        import win32api
        import win32con
    except Exception:
        return False
    if not hwnd:
        return False
    ensure_front(hwnd)
    time.sleep(0.3)
    key = win32con.VK_NEXT if direction >= 0 else win32con.VK_PRIOR
    for _ in range(max(1, int(times))):
        win32api.keybd_event(key, 0, 0, 0)
        time.sleep(0.05)
        win32api.keybd_event(key, 0, win32con.KEYEVENTF_KEYUP, 0)
        time.sleep(settle)
    return True




def window_rect(hwnd):
    """窗口的屏幕矩形（用于判断内容坐标是否真的落在可视区内）。"""
    try:
        import win32gui
        if hwnd and win32gui.IsWindow(hwnd):
            return tuple(int(v) for v in win32gui.GetWindowRect(hwnd))
    except Exception:
        pass
    return ()


# ---------------------------------------------------------------- 播放器窗口治理
# 用户 2026-11-15 10:46 明确反馈：「好几个视频点开的状态在桌面，这是要避免的」。
# 原因：点封面时若命中**封面本体**而不是下载圆环，QQ 会弹出独立的「视频播放器」窗口。
# 对策两层：① 没有下载圆环的封面一律不点（不给自己制造播放器）；
#           ② 万一还是弹出来，1 秒内检测到就发 WM_CLOSE 关掉（不激活、不抢焦点、不杀进程）。
PLAYER_TITLES = ("视频播放器", "图片查看器", "图片浏览器", "媒体播放器")


def is_player_title(title):
    """纯函数：这个窗口标题是不是 QQ 误弹出的播放器/查看器。"""
    t = str(title or "").strip()
    if not t:
        return False
    return any(k in t for k in PLAYER_TITLES)


def player_windows(qq_pids=None):
    """枚举属于 QQ 的播放器窗口，返回 [(hwnd, pid, title)]。"""
    try:
        import win32gui
        import win32process
    except Exception:
        return []
    out = []

    def cb(h, _):
        try:
            if not win32gui.IsWindowVisible(h):
                return True
            title = win32gui.GetWindowText(h)
            if not is_player_title(title):
                return True
            _, pid = win32process.GetWindowThreadProcessId(h)
            if qq_pids and int(pid) not in qq_pids:
                return True
            out.append((int(h), int(pid), title))
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(cb, None)
    except Exception:
        return out
    return out


def close_players(qq_pids=None, keep=None, log=print):
    """关掉桌面上的播放器窗口：只发 WM_CLOSE，不激活、不抢焦点、不动光标。"""
    keep = set(keep or ())
    n = 0
    for h, pid, title in player_windows(qq_pids):
        if h in keep:
            continue
        if _post(h, 0x0010, 0, 0):  # WM_CLOSE
            n += 1
    if n:
        log("[播放器] 关掉 %d 个误弹出窗口（只发 WM_CLOSE，没抢焦点）" % n)
    return n


def player_popped(qq_pids=None, known=None, seconds=1.5, poll=0.15, log=print):
    """点击后短观察：弹出了播放器就说明点到的是**播放按钮**（这个视频早就下载过了）。

    返回关掉的个数。`known` 会被就地更新（调用方后续检测继续用它做基线）。
    """
    known = known if known is not None else set()
    deadline = time.time() + seconds
    n = 0
    while time.time() < deadline:
        for h, _, _ in player_windows(qq_pids):
            if h not in known and _post(h, 0x0010, 0, 0):
                known.add(h)
                n += 1
                if log:
                    log("        [播放器] 点出来的是播放按钮（说明早就下过了），已立即关闭")
        if n:
            break
        time.sleep(poll)
    return n


def watch_players(qq_pids=None, known=(), seconds=4.0, poll=0.3, log=print):
    """点击后盯一小会儿：新冒出来的播放器立刻关掉，避免它停留在桌面。**

    返回关掉的个数。known 是点击前就存在的句柄（用户自己开的，默认不动）。
    """
    if seconds <= 0:
        return 0
    known = set(known or ())
    deadline = time.time() + seconds
    closed = 0
    while time.time() < deadline:
        now = {h for h, _, _ in player_windows(qq_pids)}
        for h in sorted(now - known):
            if _post(h, 0x0010, 0, 0):
                closed += 1
                known.add(h)
                log("[播放器] 检测到误弹出的播放器，已立即关闭（没让它停在桌面上）")
        time.sleep(poll)
    return closed


def collect_buttons(adapter, max_depth=40):
    """实时遍历 QQ 窗口，返回内层视频封面的可点坐标。

    必须每次现取：滚动/切会话之后 rect 就变了，复用旧坐标必然点空
    （2026-11-15 00:52 就是这么失败的）。每条都带 `win_rect`，
    因为 UIA 给的是内容坐标，超出窗口可视区的点在屏幕上根本不存在。
    """
    out = []
    for root in adapter.all_windows():
        try:
            hwnd = int(root.NativeWindowHandle or 0)
        except Exception:
            hwnd = 0
        wrect = window_rect(hwnd)
        stack = [(root, 0)]
        while stack:
            ctl, depth = stack.pop()
            if depth > max_depth:
                continue
            try:
                cls = str(adapter.attr(ctl, "ClassName") or "")
            except Exception:
                cls = ""
            if is_video_container(cls):
                try:
                    r = ctl.BoundingRectangle
                    rect = (int(r.left), int(r.top), int(r.right), int(r.bottom))
                except Exception:
                    rect = ()
                if rect_ok(rect):
                    ring_rect = find_ring_rect(ctl, adapter)
                    pt = button_point(rect, ring_rect)
                    if pt:
                        out.append({"hwnd": hwnd, "win_rect": wrect,
                                    "rect": rect, "ring": ring_rect,
                                    "has_ring": bool(ring_rect),
                                    "point": pt, "class": cls,
                                    "area": (rect[2] - rect[0]) * (rect[3] - rect[1])})
                continue  # 容器内部不再往下钻，避免把封面图当成另一个视频
            try:
                for sub in ctl.GetChildren():
                    stack.append((sub, depth + 1))
            except Exception:
                continue
    return out


def ensure_front(hwnd, log=print):
    """把目标窗口提到最前（只调 Z 序/前台，不改可见性、不还原/最大化）。

    2026-11-15 01:25 实测：转发窗口明明开着，但被别的窗口压住，落点 WindowFromPoint
    属于别的进程，点击被安全闸门挡下（not-qq）。这里只对**已经可见**的窗口
    调 SetWindowPos(HWND_TOP) + SetForegroundWindow，不碰 ShowWindow —— 11-13 事故是
    强制显示隐藏窗口导致的假死，可见窗口调 Z 序不是同一件事。
    """
    try:
        import win32con
        import win32gui
    except Exception:
        return False
    if not hwnd:
        return False
    try:
        if not win32gui.IsWindow(hwnd) or not win32gui.IsWindowVisible(hwnd):
            return False
        win32gui.SetWindowPos(hwnd, win32con.HWND_TOP, 0, 0, 0, 0,
                              win32con.SWP_NOMOVE | win32con.SWP_NOSIZE |
                              win32con.SWP_NOACTIVATE)
    except Exception:
        pass
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        pass
    return True


def restore_front(prev_hwnd):
    """点完把前台还给原来的窗口（用户可能正在别处打字）。"""
    if not prev_hwnd:
        return
    try:
        import win32gui
        if win32gui.IsWindow(prev_hwnd):
            win32gui.SetForegroundWindow(prev_hwnd)
    except Exception:
        pass


def point_owner_pid(x, y):
    """纯函数封装：光标位置最上层窗口属于哪个进程（点前复核，防点错应用）。"""
    import win32gui
    import win32process
    hwnd = win32gui.WindowFromPoint((int(x), int(y)))
    if not hwnd:
        return 0, 0
    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    return int(hwnd), int(pid)


def set_click_through(hwnd, on):
    """开关窗口的「鼠标穿透」。返回原来的扩展样式（供还原），失败返回 None。

    为什么需要单独控制：ghost 时默认加 WS_EX_TRANSPARENT，好处是你点那块空白
    不会被 QQ 吞掉；代价是 WindowFromPoint 会穿到下层窗口，于是
    `click_at` 的安全闸门必然返回 not-qq —— **真实补点这条兜底路径在隐形状态下失效**。
    所以真要补点时必须临时撤掉穿透，点完立刻恢复，避免误点桌面。
    """
    try:
        import win32con
        import win32gui
    except Exception:
        return None
    if not hwnd or not win32gui.IsWindow(hwnd):
        return None
    try:
        ex = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        if on and not (ex & win32con.WS_EX_TRANSPARENT):
            win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE,
                                   ex | win32con.WS_EX_TRANSPARENT)
            win32gui.SetWindowPos(hwnd, None, 0, 0, 0, 0,
                                  win32con.SWP_NOMOVE | win32con.SWP_NOSIZE |
                                  win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE |
                                  win32con.SWP_FRAMECHANGED)
        elif not on and (ex & win32con.WS_EX_TRANSPARENT):
            win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE,
                                   ex & ~win32con.WS_EX_TRANSPARENT)
            win32gui.SetWindowPos(hwnd, None, 0, 0, 0, 0,
                                  win32con.SWP_NOMOVE | win32con.SWP_NOSIZE |
                                  win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE |
                                  win32con.SWP_FRAMECHANGED)
        return ex
    except Exception:
        return None


def click_at(x, y, qq_pids, log=print, restore=True, target_hwnd=0):
    """真实坐标单击。返回 'clicked' / 'not-qq' / 'error:xxx'。

    `target_hwnd`：已知要点的窗口。给了就先临时撤掉它的鼠标穿透、点完再恢复。
    不传时行为不变（隐形窗口会返回 not-qq，这是安全闸门在正常工作）。
    """
    import win32api
    import win32con
    old_ex = None
    if target_hwnd:
        old_ex = set_click_through(target_hwnd, False)
        time.sleep(0.12)
    try:
        hwnd, pid = point_owner_pid(x, y)
        if qq_pids and pid not in qq_pids:
            return "not-qq"
        old = None
        if restore:
            try:
                old = win32api.GetCursorPos()
            except Exception:
                old = None
        try:
            win32api.SetCursorPos((int(x), int(y)))
            time.sleep(0.18)
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
            time.sleep(0.07)
            win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
            time.sleep(0.25)
            return "clicked"
        except Exception as e:
            return "error:%s" % type(e).__name__
        finally:
            if restore and old:
                try:
                    win32api.SetCursorPos(old)
                except Exception:
                    pass
    finally:
        if target_hwnd and old_ex is not None:
            # 原来是穿透态才恢复穿透；本来不穿透的窗口不动它
            if old_ex & 0x20:  # WS_EX_TRANSPARENT
                set_click_through(target_hwnd, True)



def video_dirs(data_root, uin):
    """列出该账号所有 `Video/<月>/Ori` 目录（写盘会直接落在 Ori 里）。"""
    base = os.path.join(data_root, str(uin), "nt_qq", "nt_data", "Video")
    out = []
    try:
        for name in os.listdir(base):
            d = os.path.join(base, name, "Ori")
            if os.path.isdir(d):
                out.append(d)
    except OSError:
        pass
    return out


def all_snapshots(ori_dirs):
    """纯函数：合并多个 Ori 目录的快照，键用「月/文件名」。"""
    snap = {}
    for d in ori_dirs:
        tag = os.path.basename(os.path.dirname(d))
        for name, size in snapshot(d).items():
            snap["%s/%s" % (tag, name)] = size
    return snap


def main(argv=None):
    ap = argparse.ArgumentParser(description="点击内层视频封面的下载按钮（默认只读）")
    ap.add_argument("--max-per-round", type=int, default=1, help="本轮最多点几个视频")
    ap.add_argument("--wait", type=int, default=180, help="每个视频最多等多少秒下载")
    ap.add_argument("--retry", type=int, default=0,
                    help="下载超时后补点几次（默认 0：下载中再点没用，而下载**已经完成**时"
                         "同一位置会变成播放按钮，补点就会弹出播放器窗口 —— 用户 11-15 明确不要）")
    ap.add_argument("--no-bring-front", action="store_true",
                    help="不把 QQ 窗口提到最前（默认会提，点完还原原来前台）")
    ap.add_argument("--auto-scroll", action="store_true",
                    help="封面在可视区外时自动往下滚一屏继续点（合成滚轮事件）")
    ap.add_argument("--fit", action="store_true",
                    help="临时把转发窗口放大到接近整屏（实测底部对齐、收益有限，默认关）")
    ap.add_argument("--bg-click", action="store_true",
                    help="后台点击：消息投递给 QQ 渲染窗口，不移动鼠标、不抢前台")
    ap.add_argument("--offdesk", action="store_true",
                    help="（调试）把窗口挪到屏幕外；实测离屏窗口收不到任何输入，建议改用 --ghost")
    ap.add_argument("--ghost", action="store_true",
                    help="隐形模式：窗口留在屏幕内但全透明，用户看不见，等于操作不在桌面上")
    ap.add_argument("--ghost-alpha", type=int, default=2,
                    help="隐形透明度 0~255：2 ≈ 完全看不见但鼠标仍能点中（默认）；"
                         "0 = 完全透明，鼠标会穿透过去（此时只能用投递点击）")
    ap.add_argument("--ghost-pos", default="0,0",
                    help="隐形期间窗口摆在哪里，默认 0,0（左上角，减少误点拦截）")
    ap.add_argument("--work-size", default="",
                    help="隐形期间把窗口放大到 WxH（如 1180x940），一次显示更多封面")
    ap.add_argument("--click-mode", choices=("auto", "post", "real"), default="auto",
                    help="后台/隐形模式怎么点：auto=先投递、无动静再真实补点（默认）；"
                         "post=只投递；real=直接真实点击")
    ap.add_argument("--probe-wait", type=int, default=12,
                    help="投递点击后先观察多少秒（没动静则真实补点），默认 12")
    ap.add_argument("--no-activate", action="store_true",
                    help="后台模式下不短暂激活窗口（实测会让投递被丢弃，仅调试用）")
    ap.add_argument("--offdesk-size", default="1280x1000",
                    help="离屏模式下把窗口放大到的尺寸（屏幕外看不见，放大只为多显示封面）")
    ap.add_argument("--sink", action="store_true", help="下载完成后立刻归集进 output\\")
    ap.add_argument("--player-guard", type=float, default=4.0,
                    help="每次点击后盯多少秒，发现误弹出的播放器立刻关掉（默认 4；0=不管）")
    ap.add_argument("--keep-players", action="store_true",
                    help="运行开始时不动已存在的播放器窗口（默认会先把桌面上残留的都关掉）")
    ap.add_argument("--allow-no-ring", action="store_true",
                    help="没有下载圆环的封面也点（默认不点：没有圆环时点击会命中封面本体，弹出播放器）")
    ap.add_argument("--commit", action="store_true", help="允许真点（仍需 --i-allow-ui-clicks）")
    ap.add_argument("--i-allow-ui-clicks", action="store_true",
                    help="知情开关：确认已带无障碍启动 QQ、当前窗口是目标聊天")
    args = ap.parse_args(argv)

    rows, err = qq_processes()
    if err or not flagged(rows):
        print("[拒绝] 当前 QQ 未带 --force-renderer-accessibility，或无法核实启动参数。")
        print("[拒绝] 未加载 UIA、未向 QQ 发任何消息。先双击 启动QQ-无障碍.cmd 并登录。")
        return 3

    cfg = {}
    try:
        with open(os.path.join(BASE, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        pass
    data_root = cfg.get("data_root") or r"D:\Documents\Tencent Files"
    uin = cfg.get("uin") or "<UIN>"
    ori_dirs = video_dirs(data_root, uin)

    try:
        import watch_ui
        adapter = watch_ui.UIAAdapter()
        # 主窗口收进托盘时退而认「XX的聊天记录」这类可见独立窗口（只读，不改可见性）
        adapter.setup(allow_any_visible=True)
        buttons = collect_buttons(adapter)
    except Exception as e:
        print("[失败] 只读遍历未完成：%s: %s" % (type(e).__name__, e))
        print("       请从托盘正常点开 QQ 主窗口并滚到含视频的转发记录；本脚本不会强制显示窗口。")
        return 3

    print("[定位] 内层视频封面 %d 个（原件目录 %d 个）" % (len(buttons), len(ori_dirs)))
    for b in buttons[:8]:
        inside = point_in_rect(b["point"], b.get("win_rect"))
        print("  封面 %-9s 按钮中心=%-12s 窗口内=%-5s 窗口=%s"
              % ("%dx%d" % (b["rect"][2] - b["rect"][0], b["rect"][3] - b["rect"][1]),
                 str(b["point"]), "是" if inside else "否(需滚动)", b.get("win_rect")))
    if not ori_dirs:
        print("[警告] 没找到 Video/<月>/Ori 目录，可能账号或缓存路径不对。")
    if not buttons:
        print("[提示] 当前没有可见的内层视频封面：先在 QQ 里点开那张含视频的转发卡片。")
        return 0
    if not args.commit:
        print("[试运行] 没有点任何东西。真点需 --commit --i-allow-ui-clicks。")
        return 0
    if not args.i_allow_ui_clicks:
        print("[拒绝] 真点必须显式加 --i-allow-ui-clicks。")
        return 2

    qq_pids = {int(r["pid"]) for r in rows}
    unghost_all(qq_pids)  # 清掉上次被强杀留下的隐形状态
    stray = player_windows(qq_pids)
    if stray and not args.keep_players:
        print("[播放器] 桌面上有 %d 个残留播放器窗口，先清掉（不抢焦点）" % len(stray))
        close_players(qq_pids)
        time.sleep(0.4)
    known_players = {h for h, _, _ in player_windows(qq_pids)}
    bgmode = bool(args.bg_click or args.offdesk or args.ghost)
    try:
        import win32api
        screen = (win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1))
    except Exception:
        screen = None
    before = all_snapshots(ori_dirs)
    print("[基线] Ori 现有 %d 个文件 | 屏幕 %s | 模式 %s"
          % (len(before), screen, "后台投递点击" if bgmode else "真实点击"))

    # 操作目标窗口：优先「窗口内可见封面最多」的那个（可能有多个转发窗口）
    orig_rect = None
    ghost_state = None
    counts = {}
    for b in buttons:
        if point_in_rect(b.get("point"), b.get("win_rect")):
            counts[b.get("hwnd")] = counts.get(b.get("hwnd"), 0) + 1
    target_hwnd = (max(counts, key=counts.get) if counts
                   else (plan_clicks(buttons, screen=screen) or [{}])[0].get("hwnd"))

    if args.ghost:
        pos = None
        try:
            gx, gy = str(args.ghost_pos or "").replace("，", ",").split(",")
            pos = (int(gx), int(gy))
        except Exception:
            pos = (0, 0)
        size = parse_size(args.work_size, None) if args.work_size else None
        ghost_state = ghost_on(target_hwnd, alpha=max(0, min(255, args.ghost_alpha)),
                               pos=pos, size=size)
        if ghost_state:
            buttons = collect_buttons(adapter)
            print("[隐形] 重新定位：窗口内封面 %d 个"
                  % len([b for b in buttons
                         if point_in_rect(b.get("point"), b.get("win_rect"))]))
        else:
            print("[隐形] 没设成，退回普通真实点击（会看到窗口和鼠标）")
    elif args.offdesk:
        print("[警告] 离屏模式实测收不到输入（Chromium 判定遮挡后丢弃按键/点击），"
              "只保留作调试；正式用 --ghost。")
        orig_rect = move_offdesk(target_hwnd, size=parse_size(args.offdesk_size, screen))
        if orig_rect:
            buttons = collect_buttons(adapter)  # 位置整体平移，rect 全部重取
            print("[离屏] 重新定位：窗口内封面 %d 个"
                  % len([b for b in buttons
                         if point_in_rect(b.get("point"), b.get("win_rect"))]))
        else:
            print("[离屏] 没挪成，改回原地后台投递（鼠标仍不会动）")
    elif args.fit:
        orig_rect = fit_window(target_hwnd)

    done = []
    done_rects = set()
    videos = 0
    tries = 0
    fails = 0
    scroll_budget = 12 if args.auto_scroll else 0
    limit_tries = max(2, args.max_per_round * 6)

    def do_click(b):
        """按当前模式点一下：后台投递 / 真实点击。"""
        if bgmode:
            return bg_click(b.get("hwnd"), b["point"][0], b["point"][1])
        return click_at(b["point"][0], b["point"][1], qq_pids)

    def guard_tick():
        """等待下载期间顺手关掉误弹出的播放器（不激活、不动光标）。"""
        for h, _, _ in player_windows(qq_pids):
            if h not in known_players and _post(h, 0x0010, 0, 0):
                known_players.add(h)
                print("[播放器] 点出来的播放器窗口已立即关闭（不在桌面停留）")

    guard_arg = guard_tick if args.player_guard > 0 else None

    def do_scroll(hwnd, direction):
        """按当前模式翻页：后台投递按键 / 合成 PageDown（需前台）。"""
        if bgmode:
            vk = 0x22 if direction >= 0 else 0x21  # VK_NEXT / VK_PRIOR
            if not args.no_activate:
                ensure_front(hwnd)
                time.sleep(0.35)
            bg_key(hwnd, vk)
            time.sleep(0.7)
            return True
        return scroll_page(hwnd, direction=direction)

    try:
        while videos < args.max_per_round and tries < limit_tries:
            tries += 1
            try:
                buttons = collect_buttons(adapter)
            except Exception as e:
                print("[失败] 第 %d 次遍历异常：%s" % (tries, type(e).__name__))
                break
            action, t = next_action([b for b in buttons
                                     if tuple(b["rect"]) not in done_rects], screen=screen)
            if action == "done":
                print("[结束] 这个窗口里已经看不到视频封面了（已处理 %d 个）" % videos)
                break
            if action.startswith("scroll"):
                if not args.auto_scroll:
                    print("[提示] 可见的封面都点过了/都在可视区外；如需继续，加 --auto-scroll "
                          "或手动翻一页再跑")
                    break
                if scroll_budget <= 0:
                    print("[结束] 翻页次数已用完")
                    break
                scroll_budget -= 1
                direction = -1 if action == "scroll_up" else 1
                hwnd = (t or (buttons[0] if buttons else {})).get("hwnd")
                print("[翻页] %s（剩 %d 次）" % ("往上翻" if direction < 0 else "往下翻",
                                              scroll_budget))
                before_pts = [b["rect"][1] for b in buttons]
                do_scroll(hwnd, direction)
                after_pts = [b["rect"][1] for b in collect_buttons(adapter)]
                if before_pts and after_pts and before_pts == after_pts:
                    do_scroll(hwnd, direction)  # 没翻动，再试一次
                    after_pts = [b["rect"][1] for b in collect_buttons(adapter)]
                    if before_pts == after_pts:
                        print("[结束] 翻页没有生效（可能已到顶/到底）")
                        break
                continue

            b = pick_fresh(buttons, t) or t
            if not args.allow_no_ring and not b.get("has_ring"):
                # 没有下载圆环 = 这个封面此刻不提供下载；点它只会命中封面本体，
                # 反而弹出「视频播放器」窗口停到桌面上（用户 11-15 明确不要）。
                print("[跳过] 这个封面没有下载圆环（多半早就下过了），不去点它 "
                      "—— 点了会弹出播放器窗口")
                done_rects.add(tuple(t["rect"]))
                continue
            x, y = b["point"]
            try:
                import win32gui
                prev_fg = win32gui.GetForegroundWindow()
            except Exception:
                prev_fg = None
            real_click = (not bgmode) or args.click_mode == "real"
            if real_click:
                if not bgmode and not args.no_bring_front:
                    _, owner = point_owner_pid(x, y)
                    if owner not in qq_pids:
                        print("[前置] 落点被其他窗口盖住，把 QQ 窗口提到最前…")
                        ensure_front(b.get("hwnd"))
                        time.sleep(0.4)
                elif bgmode:
                    ensure_front(b.get("hwnd"))
                    time.sleep(0.3)
                res = click_at(x, y, qq_pids)
                restore_front(prev_fg)
            else:
                # Chromium 只处理**活动窗口**的投递输入（实测：后台时投递 PageDown 与
                # 点击全被丢弃；一激活，同样的投递立刻生效）。所以后台模式要短暂激活，
                # 点完立刻把前台还回去 —— 鼠标不动、屏幕上看不到任何变化。
                if not args.no_activate:
                    try:
                        import win32gui
                        if win32gui.GetForegroundWindow() != b.get("hwnd"):
                            ensure_front(b.get("hwnd"))
                            time.sleep(0.35)
                    except Exception:
                        pass
                res = do_click(b)
                restore_front(prev_fg)
            print("[点击] (%d,%d) → %s%s" % (x, y, res, "（后台投递，鼠标没动）" if bgmode else ""))
            if res not in ("clicked", "posted"):
                fails += 1
                print("        投递/点击失败，跳过（不会盲点其他窗口）")
                if fails >= 3:
                    print("[结束] 连续 %d 次点不出去，先停手（不反复空转）" % fails)
                    break
                continue
            fails = 0
            done_rects.add(tuple(t["rect"]))
            how = "bg-post" if bgmode else "coord-click-ring"
            verdict = None
            after, nbytes = before, 0
            # 先看有没有弹出播放器：弹出来就说明这个圆环其实是播放按钮（早就下过了），
            # 立刻关掉并跳过 —— 不要再补点、也不要傻等（用户 11-15 明确不要桌面上出现播放器）。
            if args.player_guard > 0 and player_popped(qq_pids, known_players, seconds=1.5,
                                                       log=print):
                print("[跳过] 这个封面是「已下载」状态（点开的是播放按钮），换下一个")
                done.append({"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                             "point": [x, y], "rect": b.get("rect"),
                             "hwnd": b.get("hwnd"), "how": how + "+played"})
                continue
            # 隐形/后台模式下先给投递点击一个短观察窗（probe），没动静就真实补点一次：
            # 窗口本来就是隐形的，光标闪一下用户也看不到，但能保证「不点空」。
            if bgmode and args.click_mode in ("auto", "post"):
                verdict, after, nbytes = wait_download(
                    ori_dirs, before, timeout=args.probe_wait, start_timeout=args.probe_wait,
                    on_tick=guard_arg)
                if verdict == "idle" and args.click_mode == "auto":
                    print("[补点] 投递点击 %d 秒没动静，改用真实点击补一次" % args.probe_wait)
                    prev2 = None
                    try:
                        import win32gui
                        prev2 = win32gui.GetForegroundWindow()
                    except Exception:
                        pass
                    ensure_front(b.get("hwnd"))
                    time.sleep(0.3)
                    r2 = click_at(x, y, qq_pids)
                    restore_front(prev2)
                    print("[补点] (%d,%d) → %s" % (x, y, r2))
                    how = how + "+real" if r2 == "clicked" else how
                    if guard_arg:
                        guard_arg()
                    verdict, after, nbytes = wait_download(ori_dirs, before, timeout=args.wait,
                                                           on_tick=guard_arg)
                elif verdict == "idle":
                    print("[跳过] 投递点击没有触发下载（这个视频早就下过了，或投递被忽略）")
            else:
                if guard_arg:
                    guard_arg()
                verdict, after, nbytes = wait_download(ori_dirs, before, timeout=args.wait,
                                                       on_tick=guard_arg)
            done.append({"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                         "point": [x, y], "rect": b.get("rect"),
                         "hwnd": b.get("hwnd"), "how": how})
            if verdict == "timeout":
                if args.retry > 0:
                    # 已经开始下载但迟迟没写完：补点（下载中再点不会暂停）
                    print("[等待] 下载开始了但 %d 秒内没写完，补点同一位置" % args.wait)
                    for _ in range(max(0, args.retry)):
                        do_click(b)
                        verdict, after, nbytes = wait_download(ori_dirs, before,
                                                               timeout=args.wait,
                                                               on_tick=guard_arg)
                        if verdict == "done":
                            break
                else:
                    # 关键：下载**已经完成**时，同一位置的圆环会变成播放按钮，
                    # 再点就弹出播放器窗口（用户 11-15 抱怨的就是这个），所以不补点。
                    print("[等待] 下载在动但 %d 秒没写完，不补点（下完再点会打开播放器）"
                          % args.wait)
            videos += 1
            if verdict == "done":
                print("[成功] 第 %d 个视频已落盘，增量 %.1f MB" % (videos, nbytes / 1048576.0))
                before = after
            elif verdict == "idle":
                print("[跳过] 点了没有任何下载动静（这个视频早就下过了，或按钮位置已变化）")
            else:
                print("[失败] 下载开始过但没写完（可能源文件过期/网络中断）")
    finally:
        if ghost_state:
            ghost_off(target_hwnd, ghost_state)
        if orig_rect:
            restore_size(target_hwnd, orig_rect)
            print("[还原] 窗口位置/尺寸已还原（原 %dx%d）"
                  % (orig_rect[2] - orig_rect[0], orig_rect[3] - orig_rect[1]))
        # 收尾：万一有播放器在 guard 窗口外冒出来，这里一并关掉
        if args.player_guard > 0:
            close_players(qq_pids, keep=(known_players if args.keep_players else None))

    try:
        with open(os.path.join(BASE, "video_clicks.jsonl"), "a", encoding="utf-8") as f:
            for t in done:
                f.write(json.dumps(t, ensure_ascii=False) + "\n")
    except OSError as e:
        print("[警告] 点击留痕写盘失败：%s" % e)

    if args.sink:
        print("\n===== 归集 =====")
        import subprocess
        exe = os.path.join(BASE, "runtime", "python", "python.exe")
        if not os.path.isfile(exe):
            exe = sys.executable
        r = subprocess.run([exe, os.path.join(BASE, "media_sink.py"), "--commit", "--only-video"],
                           cwd=BASE, capture_output=True, text=True, errors="ignore", timeout=600,
                           **_pu.hidden())
        print((r.stdout or "").strip()[-1200:])
        if r.returncode:
            print("[警告] 归集返回码 %s" % r.returncode)
    return 0


if __name__ == "__main__":
    import procutil as _pu          # 输出编码兜底
    _pu.harden_stdio()
    sys.exit(main())
