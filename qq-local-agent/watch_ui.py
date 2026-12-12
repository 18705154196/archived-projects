# -*- coding: utf-8 -*-
"""watch_ui -- 官方 QQ 客户端的保守看守层（只收 + @ 才拟稿 + 自动点开套层转发）

设计前提（2026-11-13 本机实测 + 2026-11-06 交接单）：
  * 走**官方客户端界面**，不用 NapCat、不用 OneBot、不用机器人凭证、不注入进程。
    11-06 已确认：官方客户端登录不构成协议 8.2.5「非官方客户端」违规。
  * 本机 QQ 拒绝合成鼠标/键盘，但 UIA 的 DoDefaultAction 能切会话、能逐层点开
    合并转发卡片；打字只能用 PostMessage(WM_CHAR) 到渲染窗口，120ms/字。
  * 必须带 --force-renderer-accessibility 启动，否则无障碍树只有框架层 6~7 个节点。

本模块分两层：
  1) 纯函数判定层（should_reply / is_forward_card / RateLimiter ...）：可离线单测。
  2) UIA 动作层（UIAAdapter）：只有真跑时才 import uiautomation，便于注入模拟对象。

安全默认：
  * 默认 dry-run：只把 @ 消息写 inbox.jsonl、拟稿写 outbox.jsonl，**一条都不真发**。
  * 只有显式 --send 才启用发送，且要过五道闸：禁言 / 非群聊 / 输入框残稿 /
    限速 / 熔断冷却。
  * 自动点开转发卡片只触发客户端下载缓存，不发送任何消息，零账号风险。

用法：
  python watch_ui.py --once                # 只跑一轮，试运行
  python watch_ui.py --once --send         # 明确允许真发（仍需过五闸）
  python watch_ui.py --probe               # 只读体检：无障碍树是否就绪
"""
import argparse
import ctypes
import json
import os
import re
import sys
import time
from collections import deque

# ============================================================ 纯函数判定层

FORWARD_CARD_RE = re.compile(r"查看\s*\d+\s*条转发消息|的聊天记录|群聊的聊天记录|合并转发")
MENTION_RE = re.compile(r"@[^\s@]{1,24}")
MUTE_TEXT = "全员禁言中"


def is_forward_card(name):
    """识别合并转发/聊天记录卡片。"""
    if not name:
        return False
    return bool(FORWARD_CARD_RE.search(str(name)))


def is_mention(text, self_names):
    """判定消息是否 @ 到本人。self_names 为昵称/名片列表。"""
    if not text:
        return False
    hits = MENTION_RE.findall(text)
    if not hits:
        return False
    names = {str(n).strip().lstrip("@") for n in (self_names or []) if n}
    for h in hits:
        token = h.lstrip("@").strip()
        if token in ("全体成员", "all", "所有人"):
            continue  # @全体成员不等于点名，保守起见不回
        if not names:
            return True  # 未配置昵称时，任何点名 @ 都算
        if token in names or any(n and n in token for n in names):
            return True
    return False


class RateLimiter:
    """双档限速：单会话窗口内最多 n 条，全局每小时最多 m 条。"""

    def __init__(self, per_chat=2, per_chat_window=300, per_hour=8, now=None):
        self.per_chat = per_chat
        self.window = per_chat_window
        self.per_hour = per_hour
        self._now = now or time.time
        self._chat = {}
        self._global = deque()

    def check(self, chat, at=None):
        t = self._now() if at is None else at
        q = self._chat.setdefault(chat, deque())
        while q and t - q[0] > self.window:
            q.popleft()
        while self._global and t - self._global[0] > 3600:
            self._global.popleft()
        if len(q) >= self.per_chat:
            return False, "单会话限速"
        if len(self._global) >= self.per_hour:
            return False, "全局小时限速"
        return True, "允许"

    def hit(self, chat, at=None):
        t = self._now() if at is None else at
        self._chat.setdefault(chat, deque()).append(t)
        self._global.append(t)


