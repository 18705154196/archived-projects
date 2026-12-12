# -*- coding: utf-8 -*-
"""probe_msg_tree -- 只读：dump 一条 ml-item 的子树，定位消息正文挂在哪个属性上。

2026-11-16：probe_thread_read 能读到 6 条 ml-item，sender 有值但 text 全空，
说明 watch_ui.messages() 依赖的 `message-content__wrapper` 在当前 QQ 版本里
不再是文本载体。这个脚本只读遍历，不点任何东西。
"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import watch_ui as W  # noqa: E402


def main():
    a = W.UIAAdapter()
    a.setup(allow_any_visible=True)
    print("hwnd=%s 当前会话=%r" % (a.hwnd, a.current_chat()))

    items = [c for c, _ in a.walk()
             if "ml-item" in str(a.attr(c, "ClassName") or "")]
    print("ml-item 数 = %d" % len(items))
    if not items:
        return 1

    for idx in (0, len(items) - 1):
        ctl = items[idx]
        print("\n===== ml-item[%d] id=%s class=%r"
              % (idx, a.attr(ctl, "AutomationId"), a.attr(ctl, "ClassName")))
        for c, d in a.walk(ctl, max_depth=14):
            if d > 11:
                continue
            cls = str(a.attr(c, "ClassName") or "")
            nm = str(a.attr(c, "Name") or "").replace("\n", "\\n")
            aid = str(a.attr(c, "AutomationId") or "")
            ctype = str(a.attr(c, "ControlTypeName") or "")
            val = ""
            try:
                vp = c.GetValuePattern()
                if vp:
                    val = str(vp.Value or "")
            except Exception:
                pass
            print("  %s%s [%s] cls=%r name=%r aid=%r val=%r"
                  % ("  " * d, "└", ctype, cls[:34], nm[:60], aid[:18], val[:40]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
