# -*- coding: utf-8 -*-
"""探针：点一次转发卡片，看「到底发生了什么」。

三种可能，用硬指标区分，不猜：
  ① 新建了聊天记录窗口   → 顶层窗口集合变大
  ② 复用了既有窗口       → 集合不变，但存在「XX的聊天记录」标题
  ③ 在当前窗口内嵌展开   → 集合不变、没有记录窗，但 UIA 节点数明显增多
  ④ 完全没反应           → 三者都不成立

只点一次卡片（--click），不点视频、不碰窗口显隐。
"""
import os
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
os.chdir(BASE)

import forward_images as F
import group_hunt as G
import video_click as V
import watch_ui


def top_windows():
    """所有 QQ 顶层窗口：hwnd -> (title, vis, size)。含隐藏窗口。"""
    import win32gui
    import win32process
    from check_env import qq_processes

    rows, _ = qq_processes()
    pids = {int(r["pid"]) for r in rows if r.get("pid")}
    out = {}

    def cb(h, _):
        try:
            _, pid = win32process.GetWindowThreadProcessId(h)
            if pids and int(pid) not in pids:
                return True
            l, t, r, b = win32gui.GetWindowRect(h)
            out[h] = (win32gui.GetWindowText(h), bool(win32gui.IsWindowVisible(h)),
                      (r - l, b - t), win32gui.GetClassName(h))
        except Exception:
            pass
        return True

    win32gui.EnumWindows(cb, None)
    return out


def snapshot(ad, session):
    return {
        "wins": top_windows(),
        "nodes": ad.node_count(limit=3000, max_depth=12),
        "cards": len(F.collect_cards(ad, session)),
    }


def main():
    # 可选：--size 1280x1000 先把窗口设成这个尺寸（贴所在显示器左上角）再点。
    # 用途是分区测试「窗口多大时卡片才点得动」——铺满 1920x1080 会切 QQ 的
    # 宽屏布局，卡片可能变成另一种不可点的元素。
    size = None
    if "--size" in sys.argv:
        size = sys.argv[sys.argv.index("--size") + 1]
    ad = watch_ui.UIAAdapter()
    ad.setup(allow_any_visible=True)
    session = str(ad.current_chat() or "")
    print("[会话] %s  hwnd=%s rect=%s" % (session, ad.hwnd, V.window_rect(ad.hwnd)))
    if not session:
        return 2

    if size:
        import win32api
        import win32gui
        w, h = [int(x) for x in size.lower().split("x")]
        mon = win32api.MonitorFromWindow(ad.hwnd, 2)
        ml, mt, mr, mb = win32api.GetMonitorInfo(mon)["Monitor"]
        win32gui.SetWindowPos(ad.hwnd, None, ml, mt, w, h, 0x0004 | 0x0010)
        print("[设定] 窗口置为 %dx%d 贴 (%d,%d)" % (w, h, ml, mt))
        time.sleep(2.5)   # 布局重排 + UIA 树重建要时间，太早点到的是旧节点
        print("[设定] 实际 rect=%s" % (V.window_rect(ad.hwnd),))
    else:
        F.fit_viewport(ad.hwnd)
        time.sleep(2.0)

    before = snapshot(ad, session)
    print("[点击前] 顶层窗口 %d 个 | UIA 节点 %d | 卡片 %d 张"
          % (len(before["wins"]), before["nodes"], before["cards"]))
    rec_before = [h for h, v in before["wins"].items() if "聊天记录" in (v[0] or "")]
    print("          既有聊天记录窗：%s" % (rec_before or "无"))

    # 关键一步：先把残留的聊天记录窗关掉。QQ 会复用它，于是「等新窗口」永远等不到
    # （thread_expand 2026-11-16 踩过同一个坑）。关窗用 WM_CLOSE，不是 ShowWindow。
    if rec_before and "--keep-rec" not in sys.argv:
        import win32gui
        for h in rec_before:
            print("          [关残留] hwnd=%s title=%r" % (h, before["wins"][h][0]))
            win32gui.PostMessage(h, 0x0010, 0, 0)   # WM_CLOSE
        time.sleep(1.5)
        before = snapshot(ad, session)
        rec_before = [h for h, v in before["wins"].items() if "聊天记录" in (v[0] or "")]
        print("          [关残留] 现在聊天记录窗：%s | 顶层窗口 %d"
              % (rec_before or "无", len(before["wins"])))

    cards = F.collect_cards(ad, session)
    if not cards:
        print("[失败] 没枚举到卡片")
        return 2
    win = V.window_rect(ad.hwnd)
    tgt = F.pick_next(cards, set(), win)
    if not tgt:
        print("[失败] 没有可视区内的卡片")
        return 2
    print("\n[点击] rect=%s 预览=%s" % (tgt["rect"], str(tgt["control"].Name)[:40]))

    how = G.open_card(tgt["control"])
    print("       open_card -> %s" % (how or "失败"))
    if not how:
        alt = ad.do_default(tgt["control"], climb=8)
        print("       do_default(climb=8) -> %s" % ("ok" if alt else "失败"))
        how = "do_default" if alt else ""

    for i in (1, 2, 3, 4):
        time.sleep(1.0)
        now = snapshot(ad, session)
        new = set(now["wins"]) - set(before["wins"])
        gone = set(before["wins"]) - set(now["wins"])
        rec_now = [h for h, v in now["wins"].items() if "聊天记录" in (v[0] or "")]
        print("\n[%ds 后] 窗口 %d（新 %d / 消失 %d）| UIA 节点 %d（%+d）| 聊天记录窗 %d"
              % (i, len(now["wins"]), len(new), len(gone), now["nodes"],
                 now["nodes"] - before["nodes"], len(rec_now)))
        for h in new:
            print("          新窗口 hwnd=%s title=%r vis=%s cls=%s"
                  % (h, now["wins"][h][0], now["wins"][h][1], now["wins"][h][3]))
        if new and any(G.is_chat_record_window(now["wins"][h][0]) for h in new):
            print("       ⇒ ① 新建了聊天记录窗口")
            return 0
        if rec_now and not rec_before:
            print("       ⇒ ② 出现了聊天记录窗口（可能是复用）")
            return 0
        if now["nodes"] - before["nodes"] > 25:
            print("       ⇒ ③ 当前窗口内 UIA 节点明显增多，疑似内嵌展开")
            return 0

    print("\n⇒ ④ 点完什么都没变（卡片点击被吞）")
    return 1


if __name__ == "__main__":
    sys.exit(main())