def should_reply(ev, cfg, seen, limiter, at=None):
    """返回 (是否回, 原因)。所有拒绝都必须有明确原因，便于审计。"""
    if ev.get("self"):
        return False, "自己发的消息"
    if ev.get("chat") not in ("群聊", "私聊"):
        return False, "非会话消息"
    if ev.get("muted"):
        return False, "禁言中"
    mid = str(ev.get("id") or "")
    if mid and mid in seen:
        return False, "重复消息"
    if ev.get("chat") == "群聊":
        if cfg.get("groups"):
            if ev.get("session") not in cfg["groups"]:
                return False, "群不在白名单"
        if not cfg.get("reply_all_groups", False) and not is_mention(ev.get("text", ""), cfg.get("self_names", [])):
            return False, "群消息未被@"
    else:
        # 私聊默认不自动回：必须显式配白名单且 sender 在名单内。
        # 空列表不能解释为「放行所有人」，那是安全漏洞。
        allow = cfg.get("private_allow") or []
        if not allow or ev.get("sender") not in allow:
            return False, "私聊不在白名单"
    ok, why = limiter.check(ev.get("session") or "?", at=at)
    if not ok:
        return False, why
    return True, "被@且通过全部闸门" if ev.get("chat") == "群聊" else "私聊且通过全部闸门"


def parse_unread(name):
    """从 '消息 2条未读' / 会话项文本里抠未读数。"""
    if not name:
        return 0
    m = re.search(r"(\d+)\s*条未读", str(name))
    return int(m.group(1)) if m else 0


def session_record(ts, name, chat):
    return {"ts": round(ts, 3), "name": name, "chat": chat}


def draft_reply(ev, cfg):
    """离线拟稿模板。不调用任何模型、不联网；真正措辞交给 WorkBuddy 或本地模型。"""
    who = ev.get("sender") or "朋友"
    text = (ev.get("text") or "").strip()
    text = MENTION_RE.sub("", text).strip()
    if not text:
        text = "（对方只发了图片或媒体）"
    if len(text) > 120:
        text = text[:120] + "..."
    return f"@{who} 收到：{text}"


# ============================================================ UIA 动作层

