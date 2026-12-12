# -*- coding: utf-8 -*-
"""probe_thread_read -- 只读探针：确认新 QQ（QQNT）当前会话的消息文本能不能读出来。

背景（2026-11-16）：链接整理管道只接了老 QQ 的 Msg3.0.db；新 QQ 的 nt_msg.db
是页面级加密（改头也打不开），所以只能走 UIA 读屏幕。这个探针**不点任何东西**，
只回答三个问题：
  1. 现在能不能拿到 QQ 主窗口的 UIA 树；
  2. 当前会话是哪个、能读出几条 ml-item、文本完不完整；
  3. 会话里有没有可识别为「[聊天记录]」（合并转发）的消息项。

用法：
    runtime\\python\\python.exe _开发自测\\probe_thread_read.py
"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import thread_expand as T  # noqa: E402
import watch_ui as W  # noqa: E402


def main():
    a = W.UIAAdapter()
    try:
        info = a.setup(allow_any_visible=True)
    except Exception as e:
        print("[FAIL] 连不上 QQ 窗口：%s: %s" % (type(e).__name__, e))
        return 2
    print("[OK] 窗口 hwnd=%s area=%s visible=%s" % (info["hwnd"], info["area"], info["visible"]))
    print("[OK] UIA 节点数（≤400）= %d" % a.node_count())

    chat = a.current_chat()
    print("[会话] 当前打开：%r  是否群聊=%s" % (chat, a.is_group()))

    msgs = T.read_uia_items(a, None)
    print("[消息] 读到 %d 条 ml-item（thread_expand 读法）" % len(msgs))
    for m in msgs[-8:]:
        t = (m.get("text") or "").replace("\n", " ")
        print("   id=%-22s sender=%-12r when=%-18r card=%-5s text=%s"
              % (str(m.get("id"))[:22], (m.get("sender") or "")[:12],
                 m.get("when_raw") or m.get("when"), m.get("has_card"), t[:60]))

    cards = [m for m in msgs if m.get("has_card")]
    print("[判定] 其中合并转发卡片 %d 张" % len(cards))
    for m in cards[:5]:
        print("   id=%s text=%s" % (str(m.get("id"))[:22],
                                    (m.get("text") or "")[:90]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
