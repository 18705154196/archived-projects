# -*- coding: utf-8 -*-
"""tray.py -- 从任务栏托盘唤出 QQ 主窗口。

为什么单独做这个（2026-11-15）：
  QQ 关到托盘后 vis=0，此时 UIA 只读得到 25 个空壳节点，读不到任何聊天内容，
  所以「巡群必须主窗口可见」是死条件。之前的两个自动唤出办法都不成立：
    * 二次运行 QQ.exe —— 只激活已有实例，不弹窗（起 4 个子进程后自己退）；
    * 枚举托盘 —— 当时只枚举到「网络」「音量」两个系统图标，QQ 被折叠进
      「显示隐藏的图标」的溢出窗口里，不在常驻区。
  2026-11-15 用户把 QQ 图标拖到了常驻区（音量图标旁边），于是可以走
  「UIA 读托盘按钮 → 点它」这条路。本模块只做这一件事：
  读托盘、点图标、确认窗口回来。不 ShowWindow、不杀进程、不重新登录。

用法：
  python tray.py list          # 列出托盘里所有图标（先确认能读到 QQ）
  python tray.py wake          # 点 QQ 图标把主窗口唤出来
  python tray.py wake --dry-run  # 只找不点
"""
import argparse
import ctypes
import os
import sys
import time
from ctypes import wintypes

u32 = ctypes.WinDLL("user32", use_last_error=True)
u32.FindWindowW.restype = wintypes.HWND
u32.FindWindowExW.restype = wintypes.HWND

QQ_ICON_HINTS = ("qq", "腾讯qq", "腾讯 QQ")


def _child(parent, cls):
    return int(u32.FindWindowExW(wintypes.HWND(parent), None, cls, None) or 0)


def toolbar_handles():
    """返回任务栏里所有 ToolbarWindow32 的 hwnd（常驻区 + 溢出窗口）。"""
    out = []
    shell = int(u32.FindWindowW("Shell_TrayWnd", None) or 0)
    if shell:
        tray = _child(shell, "TrayNotifyWnd")
        pager = _child(tray, "SysPager") if tray else 0
        tb = _child(pager, "ToolbarWindow32") if pager else 0
        if tb:
            out.append(tb)
    # 溢出窗口（「显示隐藏的图标」那个小面板）是独立顶层窗口
    ovf = int(u32.FindWindowW("NotifyIconOverflowWindow", None) or 0)
    if ovf:
        tb = _child(ovf, "ToolbarWindow32")
        if tb:
            out.append(tb)
    return out


def tray_icons():
    """读托盘按钮，返回 [{'name','rect','where','ctrl'}]。

    读不到 Name 时 name 为空串 —— 这是 UIA 与 QQ 的已知情况，不当作错误。
    """
    try:
        import uiautomation as auto
    except Exception as e:
        return [], "没有 uiautomation：%s" % e
    out = []
    tbs = toolbar_handles()
    if not tbs:
        return [], "找不到任务栏 ToolbarWindow32（可能任务栏不在默认位置）"
    for i, tb in enumerate(tbs):
        where = "常驻区" if i == 0 else "溢出区"
        try:
            c = auto.ControlFromHandle(tb)
            if not c:
                continue
            for ch in c.GetChildren():
                try:
                    r = ch.BoundingRectangle
                    out.append({
                        "name": (ch.Name or "").strip(),
                        "rect": (int(r.left), int(r.top), int(r.right), int(r.bottom)),
                        "where": where,
                        "ctrl": ch,
                    })
                except Exception:
                    continue
        except Exception as e:
            return out, "%s 读取失败：%s" % (where, e)
    return out, ""


def match_qq(icons):
    """从图标里挑出疑似 QQ 的（名字含 qq / 腾讯），常驻区优先。"""
    hits = []
    for it in icons:
        n = (it.get("name") or "").lower()
        if any(h.lower() in n for h in QQ_ICON_HINTS):
            hits.append(it)
    hits.sort(key=lambda x: 0 if x.get("where") == "常驻区" else 1)
    return hits