class UIAAdapter:
    """真实 UIA 实现。延迟 import，未装库时 --probe 也能给出明确报错。"""

    def __init__(self, log=print):
        self.log = log
        self.auto = None
        self.win32gui = None
        self.hwnd = None
        self.root = None
        self.pids = set()

    def setup(self, pids=None, allow_any_visible=False):
        """选定工作窗口。

        allow_any_visible=False：只认标题正好是 "QQ" 的主窗口（默认，保持原有行为）；
        allow_any_visible=True ：主窗口收进托盘时，退而认任一**可见**的 QQ 窗口
        （例如「XX的聊天记录」独立窗口）。2026-11-15 01:15 实测：用户把主窗口收进
        托盘、转发记录窗口还开着，此时只认主窗口会直接报「窗口不可见」而整条链路停摆。
        本函数只读枚举，不改窗口可见性（11-13 假死事故就是强制显示隐藏窗口引起的）。
        """
        import uiautomation as auto
        import win32gui
        import win32process
        self.auto = auto
        self.win32gui = win32gui
        auto.SetGlobalSearchTimeout(3)
        if pids:
            self.pids = set(pids)
        else:
            # 自动取 QQ.exe 全部 PID（含 renderer 子进程）。不取的话，
            # WorkBuddy / 浏览器同属 Chrome_WidgetWin_1，会被当成 QQ 窗口，
            # 2026-11-15 00:33 的 video_targets 三条假阳性就是这么来的。
            try:
                from check_env import qq_processes
                rows, _ = qq_processes()
                self.pids = {int(r["pid"]) for r in rows if r.get("pid")}
            except Exception:
                self.pids = set()
        cands = []

        def cb(h, _):
            try:
                if win32gui.GetClassName(h) != "Chrome_WidgetWin_1":
                    return True
                _, wpid = win32process.GetWindowThreadProcessId(h)
                if self.pids and int(wpid) not in self.pids:
                    return True
                title = win32gui.GetWindowText(h)
                vis = bool(win32gui.IsWindowVisible(h))
                if title == "QQ":
                    rank = 0
                elif allow_any_visible and vis:
                    rank = 1
                else:
                    return True
                l, t, r, b = win32gui.GetWindowRect(h)
                # 可见性优先：托盘里的主窗口排在任何可见窗口之后
                cands.append((0 if vis else 1, rank, -((r - l) * (b - t)), h, vis))
            except Exception:
                pass
            return True

        win32gui.EnumWindows(cb, None)
        if not cands:
            raise RuntimeError("NO_WINDOW: 没找到 QQ 窗口（可能收进托盘了）")
        cands.sort()
        _, _, neg_area, self.hwnd, visible = cands[0]
        area = -neg_area
        if area < 300 * 250:
            raise RuntimeError("窗口面积过小，可能选到了 32x39 幽灵窗")
        if not visible:
            raise RuntimeError("QQ 窗口不可见（IsWindowVisible=0），需先唤出窗口")
        self.root = auto.ControlFromHandle(self.hwnd)
        return {"hwnd": self.hwnd, "area": area, "visible": visible}

    def node_count(self, limit=400, max_depth=7):
        n = [0]

        def walk(c, d=0):
            if d > max_depth or n[0] >= limit:
                return
            n[0] += 1
            try:
                for ch in c.GetChildren():
                    walk(ch, d + 1)
                    if n[0] >= limit:
                        return
            except Exception:
                pass

        walk(self.root)
        return n[0]

    def walk(self, control=None, depth=0, max_depth=40, out=None):
        """深度遍历，返回 (控件, 层级)。

        ★ 2026-11-15 11:05：默认深度从 9 提到 40。9.9.33 宽屏布局把会话项埋在
        第 15~17 层（RootView → … → Chrome Legacy Window → 列表 → item__content），
        深度 9 时 `sessions()` 永远读到 0 项，巡群直接卡死；UI 树只有 400 多个节点，
        全量遍历不到 1 秒。
        """
        if out is None:
            out = []
        c = control or self.root
        if depth > max_depth:
            return out
        out.append((c, depth))
        try:
            for ch in c.GetChildren():
                self.walk(ch, depth + 1, max_depth, out)
        except Exception:
            pass
        return out

    def extra_windows(self):
        """合并转发会弹出**独立窗口**「XX的聊天记录」，内层卡片不在主窗口树里。
        必须把 QQ 进程的其它可见顶层窗口也纳入遍历，否则只能点到第一层。
        """
        wins = []
        try:
            import win32process
        except Exception:
            win32process = None

        def cb(h, _):
            try:
                if self.win32gui.GetClassName(h) != "Chrome_WidgetWin_1":
                    return True
                if h == self.hwnd:
                    return True
                if self.pids and win32process is not None:
                    _, wpid = win32process.GetWindowThreadProcessId(h)
                    if int(wpid) not in self.pids:
                        return True
                l, t, r, b = self.win32gui.GetWindowRect(h)
                if (r - l) * (b - t) < 200 * 200:
                    return True
                if not self.win32gui.IsWindowVisible(h):
                    return True
                c = self.auto.ControlFromHandle(h)
                if c:
                    wins.append(c)
            except Exception:
                pass
            return True

        try:
            self.win32gui.EnumWindows(cb, None)
        except Exception:
            pass
        return wins

    def all_windows(self):
        return [self.root] + self.extra_windows()

    def card_key(self, control, window_idx=0, name=""):
        """卡片稳定标识：窗口序号 + 名称 + 矩形。同轮内用来防重复点。"""
        try:
            r = control.BoundingRectangle
            rect = (r.left, r.top, r.right, r.bottom)
        except Exception:
            rect = ()
        return (window_idx, name, rect)

    def attr(self, c, key):
        try:
            return getattr(c, key)
        except Exception:
            return ""

    # 会话项容器类名：老布局 `recent-contact-item`，9.9.33 宽屏新布局 `item__content`
    # （2026-11-15 11:00 实测：新布局下原实现一条都读不到，巡群直接卡在「会话列表 0 项」）
    SESSION_CLASS = ("recent-contact-item", "item__content")

    def sessions(self):
        """会话列表：按 (top,left) 排序（walk 顺序不可信）。

        每项返回 name（会话名）、texts（子树全部文本）、summary（摘要行，
        实测转发消息在这里显示为 `[聊天记录]`，可用来优先挑「有转发的会话」）。
        """
        rows = []
        seen = set()
        for c, _ in self.walk():
            cls = str(self.attr(c, "ClassName") or "")
            if not any(k in cls for k in self.SESSION_CLASS):
                continue
            try:
                r = c.BoundingRectangle
                pos = (int(r.top), int(r.left))
                size = (int(r.right - r.left), int(r.bottom - r.top))
                box = (int(r.left), int(r.top), int(r.right), int(r.bottom))
            except Exception:
                continue
            # 会话项是左侧栏里的扁条：太宽/太高/太小都不是（防把别处的同名 class 当成会话）
            if size[0] < 120 or size[1] < 36 or size[1] > 160:
                continue
            if box in seen:  # 内外两层容器都可能带 item__content，按矩形去重
                continue
            seen.add(box)
            texts, summary = [], []
            for sub, _ in self.walk(c, max_depth=5):
                scl = str(self.attr(sub, "ClassName") or "")
                nm = str(self.attr(sub, "Name") or "").strip()
                if nm:
                    texts.append(nm)
                if "summary-main" in scl:  # 摘要文本在子节点里，本体 Name 是空的
                    for s2, _ in self.walk(sub, max_depth=3):
                        n2 = str(self.attr(s2, "Name") or "").strip()
                        if n2:
                            summary.append(n2)
            rows.append({"control": c, "name": texts[0] if texts else "",
                         "texts": texts, "summary": " ".join(summary),
                         "pos": pos, "size": size, "rect": list(box)})
        rows.sort(key=lambda x: x["pos"])
        return rows

    def current_chat(self):
        for c, _ in self.walk():
            cl = str(self.attr(c, "ClassName") or "")
            if "chat-header__contact-name" in cl:
                return str(self.attr(c, "Name") or "")
        return ""

    def is_group(self):
        """群聊判据：会话头有群成员列表/群公告入口。宁可判不出也不要误发。"""
        hits = 0
        for c, _ in self.walk():
            nm = str(self.attr(c, "Name") or "")
            if "群公告" in nm or "群成员" in nm or "群聊设置" in nm:
                hits += 1
        return hits > 0

    def muted(self):
        for c, _ in self.walk():
            nm = str(self.attr(c, "Name") or "")
            if MUTE_TEXT in nm:
                return True
        return False

    def messages(self, limit=30):
        """消息项 ml-item，AutomationId 是真实消息 ID（稳定，可做去重）。"""
        rows = []
        for c, _ in self.walk():
            cl = str(self.attr(c, "ClassName") or "")
            if not re.search(r"\bml-item\b", cl):
                continue
            mid = str(self.attr(c, "AutomationId") or "")
            sender = ""
            text_parts = []
            for sub, _ in self.walk(c, max_depth=5):
                scl = str(self.attr(sub, "ClassName") or "")
                snm = str(self.attr(sub, "Name") or "")
                if "avatar-span" in scl and snm:
                    sender = snm
                if "message-content__wrapper" in scl and snm:
                    text_parts.append(snm)
            rows.append({
                "id": mid, "sender": sender, "text": " ".join(text_parts),
                "self": "message-container--self" in cl,
                "control": c,
            })
        return rows[-limit:]

    def forward_cards(self):
        """返回 (控件, 名称, 稳定标识)，覆盖主窗口 + 所有弹出的聊天记录窗口。"""
        cards = []
        for wi, root in enumerate(self.all_windows()):
            for c, _ in self.walk(root):
                nm = str(self.attr(c, "Name") or "")
                if is_forward_card(nm):
                    cards.append((c, nm, self.card_key(c, wi, nm)))
        return cards

    def do_default(self, control, climb=6):
        """往上爬若干层找 LegacyIAccessiblePattern.DoDefaultAction。
        本机合成鼠标被 QQ 拦截，这是唯一能真正触发点击的通道。"""
        node = control
        for _ in range(climb):
            if node is None:
                break
            try:
                pat = node.GetLegacyIAccessiblePattern()
                if pat:
                    pat.DoDefaultAction()
                    return True
            except Exception:
                pass
            try:
                node = node.GetParentControl()
            except Exception:
                break
        return False

    def editor_empty(self):
        for c, _ in self.walk():
            cl = str(self.attr(c, "ClassName") or "")
            if "ExEditor-qq-msg-editor" in cl or "ProseMirror" in cl:
                return "is-empty" in cl
        return False  # 找不到输入框一律判为不可发（保守）

    def type_text(self, text, ms_per_char=120):
        """PostMessage(WM_CHAR) 到 Chrome_RenderWidgetHostHWND，必须先 SetFocus。"""
        ed = None
        for c, _ in self.walk():
            if "ExEditor-qq-msg-editor" in str(self.attr(c, "ClassName") or ""):
                ed = c
                break
        if ed is None:
            return False
        try:
            ed.SetFocus()
        except Exception:
            pass
        u32 = ctypes.windll.user32
        WM_CHAR = 0x0102
        target = self._render_hwnd()
        if not target:
            return False
        for ch in text:
            u32.PostMessageW(target, WM_CHAR, ord(ch), 0)
            time.sleep(ms_per_char / 1000.0)
        return True

    def _render_hwnd(self):
        try:
            return self.win32gui.FindWindowEx(self.hwnd, 0, "Chrome_RenderWidgetHostHWND", None)
        except Exception:
            return None

    def send(self):
        """发送只能靠真实回车（WM_CHAR 13 到渲染窗）。发完必须校验，不信任输入框空否。"""
        u32 = ctypes.windll.user32
        target = self._render_hwnd()
        if not target:
            return False
        u32.PostMessageW(target, 0x0102, 13, 0)
        return True


