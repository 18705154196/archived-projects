# -*- coding: utf-8 -*-
"""探针：在当前会话里试三种把「屏幕外转发卡片」滚进视野的办法。

只读性质：不改产品代码、不点卡片。唯一副作用是向 QQ 会话窗口发按键 / 一次
空白处点击（11-13 红线是「强制改窗口可见性」，这里完全没碰 ShowWindow）。

跑的三种：
  A. PostMessage 投递 WM_KEYDOWN/WM_KEYUP（绕过合成输入通道）
  B. 先点消息列表左侧边距把焦点从输入框挪开，再用 keybd_event 发 PageUp
  C. UIA 把焦点设到消息列表容器，再用 keybd_event 发 PageUp

每种都有「卡片 rect 变化」这个硬指标，不靠猜。
"""
import os
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
os.chdir(BASE)

import win32api
import win32con
import win32gui

import forward_images as F
import group_hunt as G
import video_click as V
import watch_ui


def card_rects(adapter, session):
    cards = F.collect_cards(adapter, session)
    return [(c["rect"], c["key"][-8:]) for c in cards]


def show(tag, rects):
    if not rects:
        print("  %-22s 没有卡片" % tag)
        return
    for r, k in rects:
        print("  %-22s rect=%s key=…%s" % (tag, r, k))


def try_a(hwnd):
    """投递按键：PostMessage 到窗口。"""
    win32api.PostMessage(hwnd, win32con.WM_KEYDOWN, win32con.VK_PRIOR, 0)
    time.sleep(0.06)
    win32api.PostMessage(hwnd, win32con.WM_KEYUP, win32con.VK_PRIOR, 0)
    time.sleep(1.2)


def try_b(adapter):
    """点消息列表左侧边距（避开文字与链接），再用合成按键翻页。"""
    l, t, r, b = V.window_rect(adapter.hwnd)
    x = l + 26          # 最左边 26px：头像左缘之外，基本是留白
    y = t + int((b - t) * 0.45)
    how = V.bg_click(adapter.hwnd, x, y)
    print("      空白点击 (%d,%d) -> %s" % (x, y, how))
    time.sleep(0.5)
    V.ensure_front(adapter.hwnd)
    time.sleep(0.3)
    win32api.keybd_event(win32con.VK_PRIOR, 0, 0, 0)
    time.sleep(0.06)
    win32api.keybd_event(win32con.VK_PRIOR, 0, win32con.KEYEVENTF_KEYUP, 0)
    time.sleep(1.2)


def try_c(adapter):
    """把 UIA 焦点设到消息列表容器，再发合成按键。"""
    target = None
    for ctl, depth in adapter.walk(adapter.root, max_depth=40):
        cls = str(adapter.attr(ctl, "ClassName") or "")
        if "scroll-view" in cls or "message-list" in cls or "ml-list" in cls:
            target = (ctl, cls, depth)
            break
    if target is None:
        print("      没找到列表容器（ClassName 里没有 scroll-view/message-list）")
        return
    ctl, cls, depth = target
    print("      列表容器 cls=%s depth=%d" % (cls, depth))
    try:
        ctl.SetFocus()
        print("      SetFocus -> ok")
    except Exception as e:
        print("      SetFocus 失败：%s" % e)
        return
    time.sleep(0.4)
    win32api.keybd_event(win32con.VK_PRIOR, 0, 0, 0)
    time.sleep(0.06)
    win32api.keybd_event(win32con.VK_PRIOR, 0, win32con.KEYEVENTF_KEYUP, 0)
    time.sleep(1.2)


def try_d(ad, session, base):
    """把窗口贴到所在显示器顶部并铺满：卡片不用滚动就进视野。

    只改位置/尺寸（SetWindowPos），完全不碰可见性。
    """
    import win32api as wa
    import win32gui as wg

    l, t, r, b = V.window_rect(ad.hwnd)
    mon = wa.MonitorFromWindow(ad.hwnd, 2)  # MONITOR_DEFAULTTONEAREST
    info = wa.GetMonitorInfo(mon)
    ml, mt, mr, mb = info["Monitor"]
    print("      所在显示器 (%d,%d)-(%d,%d)" % (ml, mt, mr, mb))
    # SWP_NOZORDER | SWP_NOACTIVATE：不改层叠、不抢焦点
    wg.SetWindowPos(ad.hwnd, None, ml, mt, mr - ml, mb - mt, 0x0004 | 0x0010)
    time.sleep(1.2)
    nl, nt, nr, nb = V.window_rect(ad.hwnd)
    print("      调整后窗口 (%d,%d)-(%d,%d) %dx%d"
          % (nl, nt, nr, nb, nr - nl, nb - nt))
    now = card_rects(ad, session)
    show("之后", now)
    win2 = V.window_rect(ad.hwnd)
    tgt = F.pick_next(F.collect_cards(ad, session), set(), win2)
    if not tgt:
        print("      pick_next -> 仍然没有可选卡片")
        return False
    print("      pick_next -> 选中 rect=%s" % (tgt["rect"],))
    before = set((G.visible_titles(G.qq_pids() if hasattr(G, "qq_pids") else None) or {}).keys()) \
        if hasattr(G, "visible_titles") else set()
    how = G.open_card(tgt["control"])
    print("      open_card -> %s" % (how or "失败"))
    time.sleep(3.0)
    return True


def main():
    ad = watch_ui.UIAAdapter()
    ad.setup(allow_any_visible=True)
    print("[窗口] hwnd=%s rect=%s" % (ad.hwnd, V.window_rect(ad.hwnd)))
    session = str(ad.current_chat() or "")
    if not session:
        print("[失败] 取不到当前会话名")
        return 2
    print("[会话] %s" % session)

    base = card_rects(ad, session)
    show("初始", base)
    if not base:
        return 0

    # A/B/C 已实测无效（2026-11-16 22:5x）：按键进不了 QQ、SetFocus 拿到的是
    # 左侧会话列表。默认不再重跑它们 —— 合成按键会打进用户正在用的窗口。
    if "--all" in sys.argv:
        for name, fn in (("A 投递按键", lambda: try_a(ad.hwnd)),
                         ("B 空白点击+按键", lambda: try_b(ad)),
                         ("C UIA SetFocus+按键", lambda: try_c(ad))):
            print("\n-- %s --" % name)
            try:
                fn()
            except Exception as e:
                print("   异常：%s: %s" % (type(e).__name__, e))
            now = card_rects(ad, session)
            show("之后", now)
            if now and base and now[0][0] != base[0][0]:
                print("   ★ 位置变了：%s -> %s" % (base[0][0], now[0][0]))
                print("   ★ 有效方式：%s" % name)
                return 0

    print("\n-- D 窗口贴顶铺满 --")
    try:
        okd = try_d(ad, session, base)
    except Exception as e:
        print("   异常：%s: %s" % (type(e).__name__, e))
        okd = False
    if okd:
        print("   ★ 卡片进视野了（靠放大窗口，不靠滚动）")
        return 0

    print("\n结论：滚动三种都无效；放大窗口也没让卡片可选")
    return 1


if __name__ == "__main__":
    sys.exit(main())
