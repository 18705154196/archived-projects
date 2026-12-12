"""藏身屏（虚拟显示器）模块自测：不启动 QQ、不联网、纯离线。

覆盖：
  - 显示器挑选的纯函数分支（0 块 / 只有主屏 / 主屏+副屏 / 指定设备名 / 指定名不存在）
  - park / back_to_primary 对非法 hwnd 必须返回 (False, 原因)，不能抛异常
  - 源码静态约束：不得调用 ShowWindow（11-13 事故红线）；两个界面脚本必须已接上挪屏
"""

import os
import sys
import time
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import vdisplay as V  # noqa: E402

PASS = FAIL = 0


def ck(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("  [FAIL] %s %s" % (name, extra))


PRIM = {"device": "\\\\.\\DISPLAY1", "rect": (0, 0, 1920, 1080), "primary": True}
VIRT = {"device": "\\\\.\\DISPLAY2", "rect": (1920, 0, 3200, 1080), "primary": False}
BIG = {"device": "\\\\.\\DISPLAY3", "rect": (3200, 0, 7040, 2160), "primary": False}


def main():
    # --- 挑选逻辑 ---
    ck("空列表返回 None", V.choose([]) is None)
    ck("None 返回 None", V.choose(None) is None)
    ck("只有主屏时返回 None", V.choose([PRIM]) is None)
    ck("主屏+副屏选副屏", V.choose([PRIM, VIRT]) is VIRT)
    ck("两块副屏选面积小的", V.choose([PRIM, BIG, VIRT]) is VIRT)

    # --- 窗口落点与收缩（纯函数，防「窗口跨屏露出」）---
    # 主屏 1920x1080、QQ 常见窗口 1180x940：不缩，居中
    f = V.fit_rect(1180, 940, (0, 0, 1920, 1080))
    ck("1920x1080 屏不缩尺寸", f is not None and f[2] == 1180 and f[3] == 940, str(f))
    ck("1920x1080 屏水平居中", f is not None and f[0] == 370, str(f))
    ck("1920x1080 屏垂直居中", f is not None and f[1] == 70, str(f))
    # 虚拟屏只有 800x600：必须缩到 720x520
    f2 = V.fit_rect(1180, 940, (1920, 0, 2720, 600))
    ck("800x600 屏收缩到 720x520", f2 is not None and f2[2] == 720 and f2[3] == 520, str(f2))
    ck("800x600 屏落点在屏内", f2 is not None and f2[0] >= 1920 and f2[0] + f2[2] <= 2720, str(f2))
    # 只高度不够
    f3 = V.fit_rect(1180, 940, (0, 0, 1280, 720))
    ck("1280x720 屏只压高度", f3 is not None and f3[2] == 1180 and f3[3] == 640, str(f3))
    # 太小放不下最小窗口
    ck("600x400 屏返回 None", V.fit_rect(1180, 940, (0, 0, 600, 400)) is None)
    ck("恰好 640x480 能放下", V.fit_rect(1180, 940, (0, 0, 640, 480)) == (40, 40, 560, 400))
    # 任意尺寸都不得越界
    ok_all = True
    for w in (400, 560, 800, 1180, 1920, 2560):
        for h in (300, 400, 600, 940, 1080, 1440):
            for rect in ((0, 0, 1920, 1080), (1920, 0, 2720, 600), (0, -1080, 1920, 0)):
                r = V.fit_rect(w, h, rect)
                if r is None:
                    continue
                x, y, ww, hh = r
                if x < rect[0] or y < rect[1] or x + ww > rect[2] or y + hh > rect[3]:
                    ok_all = False
    ck("任意窗口/屏组合都不越界", ok_all)
    ck("顺序无关", V.choose([VIRT, BIG, PRIM]) is VIRT)
    ck("指定设备名命中", V.choose([PRIM, BIG, VIRT], target="display3") is BIG)
    ck("指定全名命中", V.choose([PRIM, BIG], target="\\\\.\\display3") is BIG)
    ck("指定名不存在时回退副屏", V.choose([PRIM, VIRT], target="display9") is VIRT)
    ck("指定名不存在且只有主屏→None", V.choose([PRIM], target="display9") is None)
    ck("target 为空串视作不指定", V.choose([PRIM, VIRT], target="") is VIRT)

    # --- 真实枚举 ---
    ms = V.monitors()
    ck("monitors 返回列表", isinstance(ms, list))
    ck("每项有 device/rect/primary", all(
        set(m) == {"device", "rect", "primary"} for m in ms))
    ck("rect 是 4 元组", all(len(m["rect"]) == 4 for m in ms))
    ck("至少一块主屏", any(m["primary"] for m in ms) or not ms)
    ck("rect 右>左 且 下>上", all(
        m["rect"][2] > m["rect"][0] and m["rect"][3] > m["rect"][1] for m in ms))

    # --- 非法 hwnd 不得抛异常 ---
    ok, why = V.park(123456789)
    ck("非法 hwnd park 返回 False", ok is False)
    ck("非法 hwnd park 带中文原因", isinstance(why, str) and why)
    ok2, why2 = V.back_to_primary(123456789)
    ck("非法 hwnd 归位返回 False", ok2 is False)
    # ★ 这里绝不能调真的 ensure_parked()：它就是 park(0) 的薄封装，
    #   内部会用 find_qq_hwnd() 找到**用户真的 QQ 主窗口**并挪到藏身屏。
    #   2026-11-16 踩过：跑一遍全量自测，用户的 QQ 就被挪走一次，
    #   现象酷似「QQ 自己回弹到藏身屏」，查了半天。
    #   自测的硬约束：只碰 mock，不碰真实窗口。
    _om3, _of3 = V.monitors, V.find_qq_hwnd
    try:
        V.monitors = lambda: [PRIM]          # 单屏 → park 直接失败
        V.find_qq_hwnd = lambda: 0
        _ok3, _why3 = V.ensure_parked()
        ck("ensure_parked 无藏身屏时静默返回 False", _ok3 is False)
        V.monitors = lambda: [PRIM, VIRT]
        _ok4, _why4 = V.ensure_parked()
        ck("ensure_parked 找不到窗口时不抛异常", _ok4 is False and isinstance(_why4, str))
    finally:
        V.monitors, V.find_qq_hwnd = _om3, _of3

    # --- 单屏时的降级说明 ---
    if len(ms) <= 1:
        ck("单屏时挑选结果为空", V.choose(ms) is None)
        okp, whyp = V.park(0)
        ck("单屏 park 必须失败", okp is False)
        ck("单屏 park 说明原因", isinstance(whyp, str) and len(whyp) > 4, whyp)

    # --- 状态结构 ---
    st = V.status()
    ck("status 字段齐全",
       set(st) >= {"monitors", "count", "park_device", "can_park"})
    ck("status.count 与列表一致", st["count"] == len(st["monitors"]))
    ck("can_park 与 choose 一致", st["can_park"] == (V.choose(ms) is not None))

    # --- 批量挪窗口 park_all（11-16 新增：点开的新窗口会绕开主面板直接弹在物理屏上）---
    om, ow = V.monitors, V.qq_windows
    try:
        V.monitors = lambda: [PRIM]
        V.qq_windows = lambda **kw: [111, 222]
        r = V.park_all()
        ck("单屏时 park_all 不动任何窗口", r == (0, 0, []), str(r))
        V.monitors = lambda: [PRIM, VIRT]
        V.qq_windows = lambda **kw: []
        ck("没有 QQ 窗口时返回 0/0", V.park_all() == (0, 0, []))
        V.qq_windows = lambda **kw: [999999999]
        okn, tot, fails = V.park_all()
        ck("非法句柄计入失败但不抛异常", (okn, tot) == (0, 1) and len(fails) == 1, str(fails))
        V.qq_windows = lambda **kw: [0, None]
        ck("空句柄直接跳过（不能退化成自动找主窗口）", V.park_all() == (0, 0, []))
    finally:
        V.monitors, V.qq_windows = om, ow
    ck("批量挪窗口覆盖播放器窗口类", "TXGuiFoundation" in V.QQ_CLASSES,
       str(V.QQ_CLASSES))
    ck("批量挪窗口覆盖主面板窗口类", "Chrome_WidgetWin_1" in V.QQ_CLASSES)

    # --- 经典版老 QQ 必须排除（11-16 用户看到老 QQ 也被一并挪走）---
    ck("经典版 QQ 判为非 QQNT",
       V.is_qqnt_row({"exe": r"F:\Program Files (x86)\Tencent\QQ\Bin\QQ.exe"}) is False)
    ck("QQNT 判为 QQNT", V.is_qqnt_row({"exe": r"F:\Program Files\QQ.exe"}) is True)
    ck("拿不到路径时按 QQNT 处理（不误杀）", V.is_qqnt_row({"exe": ""}) is True)
    ck("路径判断大小写不敏感",
       V.is_qqnt_row({"exe": r"f:\PROGRAM FILES (X86)\TENCENT\qq\bin\QQ.exe"}) is False)
    ck("行结构缺失也不炸", V.is_qqnt_row(None) is True and V.is_qqnt_row({}) is True)
    _mix = [{"pid": 1, "exe": r"F:\Program Files\QQ.exe"},
            {"pid": 2, "exe": r"F:\Program Files (x86)\Tencent\QQ\Bin\QQ.exe"},
            {"pid": 3, "exe": r"F:\Program Files\QQ.exe"}]
    ck("qqnt_pids 只留 QQNT", V.qqnt_pids(_mix) == {1, 3}, str(V.qqnt_pids(_mix)))
    ck("qqnt_pids 容忍空输入",
       V.qqnt_pids(None) == set() and V.qqnt_pids([]) == set())
    ck("qq_windows 默认不含经典版", V.qq_windows.__defaults__[3] is False)

    # --- 归位 home_all（与 park_all 方向相反，是「保你看得见」）---
    om2, ow2, oc2, ob2 = V.monitors, V.qq_windows, V.center_in, V.back_to_primary
    try:
        # home_all 与 park_all 不同：拉回主屏不需要第二块显示器，
        # 单屏下窗口照样可能被挪到屏幕外（比如被旧版本挪过），所以这里不能 no-op。
        V.back_to_primary = lambda h, margin=60: (True, "mock")
        V.monitors = lambda: [PRIM]
        V.qq_windows = lambda **kw: [111]
        V.center_in = lambda h, r: False
        ck("单屏也能把屏幕外的窗口拉回来（不依赖藏身屏）",
           V.home_all() == (1, 1, []), str(V.home_all()))
        V.monitors = lambda: [PRIM, VIRT]
        V.qq_windows = lambda **kw: []
        ck("没有窗口时 home_all 返回 0/0", V.home_all() == (0, 0, []))
        V.qq_windows = lambda **kw: [333, 444]
        V.center_in = lambda h, r: True
        ck("本来就在主屏的窗口不动（不打乱你的布局）", V.home_all() == (0, 0, []),
           str(V.home_all()))
        V.center_in = lambda h, r: False
        ck("屏幕外的窗口逐个归位", V.home_all() == (2, 2, []))
    finally:
        V.monitors, V.qq_windows, V.center_in, V.back_to_primary = om2, ow2, oc2, ob2
    ck("home_all 默认把经典版老 QQ 一起带回", V.home_all.__defaults__[0] is True)

    # --- 单独跑完要不要归位（2026-11-16 用户定语义的必然推论）---
    # 总开关开着 → 保持藏身；开关没开、手动跑单个脚本 → 跑完必须还回来。
    import tempfile
    _tmp = tempfile.mkdtemp(prefix="vd_auto_")
    try:
        _p = os.path.join(_tmp, "s.json")
        ck("没有心跳文件时判定为「总开关没跑」", V.autopilot_alive(_p) is False)
        with open(_p, "w", encoding="utf-8") as f:
            f.write('{"running": false, "pid": 1, "stamp": 1}')
        ck("running=false 判定为没跑", V.autopilot_alive(_p) is False)
        with open(_p, "w", encoding="utf-8") as f:
            f.write('{"running": true, "pid": 999999999, "stamp": %d}' % int(time.time()))
        ck("pid 已经死了判定为没跑", V.autopilot_alive(_p) is False)
        with open(_p, "w", encoding="utf-8") as f:
            f.write('{"running": true, "pid": %d, "stamp": 1}' % os.getpid())
        ck("心跳太旧（>2 分钟）判定为没跑", V.autopilot_alive(_p) is False)
        with open(_p, "w", encoding="utf-8") as f:
            f.write('{"running": true, "pid": %d, "stamp": %d}' % (os.getpid(), int(time.time())))
        ck("自己在跑 + 心跳新鲜，判定为总开关在跑", V.autopilot_alive(_p) is True)
    finally:
        try:
            for _n in os.listdir(_tmp):
                os.remove(os.path.join(_tmp, _n))
            os.rmdir(_tmp)
        except OSError:
            pass

    om3, oa3, oh3 = V.monitors, V.autopilot_alive, V.home_all
    try:
        V.monitors = lambda: [PRIM]
        V.autopilot_alive = lambda *a, **k: False
        V.home_all = lambda **kw: (0, 0, [])
        ck("单屏时单独跑完不折腾窗口",
           V.leave_hidden_if_standalone() == (False, "只有一块屏，不需要归位"))
        V.monitors = lambda: [PRIM, VIRT]
        V.autopilot_alive = lambda *a, **k: True
        ck("总开关在跑 → 保持藏身，绝不归位",
           V.leave_hidden_if_standalone()[0] is False
           and "保持藏身" in V.leave_hidden_if_standalone()[1])
        V.autopilot_alive = lambda *a, **k: False
        V.home_all = lambda **kw: (2, 2, [])
        _m, _w = V.leave_hidden_if_standalone()
        ck("开关之外单独跑 → 跑完送回主屏", _m is True and "送回主屏" in _w, _w)
        V.home_all = lambda **kw: (0, 0, [])
        ck("本来就在主屏时返回「没动」", V.leave_hidden_if_standalone()[0] is False)
    finally:
        V.monitors, V.autopilot_alive, V.home_all = om3, oa3, oh3

    # --- 源码静态约束 ---
    src = open(os.path.join(BASE, "vdisplay.py"), encoding="utf-8").read()
    ck("vdisplay 不调用 ShowWindow（红线）", "ShowWindow(" not in src)
    ck("vdisplay 不做窗口隐藏（不碰 LAYERED/alpha）",
       "SetLayeredWindowAttributes" not in src and "GWL_EXSTYLE" not in src)
    # SetWindowPos 的 cx/cy 传 0 且不带 SWP_NOSIZE 时，Win32 会把尺寸真的设成 0×0
    ck("归位带 SWP_NOSIZE（否则窗口会被压成 0×0）",
       "SWP_NOSIZE" in V.back_to_primary.__code__.co_names,
       str(set(V.back_to_primary.__code__.co_names) & {"SWP_NOSIZE"}))
    ck("归位后回读校验落点", "实际停在" in src)
    for fn in ("group_hunt.py", "forward_images.py"):
        t = open(os.path.join(BASE, fn), encoding="utf-8").read()
        # ★ 11-16 起改成 park_all：主面板挪走之后，点开的聊天记录/播放器是新窗口，
        #   只挪主窗口等于只挡一半。断言两种写法都算接上。
        ck("%s 已接挪屏" % fn, "park_all(" in t or "vdisplay.park" in t)
        # ★ 11-16：单独跑（不经开关）跑完必须把 QQ 还回主屏，否则「命令跑完 QQ 不见了」。
        ck("%s 单独跑完会归位" % fn, "leave_hidden_if_standalone" in t)
    auto = open(os.path.join(BASE, "auto.py"), encoding="utf-8").read()
    # ★ 11-16：停止时从「只归位主窗口」升级为 home_all（聊天记录窗/播放器/老 QQ 一起回）
    ck("auto.py 停止时归位", "home_all(" in auto or "back_to_primary" in auto)
    ck("auto.py 归位覆盖所有 QQ 窗口", "home_all(" in auto)
    ck("auto.py 作业前批量挪屏", "park_all(" in auto)
    # ★ 11-19 用户最终改回「开关开着就一直在藏身屏」（中途试过人在就显示，已回退）。
    #   藏身位置不再由空闲决定：park_tick 无条件 park_all，不在 tick 内 home_all。
    #   归位只在 finally / switch stop / 启动器发生。让路判定仍走 idle，与藏身无关。
    ck("auto.py 有持续维持藏身的 tick", "def park_tick" in auto and "park_tick()" in auto)
    ck("auto.py 开关开着常驻藏身（tick 内只有 park_all，无 home_all）",
       "park_all(" in auto and auto.count("home_all(") == 1
       and "keep_on_primary" not in auto,
       "home_all 出现 %d 次" % auto.count("home_all("))
    ck("auto.py 作业结束后不手动归位（开关关才回主屏）",
       "刻意**不归位**" in auto and auto.count("home_all(") == 1)
    ck("auto.py 藏身 tick 是周期调用（不是只挪一次）",
       "next_park" in auto and auto.count("park_tick(") >= 3)
    gh = open(os.path.join(BASE, "group_hunt.py"), encoding="utf-8").read()
    ck("group_hunt 有 --no-park 开关", "--no-park" in gh)

    print("vdisplay 自测：%d 通过 / %d 失败" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
