# -*- coding: utf-8 -*-
"""thread_expand 离线自测：用假 UIA 树验证逐层展开，不碰真实 QQ、不联网。

覆盖：
  * 卡片识别 / 预览噪声清洗 / txt 格式
  * 三层嵌套展开（对应 15:55 那张「群聊的聊天记录 → [聊天记录] → [聊天记录]」）
  * 深度上限、单轮卡片上限
  * 跨轮去重（同一批消息不会每轮重复追加）
  * 卡片点不开时保留预览兜底
  * 每个点开的窗口都被关掉（不泄漏窗口）
"""
import io
import os
import shutil
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import thread_expand as T  # noqa: E402

PASS, FAIL = 0, []


def check(name, got, want=""):
    global PASS
    if got == want:
        PASS += 1
        print("  PASS  %s" % name)
    else:
        FAIL.append(name)
        print("  FAIL  %s  得到 %r 期望 %r" % (name, got, want))


ROOT_DIR = os.path.join(BASE, "_selftest_tmp_thread")


def msg(mid, sender, text):
    return {"id": mid, "sender": sender, "text": text, "when": "2026/11/16 15:55"}


def card(mid, preview):
    return {"id": mid, "sender": "", "text": preview, "when": "2026/11/16 15:55"}


# 三层结构：外层卡片 → 内层卡片 → 第三层消息
PREVIEW = "群聊的聊天记录 QQ用户: 太黄青色预警‼️ QQ用户: [视频] 查看8条转发消息"
TREE = {
    "root": [
        msg("m1", "张三", "看这个 https://a.example/1 提取码 abcd"),
        card("m2", PREVIEW),
        msg("m3", "赵六", "普通消息，没有链接"),
    ],
    "m2": [
        msg("m2c1", "李四", "https://pan.baidu.com/s/xyz 密码 1234"),
        card("m2c2", "群聊的聊天记录 QQ用户: [聊天记录] 查看3条转发消息"),
    ],
    "m2c2": [
        msg("m2c2c1", "王五", "https://b.example/x 解压码 zzzz"),
    ],
}

opened, closed = [], []


def read_items(node):
    return TREE.get(node or "root", [])


def open_card(item):
    opened.append(item["id"])
    nxt = "m2" if item["id"] == "m2" else ("m2c2" if item["id"] == "m2c2" else None)
    return nxt


def close_win(node):
    closed.append(node)


print("== 第 1 组：纯函数 ==")
check("卡片预览被识别", T.is_card(PREVIEW), True)
check("普通消息不算卡片", T.is_card("看这个 https://a.example/1"), False)
check("预览噪声被清掉",
      T.clean_text(PREVIEW), "QQ用户: 太黄青色预警‼️ QQ用户: [视频]")
check("正文原样保留",
      T.clean_text("https://a.example/1\n提取码 abcd"),
      "https://a.example/1\n提取码 abcd")
check("时间从正文里挑出", T.pick_time(["2026/11/16 15:55 说的"]), "2026/11/16 15:55")
check("横杠日期统一成斜杠", T.pick_time(["2026-11-16 15:55"]), "2026/11/16 15:55")
check("挑不到时间用兜底", T.pick_time(["没有时间"], "2026/01/01 00:00"), "2026/01/01 00:00")
import datetime as _dt  # noqa: E402
_NOW = _dt.datetime(2026, 11, 16, 17, 40)
check("「昨天」按天回退", T.resolve_when("昨天 15:28", _NOW), "2026/11/15 15:28")
check("「前天」回退两天", T.resolve_when("前天 09:05", _NOW), "2026/11/14 09:05")
check("今天已过的时分不改日期", T.resolve_when("16:30", _NOW), "2026/11/16 16:30")
check("晚于此刻的时分算昨天", T.resolve_when("23:50", _NOW), "2026/11/15 23:50")
check("txt 块首行是【QQ】元数据", T.block("张三", "2026/11/16 15:55", "hi").splitlines()[0],
      "【QQ】张三 2026/11/16 15:55")
check("嵌套层标出 L2", T.block("王五", "t", "x", 2).splitlines()[0], "【QQ】王五(L2) t")
check("会话名里的斜杠被替换", T.safe_name("群聊/a\\b:c"), "群聊_a_b_c")

print("\n== 第 2 组：三层展开 ==")
st = {}
res = T.expand_tree(read_items, open_card, close_win, "root", chat="测试群",
                    max_depth=3, max_cards=20, state=st, log=lambda *a: None)