def parse_uin(name):
    """从托盘图标名里抠出 QQ 号（纯函数）。

    实测两种真实格式：
      'QQ: <UIN>\\n声音: 开启\\n消息提醒框: 开启...'
      'QQ: .紸角.頹廢,(<UIN2>)\\r\\n声音: 开启...'
    """
    import re
    first = str(name or "").replace("\r", "\n").split("\n")[0]
    m = re.search(r"[（(](\d{5,12})[)）]", first)
    if m:
        return m.group(1)
    m = re.search(r"QQ[:：]\s*(\d{5,12})", first)
    return m.group(1) if m else ""


def logged_in():
    """当前登录着的 QQ 号 {uin: 是否在常驻区}。读不到就返回空 dict。"""
    icons, _err = tray_icons()
    out = {}
    for it in match_qq(icons):
        u = parse_uin(it.get("name"))
        if u:
            out[u] = (it.get("where") == "常驻区")
    return out


def recent_write(data_root, uin, minutes=90):
    """该号的数据目录最近有没有被写过（判断账号是否还活着）。

    为什么不能只看托盘：QQ 的图标会躲进溢出区的折叠里，那时候 `logged_in()`
    读不到它，但账号其实好好登录着（实测 <UIN2> 的 Msg3.0.db 还在按分钟写）。
    托盘读数 + 目录写入，两条证据一起看才不会误报「没登录，会跳过」。
    """
    base = os.path.join(data_root, str(uin))
    if not os.path.isdir(base):
        return False
    cutoff = time.time() - minutes * 60
    # 有界四层：新版写在 <uin>/nt_qq/nt_data/<Pic|Video>/<月>/Ori，老版写在 <uin>/Msg3.0.db
    # 与 <uin>/<Image|Video|Audio>/。只看一层的 mtime 完全不够（目录不会因为内部文件
    # 被写而更新），三四层正好覆盖两种布局，同时不会把几千个文件全 stat 一遍。
    stack = [(base, 0)]
    seen = 0
    while stack and seen < 4000:
        d, lvl = stack.pop()
        try:
            names = os.listdir(d)
        except Exception:
            continue
        for n in names:
            seen += 1
            if seen >= 4000:
                break
            p = os.path.join(d, n)
            try:
                if os.path.getmtime(p) >= cutoff:
                    return True
            except Exception:
                continue
            if lvl < 4:
                try:
                    if os.path.isdir(p):
                        stack.append((p, lvl + 1))
                except Exception:
                    pass
    return False


def qq_main_visible():
    """QQ 主窗口当前是否可见（标题正好 QQ、类名 Chrome_WidgetWin_1、面积够大）。"""
    import win32gui
    found = []

    def cb(h, _):
        try:
            if win32gui.GetClassName(h) != "Chrome_WidgetWin_1":
                return True
            if win32gui.GetWindowText(h) != "QQ":
                return True
            if not win32gui.IsWindowVisible(h):
                return True
            l, t, r, b = win32gui.GetWindowRect(h)
            if (r - l) * (b - t) > 200000:
                found.append(int(h))
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(cb, None)
    except Exception:
        return 0
    return found[0] if found else 0


def activate(icon, double=True):
    """点一个托盘图标把窗口唤出来。优先 UIA 默认动作，退化为坐标点击。"""
    ctrl = icon.get("ctrl")
    try:
        pat = ctrl.GetLegacyIAccessiblePattern()
        if pat:
            pat.DoDefaultAction()
            return "DoDefaultAction"
    except Exception:
        pass
    try:
        r = icon.get("rect") or (0, 0, 0, 0)
        x, y = (r[0] + r[2]) // 2, (r[1] + r[3]) // 2
        ctypes.windll.user32.SetCursorPos(x, y)
        time.sleep(0.05)
        for _ in range(2 if double else 1):
            ctypes.windll.user32.mouse_event(0x0002, 0, 0, 0, 0)
            ctypes.windll.user32.mouse_event(0x0004, 0, 0, 0, 0)
            time.sleep(0.12)
        return "点击坐标(%d,%d)" % (x, y)
    except Exception as e:
        return "失败:%s" % type(e).__name__


