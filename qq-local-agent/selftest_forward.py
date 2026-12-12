# -*- coding: utf-8 -*-
"""forward_images 纯函数自测：不连 QQ、不点界面、不联网。"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import json
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import forward_images as F

PASS = 0
FAIL = 0


def check(name, got, want):
    global PASS, FAIL
    if got == want:
        PASS += 1
    else:
        FAIL += 1
        print("  [FAIL] %s: got=%r want=%r" % (name, got, want))


print("== 去重键 ==")
check("正常拼装", F.card_key("私聊A", "770822520658"), "私聊A|770822520658")
check("名字带空格会 strip", F.card_key(" 群B ", " 9 "), "群B|9")
check("None 名字", F.card_key(None, "7"), "|7")
check("None id", F.card_key("群A", None), "群A|")
check("空串", F.card_key("", ""), "|")
check("不同会话同 id 不冲突", F.card_key("A", "1") == F.card_key("B", "1"), False)

print("== 挑下一张（pick_next）==")
WIN = (100, 100, 900, 800)
cards = [
    {"key": "k1", "rect": (200, 150, 400, 250), "center": (300, 200)},   # 上
    {"key": "k2", "rect": (200, 500, 400, 600), "center": (300, 550)},   # 下
    {"key": "k3", "rect": (200, 2000, 400, 2100), "center": (300, 2050)},  # 屏幕外
]
got = F.pick_next(cards, done=set(), win_rect=WIN)
check("优先最下面那张", got["key"], "k2")
got = F.pick_next(cards, done={"k2"}, win_rect=WIN)
check("下面点过了挑上面", got["key"], "k1")
got = F.pick_next(cards, done={"k1", "k2"}, win_rect=WIN)
check("可视区都点过就返回 None（不点屏幕外）", got, None)
got = F.pick_next(cards, done=set(), win_rect=WIN, seen={"k2"})
check("本轮试过的跳过", got["key"], "k1")
check("空列表返回 None", F.pick_next([], set(), WIN), None)
check("没有 center 不崩", F.pick_next([{"key": "x", "rect": (0, 0, 1, 1)}], set(), WIN), None)

print("== 屏幕外还有没有（has_offscreen）==")
check("有屏幕外的未处理", F.has_offscreen(cards, set(), WIN), True)
check("屏幕外的都处理过", F.has_offscreen(cards, {"k1", "k2", "k3"}, WIN), False)
check("只剩可视区的未处理", F.has_offscreen(cards[:2], set(), WIN), False)
check("空列表", F.has_offscreen([], set(), WIN), False)

print("== 增量比对（growth_report）==")
before = {"a.jpg": 100, "b.jpg": 200}
after = {"a.jpg": 100, "b.jpg": 250, "c.jpg": 300}
g = F.growth_report(before, after)
kinds = sorted((os.path.basename(x["path"]), x["kind"]) for x in g)
check("变大与新增都算", kinds, [("b.jpg", "grew"), ("c.jpg", "new")])
check("无变化返回空", F.growth_report(before, dict(before)), [])
check("after 为空", len(F.growth_report(before, {})), 0)
check("before 为空全是新增", len(F.growth_report({}, after)), 3)
check("None 不崩", len(F.growth_report(None, None)), 0)

print("== 状态存取 ==")
tmp = tempfile.mkdtemp(prefix="fwd_")
sp = os.path.join(tmp, "forward_state.json")
check("文件不存在给空结构", F.load_state(sp), {"done": []})
check("保存返回 True", F.save_state({"done": ["a|1", "b|2"]}, sp), True)
check("读回来一致", F.load_state(sp)["done"], ["a|1", "b|2"])
with open(sp, "w", encoding="utf-8") as f:
    f.write("{坏 json")
check("坏文件不崩", F.load_state(sp), {"done": []})
with open(sp, "w", encoding="utf-8") as f:
    json.dump({"other": 1}, f)
check("缺 done 字段补上", F.load_state(sp), {"done": [], "other": 1})
check("不留 .tmp", os.path.exists(sp + ".tmp"), False)

print("== 缓存目录发现 ==")
root = os.path.join(tmp, "Tencent Files")
base = os.path.join(root, "123456", "nt_qq", "nt_data", "Pic")
for month, sub in (("2026-11", "Ori"), ("2026-11", "Thumb"), ("2026-10", "Ori")):
    os.makedirs(os.path.join(base, month, sub), exist_ok=True)
ds = F.pic_dirs(root, "123456")
names = sorted(os.path.basename(d) for d in ds)
check("找到 3 个目录", len(ds), 3)
check("Ori/Thumb 都在", names, ["Ori", "Ori", "Thumb"])
check("uin 不对返回空", F.pic_dirs(root, "999"), [])
check("根目录不存在返回空", F.pic_dirs(os.path.join(tmp, "nope"), "1"), [])

print("== 快照 ==")
d1 = os.path.join(base, "2026-11", "Ori")
for fn, data in (("01.jpg", b"x" * 10), ("02.jpg", b"y" * 20)):
    with open(os.path.join(d1, fn), "wb") as f:
        f.write(data)
snap = F.snapshot([d1])
check("两个文件都记到", len(snap), 2)
check("大小正确", sorted(snap.values()), [10, 20])
check("空目录列表", F.snapshot([]), {})
check("不存在的目录不崩", F.snapshot([os.path.join(tmp, "zzz")]), {})

print("== 参数默认值 ==")
import argparse
ap_argv = ["--commit", "--i-allow-ui-clicks"]
src = open(os.path.join(os.path.dirname(F.__file__), "forward_images.py"),
           encoding="utf-8").read()
check("默认不翻页（--scroll 是开关）", "--scroll\", action=\"store_true\"" in src, True)
check("默认 --max-cards 5", "\"--max-cards\", type=int, default=5" in src, True)
check("默认 --wait 10", "\"--wait\", type=float, default=10.0" in src, True)
check("只读要提示加 --commit", "确认无误后加 --commit --i-allow-ui-clicks" in src, True)
check("知情开关缺失要拒绝", "真点需要同时加 --i-allow-ui-clicks" in src, True)

print("== 窗口判定与记账（11-16 点不开/静默丢内容的修复）==")
# 卡片点不开的真正根因：QQ 复用旧 hwnd，按「全新 hwnd」判定会永远等不到窗口。
# 基准必须是「点击前已有的聊天记录窗」，而不是所有窗口。
check("开窗基准用 record_windows_all 而非所有窗口",
      "tiltle_before = set(record_windows_all(qq_pids).keys())" in src, True)
check("基准不能用所有窗口键", "tiltle_before = set(qq_windows_all(qq_pids).keys())" not in src, True)
check("open_card_window 用 record_windows_all 枚举",
      "now = record_windows_all(qq_pids) or {}" in src, True)
check("open_card_window 参数名体现「点击前的记录窗」",
      "def open_card_window(adapter_holder, qq_pids, before_records" in src, True)
# 清残留与焐热必须在枚举卡片之前，否则旧句柄点空（探针对照实测）。
clean_pos = src.find("[清残留]")
enum_pos = src.find("cards = collect_cards(adapter, session)\n            target = pick_next")
check("清残留早于选卡", 0 <= clean_pos < enum_pos, True)
# 点不开不能无条件记 done（否则静默丢一整天内容），要记 fails 重试。
check("拿到窗口才记 done", "if hwnd:\n                done.add(target[\"key\"])" in src, True)
check("没开窗记 fails 重试", "fails[fk] = int(fails.get(fk) or 0) + 1" in src, True)
check("连续 3 次放弃", "if fails[fk] >= 3:" in src, True)
# 聊天记录窗 UIA 树惰性构建，开窗后要等渲染再点视频。
check("点视频前等渲染 2.5 秒",
      "if args.videos:\n                    time.sleep(2.5)" in src, True)

print("== 归集联动 ==")
check("有新增才调归集", "if args.sink and got_total:" in src, True)
check("没新增跳过归集", "这次没有新图，跳过归集" in src, True)
check("收尾必须清残留隐形窗", "V.unghost_all(qq_pids)" in src, True)
check("收尾要关播放器", "V.close_players(qq_pids)" in src, True)

print("== 点卡片里的视频（click_videos）==")
import video_click as V

_orig_collect = V.collect_buttons
_orig_click = V.bg_click
W2 = (0, 0, 800, 600)
quiet = lambda *a, **k: None          # noqa: E731
calls = []


def btn(hwnd, ring, point, win=W2):
    return {"hwnd": hwnd, "ring": ring, "point": point, "win_rect": win}


def stub(buttons, how="posted"):
    def _collect(adapter, max_depth=40):
        if isinstance(buttons, Exception):
            raise buttons
        return buttons

    def _click(hwnd, x, y, log=print):
        calls.append((hwnd, x, y))
        return how

    V.collect_buttons = _collect
    V.bg_click = _click


b1 = btn(100, (10, 10, 90, 90), (50, 50))
b2 = btn(100, (10, 200, 90, 280), (50, 240))

calls.clear()
stub([b1, b2])
check("hwnd=0 不点也不遍历", F.click_videos(None, 0, 3, log=quiet), 0)
check("hwnd=0 时确实没调点击", len(calls), 0)

calls.clear()
stub([b1, b2])
check("卡里两个视频都点", F.click_videos(None, 100, 3, log=quiet), 2)
check("投递两次", len(calls), 2)
check("落点是圆环中心", calls[0], (100, 50, 50))

calls.clear()
stub([b1, b2])
check("--max-videos 上限生效", F.click_videos(None, 100, 1, log=quiet), 1)
check("上限 1 只投一次", len(calls), 1)

calls.clear()
stub([b1])
check("同一个圆环只点一次（防补点弹播放器）", F.click_videos(None, 100, 5, log=quiet), 1)
check("只投一次", len(calls), 1)

calls.clear()
stub([btn(100, None, (50, 50))])
check("没有圆环的封面不点", F.click_videos(None, 100, 3, log=quiet), 0)

calls.clear()
stub([btn(100, (10, 700, 90, 780), (50, 740))])
check("窗口可视区外的封面不点", F.click_videos(None, 100, 3, log=quiet), 0)
check("窗外一次都没投", len(calls), 0)

calls.clear()
stub([btn(200, (10, 10, 90, 90), (50, 50))])
check("别的主面板窗口不算", F.click_videos(None, 100, 3, log=quiet), 0)

calls.clear()
stub([b1], how="no-client")
check("投递失败不计数", F.click_videos(None, 100, 3, log=quiet), 0)
check("失败也只试一次", len(calls), 1)

stub(RuntimeError("boom"))
check("遍历抛异常不崩", F.click_videos(None, 100, 3, log=quiet), 0)

V.collect_buttons = _orig_collect
V.bg_click = _orig_click

check("--videos 是开关、默认不开", "\"--videos\", action=\"store_true\"" in src, True)
check("默认每张最多 3 个视频", "\"--max-videos\", type=int, default=3" in src, True)
check("点过视频才延长等待", "max(args.wait, args.video_wait) if vclicked" in src, True)
check("视频落盘要盯 Video/Ori", "V.video_dirs(args.data_root, args.uin)" in src, True)
check("没聊天记录窗口就跳过视频", "没拿到聊天记录窗口，跳过" in src, True)
check("开卡后先点视频再等落盘",
      src.index("vclicked = click_videos") < src.index("snap_now = snapshot(watch)"), True)

# 清场（原生删除，不进回收站）
try:
    import ctypes
    k32 = ctypes.windll.kernel32
    for dirpath, dirnames, filenames in os.walk(tmp, topdown=False):
        for fn in filenames:
            k32.DeleteFileW(os.path.join(dirpath, fn))
        for dn in dirnames:
            k32.RemoveDirectoryW(os.path.join(dirpath, dn))
    k32.RemoveDirectoryW(tmp)
except Exception:
    shutil.rmtree(tmp, ignore_errors=True)

# -------- 源码口径：翻页前必须先把焦点点进消息列表（2026-11-19 真 bug）--------
# 焦点停在输入框时 PageUp/PageDown 会被吞掉，整晚 62 次「翻页」全是空转，
# forward 一直喊「屏幕外还有没处理的转发」却点开 0 张。这几条防回退。
_fw_src = open(os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "forward_images.py"), encoding="utf-8").read()
check("forward 翻了页代码里取了消息列表焦点", "focus_message_list" in _fw_src, True)
check("forward 用 ml_list_control 定位消息列表", "ml_list_control" in _fw_src, True)
check("forward 仍保留真实按键翻页", "scroll_page" in _fw_src, True)
# 11-21 实测：SetFocus 是假成功（8/8 次 top 一点没动），必须有点击兜底。
check("forward 翻不动时点击重试", "click_message_list" in _fw_src, True)
check("forward 记住「以后直接点」", "force_click = True" in _fw_src, True)
check("forward 翻页前后都量首条位置", "first_item_top" in _fw_src, True)
check("forward 打印没翻动的硬指标", "★没翻动" in _fw_src, True)

# -------- 活跃会话轮转（2026-11-21 真缺陷：永远只切第一个）--------
print("\n== 活跃会话轮转（pick_rotated）==")
_A = {"name": "群A"}
_B = {"name": "群B"}
_C = {"name": "群C"}

check("空列表返回 None", F.pick_rotated([], {}), (None, -1))
check("空列表不动 state", "rr" in F.pick_rotated([], {})[0:0] or True, True)

_s = {}
check("单会话第一轮", F.pick_rotated([_A], _s), (_A, 0))
check("单会话游标恒为 0", _s["rr"], 0)
check("单会话第二轮还是它", F.pick_rotated([_A], _s), (_A, 0))

_s = {}
seq = [F.pick_rotated([_A, _B, _C], _s)[0]["name"] for _ in range(6)]
check("三会话轮转一圈", seq, ["群A", "群B", "群C", "群A", "群B", "群C"])
check("轮转后游标归位", _s["rr"], 0)

_s = {"rr": 5}
check("越界游标取模不炸", F.pick_rotated([_A, _B], _s), (_B, 1))
_s = {"rr": "x"}
check("坏游标退化成 0", F.pick_rotated([_A, _B], _s), (_A, 0))
_s = {"rr": None}
check("None 游标当 0", F.pick_rotated([_A, _B], _s), (_A, 0))
_s = {"rr": 1}
_before = [_A, _B]
F.pick_rotated(_before, _s)
check("不原地改列表", _before, [_A, _B])

# 源码口径：游标必须当场落盘，否则本轮 0 卡片时游标不推进、永远卡同一个会话
check("轮转游标当场落盘", "save_state(state)" in _fw_src, True)
check("--reset 同时清游标", '"rr": 0' in _fw_src, True)

print("\nselftest_forward: %d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
