# -*- coding: utf-8 -*-
"""verify_ui -- 带无障碍开关重新登录后的「一次性只读验证」。

目的（为「合并转发内多层嵌套视频自动落盘」取真机依据）：
  1. 确认加 --force-renderer-accessibility 后，UIA 树是否真的展开（节点数 >> 30）；
  2. 把 QQ 所有顶层窗口（含合并转发弹出的独立「XX的聊天记录」窗口）的节点
     ClassName / Name / AutomationId / 深度 dump 到 ui_probe.json，供离线分析
     「内层视频消息 / 播放按钮 / 下载入口」到底长什么样；
  3. 报告转发卡片数量、视频相关节点数量，判断能否钻到第 2、3 层。

★★ 2026-11-13 事故红线（务必保持）：
  本脚本只做 EnumWindows + UIA GetChildren + 读属性，**绝不**：
    ShowWindow / SetFocus / WM_GETOBJECT / SPI_SETSCREENREADER /
    WM_SETTINGCHANGE / DoDefaultAction / PostMessage / 任何点击或输入。
  未带无障碍开关时直接拒绝，连 UIA 都不 import（纯 CIM 命令行判断）。
  上次就是「对未开无障碍的 QQ 做遍历 + 强制显示隐藏窗口」把界面搞成
  「能画不能点」的假死，这次不重演。

只读、不联网、不登录、不改 QQ 状态、不写 QQ 数据目录。
"""
import argparse
import json
import os
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

from check_env import qq_processes, FLAG  # noqa: E402


def flagged(rows):
    """纯函数：挑出带无障碍开关的进程。"""
    return [r for r in rows if FLAG in (r.get("cmd") or "")]


def is_video_hint(node):
    """纯函数：节点是否像「视频 / 播放 / 下载」相关控件。"""
    blob = (str(node.get("name") or "") + " " + str(node.get("class") or "")).lower()
    return any(k in blob for k in
               ("视频", "播放", "下载", "video", "player", "mp4", "媒体"))


def dump_windows(adapter, limit_per_window=2000, max_depth=40):
    """只读遍历所有 QQ 顶层窗口，返回可 JSON 序列化的节点样本。

    2026-11-15 00:31 首次真机读数发现：max_depth=9 时节点在
    `Chrome_RenderWidgetHostHWND` 的 d9 处正好截断（每个窗口 14 个节点），
    是**本项目自己的深度上限**，不是 QQ 不暴露节点。默认深度提到 40。
    """
    out = []
    for wi, root in enumerate(adapter.all_windows()):
        nodes = []
        for control, depth in adapter.walk(root, max_depth=max_depth):
            if len(nodes) >= limit_per_window:
                break
            try:
                r = control.BoundingRectangle
                box = [r.left, r.top, r.right, r.bottom]
            except Exception:
                box = []
            nodes.append({
                "depth": depth,
                "class": str(adapter.attr(control, "ClassName") or "")[:160],
                "name": str(adapter.attr(control, "Name") or "")[:160],
                "aid": str(adapter.attr(control, "AutomationId") or "")[:80],
                "ctype": str(adapter.attr(control, "ControlType") or ""),
                "rect": box,
            })
        out.append({"window": wi, "sampled": len(nodes), "nodes": nodes})
    return out


def summarize(windows, cards, nodes):
    """纯函数：把体检结果压成一句人话。"""
    ready = nodes > 30
    if not ready:
        return "不通过：无障碍树只有 %d 个节点，说明开关没生效或窗口没展开" % nodes
    return ("通过：节点 %d 个 / 顶层窗口 %d 个 / 转发卡片 %d 个。"
            "能读到内层卡片，下一步才可谈自动点开视频。" % (nodes, len(windows), cards))