def hide(timeout=6.0, dry_run=False, log=print):
    """把 QQ 主面板收回托盘（跑完巡群用）。返回 (ok, 说明)。

    2026-11-15 20:2x 真机实测：UIA 的 WindowPattern.Close() 0.4 秒把 vis 1→0，
    QQ 进程与登录态全部保留，只是面板回到托盘。

    ★ 为什么不用 ShowWindow(SW_HIDE)：11-13 事故就是用 ShowWindow 强制改可见性
    把 QQ 弄成「能画不能点」的假死；这里走的是 UIA 正规窗口关闭语义，
    没有强制改 WS_VISIBLE，也没重启/重登。
    ★ 也别指望再点一次托盘图标能收起：实测 tray.activate() 走 DoDefaultAction，
    QQ 只解释为「唤出」，对已可见的窗口不做事（返回「主窗口本来就可见」）。
    """
    if not qq_main_visible():
        return True, "主窗口本来就没显示"
    if dry_run:
        return True, "主窗口可见，试运行不收"
    import win32gui
    try:
        import watch_ui
        ad = watch_ui.UIAAdapter()
        ad.setup(allow_any_visible=True)
    except Exception as e:
        return False, "UIA 初始化失败：%s: %s" % (type(e).__name__, e)
    try:
        ad.root.GetWindowPattern().Close()
    except Exception as e:
        return False, "WindowPattern.Close 失败：%s: %s" % (type(e).__name__, e)
    t0 = time.time()
    while time.time() - t0 < timeout:
        if not qq_main_visible():
            return True, "已收回托盘（%.1fs）" % (time.time() - t0)
        time.sleep(0.3)
    return False, "Close 之后主窗口仍可见（%.0fs）" % (time.time() - t0)


def wake(timeout=6.0, dry_run=False, log=print):
    """唤出 QQ 主窗口。返回 (ok, 说明)。"""
    if qq_main_visible():
        return True, "主窗口本来就可见"
    icons, err = tray_icons()
    if err:
        return False, err
    hits = match_qq(icons)
    if not hits:
        names = [i.get("name") or "(无名)" for i in icons]
        return False, "托盘里没有 QQ 图标（读到 %d 个：%s）" % (len(icons), "、".join(names[:8]))
    icon = hits[0]
    if dry_run:
        return True, "找到 QQ 图标（%s %s），试运行不点" % (icon["where"], icon["rect"])
    how = activate(icon)
    t0 = time.time()
    while time.time() - t0 < timeout:
        if qq_main_visible():
            return True, "%s 唤出成功（%.1fs，%s）" % (how, time.time() - t0, icon["where"])
        time.sleep(0.4)
    return False, "%s 点过了但 %.0f 秒内主窗口没出来" % (how, timeout)


def main(argv=None):
    ap = argparse.ArgumentParser(description="从任务栏托盘唤出 QQ")
    ap.add_argument("cmd", nargs="?", default="list", choices=("list", "wake", "hide"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--timeout", type=float, default=6.0)
    args = ap.parse_args(argv)

    if args.cmd == "list":
        icons, err = tray_icons()
        if err:
            print("[失败]", err)
            return 2
        print("[托盘] 读到 %d 个图标：" % len(icons))
        for it in icons:
            print("  %-10s %-22s %s" % (it["where"], it["name"] or "(无名)", it["rect"]))
        hits = match_qq(icons)
        print("[结论]", "找到疑似 QQ：%s" % [h["name"] for h in hits] if hits
              else "没找到 QQ（它可能还在溢出窗口里，或没被拖到常驻区）")
        return 0 if hits else 1

    if args.cmd == "hide":
        ok, why = hide(timeout=args.timeout, dry_run=args.dry_run)
        print("[收回]", "成功：" if ok else "失败：", why)
        return 0 if ok else 1

    ok, why = wake(timeout=args.timeout, dry_run=args.dry_run)
    print("[唤出]", "成功：" if ok else "失败：", why)
    return 0 if ok else 1


if __name__ == "__main__":
    import procutil as _pu          # 输出编码兜底：账号昵称带 emoji 时不许崩
    _pu.harden_stdio()
    sys.exit(main())