# ============================================================ 编排层

def exit_code(had_error=False, not_ready=False):
    """退出码判定纯函数：异常或 UIA 未就绪都必须非 0，供编排层识别。"""
    return 1 if (had_error or not_ready) else 0


def probe(adapter):
    info = adapter.setup()
    info["nodes"] = adapter.node_count()
    info["ready"] = info["nodes"] > 30
    info["chat"] = adapter.current_chat()
    info["sessions"] = [s["name"] for s in adapter.sessions()[:8]]
    info["forward_cards"] = [c[1] for c in adapter.forward_cards()[:5]]
    return info


def run_once(adapter, cfg, seen, limiter, sink, at=None, log=print):
    """跑一轮。sink 是回调：sink(kind, dict) 负责落 inbox/outbox/sessions 文件。"""
    t = at or time.time()
    info = adapter.setup()
    nodes = adapter.node_count()
    if nodes <= 30:
        log("[体检不通过] 无障碍树仅", nodes, "个节点，需用 --force-renderer-accessibility 启动 QQ")
        return {"ok": False, "reason": "UIA 未就绪", "nodes": nodes}

    chat_name = adapter.current_chat()
    chat = "群聊" if adapter.is_group() else "私聊"
    if chat_name:
        sink("session", session_record(t, chat_name, chat))

    # 1) 自动点开合并转发卡片：逐层钻，触发客户端把内层媒体下载到 nt_data
    #    同一张卡片本轮只点一次；否则卡片仍留在列表里，会被下一层重复点开。
    opened = 0
    opened_keys = set()
    for depth in range(cfg.get("max_drill_depth", 3)):
        cards = adapter.forward_cards()
        if not cards:
            break
        progressed = False
        batch = 0
        for item in cards:
            if len(item) == 3:
                card, name, key = item
            else:
                card, name = item
                key = (depth, name, id(card))
            if key in opened_keys:
                continue
            if batch >= cfg.get("max_cards_per_round", 6):
                break
            if adapter.do_default(card):
                opened_keys.add(key)
                opened += 1
                progressed = True
                batch += 1
                sink("card", {"ts": t, "name": name, "depth": depth + 1, "session": chat_name})
                time.sleep(cfg.get("card_delay_ms", 700) / 1000.0)
        if not progressed:
            break

    # 2) 读消息，只对被 @ 的做拟稿
    events = []
    for m in adapter.messages(cfg.get("read_limit", 30)):
        ev = dict(m)
        ev.pop("control", None)
        ev.update({"chat": chat, "session": chat_name, "muted": adapter.muted(), "ts": t})
        ok, why = should_reply(ev, cfg, seen, limiter, at=t)
        if ok:
            ev["reason"] = why
            events.append(ev)
            sink("inbox", ev)
            draft = draft_reply(ev, cfg)
            sink("outbox", {"target": chat_name, "chat": chat, "text": draft, "in_reply_to": ev["id"], "ts": t})
            limiter.hit(chat_name or "?", at=t)
            seen.add(ev["id"])
        else:
            ev["reason"] = why
            sink("skip", ev)
    return {"ok": True, "chat": chat, "session": chat_name,
            "cards_opened": opened, "candidates": len(events), "nodes": nodes}


