# -*- coding: utf-8 -*-
"""thread_expand -- 把 QQNT 的合并转发逐层展开成纯文本，喂给链接整理管道。

为什么需要它
------------
老 QQ（<UIN2>）的消息在 `Msg3.0.db` 里，media-extract 的管道能直接解出正文。
新 QQ（QQNT，<UIN>）的 `nt_db/*.db` 是页级加密：头部被改写成
`SQLite header 3`，把前 16 字节改回 `SQLite format 3` 仍然 `file is not a database`
（2026-11-16 实测 3 个库），密钥拿不到。所以新 QQ 只能走 UIA 读界面文本。

难点不在读单条，而在**合平转发是嵌套的**：一张卡片里还有 `[聊天记录]`，
只点一层只能拿到预览（「查看 8 条转发消息」），内层的链接一条都拿不到。

输出格式
--------
与 media-extract 的 `qq_links` 完全一致（它只认 txt，格式是硬约定）：

    【QQ】发送者 2026/11/16 17:30
    正文，链接原样保留

每个会话一个文件，按天滚动：`threads\\<会话>__2026-11-16.txt`。

安全边界（与 group_hunt 一致，不回退）
--------------------------------------
* 默认只报告，不点、不切会话；真动要 `--commit --i-allow-ui-clicks`。
* 只切会话、只点 `forward-msg` 卡片；不碰输入框、不发消息。
* 每层弹出来的窗口用完 `WM_CLOSE` 关掉，不留在桌面上。
* 递归深度上限默认 3 层，单层卡片数上限 20，防死循环。
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

import guard  # 纯函数：会话活没活（死群/沉寂群别点）

STATE = os.path.join(BASE, "thread_state.json")
OUT_DIR = os.path.join(BASE, "threads")

CARD_MARK = "聊天记录"
# 卡片预览里的固定噪声：真实 UIA 里这些是**空格连成一行**的，不能按整行删，
# 否则「群聊的聊天记录 QQ用户: xx 查看8条转发消息」会被整行丢掉（2026-11-16 自测发现）。
RE_NOISE = re.compile(r"查看\s*\d+\s*条转发消息|[\u4e00-\u9fa5]{0,6}的聊天记录")
RE_TS_FULL = re.compile(r"(20\d{2}[/-]\d{1,2}[/-]\d{1,2}\s+\d{1,2}:\d{2})")
RE_TS_SHORT = re.compile(r"(?<!\d)(\d{1,2}:\d{2})(?!\d)")
RE_ID = re.compile(r"\bml-item\b")
# 聊天记录弹窗里的消息项 class 是纯 `message`（主窗口里是 ml-item）。
# 不能写成包含匹配：message-container / message-content / message__timestamp 都会误命中。
RE_MSG_ONLY = re.compile(r"(?:^|\s)message(?:\s|$)")


# ------------------------------------------------------------------ 纯函数
def is_card(text):
    """是不是一条「合并转发卡片」（预览里带 [聊天记录]）。纯函数。

    只用于没有控件信息时的兜底判断；真机优先看有没有 forward-msg 控件
    （`_is_card_item`），因为正文里出现「聊天记录」三个字并不等于卡片。
    """
    return CARD_MARK in str(text or "")


def _is_card_item(item):
    """真机给了 has_card 就用控件判据，否则退回文本判据。"""
    flag = (item or {}).get("has_card")
    if flag is not None:
        return bool(flag)
    return is_card((item or {}).get("text"))


def clean_text(text):
    """把卡片预览的噪声片段去掉，只留可能有链接的正文。纯函数。

    预览长这样（真实 UIA 是空格连成一行）：
        群聊的聊天记录 QQ用户: 太黄青色预警‼️ QQ用户: [视频] 查看8条转发消息
    噪声按**片段**剔，不按整行剔 —— 整行剔会连正文一起丢掉。
    """
    t = str(text or "").replace("\r", "\n")
    keep = []
    for line in t.split("\n"):
        s = RE_NOISE.sub(" ", line).strip()
        s = re.sub(r"\s{2,}", " ", s).strip()
        if s:
            keep.append(s)
    return "\n".join(keep).strip()


def pick_time(texts, fallback=None):
    """从一串文本里挑一个时间戳。纯函数；挑不到返回 fallback。"""
    for t in texts or ():
        m = RE_TS_FULL.search(str(t))
        if m:
            return m.group(1).replace("-", "/")
    for t in texts or ():
        m = RE_TS_SHORT.search(str(t))
        if m:
            return m.group(1)
    return fallback or time.strftime("%Y/%m/%d %H:%M")


def block(sender, when, text, depth=0):
    """生成一段 txt。纯函数。depth>0 时在发送者后标出嵌套层，便于人工核对。"""
    who = str(sender or "未知").strip() or "未知"
    if depth > 0:
        who = "%s(L%d)" % (who, depth)
    body = str(text or "").strip()
    return "【QQ】%s %s\n%s\n" % (who, when, body)


def dedup_key(chat, path, mid):
    """一层一条的稳定键。纯函数。"""
    return "%s|%s|%s" % (str(chat or "").strip(), str(path or ""), str(mid or ""))


def safe_name(name):
    """会话名转文件名。纯函数。"""
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(name or "未命名")).strip(" .")
    return (s or "未命名")[:60]


def out_path(chat, day=None, out_dir=OUT_DIR):
    return os.path.join(out_dir, "%s__%s.txt" % (safe_name(chat),
                                                 day or time.strftime("%Y-%m-%d")))


# ------------------------------------------------------------------ 递归展开
def expand_tree(read_items, open_card, close_win, root, chat="",
                max_depth=3, max_cards=20, state=None, log=print):
    """逐层展开一棵会话树。纯逻辑：三个动作全部由调用方注入，便于离线自测。

    参数
    ----
    read_items(node) -> [{"id","sender","text","when"}]  读一层里的消息项
    open_card(item) -> 子节点 或 None                     点开一张卡片，返回新窗口根
    close_win(node)                                       关掉刚点开的窗口
    root                                                  初始窗口根
    state   {"done": [key, ...]}                          跨轮去重，会被原地更新

    返回 {"rows": [...], "opened": n, "failed": n, "skipped": n}
    """
    st = state if isinstance(state, dict) else {}
    done = set(st.get("done") or [])
    rows, stats = [], {"opened": 0, "failed": 0, "skipped": 0}
    seen_path = set()

    def rec(node, depth, path):
        if depth > max_depth:
            return
        items = read_items(node) or []
        for it in items:
            mid = str(it.get("id") or "")
            key = dedup_key(chat, path, mid)
            if key in seen_path:
                continue
            seen_path.add(key)
            text = clean_text(it.get("text"))
            # 跨轮去重对「普通消息」和「卡片」一视同仁：否则每跑一次都会把
            # 同一批消息再追加一遍，txt 越滚越大、管道还要整文件重扫。
            if key in done:
                stats["skipped"] += 1
                continue
            if not _is_card_item(it):
                if text:
                    rows.append({"depth": depth, "sender": it.get("sender") or "",
                                 "when": it.get("when") or pick_time([it.get("text")]),
                                 "text": text, "key": key})
                    done.add(key)
                continue
            # 卡片：已经展开过就跳过，不再点（省时间也防重复弹窗）
            if stats["opened"] >= max_cards:
                stats["skipped"] += 1
                continue
            child = open_card(it)
            if child is None:
                stats["failed"] += 1
                # 点不开也要留兜底：预览里那句人写的说明/链接，是唯一能拿到的内容
                if text:
                    rows.append({"depth": depth, "sender": it.get("sender") or "",
                                 "when": it.get("when") or pick_time([it.get("text")]),
                                 "text": text + "\n（卡片未展开，以上仅为预览）",
                                 "key": key})
                    done.add(key)
                log("    [失败] 卡片点不开：%s" % (text[:40].replace("\n", " ") or mid))
                continue
            stats["opened"] += 1
            done.add(key)
            try:
                rec(child, depth + 1, key)
            finally:
                close_win(child)

    rec(root, 0, chat)
    final_done = sorted(done)[-20000:]
    # 直接写键：state 与 st 常是同一个对象，先 clear 会把刚算好的 done 清掉
    if isinstance(state, dict):
        state["done"] = final_done
    return {"rows": rows, "opened": stats["opened"],
            "failed": stats["failed"], "skipped": stats["skipped"]}


def deep_expand_loop(read_items, open_card, close_win, root, chat="",
                     page_up=None, get_top=None, refocus=None, pages=10,
                     max_depth=3, max_cards=20, state=None, log=print):
    """深度展开：翻一页 → 读+展开 → 再翻，直到翻不动或用完页数。纯逻辑。

    参数全部由调用方注入，便于离线自测：
      read_items(node) -> [items]      读当前屏消息
      open_card(item) -> child|None    点开转发卡片
      close_win(node)                  关掉卡片窗口
      root                             起始根节点（None=主窗口）
      page_up() -> bool                往上翻一页；返回是否发出
      get_top() -> int|None            当前首条消息的 top（判断有没有真的翻动）

    安全闸门：翻完一页若 get_top() 没变（到顶/焦点丢了），立刻停止并说明，
    绝不空转。返回 {"rows","opened","failed","skipped","pages"}。
    """
    st = state if isinstance(state, dict) else {}
    rows = []
    tot = {"opened": 0, "failed": 0, "skipped": 0}
    pages_done = 0
    if page_up is None or get_top is None:
        # 没有翻页能力时退化为单页展开，绝不死循环
        res = expand_tree(read_items, open_card, close_win, root, chat=chat,
                          max_depth=max_depth, max_cards=max_cards,
                          state=st, log=log)
        return {"rows": res["rows"], "opened": res["opened"],
                "failed": res["failed"], "skipped": res["skipped"], "pages": 0}

    for i in range(1, max(1, int(pages)) + 1):
        res = expand_tree(read_items, open_card, close_win, root, chat=chat,
                          max_depth=max_depth, max_cards=max_cards,
                          state=st, log=log)
        rows.extend(res["rows"])
        tot["opened"] += res["opened"]
        tot["failed"] += res["failed"]
        tot["skipped"] += res["skipped"]
        log("  [深度] 第 %d 页：收录 %d 条 / 点开卡片 %d 张"
            % (i, len(res["rows"]), res["opened"]))
        pages_done = i          # 这一页已经读过，无论后面翻不翻得动都算

        before = get_top()
        if not page_up():
            log("  [深度] 发不出 PageUp，停止")
            break
        after = get_top()
        # ★ 第 1 页翻不动多半是「焦点没在消息列表上」（SetFocus 在 QQNT 常无效）。
        #   这时用 refocus()（点击消息列表）重试一次；还不动才认为到顶/不可翻。
        if (i == 1 and refocus is not None
                and before is not None and after is not None
                and after == before):
            log("  [深度] 第 1 页没翻动，改用点击取焦点后重试")
            try:
                if refocus():
                    before = get_top()
                    if not page_up():
                        log("  [深度] 重试仍发不出 PageUp，停止")
                        break
                    after = get_top()
            except Exception as e:
                log("  [深度] 重试取焦点出错：%s: %s" % (type(e).__name__, e))
        if before is None or after is None:
            log("  [深度] 取不到消息位置，停止")
            break
        if after == before:
            log("  [深度] 第 %d 页没有翻动（多半已到顶部），停止" % i)
            break
        log("  [深度] 已翻动：首条 top %s -> %s" % (before, after))
    return {"rows": rows, "opened": tot["opened"], "failed": tot["failed"],
            "skipped": tot["skipped"], "pages": pages_done}


# ------------------------------------------------------------------ 真机 IO
def _qqnt_pids():
    try:
        import vdisplay
        return vdisplay.qqnt_pids()
    except Exception:
        return set()


def resolve_when(raw, now=None):
    """把「17:25」「星期五 16:30」「昨天 15:28」补成完整日期。纯函数。

    界面只在时间分隔条上给时间（不是每条消息都有），所以：
      * 「昨天/前天」按天数回退；
      * 只给时分时按「今天 + 时分，晚于此刻就当成昨天」；
      * 完全没给时间时由调用方继承上一条（见 read_uia_items 的 last_when）。
    """
    import datetime
    now = now or datetime.datetime.now()
    s = str(raw or "")
    m = re.search(r"(\d{1,2}):(\d{2})", s)
    if not m:
        return now.strftime("%Y/%m/%d %H:%M")
    try:
        dt = now.replace(hour=int(m.group(1)), minute=int(m.group(2)),
                         second=0, microsecond=0)
    except ValueError:
        return now.strftime("%Y/%m/%d %H:%M")
    if "前天" in s:
        dt -= datetime.timedelta(days=2)
    elif "昨天" in s:
        dt -= datetime.timedelta(days=1)
    elif dt > now + datetime.timedelta(minutes=2):
        dt -= datetime.timedelta(days=1)
    return dt.strftime("%Y/%m/%d %H:%M")


def _names_under(adapter, ctl, max_depth=4):
    """取一个控件子树里所有非空 Name（含自身）。用于正文/时间。"""
    out = []
    for c, _ in adapter.walk(ctl, max_depth=max_depth):
        n = str(adapter.attr(c, "Name") or "").strip()
        if n:
            out.append(n)
    return out


# ------------------------------------------------------------------ 深度翻页
# ★ 2026-11-19 实测（用户方案「离开 2~3 小时后允许前台回滚」）：
#   UIA 只读**当前渲染**的消息。QQ 的 ml-list 是虚拟滚动，屏外更早的消息
#   只有在滚动时才会被渲染进树里。要拿历史链接，必须真的翻页。
#   实测结论：页面位移 890px/次真实翻页；但前提两条——
#     ① QQ 必须是前台窗口（否则 Chromium 丢弃合成按键）；
#     ② 焦点必须落在 ml-list 上（QQ 默认焦点在输入框，PageUp 被吞）。
#   昨天判「翻页无效」是因为探针没提前台、且点的是左边缘 26px（落在头像/边栏）。
#
#   安全性：ensure_front 只调 SetForegroundWindow，**不移动窗口、不改可见性**。
#   所以深度抓取可以在藏身屏（虚拟显示器）上跑——窗口是前台但屏幕看不见，
#   用户零打扰，也不违反 11-13 红线（没碰 ShowWindow）。

def ml_list_control(adapter):
    """找消息列表容器（QQNT 9.9.33 类名 `ml-list list`）。"""
    for c, _ in adapter.walk(adapter.root, max_depth=30):
        if "ml-list" in str(adapter.attr(c, "ClassName") or ""):
            return c
    return None


def first_item_top(adapter, ml):
    """ml-list 内最上面那条 ml-item 的 top（判断有没有真的翻动）。"""
    tops = []
    for c, _ in adapter.walk(ml, max_depth=25):
        if "ml-item" in str(adapter.attr(c, "ClassName") or ""):
            try:
                tops.append(int(c.BoundingRectangle.top))
            except Exception:
                pass
    return min(tops) if tops else None


def click_message_list(adapter, ml, log=print):
    """点 ml-list 内部右侧留白拿焦点。返回是否点成功。

    ★ 2026-11-19 真机实测：`ml.SetFocus()` 在这版 QQNT 上**拿不到消息列表焦点**
      （PageUp 仍被输入框吞掉，列表不动）；点击才有效。所以它只作兜底，
      先试 SetFocus（零点击最安全），翻不动再点。
    落点取「右侧留白 + 可视段中部」：避开左侧头像、正文、卡片与链接。
    """
    try:
        import win32api
        import win32con
        r = ml.BoundingRectangle
        left, top, right, bottom = (int(r.left), int(r.top),
                                    int(r.right), int(r.bottom))
        try:
            import win32gui
            wl, wt, wr, wb = win32gui.GetWindowRect(adapter.hwnd)
            top = max(top, wt)
            bottom = min(bottom, wb)
        except Exception:
            pass
        if bottom - top < 40 or right - left < 80:
            # ★ 2026-11-22：这里原来静默 return False，导致 forward 凌晨连翻 8 页
            #   全是「★没翻动」却查不出原因（点击重试根本不会打印）。
            #   尺寸不够就明说，别再让排查断在这里。
            log("    [深度] 消息列表太小，点不了取焦点（%dx%d）"
                % (right - left, bottom - top))
            return False
        fx = right - 50                       # 右侧留白
        fy = int((top + bottom) / 2)
        win32api.SetCursorPos((fx, fy))
        time.sleep(0.12)
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        time.sleep(0.05)
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        time.sleep(0.35)
        return True
    except Exception as e:
        log("    [深度] 点击取焦点失败：%s: %s" % (type(e).__name__, e))
        return False


def focus_message_list(adapter, ml, log=print):
    """把输入焦点交给消息列表，返回采用的方式（setfocus / click / 空=都失败）。

    先试 UIA SetFocus（零点击、最安全）；它在这版 QQNT 上常常无效，
    所以调用方发现「翻不动」时应当改用 click_message_list 重试。
    """
    try:
        ml.SetFocus()
        return "setfocus"
    except Exception:
        pass
    if click_message_list(adapter, ml, log=log):
        return "click"
    return ""


def page_up_once(adapter, settle=1.1):
    """发一次 PageUp（往上翻，看更早的消息）。返回是否发出。"""
    try:
        import win32api
        import win32con
    except Exception:
        return False
    try:
        win32api.keybd_event(win32con.VK_PRIOR, 0, 0, 0)
        time.sleep(0.05)
        win32api.keybd_event(win32con.VK_PRIOR, 0, win32con.KEYEVENTF_KEYUP, 0)
        time.sleep(settle)
        return True
    except Exception:
        return False


def page_end(adapter, times=2):
    """End 回到底部（尽量还原阅读位置）。"""
    try:
        import win32api
        import win32con
    except Exception:
        return
    for _ in range(max(1, int(times))):
        try:
            win32api.keybd_event(win32con.VK_END, 0, 0, 0)
            time.sleep(0.05)
            win32api.keybd_event(win32con.VK_END, 0, win32con.KEYEVENTF_KEYUP, 0)
            time.sleep(0.25)
        except Exception:
            return


def read_uia_items(adapter, node):
    """读一层 UIA 树里的 ml-item。node=None 表示 adapter 的主窗口。

    2026-11-16 实测结构（QQNT 9.9.33）：
        ml-item
          └ message
              ├ message__timestamp › TextControl('星期五 16:30')
              └ message-container
                  ├ avatar-span('Ghs')
                  └ message-content__wrapper › msg-content-container
                        › message-content mix-message__inner › TextControl('还没好？')
    注意正文**不在** message-content__wrapper 的 Name 上（它是空的），
    必须再往下挖到 TextControl —— watch_ui.messages() 就是栽在这一步。
    """
    out = []
    try:
        nodes = list(adapter.walk(node))
    except Exception:
        nodes = []
    # 先决定用哪种消息容器：主窗口用 ml-item；聊天记录弹窗里只有纯 message。
    # 两者混用会重复（ml-item 里套着 message），所以整棵树只取一种。
    use_ml = False
    for c, _ in nodes:
        if RE_ID.search(str(adapter.attr(c, "ClassName") or "")):
            use_ml = True
            break
    pat = RE_ID if use_ml else RE_MSG_ONLY
    last_when = ""
    for ctl, _ in nodes:
        cl = str(adapter.attr(ctl, "ClassName") or "")
        if not pat.search(cl):
            continue
        mid = str(adapter.attr(ctl, "AutomationId") or "")
        sender, when_raw, parts, fwd = "", "", [], None
        card_parts = []
        try:
            subs = list(adapter.walk(ctl, max_depth=10))
        except Exception:
            subs = []
        for sub, _ in subs:
            scl = str(adapter.attr(sub, "ClassName") or "")
            snm = str(adapter.attr(sub, "Name") or "")
            if "avatar-span" in scl and snm and not sender:
                sender = snm
            if "message__timestamp" in scl and not when_raw:
                got = _names_under(adapter, sub, max_depth=3)
                when_raw = got[0] if got else ""
            # 正文容器：排除 wrapper 本身（Name 恒空），只要内层
            if "message-content" in scl and "wrapper" not in scl:
                parts.extend(_names_under(adapter, sub, max_depth=4))
            # 合并转发卡片：forward-msg 自身的 Name 是空的，预览文字在它子树里，
            # 所以不能要求 snm 非空，否则整张卡片会漏判（2026-11-16 实测 3 张全漏）。
            if "forward-msg" in scl and fwd is None:
                fwd = sub
                card_parts.extend(_names_under(adapter, sub, max_depth=6))
        text = " ".join(p for p in (parts + card_parts) if p)
        # 聊天记录弹窗里的 message 没有 AutomationId，若留空会让同层所有消息
        # 共用一个去重键（只剩第一条）。用「发送者+时间+正文」的短指纹兜底。
        if not mid:
            mid = "h" + hashlib.md5((sender + "|" + when_raw + "|" + text)
                                    .encode("utf-8")).hexdigest()[:12]
        # 时间分隔条不是每条消息都有：没给就继承上一条，绝不写抓取时刻
        if when_raw:
            last_when = when_raw
        out.append({"id": mid, "sender": sender, "text": text,
                    "when": resolve_when(when_raw or last_when),
                    "when_raw": when_raw or last_when,
                    "control": ctl, "fwd": fwd,
                    # 控件判据比文本判据准：正文里出现「聊天记录」不算卡片
                    "has_card": fwd is not None})
    return out


def record_windows(qq_pids):
    """当前所有可见的「聊天记录」窗口 {hwnd: title}。"""
    import group_hunt as G
    return {h: t for h, t in G.visible_titles(qq_pids).items()
            if G.is_chat_record_window(t)}


def close_windows(hwnds, log=print):
    """WM_CLOSE 掉一批窗口（只用于我们自己点开的聊天记录窗）。"""
    import ctypes
    n = 0
    for h in list(hwnds or ()):
        try:
            ctypes.windll.user32.PostMessageW(int(h), 0x0010, 0, 0)
            n += 1
        except Exception:
            pass
    return n


def make_open_card(adapter, qq_pids, wait=8.0, log=print):
    """返回一个 open_card(item) 实现：点开卡片并拿到「聊天记录」窗口。

    2026-11-16 实测两个坑：
      1. `forward-msg` 自身既没有 LegacyIAccessiblePattern 也没有 InvokePattern，
         group_hunt.open_card 直接返回空 → 要往上爬用祖先的 DoDefaultAction；
      2. 点开后窗口**未必是新建的**：上一次没关掉的话 QQ 会复用同一个窗口，
         于是「等新窗口」永远等不到（本机连续 3 次点击留下 3 个 480x539 的残留窗）。
         所以点之前必须先把残留窗关掉，点之后还要能接受「唯一一个既有窗口」。
    """
    import group_hunt as G

    def opener(item):
        fwd = item.get("fwd")
        whole = item.get("control")
        if fwd is None and whole is None:
            return None
        before = set(G.visible_titles(qq_pids).keys())
        clicked = ""
        for cand in (fwd, whole):
            if cand is None:
                continue
            if G.open_card(cand):
                clicked = "open_card"
                break
            if adapter.do_default(cand, climb=8):
                clicked = "do_default"
                break
        if not clicked:
            return None
        deadline = time.time() + wait
        falls = None
        while time.time() < deadline:
            now = G.visible_titles(qq_pids)
            for h in now:
                if h in before:
                    continue
                if G.is_chat_record_window(now.get(h)):
                    return adapter.auto.ControlFromHandle(int(h))
            # 兜底：没有新窗口，但确实存在聊天记录窗口（被 QQ 复用了）
            if falls is None:
                cand = [h for h, t in now.items() if G.is_chat_record_window(t)]
                if cand:
                    falls = cand[-1]
            time.sleep(0.3)
        if falls:
            log("    [提示] 没有新窗口，沿用既有的聊天记录窗口 hwnd=%s" % falls)
            return adapter.auto.ControlFromHandle(int(falls))
        log("    [提示] 点了（%s）但没等到聊天记录窗口" % clicked)
        return None

    return opener


def make_close(adapter, log=print):
    def closer(node):
        try:
            hwnd = getattr(node, "NativeWindowHandle", None)
            if not hwnd:
                return
            import ctypes
            ctypes.windll.user32.PostMessageW(int(hwnd), 0x0010, 0, 0)  # WM_CLOSE
            adapter.attr(node, "Name")  # 探活，失败就算了
        except Exception:
            pass

    return closer


# ------------------------------------------------------------------ 落盘
def append_blocks(path, blocks, log=print):
    """把若干 block 追加到 txt。已存在则只追加，不重写（管道按 文件名|大小 增量）。"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    existed = os.path.exists(path)
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        for b in blocks:
            f.write(b)
    log("    [写出] %s %s（%d 条）" % ("追加" if existed else "新建",
                                      os.path.basename(path), len(blocks)))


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
    except Exception:
        pass


