# -*- coding: utf-8 -*-
"""watch_ui 离线自测：模拟 UIA 适配器，不连 QQ、不弹窗、不发消息。"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import json
import os
import sys

import watch_ui as W

PASS = 0
FAIL = 0


def eq(name, got, want, extra=""):
    global PASS, FAIL
    if got == want:
        PASS += 1
    else:
        FAIL += 1
        print(f"  [FAIL] {name}: got={got!r} want={want!r} {extra}")


def true(name, cond, extra=""):
    eq(name, bool(cond), True, extra)


class FakeCtrl:
    def __init__(self, name="", cls="", aid=""):
        self.Name = name
        self.ClassName = cls
        self.AutomationId = aid
        self.children = []
        self.did = False

    def GetChildren(self):
        return self.children

    def GetLegacyIAccessiblePattern(self):
        return self

    def DoDefaultAction(self):
        self.did = True

    def GetParentControl(self):
        return None

    @property
    def BoundingRectangle(self):
        return type("R", (), {"top": 0, "left": 0})()


class FakeAdapter:
    """可编排的假 UIA：控制节点数、会话、消息、卡片、禁言等。"""

    def __init__(self, nodes=575, chat="秋名山", group=True, muted=False,
                 cards=None, messages=None, editor_empty=True, spawn_on_click=None):
        self.nodes = nodes
        self.chat = chat
        self.group = group
        self._muted = muted
        self.cards = cards if cards is not None else []       # 主窗口卡片
        self.extra = []                                       # 弹出窗口里的内层卡片
        self.spawn_on_click = spawn_on_click or []            # 点开后模拟弹出的内层卡片
        self.messages_data = messages if messages is not None else []
        self._editor_empty = editor_empty
        self.opened = []
        self.sends = []
        self.typed = []

    def setup(self):
        return {"hwnd": 1, "area": 613440, "visible": True}

    def node_count(self, limit=400, max_depth=7):
        return self.nodes

    def current_chat(self):
        return self.chat

    def is_group(self):
        return self.group

    def sessions(self):
        return [{"name": self.chat, "texts": [self.chat], "pos": (0, 0), "control": FakeCtrl()}]

    def muted(self):
        return self._muted

    def editor_empty(self):
        return self._editor_empty

    def messages(self, limit=30):
        return list(self.messages_data[-limit:])

    def forward_cards(self):
        # 三元组 (控件, 名称, 稳定标识)，与真实适配器一致
        # 主窗口 index=0，弹出的聊天记录窗口 index=1
        out = [(c, c.Name, (0, id(c))) for c in self.cards]
        out += [(c, c.Name, (1, id(c))) for c in self.extra]
        return out

    def do_default(self, control, climb=6):
        control.did = True
        self.opened.append(control.Name)
        if self.spawn_on_click:
            self.extra.append(self.spawn_on_click.pop(0))
        return True

    def type_text(self, text, ms_per_char=120):
        self.typed.append(text)
        return True

    def send(self):
        self.sends.append(1)
        return True


def collector():
    rows = {}

    def sink(kind, obj):
        rows.setdefault(kind, []).append(obj)
    return rows, sink


def msg(mid, text, sender="群友A", self_=False):
    return {"id": mid, "text": text, "sender": sender, "self": self_}


CFG = {"self_names": ["大肥鱼"], "groups": ["秋名山"], "private_allow": [],
       "reply_all_groups": False, "max_drill_depth": 3, "max_cards_per_round": 6,
       "card_delay_ms": 0, "read_limit": 30}

print("== 第 1 组：转发卡片识别 ==")
true("查看16条转发消息", W.is_forward_card("查看16条转发消息"))
true("群聊的聊天记录", W.is_forward_card("群聊的聊天记录"))
true("XX的聊天记录", W.is_forward_card("小明的聊天记录"))
true("合并转发", W.is_forward_card("合并转发消息"))
eq("普通文本不误判", W.is_forward_card("今天天气不错"), False)
eq("空值", W.is_forward_card(None), False)

print("== 第 2 组：@ 判定 ==")
true("点名 @大肥鱼", W.is_mention("@大肥鱼 在吗", ["大肥鱼"]))
true("未配置昵称时任意点名", W.is_mention("@张三 在吗", []))
eq("@全体成员不算点名", W.is_mention("@全体成员 开会", ["大肥鱼"]), False)
eq("没 @ 不算", W.is_mention("今天天气不错", ["大肥鱼"]), False)
eq("只 @别人不算", W.is_mention("@张三 你好", ["大肥鱼"]), False)
eq("空文本", W.is_mention("", ["大肥鱼"]), False)
true("名片包含匹配", W.is_mention("@大肥鱼(管理员) 在吗", ["大肥鱼"]))

print("== 第 3 组：限速器 ==")
now = [1000.0]
rl = W.RateLimiter(per_chat=2, per_chat_window=300, per_hour=8, now=lambda: now[0])
eq("首次允许", rl.check("A"), (True, "允许"))
rl.hit("A")
eq("第二次允许", rl.check("A"), (True, "允许"))
rl.hit("A")
eq("第三次拒绝", rl.check("A"), (False, "单会话限速"))
eq("别群不受影响", rl.check("B"), (True, "允许"))
now[0] += 301
eq("过窗口恢复", rl.check("A"), (True, "允许"))
rl2 = W.RateLimiter(per_chat=99, per_hour=2, now=lambda: now[0])
rl2.hit("A"); rl2.hit("A")
eq("全局小时限速", rl2.check("A"), (False, "全局小时限速"))

print("== 第 4 组：should_reply 全闸门 ==")
def sr(ev, cfg=None, seen=None, rl=None):
    rl = rl or W.RateLimiter(now=lambda: 1000.0)
    return W.should_reply(ev, cfg or CFG, seen or set(), rl, at=1000.0)

base = {"id": "m1", "text": "@大肥鱼 在吗", "sender": "群友A", "self": False,
        "chat": "群聊", "session": "秋名山", "muted": False}
eq("被@通过", sr(base)[0], True)
eq("未@拒绝", sr(dict(base, text="大家好"))[0], False)
eq("自己发的拒绝", sr(dict(base, self=True))[0], False)
eq("禁言拒绝", sr(dict(base, muted=True))[0], False)
eq("重复消息拒绝", sr(base, seen={"m1"})[0], False)
eq("群白名单外拒绝", sr(dict(base, session="别的群"))[0], False)
eq("非会话拒绝", sr(dict(base, chat="通知"))[0], False)
eq("私聊白名单外拒绝", sr(dict(base, chat="私聊", sender="陌生人"))[0], False)
eq("私聊白名单内通过", sr(dict(base, chat="私聊", sender="熟人"),
                     cfg=dict(CFG, private_allow=["熟人"]))[0], True)
eq("reply_all 放开@", sr(dict(base, text="随便聊聊"),
                        cfg=dict(CFG, reply_all_groups=True))[0], True)

print("== 第 5 组：辅助纯函数 ==")
eq("未读数解析", W.parse_unread("消息 12条未读"), 12)
eq("无未读", W.parse_unread("消息"), 0)
eq("空值", W.parse_unread(None), 0)
eq("会话记录结构", W.session_record(1000, "秋名山", "群聊"),
   {"ts": 1000, "name": "秋名山", "chat": "群聊"})
d = W.draft_reply({"sender": "群友A", "text": "@大肥鱼 " + "长" * 200}, CFG)
true("拟稿含发送者", "群友A" in d)
true("拟稿剥离@", "@大肥鱼" not in d)
true("拟稿截断", len(d) < 160)
eq("空文本拟稿不崩", "朋友" in W.draft_reply({"sender": "", "text": ""}, CFG), True)

print("== 第 6 组：UIA 未就绪时安全退出 ==")
ad = FakeAdapter(nodes=7)
rows, sink = collector()
r = W.run_once(ad, CFG, set(), W.RateLimiter(now=lambda: 1000.0), sink, at=1000.0, log=lambda *a: None)
eq("未就绪返回 ok=False", r["ok"], False)
eq("未就绪原因", r["reason"], "UIA 未就绪")
eq("未就绪不点任何卡片", ad.opened, [])
eq("未就绪不产生 inbox", len(rows.get("inbox", [])), 0)
eq("未就绪不产生 outbox", len(rows.get("outbox", [])), 0)

print("== 第 7 组：正常一轮（点卡片 + @ 才拟稿）==")
cards = [FakeCtrl("查看16条转发消息"), FakeCtrl("群聊的聊天记录")]
msgs = [msg("m1", "普通闲聊"), msg("m2", "@大肥鱼 帮我把刚才的转发存一下"),
        msg("m3", "@别人 你好"), msg("m4", "我自己发的", self_=True)]
ad = FakeAdapter(nodes=575, cards=cards, messages=msgs)
rows, sink = collector()
rl = W.RateLimiter(now=lambda: 1000.0)
r = W.run_once(ad, CFG, set(), rl, sink, at=1000.0, log=lambda *a: None)
eq("本轮成功", r["ok"], True)
eq("会话判定为群聊", r["chat"], "群聊")
eq("卡片被点开", len(ad.opened), 2)
true("写了会话标记", len(rows.get("session", [])) == 1)
eq("会话标记名", rows["session"][0]["name"], "秋名山")
eq("只有 1 条候选", len(rows.get("inbox", [])), 1)
eq("候选是 m2", rows["inbox"][0]["id"], "m2")
eq("拟稿 1 条", len(rows.get("outbox", [])), 1)
eq("拟稿指向正确会话", rows["outbox"][0]["target"], "秋名山")
eq("跳过 3 条", len(rows.get("skip", [])), 3)
eq("卡片记录 2 条", len(rows.get("card", [])), 2)
eq("全程零真发", ad.sends, [])
eq("全程零打字", ad.typed, [])

print("== 第 8 组：禁言 / 白名单 / 重复 / 限速 在编排层生效 ==")
ad = FakeAdapter(nodes=575, muted=True, messages=[msg("n1", "@大肥鱼 在吗")])
rows, sink = collector()
r = W.run_once(ad, CFG, set(), W.RateLimiter(now=lambda: 1000.0), sink, at=1000.0, log=lambda *a: None)
eq("禁言时零候选", r["candidates"], 0)
eq("禁言时零拟稿", len(rows.get("outbox", [])), 0)

ad = FakeAdapter(nodes=575, chat="陌生群", messages=[msg("n2", "@大肥鱼 在吗")])
rows, sink = collector()
r = W.run_once(ad, CFG, set(), W.RateLimiter(now=lambda: 1000.0), sink, at=1000.0, log=lambda *a: None)
eq("白名单外零候选", r["candidates"], 0)

ad = FakeAdapter(nodes=575, messages=[msg("n3", "@大肥鱼 在吗")])
rows, sink = collector()
seen = {"n3"}
r = W.run_once(ad, CFG, seen, W.RateLimiter(now=lambda: 1000.0), sink, at=1000.0, log=lambda *a: None)
eq("已见消息不再拟稿", r["candidates"], 0)

ad = FakeAdapter(nodes=575, messages=[msg(f"k{i}", f"@大肥鱼 第{i}条") for i in range(5)])
rows, sink = collector()
rl = W.RateLimiter(per_chat=2, per_hour=99, now=lambda: 1000.0)
r = W.run_once(ad, CFG, set(), rl, sink, at=1000.0, log=lambda *a: None)
eq("单轮限速截断到 2 条", r["candidates"], 2)
eq("拟稿也只有 2 条", len(rows.get("outbox", [])), 2)

print("== 第 9 组：私聊与卡片上限 ==")
ad = FakeAdapter(nodes=575, group=False, chat="好友A",
                 messages=[msg("p1", "在吗", sender="好友A")])
rows, sink = collector()
cfg2 = dict(CFG, private_allow=["好友A"])
r = W.run_once(ad, cfg2, set(), W.RateLimiter(now=lambda: 1000.0), sink, at=1000.0, log=lambda *a: None)
eq("私聊判定", r["chat"], "私聊")
eq("私聊白名单内出候选", r["candidates"], 1)
eq("私聊会话标记", rows["session"][0]["chat"], "私聊")

many = [FakeCtrl(f"查看{i}条转发消息") for i in range(12)]
ad = FakeAdapter(nodes=575, cards=many, messages=[])
rows, sink = collector()
cfg3 = dict(CFG, max_cards_per_round=3, max_drill_depth=1)
r = W.run_once(ad, cfg3, set(), W.RateLimiter(now=lambda: 1000.0), sink, at=1000.0, log=lambda *a: None)
eq("单轮卡片数有上限", r["cards_opened"], 3)

print("== 第 9b 组：独立窗口里的内层卡片能被逐层钻取 ==")
outer = FakeCtrl("查看16条转发消息")
inner = FakeCtrl("群聊的聊天记录")
inner2 = FakeCtrl("查看8条转发消息")
ad = FakeAdapter(nodes=575, cards=[outer], messages=[],
                 spawn_on_click=[inner, inner2])
rows, sink = collector()
r = W.run_once(ad, CFG, set(), W.RateLimiter(now=lambda: 1000.0), sink,
               at=1000.0, log=lambda *a: None)
eq("三层共点开 3 张卡片", r["cards_opened"], 3)
eq("点开顺序是外->内", ad.opened, ["查看16条转发消息", "群聊的聊天记录", "查看8条转发消息"])
eq("卡片记录带层级", [x["depth"] for x in rows["card"]], [1, 2, 3])
eq("外层卡未被重复点", ad.opened.count("查看16条转发消息"), 1)

print("== 第 9c 组：退出码不产生假阳性 ==")
eq("正常成功返回 0", W.exit_code(False, False), 0)
eq("UIA 未就绪返回 1", W.exit_code(False, True), 1)
eq("异常返回 1", W.exit_code(True, False), 1)
eq("两者都有的返回 1", W.exit_code(True, True), 1)

print("== 第 10 组：sessions.jsonl 与 media_sink 归因联通 ==")
import tempfile
import media_sink as M
tmp = os.path.join(tempfile.gettempdir(), "_qqla_selftest_watch")
os.makedirs(tmp, exist_ok=True)
sp = os.path.join(tmp, "sessions.jsonl")
with open(sp, "w", encoding="utf-8") as f:
    f.write(json.dumps({"ts": 990, "name": "秋名山", "chat": "群聊"}, ensure_ascii=False) + "\n")
ss = M.load_sessions(sp)
eq("会话标记可读", len(ss), 1)
eq("归因到群聊", M.attribute(1000, ss, 300)[0], "群聊_秋名山")
eq("超出窗口不归因", M.attribute(2000, ss, 300)[0], "未归因")

print(f"\n结果：{PASS}/{PASS + FAIL} 通过")
sys.exit(0 if FAIL == 0 else 1)