def file_sink(base):
    """把事件写成 jsonl，全部为本地文件，不联网。"""
    paths = {
        "session": os.path.join(base, "sessions.jsonl"),
        "inbox": os.path.join(base, "inbox.jsonl"),
        "outbox": os.path.join(base, "outbox.jsonl"),
        "skip": os.path.join(base, "skipped.jsonl"),
        "card": os.path.join(base, "cards.jsonl"),
    }

    def write(kind, obj):
        p = paths.get(kind)
        if not p:
            return
        os.makedirs(base, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")

    return write


DEFAULT_CFG = {
    "self_names": [],
    "groups": [],
    "private_allow": [],
    "reply_all_groups": False,
    "max_drill_depth": 3,
    "max_cards_per_round": 6,
    "card_delay_ms": 700,
    "read_limit": 30,
}


def main(argv=None):
    ap = argparse.ArgumentParser(description="官方 QQ 保守看守层")
    ap.add_argument("--config", default=r"D:\qq-local-agent\config.json")
    ap.add_argument("--base", default=r"D:\qq-local-agent")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--send", action="store_true", help="明确允许真发；默认只拟稿")
    ap.add_argument("--interval", type=int, default=60, help="循环间隔秒")
    ap.add_argument("--allow-unflagged", action="store_true",
                    help="知情豁免：QQ 未带无障碍开关时仍强行做 UIA（可能引发界面假死）")
    args = ap.parse_args(argv)

    # ★ 2026-11-13 事故门禁：未带 --force-renderer-accessibility 时，
    #   禁止对 QQ 做 UIA 遍历。实测后果：窗口 enabled / 未 hung / 进程 Responding=True，
    #   但界面「能画不能点」，与 11-06 交接单记录的故障完全一致。
    #   媒体归集不依赖本层，日常请走 run.py（已自动降级）。
    if not args.allow_unflagged:
        try:
            from check_env import qq_processes, FLAG
            rows, err = qq_processes()
            if err:
                print("[拒绝] 无法核实 QQ 启动参数（%s），保守起见不碰界面。" % err)
                return 3 if args.probe else 1
            if rows and not any(FLAG in r["cmd"] for r in rows):
                print("[拒绝] 当前 QQ 未带 --force-renderer-accessibility。")
                print("[拒绝] 实测：对未开无障碍的 QQ 做 UIA 遍历会让界面假死")
                print("       （窗口未 hung、进程 Responding=True，但点不动）。")
                print("[拒绝] 本次未向 QQ 发任何消息。媒体归集直接双击 自动收集-开关.cmd 即可。")
                print("[拒绝] 确需强行探测请显式加 --allow-unflagged。")
                return 3 if args.probe else 1
        except Exception as e:
            print("[拒绝] 门禁体检异常，保守起见不碰界面：", e)
            return 3 if args.probe else 1

    cfg = dict(DEFAULT_CFG)
    if os.path.isfile(args.config):
        try:
            with open(args.config, encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception as e:
            print("[警告] 配置读取失败，用默认值:", e)

    adapter = UIAAdapter()

    if args.probe:
        try:
            info = probe(adapter)
            print(json.dumps(info, ensure_ascii=False, indent=2, default=str))
            return 0 if info["ready"] else 3
        except Exception as e:
            print("[体检失败]", e)
            return 3

    sink = file_sink(args.base)
    seen = set()
    limiter = RateLimiter(per_chat=cfg.get("rate_per_chat", 2),
                          per_chat_window=cfg.get("rate_window", 300),
                          per_hour=cfg.get("rate_per_hour", 8))
    print(f"[启动] 模式={'真发' if args.send else '试运行(只拟稿)'} | 配置 {args.config}")
    if args.send:
        print("[警告] 已启用真发。仍会过五道闸；建议只在专用小号上使用。")

    had_error = False
    not_ready = False
    while True:
        try:
            r = run_once(adapter, cfg, seen, limiter, sink, log=print)
            print("[本轮]", json.dumps(r, ensure_ascii=False, default=str))
            if not r.get("ok"):
                not_ready = True  # UIA 未就绪不是异常，但也不能算成功
            if r.get("ok") and args.send and r.get("candidates"):
                # 真发通道：逐条过闸，失败即熔断，不重试
                if adapter.muted() or not adapter.editor_empty():
                    print("[熔断] 禁言或输入框有残稿，本轮不发送")
                else:
                    print("[发送] 需人工确认 outbox 内容后再启用；本版本不自动批量发送")
        except Exception as e:
            had_error = True
            print("[本轮异常]", type(e).__name__, e)
        if args.once:
            break
        time.sleep(args.interval)
    # 失败必须让编排层看见：异常 / UIA 未就绪都返回非 0，杜绝「实际失败报成功」
    return exit_code(had_error, not_ready)


if __name__ == "__main__":
    import procutil as _pu          # 输出编码兜底：会话名带 emoji / 怪字符时不许崩
    _pu.harden_stdio()
    sys.exit(main())