# ------------------------------------------------------------------ CLI
def main(argv=None):
    ap = argparse.ArgumentParser(description="逐层展开 QQNT 合并转发，输出给链接整理管道")
    ap.add_argument("--chat", default="", help="只处理这个会话名（默认当前打开的会话）")
    ap.add_argument("--all", action="store_true",
                    help="遍历会话列表，逐个会话切换并展开（新 QQ 全量覆盖靠这个）")
    ap.add_argument("--max-chats", type=int, default=12,
                    help="--all 时本轮最多处理几个会话（会话列表可见项，从上往下）")
    # ★ 2026-11-21 用户要求：只处理还活着的会话。实测会话列表 8 项里只有 2 项
    #   有新消息，其余是「你已被移出群聊 / 该群已被群主解散 / 十几天没动静」，
    #   以前每轮都把它们点开翻十几页，七成时间白花。
    ap.add_argument("--max-age-days", type=float, default=3.0,
                    help="只处理最近 N 天有新消息的会话（0=不限；默认 3）")
    ap.add_argument("--include-dead", action="store_true",
                    help="连「已解散 / 已被移出」的死群也点开（默认跳过）")
    ap.add_argument("--depth", type=int, default=3, help="最大展开层数（默认 3）")
    ap.add_argument("--max-cards", type=int, default=20, help="本轮最多点开几张卡片")
    ap.add_argument("--out-dir", default=OUT_DIR)
    ap.add_argument("--state", default=STATE)
    ap.add_argument("--commit", action="store_true", help="真跑（还要 --i-allow-ui-clicks）")
    ap.add_argument("--i-allow-ui-clicks", action="store_true",
                    help="知情开关：确认 QQ 已带 --force-renderer-accessibility 启动")
    ap.add_argument("--reset", action="store_true", help="清空去重记录，重新展开")
    ap.add_argument("--keep-open", action="store_true",
                    help="不清理上次残留的聊天记录窗口（调试用）")
    # ★ 深度抓取（2026-11-19）：翻页把更早的历史消息翻进来再展开。
    # 只应在「人确实长时间不在」时用（auto.py 按连续空闲 >= DEEP_IDLE 才传）。
    ap.add_argument("--deep-scroll", action="store_true",
                    help="深度：先翻页把更早消息翻进视野再展开（会提前台，需人不在）")
    ap.add_argument("--scroll-pages", type=int, default=10,
                    help="深度模式最多翻几页（默认 10，每页约一屏）")
    ap.add_argument("--scroll-settle", type=float, default=1.1,
                    help="每页翻完等待渲染的秒数")
    args = ap.parse_args(argv)

    state = load_state(args.state)
    if args.reset:
        state = {}

    if not args.commit:
        print("[试运行] 只报告，不切会话、不点卡片。")
    elif not args.i_allow_ui_clicks:
        print("[拒绝] 真跑必须显式加 --i-allow-ui-clicks。")
        return 3

    import watch_ui as W
    a = W.UIAAdapter()
    try:
        a.setup(allow_any_visible=True)
    except Exception as e:
        print("[跳过] 找不到可见的 QQ 主窗口：%s（先从托盘点开）" % e)
        return 4

    def run_one(chat_name, verbose=False):
        """展开一个会话并落盘，返回统计。调用前会话必须已经切好。"""
        items = read_uia_items(a, None)
        if verbose:
            print("[消息] 本层 %d 条，其中卡片 %d 张"
                  % (len(items), len([i for i in items if _is_card_item(i)])))
            for it in items[-6:]:
                print("   %-22s %-10s %s"
                      % (str(it["id"])[:22], (it["sender"] or "")[:10],
                         clean_text(it["text"]).replace("\n", " ")[:60]))
        res = expand_tree(read_items=lambda node: read_uia_items(a, node),
                          open_card=make_open_card(a, qq_pids),
                          close_win=make_close(a),
                          root=None, chat=chat_name, max_depth=args.depth,
                          max_cards=args.max_cards, state=state)
        blocks = [block(r["sender"], r["when"], r["text"], r["depth"])
                  for r in res["rows"]]
        if blocks:
            append_blocks(out_path(chat_name, out_dir=args.out_dir), blocks)
        return res

    def deep_run(chat_name, verbose=False):
        """深度抓取：提前台 → 焦点进消息列表 → 逐页翻页并展开 → 回底 → 还原前台。

        ★ 只翻「看得到的这一屏」是不够的：QQ 的 ml-list 是虚拟滚动，
          更早的消息不滚动就根本不在 UIA 树里。这里每翻一页就重新读+展开一次，
          跨页去重交给 expand_tree 的 state["done"]。
        ★ 安全闸门：每页用「首条 top 有没有真的变」判断翻动与否；连续翻不动就停，
          绝不死循环。结束一定 End 回底部、并把前台还给原窗口。
        """
        try:
            import win32gui
        except Exception:
            return run_one(chat_name, verbose)
        try:
            import video_click as V
        except Exception:
            V = None

        ml = ml_list_control(a)
        if ml is None:
            print("[深度] 找不到消息列表容器，退回浅层")
            return run_one(chat_name, verbose)

        prev_fg = None
        try:
            prev_fg = win32gui.GetForegroundWindow()
        except Exception:
            pass
        if V is not None:
            V.ensure_front(a.hwnd)
            time.sleep(0.5)
        how = focus_message_list(a, ml)
        print("[深度] 前台=%r 焦点=%s"
              % (win32gui.GetWindowText(win32gui.GetForegroundWindow()) if V else "?",
                 how or "失败"))

        try:
            res = deep_expand_loop(
                read_items=lambda node: read_uia_items(a, node),
                open_card=make_open_card(a, qq_pids),
                close_win=make_close(a),
                root=None, chat=chat_name,
                page_up=lambda: page_up_once(a, settle=args.scroll_settle),
                get_top=lambda: first_item_top(a, ml),
                refocus=lambda: click_message_list(a, ml),
                pages=args.scroll_pages, max_depth=args.depth,
                max_cards=args.max_cards, state=state, log=print)
            if res["rows"]:
                blocks = [block(r["sender"], r["when"], r["text"], r["depth"])
                          for r in res["rows"]]
                append_blocks(out_path(chat_name, out_dir=args.out_dir), blocks)
            pages_done = res.get("pages", 0)
        finally:
            page_end(a)
            if V is not None and prev_fg:
                V.restore_front(prev_fg)
            print("[深度] 共翻 %d 页，已回到底部并还原前台" % pages_done)
        return res

    qq_pids = _qqnt_pids()
    stale = record_windows(qq_pids)
    if stale and not args.keep_open:
        n = close_windows(stale.keys())
        print("[清理] 关掉 %d 个上次残留的聊天记录窗口" % n)
        time.sleep(1.0)

    if args.all:
        if not args.commit:
            rows = a.sessions()
            print("[试运行] 会话列表读到 %d 个（不切换、不点卡片）：" % len(rows))
            for r in rows[:20]:
                ok, why = guard.session_is_live(r, max_age_days=args.max_age_days)
                print("   %-28s %-4s %s" % (str(r.get("name"))[:28],
                                            "处理" if ok else "跳过", why))
            return 0
        rows = [r for r in a.sessions() if str(r.get("name") or "").strip()]
        # ★ 2026-11-21：先剔死群/沉寂群，再按会话列表顺序取前 N 个。
        #   会话列表本身按最近消息排序，剔完剩下的就是真正还活着的，
        #   因此 max_chats 不再是「前 8 个里碰运气」，而是「活群的全覆盖」。
        if not args.include_dead:
            live, dropped = [], []
            for r in rows:
                ok, why = guard.session_is_live(r, max_age_days=args.max_age_days)
                if ok:
                    live.append(r)
                else:
                    dropped.append("%s(%s)" % (str(r.get("name"))[:14], why))
            if not live:
                print("[跳过] %d 个会话全部被判为死群/沉寂群，本轮不动 QQ。"
                      "想放宽：--max-age-days 7 或 --include-dead" % len(rows))
                return 0
            if dropped:
                print("[过滤] 会话 %d 个 → 可处理 %d 个 | 跳过：%s"
                      % (len(rows), len(live), "；".join(dropped[:8])))
            rows = live
        cap = min(len(rows), max(1, args.max_chats))
        print("[遍历] 会话列表读到 %d 个，本轮最多处理 %d 个" % (len(rows), cap))
        tot = {"rows": 0, "opened": 0, "failed": 0, "skipped": 0}
        done_chats = 0
        for i, row in enumerate(rows[:cap], 1):
            name = str(row["name"]).strip()
            if not a.do_default(row["control"], climb=6):
                print("  [跳过] %s：会话项点不动" % name)
                continue
            time.sleep(0.8)          # 等消息列表渲染完，否则读到上一条会话
            cur = a.current_chat() or name
            print("  [%d/%d] %s" % (i, cap, cur))
            r = deep_run(cur) if args.deep_scroll else run_one(cur)
            done_chats += 1
            save_state(state, args.state)   # 每个会话落一次盘，中断也不白跑
            tot["rows"] += len(r["rows"])
            tot["opened"] += r["opened"]
            tot["failed"] += r["failed"]
            tot["skipped"] += r["skipped"]
        print("[结果] 处理 %d 个会话 | 收录 %d 条 | 点开卡片 %d 张 | 点不开 %d | 跳过 %d"
              % (done_chats, tot["rows"], tot["opened"], tot["failed"], tot["skipped"]))
        return 0

    chat = args.chat or a.current_chat()
    if not chat:
        print("[跳过] 读不到当前会话名。")
        return 4
    print("[会话] %s" % chat)
    if not args.commit:
        items = read_uia_items(a, None)
        print("[试运行] 本层 %d 条，其中卡片 %d 张"
              % (len(items), len([i for i in items if _is_card_item(i)])))
        for it in items[-8:]:
            print("   %-22s %-10s %s"
                  % (str(it["id"])[:22], (it["sender"] or "")[:10],
                     clean_text(it["text"]).replace("\n", " ")[:60]))
        print("[试运行] 以上为只读结果。加 --commit --i-allow-ui-clicks 才展开。")
        return 0

    res = deep_run(chat, verbose=True) if args.deep_scroll else run_one(chat, verbose=True)
    save_state(state, args.state)
    print("[结果] 收录 %d 条 | 点开卡片 %d 张 | 点不开 %d | 跳过 %d"
          % (len(res["rows"]), res["opened"], res["failed"], res["skipped"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