texts = [r["text"] for r in res["rows"]]
depths = {r["key"].rsplit("|", 1)[-1]: r["depth"] for r in res["rows"]}
check("收录条数（m1 + m2 内 1 条 + m2c2 内 1 条 + 普通 m3）", len(res["rows"]), 4)
check("第二层消息 depth=1", depths.get("m2c1"), 1)
check("第三层消息 depth=2", depths.get("m2c2c1"), 2)
check("第三层的解压码被收到", any("zzzz" in t for t in texts), True)
check("第二层的网盘链接被收到", any("pan.baidu.com" in t for t in texts), True)
check("点开 2 张卡片", res["opened"], 2)
check("每个点开的窗口都关了", len(closed), 2)
check("封面预览没进正文（卡片本身不入 rows）", any("[视频]" in t for t in texts), False)

print("\n== 第 3 组：跨轮去重 ==")
opened.clear()
res2 = T.expand_tree(read_items, open_card, close_win, "root", chat="测试群",
                     max_depth=3, max_cards=20, state=st, log=lambda *a: None)
check("第二轮不再收录任何内容", len(res2["rows"]), 0)
check("第二轮不再点卡片", res2["opened"], 0)
check("第二轮全部计入跳过", res2["skipped"] > 0, True)

print("\n== 第 4 组：深度上限 ==")
st2 = {}
res3 = T.expand_tree(read_items, open_card, close_win, "root", chat="测试群",
                     max_depth=1, max_cards=20, state=st2, log=lambda *a: None)
check("深度 1 时第三层不展开", any("zzzz" in r["text"] for r in res3["rows"]), False)
check("深度 1 时第二层还在", any("pan.baidu.com" in r["text"] for r in res3["rows"]), True)

print("\n== 第 5 组：卡片点不开时保留预览 ==")
st3 = {}


def open_fail(item):
    return None


res4 = T.expand_tree(read_items, open_fail, close_win, "root", chat="测试群",
                     max_depth=3, max_cards=20, state=st3, log=lambda *a: None)
check("点不开记一次失败", res4["failed"] >= 1, True)
check("点不开也留下预览兜底",
      any("卡片未展开" in r["text"] for r in res4["rows"]), True)
check("失败时没点开任何窗口", res4["opened"], 0)

print("\n== 第 6 组：单轮卡片上限 ==")
st4 = {}
res5 = T.expand_tree(read_items, open_card, close_win, "root", chat="测试群",
                     max_depth=3, max_cards=1, state=st4, log=lambda *a: None)
check("上限 1 时只点 1 张", res5["opened"], 1)
check("被上限挡掉的计入跳过", res5["skipped"], 1)

print("\n== 第 7 组：落盘格式与管道对接 ==")
if os.path.isdir(ROOT_DIR):
    shutil.rmtree(ROOT_DIR, ignore_errors=True)
p = T.out_path("群聊/测试 群", day="2026-11-16", out_dir=ROOT_DIR)
check("文件名去掉非法字符", os.path.basename(p), "群聊_测试 群__2026-11-16.txt")
blocks = [T.block("张三", "2026/11/16 15:55", "https://a.example/1 提取码 abcd")]
T.append_blocks(p, blocks, log=lambda *a: None)
T.append_blocks(p, blocks, log=lambda *a: None)
raw = io.open(p, encoding="utf-8").read()
check("追加两次后是两段", raw.count("【QQ】"), 2)
check("首行是【QQ】元数据（管道靠它切分）", raw.splitlines()[0], "【QQ】张三 2026/11/16 15:55")
check("链接完整保留", "https://a.example/1" in raw, True)
check("文件是 UTF-8 无 BOM", raw.encode("utf-8")[:3] != b"\xef\xbb\xbf", True)

shutil.rmtree(ROOT_DIR, ignore_errors=True)

# ------------------------------------------------------------------ 第 8 组
print("\n== 第 8 组：深度翻页循环（2026-11-19 分级抓取） ==")


def _mk_page(first_mid, n, top):
    """造一页消息 + 一个 top 值。"""
    items = [msg("%d" % (first_mid + i), "甲", "第%d条 https://e.example/%d" % (i, first_mid + i))
             for i in range(n)]
    return items, top


# 模拟 3 页：每翻一页 top 上移 500，第 4 次翻不动
_state = {}
_pages = {
    0: _mk_page(100, 2, 1000),
    1: _mk_page(200, 2, 500),
    2: _mk_page(300, 2, 0),
    3: _mk_page(300, 2, 0),   # 翻不动
}
_cursor = {"i": 0}


def _read(node):
    return _pages.get(_cursor["i"], ([], None))[0]


def _open(item):
    return None            # 都点不开，走预览兜底路径


def _close(node):
    pass


def _page_up():
    _cursor["i"] += 1
    return True


def _get_top():
    return _pages.get(_cursor["i"], ([], None))[1]