def main(argv=None):
    ap = argparse.ArgumentParser(description="重新登录后的一次性只读 UIA 验证")
    ap.add_argument("--out", default=os.path.join(BASE, "ui_probe.json"))
    ap.add_argument("--limit", type=int, default=2000, help="每个窗口最多 dump 多少节点")
    ap.add_argument("--max-depth", type=int, default=40, help="UIA 遍历最大层级，默认 40")
    args = ap.parse_args(argv)

    rows, err = qq_processes()
    if err:
        print("[拒绝] 无法核实 QQ 启动参数（%s），保守起见不碰界面。" % err)
        return 3
    good = flagged(rows)
    if not good:
        print("[拒绝] 当前 QQ 未带 --force-renderer-accessibility。")
        print("[拒绝] 按 11-13 事故复盘，未开无障碍时对 QQ 做 UIA 遍历会让界面假死。")
        print("[拒绝] 本次没有加载 UIA、没有向 QQ 发任何消息。")
        print("")
        print("  正确顺序：正常退出 QQ → 双击 启动QQ-无障碍.cmd → 登录 → 再跑本脚本")
        return 3

    print("[门禁通过] PID %s 带无障碍开关，开始只读体检（不点击、不改窗口状态）。"
          % ", ".join(str(r.get("pid")) for r in good[:4]))
    try:
        import watch_ui
        adapter = watch_ui.UIAAdapter()
        info = watch_ui.probe(adapter)
    except Exception as e:
        print("[体检失败] %s: %s" % (type(e).__name__, e))
        print("  多为 QQ 主窗口收进托盘或没打开聊天窗口；请从托盘正常点开 QQ 后重试。")
        print("  本脚本不会强制显示窗口（那正是上次假死的嫌疑动作）。")
        return 3

    try:
        windows = dump_windows(adapter, args.limit, args.max_depth)
        cards = adapter.forward_cards()
    except Exception as e:
        print("[警告] 节点 dump 不完整：%s" % e)
        windows, cards = [], []

    hints = [n for w in windows for n in w["nodes"] if is_video_hint(n)]
    # 延迟导入：video_click 顶层复用了本模块的 flagged/dump_windows，
    # 顶层互导会成环；运行到此处本模块已加载完毕，安全。
    # ★ 2026-11-16：video_click 重构后 video_targets 已不存在，
    #   这里曾直接崩掉（节点数明明已经 dump 成功却拿不到报告）。
    #   诊断脚本不该被「统计可点候选」这个附加功能卡死，取不到就记 0。
    import video_click as VC
    targets = []
    try:
        fn = getattr(VC, "video_targets", None)
        if fn is not None:
            targets = fn(windows)
    except Exception as e:
        print("[提示] 可点候选统计跳过：%s: %s" % (type(e).__name__, e))
    report = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "flag_pids": [r.get("pid") for r in good],
        "probe": info,
        "forward_cards": [str(c[1]) for c in cards],
        "video_hint_count": len(hints),
        "video_hints": hints[:80],
        "video_targets": [{k: (str(v) if k == "key" else v) for k, v in t.items()}
                          for t in targets],
        "windows": windows,
    }
    try:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2, default=str)
    except OSError as e:
        print("[警告] 结果写盘失败：%s" % e)

    total_nodes = sum(len(w.get("nodes") or []) for w in windows)
    nodes = total_nodes or int(info.get("nodes") or 0)
    print("")
    print("  节点数     : %d（本次 dump 合计；probe 首屏只报 %s）"
          % (nodes, info.get("nodes")))
    print("  顶层窗口   : %d（已按 QQ 进程 PID 过滤，不含浏览器/编辑器）" % len(windows))
    print("  转发卡片   : %d" % len(cards))
    print("  视频类节点 : %d" % len(hints))
    print("  可点候选   : %d（video_click.py 判定，本脚本一个都不点）" % len(targets))
    print("  当前会话   : %s" % (info.get("chat") or "-"))
    print("  节点明细   : %s" % args.out)
    print("")
    print("[结论] " + summarize(windows, len(cards), nodes))
    if hints:
        print("\n视频相关节点样例（最多 8 条，看清楚内层视频长什么样）：")
        for h in hints[:8]:
            print("  d%-2s %-28s %s" % (h["depth"], h["class"][:28], h["name"][:60]))
    if targets:
        print("\n[关键] 已定位到内层视频候选 → 自动点开有戏；"
              "下一步跑 python video_click.py --commit --i-allow-ui-clicks 实测能否逼出 mp4。")
    else:
        print("\n[关键] 没定位到视频候选 → 先看 ui_probe.json 里的真实 class/name，"
              "调 --keywords；仍找不到就判「自动点开不行」，退回手动点开 + 自动归集。")
    return 0 if nodes > 30 else 3


if __name__ == "__main__":
    sys.exit(main())
