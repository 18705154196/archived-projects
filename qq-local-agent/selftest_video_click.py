# -*- coding: utf-8 -*-
"""video_click 离线自测：不加载 UIA、不点任何东西、不联网。

覆盖 2026-11-15 01:05 真机读数的三条铁律：
  1. 内层视频容器认 class（`msg-preview ... video-element`），不认名字；
  2. 下载按钮 = 封面几何中心（`circle-progress` 56×56，中心与封面中心重合）；
  3. 坐标必须现场现取，点完要能判断「缓存真的写了没有」。
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import video_click as V  # noqa: E402

PASS = 0
FAIL = 0


def check(name, got, want):
    global PASS, FAIL
    if got == want:
        PASS += 1
    else:
        FAIL += 1
        print("  [FAIL] %s: got=%r want=%r" % (name, got, want))


# --- 容器识别 ---
check("真实视频容器识别",
      V.is_video_container("msg-preview msg-preview--video video-element"), True)
check("普通 msg-preview（图片/文件预览）不算视频",
      V.is_video_container("msg-preview"), False)
check("消息行不算视频容器", V.is_video_container("ml-item"), False)
check("空 class 不算", V.is_video_container(""), False)
check("大小写不敏感", V.is_video_container("MSG-PREVIEW MSG-PREVIEW--VIDEO"), True)

# --- 下载按钮识别 ---
check("下载按钮本体识别", V.is_download_ring("circle-progress file-progress"), True)
check("内部 svg 不算按钮", V.is_download_ring("circle-progress__svg"), False)
check("内部 content 不算按钮", V.is_download_ring("circle-progress__content"), False)
check("别的圆环不算", V.is_download_ring("avatar-circle"), False)

# --- 矩形有效性 ---
check("288×288 封面有效", V.rect_ok([534, 415, 822, 703]), True)
check("40×40 图标无效", V.rect_ok([0, 0, 40, 40]), False)
check("零矩形无效", V.rect_ok([0, 0, 0, 0]), False)
check("空矩形无效", V.rect_ok([]), False)
check("None 无效", V.rect_ok(None), False)
check("20×20 按钮在低门槛下有效", V.rect_ok([650, 531, 706, 587], min_side=20), True)

# --- 按钮坐标（真机读数复算） ---
check("无按钮 rect 时退回封面中心",
      V.button_point([534, 415, 822, 703]), (678, 559))
check("有按钮 rect 时用按钮中心（真机：两者重合）",
      V.button_point([534, 415, 822, 703], [650, 531, 706, 587]), (678, 559))
check("窄封面也居中",
      V.button_point([534, 737, 695, 1025], [586, 853, 643, 909]), (614, 881))
check("按钮 rect 偏移时以按钮为准（滚动后不偏）",
      V.button_point([0, 0, 288, 288], [100, 100, 156, 156]), (128, 128))
check("按钮 rect 太小则忽略",
      V.button_point([0, 0, 288, 288], [10, 10, 12, 12]), (144, 144))
check("封面无效返回 None", V.button_point([0, 0, 0, 0]), None)
check("封面为 None 返回 None", V.button_point(None), None)

# --- 候选排序与限量 ---
btns = [{"hwnd": 1, "rect": [0, 0, 200, 200], "point": (100, 100), "area": 40000},
        {"hwnd": 1, "rect": [0, 300, 288, 588], "point": (144, 444), "area": 82944},
        {"hwnd": 2, "rect": [0, 0, 288, 288], "point": (144, 144), "area": 82944}]
p = V.plan_clicks(btns)
check("按面积降序", [x["area"] for x in p], [82944, 82944, 40000])
check("全部返回", len(p), 3)
check("限量生效", len(V.plan_clicks(btns, max_n=1)), 1)
check("限量 0 返回空", V.plan_clicks(btns, max_n=0), [])
check("seen 去重生效", len(V.plan_clicks(btns, seen=[p[1]["key"]])), 2)
check("同一帧两次调用结果稳定",
      [x["point"] for x in V.plan_clicks(btns)], [x["point"] for x in V.plan_clicks(btns)])

# --- 屏幕内优先（真机：窗口内容比 1080 高的屏幕还长，一半封面在可视区外） ---
check("屏幕内判定：屏内 True", V.point_on_screen((678, 201), (1920, 1080)), True)
check("屏幕内判定：屏外 False", V.point_on_screen((678, 1362), (1920, 1080)), False)
check("屏幕内判定：无屏幕信息按屏内处理", V.point_on_screen((678, 5000), None), True)
check("屏幕内判定：边界 1080 算屏外", V.point_on_screen((0, 1080), (1920, 1080)), False)
off = [{"hwnd": 1, "rect": [0, 1300, 288, 1588], "point": (144, 1444), "area": 82944},
       {"hwnd": 1, "rect": [0, 100, 288, 388], "point": (144, 244), "area": 82944}]
check("屏外的排在屏内之后",
      V.plan_clicks(off, screen=(1920, 1080))[0]["point"], (144, 244))
check("屏内标记正确",
      [x["on_screen"] for x in V.plan_clicks(off, screen=(1920, 1080))], [True, False])

# --- 点击前找同一个封面（一个转发窗口里 8 个封面，取错就点错视频） ---
same = [{"hwnd": 1, "rect": [100, 100, 388, 388], "point": (244, 244), "area": 82944},
        {"hwnd": 1, "rect": [100, 400, 388, 688], "point": (244, 544), "area": 82944}]
check("rect 完全一致时精确命中",
      V.pick_fresh(same, {"rect": [100, 400, 388, 688], "point": (244, 544)})["point"],
      (244, 544))
moved = [{"hwnd": 1, "rect": [100, 90, 388, 378], "point": (244, 234), "area": 82944}]
check("rect 不一致时不猜（避免点到相邻视频）",
      V.pick_fresh(moved, {"rect": [100, 400, 388, 688], "point": (244, 544)}), None)
check("空列表返回 None", V.pick_fresh([], {"rect": [0, 0, 288, 288], "point": (144, 144)}), None)
check("目标没有 rect 返回 None", V.pick_fresh(same, {"point": (144, 144)}), None)

# --- 每轮该干什么（点 / 滚动 / 收工） ---
wr = (474, 248, 954, 787)
inb = [{"hwnd": 1, "win_rect": wr, "rect": [534, 500, 822, 788], "point": (678, 644), "area": 82944}]
outb = [{"hwnd": 1, "win_rect": wr, "rect": [534, 1300, 822, 1588], "point": (678, 1444), "area": 82944}]
check("窗口内候选 → click", V.next_action(inb, screen=(1920, 1080))[0], "click")
check("封面在可视区下方 → scroll_down",
      V.next_action(outb, screen=(1920, 1080))[0], "scroll_down")
check("没有候选 → done", V.next_action([], screen=(1920, 1080))[0], "done")
check("click 时带回目标",
      V.next_action(inb, screen=(1920, 1080))[1]["point"], (678, 644))
check("窗口判定优先于屏幕判定（窗口外但屏内也要翻）",
      V.next_action([{"hwnd": 1, "win_rect": (474, 248, 954, 787),
                      "rect": [534, 900, 822, 1188], "point": (678, 1044),
                      "area": 82944}], screen=(1920, 1080))[0], "scroll_down")
upb = [{"hwnd": 1, "win_rect": wr, "rect": [534, -600, 822, -312],
        "point": (678, -456), "area": 82944}]
check("封面在可视区上方 → scroll_up（翻过头了要往回翻）",
      V.next_action(upb, screen=(1920, 1080))[0], "scroll_up")
check("point_in_rect 左闭右开", V.point_in_rect((954, 300), wr), False)
check("point_in_rect 左上边界算内", V.point_in_rect((474, 248), wr), True)


# --- 缓存快照 / 增量判定 ---
class FakeAdapter:
    """只实现 collect_buttons 用到的最小接口。"""

    def __init__(self, roots):
        self.roots = roots

    def all_windows(self):
        return self.roots

    def attr(self, c, key):
        return getattr(c, key, "")


class FakeCtl:
    def __init__(self, cls, rect, children=None):
        self.ClassName = cls
        self._rect = rect
        self._children = children or []
        self.NativeWindowHandle = 1234

    @property
    def BoundingRectangle(self):
        class R(object):
            pass
        r = R()
        r.left, r.top, r.right, r.bottom = self._rect
        return r

    def GetChildren(self):
        return list(self._children)


ring = FakeCtl("circle-progress file-progress", (650, 531, 706, 587))
cover = FakeCtl("image pic-no-drag", (535, 416, 821, 702))
video = FakeCtl("msg-preview msg-preview--video video-element",
                (534, 415, 822, 703), [cover, ring])
small = FakeCtl("msg-preview msg-preview--video video-element", (0, 0, 40, 40), [])
pic = FakeCtl("msg-preview", (0, 0, 300, 300), [])
found = V.collect_buttons(FakeAdapter([FakeCtl("Chrome_WidgetWin_1", (0, 0, 900, 900),
                                               [video, small, pic])]))
check("collect_buttons 只挑视频容器", len(found), 1)
check("collect_buttons 坐标取按钮中心", found[0]["point"], (678, 559))
check("collect_buttons 记录按钮 rect", found[0]["ring"], (650, 531, 706, 587))
check("collect_buttons 带 hwnd", found[0]["hwnd"], 1234)
check("collect_buttons 面积计算",
      found[0]["area"], (822 - 534) * (703 - 415))

tmp = tempfile.mkdtemp(prefix="vclick_")
d1 = os.path.join(tmp, "2026-11", "Ori")
os.makedirs(d1)
for n, size in (("a.mp4", 100), ("b.mp4", 200)):
    with open(os.path.join(d1, n), "wb") as f:
        f.write(b"\0" * size)
snap = V.snapshot(d1)
check("snapshot 记录文件", sorted(snap), ["a.mp4", "b.mp4"])
check("snapshot 记录体积", snap["b.mp4"], 200)
check("snapshot 空目录返回空字典", V.snapshot(os.path.join(tmp, "nope")), {})

g = V.growth(snap, {"a.mp4": 100, "b.mp4": 500, "c.mp4": 900})
check("growth 识别新增", g["new"], ["c.mp4"])
check("growth 识别变大", g["grown"], ["b.mp4"])
check("growth 字节增量", g["bytes"], 300 + 900)
check("growth 标记有进展", g["progress"], True)
check("growth 无进展", V.growth(snap, snap)["progress"], False)

allsnap = V.all_snapshots([d1])
check("all_snapshots 键带月份",
      sorted(allsnap), ["2026-11/a.mp4", "2026-11/b.mp4"])
check("video_dirs 容错不抛异常", isinstance(V.video_dirs(tmp, "0000"), list), True)

# --- 等待下载（注入快照序列，不碰真实磁盘轮询） ---
orig = V.all_snapshots
seq = [{"2026-11/a.mp4": 100},
       {"2026-11/a.mp4": 5000},
       {"2026-11/a.mp4": 9000},
       {"2026-11/a.mp4": 9000},
       {"2026-11/a.mp4": 9000}]
it = iter(seq)
V.all_snapshots = lambda dirs: next(it, seq[-1])
verdict, after, nbytes = V.wait_download([], {"2026-11/a.mp4": 100},
                                         timeout=3, poll=0.01, log=lambda *_: None)
V.all_snapshots = orig
check("下载稳定后判定 done", verdict, "done")
check("done 时字节增量正确", nbytes >= 8900, True)

V.all_snapshots = lambda dirs: dict(snap)
verdict2, _, nbytes2 = V.wait_download([], dict(snap), timeout=0.3, poll=0.05,
                                       log=lambda *_: None)
V.all_snapshots = orig
check("毫无动静判定 idle（不是 timeout）", verdict2, "idle")
check("idle 时增量 0", nbytes2, 0)

# --- 下载开始了但没稳定下来 → timeout（要补点，不能当成 idle 跳过） ---
grow = [{"a": 100}, {"a": 5000}, {"a": 20000}, {"a": 90000}]
gi = iter(grow)
V.all_snapshots = lambda dirs: next(gi, grow[-1])
verdict3, _, nbytes3 = V.wait_download([], {"a": 100}, timeout=0.25, poll=0.05,
                                       stable=99, log=lambda *_: None)
V.all_snapshots = orig
check("一直变大但没稳定 → timeout", verdict3, "timeout")
check("timeout 时仍有增量", nbytes3 > 0, True)

# --- 隐形窗口参数解析（纯函数） ---
check("解析 1280x1000", V.parse_size("1280x1000"), (1280, 1000))
check("解析 1280X1000（大写）", V.parse_size("1280X1000"), (1280, 1000))
check("解析 1180*940（星号）", V.parse_size("1180*940"), (1180, 940))
check("非法尺寸回退屏幕 1920x1080", V.parse_size("abc", (1920, 1080)), (1920, 1080))
check("过小尺寸回退屏幕 1920x1080", V.parse_size("100x100", (1920, 1080)), (1920, 1080))
check("空串回退默认 1280x1000", V.parse_size(""), (1280, 1000))

# --- 投递点击的前置条件（没有窗口句柄不该瞎发消息） ---
check("bg_click 无句柄拒绝", V.bg_click(0, 10, 10, log=lambda *_: None), "no-hwnd")
check("render_child 无句柄返回 0", V.render_child(0), 0)
check("unghost_all 不崩且返回整数",
      isinstance(V.unghost_all(set(), log=lambda *_: None), int), True)
check("ghost_off 空状态不崩", V.ghost_off(0, None, log=lambda *_: None), None)

# --- 播放器窗口识别（2026-11-15 10:46 用户要求：不要在桌面留下点开的播放器） ---
check("识别「视频播放器」", V.is_player_title("视频播放器"), True)
check("识别「图片查看器」", V.is_player_title("QQ图片查看器"), True)
check("不误判主窗口 QQ", V.is_player_title("QQ"), False)
check("不误判聊天记录窗口", V.is_player_title("群聊的聊天记录"), False)
check("空标题不算播放器", V.is_player_title(""), False)
check("player_windows 空 PID 集不崩", isinstance(V.player_windows(set()), list), True)
check("close_players 无窗口返回 0",
      V.close_players(set(), log=lambda *_: None), 0)
check("watch_players 0 秒直接返回 0",
      V.watch_players(set(), seconds=0, log=lambda *_: None), 0)
check("player_popped 无窗口返回 0",
      V.player_popped(set(), set(), seconds=0.2, log=lambda *_: None), 0)
check("player_popped known 可为 None", V.player_popped(set(), None, seconds=0.2,
                                                  log=lambda *_: None), 0)

print("selftest_video_click: %d passed, %d failed" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