res = T.deep_expand_loop(_read, _open, _close, root=None, chat="测试群",
                         page_up=_page_up, get_top=_get_top, pages=10,
                         max_depth=1, max_cards=5, state=_state,
                         log=lambda *a: None)
check("深度循环收录了前 3 页全部消息（2×3）", len(res["rows"]), 6)
check("翻不动即停（只翻 3 页，第 4 页 top 相同）", res["pages"], 3)
check("普通消息不算卡片失败", res["failed"], 0)
check("跨页去重账本覆盖 6 条", len(_state.get("done") or []), 6)

# 页数上限：正常翻动但只允许 2 页
_cursor2 = {"i": 0}
_pages2 = {0: _mk_page(500, 1, 900), 1: _mk_page(600, 1, 400),
           2: _mk_page(700, 1, -100), 3: _mk_page(800, 1, -600)}
res2 = T.deep_expand_loop(lambda n: _pages2.get(_cursor2["i"], ([], None))[0],
                          _open, _close, root=None, chat="测试群",
                          page_up=lambda: (_cursor2.__setitem__("i", _cursor2["i"] + 1), True)[1],
                          get_top=lambda: _pages2.get(_cursor2["i"], ([], None))[1],
                          pages=2, max_depth=1, max_cards=5, state={},
                          log=lambda *a: None)
check("页数上限生效（pages=2）", res2["pages"], 2)
check("只读到 2 页内容", len(res2["rows"]), 2)

# 无翻页能力 → 退化单页，不报错
res3 = T.deep_expand_loop(lambda n: _mk_page(900, 2, 100)[0], _open, _close,
                          root=None, chat="测试群", page_up=None, get_top=None,
                          pages=10, max_depth=1, max_cards=5, state={},
                          log=lambda *a: None)
check("无翻页能力退化为单页", res3["pages"], 0)
check("单页也收到消息", len(res3["rows"]), 2)

# page_up 发不出去（返回 False）→ 立即停
res4 = T.deep_expand_loop(lambda n: _mk_page(1000, 1, 100)[0], _open, _close,
                          root=None, chat="测试群",
                          page_up=lambda: False,
                          get_top=lambda: 100,
                          pages=5, max_depth=1, max_cards=5, state={},
                          log=lambda *a: None)
check("page_up 失败只跑一页", res4["pages"], 1)
check("page_up 失败仍保留首屏内容", len(res4["rows"]), 1)

# 卡片页：卡片点不开 → 记失败 + 保留预览兜底（不丢内容）
_card_tree = {"root": [card(2000, "群聊的聊天记录 QQ用户: 说明 查看3条转发消息")]}
_res5 = T.deep_expand_loop(lambda n: _card_tree.get("root"), _open, _close,
                           root=None, chat="测试群",
                           page_up=lambda: False, get_top=lambda: 1,
                           pages=3, max_depth=1, max_cards=5, state={},
                           log=lambda *a: None)
check("卡片点不开记 1 次失败", _res5["failed"], 1)
check("卡片点不开仍留预览兜底", len(_res5["rows"]), 1)

# 焦点兜底：第 1 页翻不动 → refocus 后重试成功
_focus = {"ok": False, "top": 500}


def _pu():
    if not _focus["ok"]:
        return True          # 发了但没效果
    _focus["top"] -= 400     # 有焦点后才真的翻动
    return True


def _refocus():
    _focus["ok"] = True
    return True


_c6 = {"i": 0}
_res6 = T.deep_expand_loop(lambda n: _mk_page(3000 + _c6["i"] * 10, 1, _focus["top"])[0],
                           _open, _close, root=None, chat="测试群",
                           page_up=_pu, get_top=lambda: _focus["top"],
                           refocus=_refocus, pages=3, max_depth=1,
                           max_cards=5, state={}, log=lambda *a: None)
check("refocus 后重试生效（翻动成功）", _res6["pages"] >= 1, True)
check("refocus 后被调用", _focus["ok"], True)

# 焦点兜底失败：refocus 也翻不动 → 停在第 1 页
_focus2 = {"top": 500}
_res7 = T.deep_expand_loop(lambda n: _mk_page(4000, 1, _focus2["top"])[0],
                           _open, _close, root=None, chat="测试群",
                           page_up=lambda: True,
                           get_top=lambda: _focus2["top"],
                           refocus=lambda: True, pages=5, max_depth=1,
                           max_cards=5, state={}, log=lambda *a: None)
check("refocus 仍翻不动就停在 1 页", _res7["pages"], 1)

print("\n结果：%d/%d 通过" % (PASS, PASS + len(FAIL)))
sys.exit(0 if not FAIL else 1)
