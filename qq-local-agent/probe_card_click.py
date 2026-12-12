# -*- coding: utf-8 -*-
"""probe_card_click -- 只读定位 + 单次点击诊断：合并转发卡片到底能不能点开。

2026-11-16：thread_expand 对三张卡片都报告「点了但没等到聊天记录窗口」。
需要看清三件事：
  1. 卡片里的 forward-msg 控件到底有几层、各自坐标多大、支持哪些 pattern；
  2. 点一次之后，**所有** QQ 顶层窗口（含不可见、含小面积）有什么变化；
  3. 新窗口的标题/类名长什么样，是否被 is_chat_record_window 漏判。

默认只打印候选，不点。加 --click 才点第一个候选，并且只点一次。
"""
import argparse
import os
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import group_hunt as G  # noqa: E402
import thread_expand as T  # noqa: E402
import watch_ui as W  # noqa: E402


def all_qq_windows():
    """列出所有 QQ 顶层窗口（不过滤可见性/面积），用于点击前后对比。"""
    import win32gui
    import win32process
    out = {}
    pids = T._qqnt_pids() or set()

    def cb(h, _):
        try:
            cls = win32gui.GetClassName(h)
            if "Chrome_WidgetWin" not in cls and "TXGuiFoundation" not in cls:
                return True
            _, pid = win32process.GetWindowThreadProcessId(h)
            if pids and int(pid) not in pids:
                return True
            out[int(h)] = (win32gui.GetWindowText(h), cls, win32gui.GetWindowRect(h),
                           bool(win32gui.IsWindowVisible(h)))
        except Exception:
            pass
        return True

    win32gui.EnumWindows(cb, None)
    return out


def supports(ctl):
    tags = []
    try:
        if ctl.GetLegacyIAccessiblePattern():
            tags.append("legacy")
    except Exception:
        pass
    try:
        if ctl.GetInvokePattern():
            tags.append("invoke")
    except Exception:
        pass
    return ",".join(tags) or "-"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--click", action="store_true", help="真的点一次第一个候选")
    ap.add_argument("--index", type=int, default=0, help="点第几张卡片（从 0 开始）")
    args = ap.parse_args()

    a = W.UIAAdapter()
    a.setup(allow_any_visible=True)
    chat = a.current_chat()
    items = T.read_uia_items(a, None)
    cards = [i for i in items if i.get("has_card")]
    print("会话=%r 卡片=%d 张" % (chat, len(cards)))
    if not cards:
        return 1
    card = cards[min(args.index, len(cards) - 1)]
    print("目标卡片 id=%s 预览=%s" % (card["id"], (card["text"] or "")[:60]))

    print("\n-- 卡片内所有 forward-msg 控件 --")
    cands = []
    for c, d in a.walk(card["control"], max_depth=12):
        cls = str(a.attr(c, "ClassName") or "")
        if "forward-msg" not in cls:
            continue
        try:
            r = c.BoundingRectangle
            box = (int(r.left), int(r.top), int(r.right), int(r.bottom))
            wh = (box[2] - box[0], box[3] - box[1])
        except Exception:
            box, wh = (0, 0, 0, 0), (0, 0)
        nm = str(a.attr(c, "Name") or "")
        print("  d=%-2d %-12s patterns=%-12s %4dx%-4d at(%s,%s) cls=%r name=%r"
              % (d, "forward", supports(c), wh[0], wh[1], box[0], box[1],
                 cls[:30], nm[:24]))
        cands.append(c)

    print("\n-- 消息项本身 --")
    print("  ml-item patterns=%s" % supports(card["control"]))

    if not args.click:
        print("\n（只读模式，没点。要真点一次加 --click）")
        return 0

    before = all_qq_windows()
    print("\n点击前 QQ 顶层窗口 %d 个" % len(before))

    ok1 = G.open_card(card["fwd"]) if card.get("fwd") is not None else False
    print("open_card(fwd) ->", ok1)
    if not ok1:
        print("do_default(fwd, climb=8) ->", a.do_default(card["fwd"], climb=8))
    time.sleep(3.0)

    after = all_qq_windows()
    print("\n点击后 QQ 顶层窗口 %d 个" % len(after))
    for h, (title, cls, rect, vis) in after.items():
        mark = "NEW " if h not in before else "    "
        w, hh = rect[2] - rect[0], rect[3] - rect[1]
        print("  %s hwnd=%-9s vis=%-5s %4dx%-4d title=%r cls=%s"
              % (mark, h, vis, w, hh, title[:40], cls[:22]))

    new = [h for h in after if h not in before]
    for h in new:
        title, cls, rect, vis = after[h]
        print("  [判定] is_chat_record_window(%r) = %s"
              % (title, G.is_chat_record_window(title)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
