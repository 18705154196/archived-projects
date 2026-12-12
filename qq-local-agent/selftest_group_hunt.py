# -*- coding: utf-8 -*-
"""group_hunt 纯函数自测：不连 QQ、不加载 UIA、不联网。"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import os
import sys

import group_hunt as G

PASS = 0
FAIL = 0


def check(name, got, want):
    global PASS, FAIL
    if got == want:
        PASS += 1
    else:
        FAIL += 1
        print("  [FAIL] %s: got=%r want=%r" % (name, got, want))


print("== 聊天记录窗口识别 ==")
check("「群聊的聊天记录」命中", G.is_chat_record_window("群聊的聊天记录"), True)
check("「XX的聊天记录」命中", G.is_chat_record_window("某某的聊天记录"), True)
check("「合并转发」命中", G.is_chat_record_window("合并转发"), True)
check("主窗口 QQ 不命中", G.is_chat_record_window("QQ"), False)
check("空标题不命中", G.is_chat_record_window(""), False)
check("None 不崩", G.is_chat_record_window(None), False)

print("== 去重键 ==")
check("正常拼装", G.card_key("群A", "123"), "群A|123")
check("去空白", G.card_key(" 群A ", " 123 "), "群A|123")
check("缺 member 不崩", G.card_key(None, None), "|")

print("== pick_cards 选卡片 ==")
rows = [
    {"id": "3", "group": "群A", "rect": [0, 300, 10, 400]},
    {"id": "1", "group": "群A", "rect": [0, 100, 10, 200]},
    {"id": "2", "group": "群A", "rect": [0, 200, 10, 300]},
]
done = {G.card_key("群A", "1")}
got = G.pick_cards(rows, done, limit=2)
check("已处理跳过 + 按 top 升序 + 限 2 张", [r["id"] for r in got], ["2", "3"])
check("limit 大于总量时全给", len(G.pick_cards(rows, set(), limit=9)), 3)
check("全处理过就返回空", G.pick_cards(rows, {G.card_key("群A", x) for x in "123"},
                                     limit=3), [])
check("空输入不崩", G.pick_cards([], set()), [])
check("rect 缺失也能排（默认 0）", len(G.pick_cards([{"id": "9", "group": "g"}], set(), 1)), 1)

print("== 状态存取 ==")
tmp = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "_selftest_group_state.json")
check("save_state 成功", G.save_state({"done": ["群A|1"]}, tmp), True)
check("load_state 读回", G.load_state(tmp), {"done": ["群A|1"]})
os.remove(tmp)
check("load_state 文件不存在返回空 dict", G.load_state(tmp), {})
check("save_state 目录不存在返回 False",
      G.save_state({}, r"Z:\no_such_dir_9f3\x.json"), False)

print("== rect_of 容错 ==")
check("None 控件返回 []", G.rect_of(None), [])
check("无 BoundingRectangle 返回 []", G.rect_of(object()), [])

print("== 会话标记（归因用） ==")
import json
sess = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "_selftest_sessions.jsonl")
check("mark_session 写入成功", G.mark_session("测试群", "群聊", sess), True)
check("mark_session 追加第二行", G.mark_session("私聊A", "私聊", sess), True)
lines = [json.loads(x) for x in open(sess, encoding="utf-8") if x.strip()]
check("两行都写进去了", len(lines), 2)
check("群名正确", lines[0]["name"], "测试群")
check("会话类型正确", lines[1]["chat"], "私聊")
check("带时间戳", isinstance(lines[0]["ts"], (int, float)), True)
os.remove(sess)

# --- 新增开关是否真的进了命令行（只读 --help，不触发任何界面动作） ---
import subprocess
_help = subprocess.run([sys.executable, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "group_hunt.py"), "--help"],
    capture_output=True, text=True, encoding="utf-8", errors="replace")
_txt = (_help.stdout or "") + (_help.stderr or "")
check("--no-early-stop 出现在参数表", "--no-early-stop" in _txt, True)
check("--card-max-videos 出现在参数表", "--card-max-videos" in _txt, True)
check("--max-age-days 出现在参数表", "--max-age-days" in _txt, True)
check("--include-dead 出现在参数表", "--include-dead" in _txt, True)

# ★ 回归（2026-11-21 16:47 实跑踩到）：本文件里有个局部函数就叫 guard()，
#   裸 `import guard` 被它覆盖 → 运行时 'function' object has no attribute
#   'session_is_live'，hunt 每轮返回 1。必须用别名导入、且不要裸写 guard.xxx。
_gh_src = open(os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "group_hunt.py"), encoding="utf-8").read()
check("guard 模块用别名导入（防被 def guard() 覆盖）",
      "import guard as _live" in _gh_src, True)
check("不裸用 guard.session_is_live 调用",
      "guard.session_is_live(" in _gh_src, False)
check("确实调用了 _live.session_is_live", "_live.session_is_live" in _gh_src, True)

print("selftest_group_hunt: %d passed, %d failed" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
