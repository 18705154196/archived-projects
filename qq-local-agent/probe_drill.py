# -*- coding: utf-8 -*-
"""probe_drill -- 只点开**一个**合并转发卡片，读内层真实节点结构。

目的：回答「自动点开内层视频」是否可行。2026-11-15 00:33 的只读读数已经证明：
  - QQ 主窗口能读到 `forward-msg`（卡片本体，Group）与 `查看N条转发消息`；
  - 卡片预览里的视频只以 `某某: [视频]` **文本**出现（ControlType=Text，不可点）；
  - 内层结构必须点开卡片后的独立窗口才知道。

安全边界（不回退）：
  * 未带 --force-renderer-accessibility 拒绝，且不加载 UIA；
  * 只点**一张**卡片，只点一次；不坐标点击、不移动鼠标、不抢前台；
  * 触发方式只用 UIA 原生 LegacyIAccessiblePattern.DoDefaultAction / InvokePattern.Invoke，
    不发窗口消息、不 PostMessage、不 ShowWindow / SetFocus；
  * 只读导出，不发送任何消息。
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import argparse
import json
import os
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from check_env import qq_processes  # noqa: E402
from verify_ui import flagged, dump_windows  # noqa: E402


def rect_of(control, attr):
    try:
        r = control.BoundingRectangle
        return [int(r.left), int(r.top), int(r.right), int(r.bottom)]
    except Exception:
        return []


def on_screen(rect, screen):
    if len(rect) != 4:
        return False
    w, h = screen
    area = (rect[2] - rect[0]) * (rect[3] - rect[1])
    if area <= 0:
        return False
    return rect[0] >= 0 and rect[1] >= 0 and rect[2] <= w and rect[3] <= h


def video_card_candidates(adapter, wins, max_depth=40):
    """纯函数式：找预览里含「[视频]」的文本节点，上爬到父 forward-msg 卡片。

    2026-11-15 00:40 第一次 drill 点到了不含视频的卡片（内容是 magnet 链接），
    所以不能按 top 排序盲点，必须按「预览里有 [视频]」精确定位。
    """
    out = []
    for wi, root in enumerate(wins):
        for c, d in adapter.walk(root, max_depth=max_depth):
            if str(adapter.attr(c, "ControlType") or "") not in ("50020", "Text"):
                continue
            if "[视频]" not in str(adapter.attr(c, "Name") or ""):
                continue
            node = c
            for _ in range(6):
                try:
                    node = node.GetParentControl()
                except Exception:
                    break
                if node is None:
                    break
                if "forward-msg" in str(adapter.attr(node, "ClassName") or ""):
                    out.append((wi, 0, "forward-msg", rect_of(node, adapter), node))
                    break
    seen, uniq = set(), []
    for x in out:
        k = tuple(x[3])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(x)
    return uniq


def pick_cards(items):
    """纯函数：从 [(window, depth, class, rect)] 里挑可点的卡片，按 top 升序。"""
    out = [x for x in items if "forward-msg" in str(x[2]) and x[3]]
    out.sort(key=lambda x: (x[3][1], x[3][0]))
    return out


def layer_stats(nodes):
    """纯函数：按 class 前缀统计，快速看内层有哪些控件类型。"""
    st = {}
    for n in nodes:
        c = (str(n.get("class") or "").split()[0] if n.get("class") else "")[:24]
        st[c or "(无class)"] = st.get(c or "(无class)", 0) + 1
    return dict(sorted(st.items(), key=lambda kv: -kv[1])[:20])


def try_legacy(c):
    try:
        p = c.GetLegacyIAccessiblePattern()
        if p:
            p.DoDefaultAction()
            return True
    except Exception:
        pass
    return False


def try_invoke(c):
    try:
        p = c.GetInvokePattern()
        if p:
            p.Invoke()
            return True
    except Exception:
        pass
    return False


def main(argv=None):
    ap = argparse.ArgumentParser(description="点开一张转发卡片并只读导出内层节点")
    ap.add_argument("--out", default=os.path.join(BASE, "ui_probe3.json"))
    ap.add_argument("--max-depth", type=int, default=40)
    ap.add_argument("--limit", type=int, default=2000)
    ap.add_argument("--pick", choices=["video", "top"], default="video",
                    help="video=只点预览含 [视频] 的卡片（默认）；top=最上面那张")
    args = ap.parse_args(argv)

    rows, err = qq_processes()
    if err or not flagged(rows):
        print("[拒绝] 当前 QQ 未带 --force-renderer-accessibility，或无法核实启动参数。")
        print("[拒绝] 未加载 UIA、未向 QQ 发任何消息。")
        return 3

    import win32api
    screen = (win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1))

    try:
        import watch_ui
        adapter = watch_ui.UIAAdapter()
        adapter.setup()
        wins = adapter.all_windows()
    except Exception as e:
        print("[失败] UIA 初始化失败：%s: %s" % (type(e).__name__, e))
        return 3

    print("[窗口] QQ 进程窗口 %d 个（已按 PID 过滤）" % len(wins))
    for i, root in enumerate(wins):
        try:
            print("   w%d %r" % (i, str(adapter.attr(root, "Name") or "")[:48]))
        except Exception:
            pass

    items, controls = [], []
    for wi, root in enumerate(wins):
        for c, d in adapter.walk(root, max_depth=args.max_depth):
            cls = str(adapter.attr(c, "ClassName") or "")
            if "forward-msg" not in cls:
                continue
            r = rect_of(c, adapter)
            items.append((wi, d, cls, r))
            controls.append(c)

    done = set()
    log_path = os.path.join(BASE, "drill_clicks.jsonl")
    try:
        with open(log_path, encoding="utf-8") as f:
            for line in f:
                try:
                    done.add(tuple(json.loads(line).get("rect") or ()))
                except Exception:
                    pass
    except OSError:
        pass

    vcards = video_card_candidates(adapter, wins, args.max_depth)
    if args.pick == "video" and vcards:
        print("[定位] 预览含 [视频] 的卡片 %d 张（已点过的会跳过）" % len(vcards))
        cand = vcards
    else:
        base = pick_cards(items)
        cand = [(x[0], x[1], x[2], x[3], controls[items.index(x)]) for x in base]
        print("[卡片] forward-msg 共 %d 个" % len(items))

    for c in cand:
        print("   候选 rect=%-26s 屏幕内=%s 已点过=%s"
              % (str(c[3]), on_screen(c[3], screen), tuple(c[3]) in done))
    # UIA 原生 DoDefaultAction 不要求元素可见，离屏也允许尝试；屏幕内优先。
    ready = [c for c in cand if len(c[3]) == 4 and tuple(c[3]) not in done]
    ready.sort(key=lambda c: (0 if on_screen(c[3], screen) else 1,
                              c[3][1] if len(c[3]) == 4 else 0))
    if not ready:
        print("[结论] 没有可点的目标卡片：可能都在屏幕外、或含视频的卡片已经点过。")
        print("       请把 QQ 主窗口滚到含视频转发卡片的位置后重试。")
        return 4

    target = ready[0]
    ctl = target[4]
    print("[目标] w%d d%s rect=%s" % (target[0], target[1], target[3]))

    how = ""
    if try_legacy(ctl):
        how = "LegacyIAccessible.DoDefaultAction"
    elif try_invoke(ctl):
        how = "InvokePattern.Invoke"
    elif getattr(adapter, "do_default", None) and adapter.do_default(ctl):
        how = "adapter.do_default(上爬)"
    if not how:
        print("[结论] 卡片不支持任何 UIA 原生触发方式；不做坐标点击（会抢前台/误点）。")
        return 5
    print("[点击] 已通过 %s 触发，等 1.6 秒读新窗口..." % how)
    try:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                                "how": how, "rect": target[3]},
                               ensure_ascii=False) + "\n")
    except OSError:
        pass
    time.sleep(1.6)

    try:
        adapter2 = watch_ui.UIAAdapter()
        adapter2.setup()
        windows = dump_windows(adapter2, args.limit, args.max_depth)
    except Exception as e:
        print("[警告] 重新遍历失败：%s: %s" % (type(e).__name__, e))
        windows = []

    report = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "trigger": how,
        "target_rect": target[3],
        "windows": windows,
    }
    try:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2, default=str)
    except OSError as e:
        print("[警告] 写盘失败：%s" % e)

    print("")
    for i, w in enumerate(windows):
        nodes = w.get("nodes") or []
        vids = [n for n in nodes
                if any(k in (str(n.get("name") or "") + str(n.get("class") or "")).lower()
                       for k in ("视频", "video", "mp4", "播放"))]
        print("窗口 %d：节点 %d / 视频相关 %d" % (i, len(nodes), len(vids)))
        print("   class 分布：%s" % json.dumps(layer_stats(nodes), ensure_ascii=False)[:300])
        for n in vids[:10]:
            print("   d%-2s ct=%-8s %-22s rect=%s | %s"
                  % (n.get("depth"), str(n.get("ctype") or "")[:8],
                     (n.get("class") or "")[:22], n.get("rect"),
                     (n.get("name") or "")[:40]))
    print("\n[明细] %s" % args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
