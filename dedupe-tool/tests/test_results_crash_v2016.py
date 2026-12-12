# -*- coding: utf-8 -*-
"""v2.0.16 回归：坏时间戳不能再让「结果接口」整体崩掉。

现象：扫完 528473 条、算出 128 个重复组，右边一片空白，只剩操作日志。
根因：E 盘有 11 个文件 mtime = -28800（打包机把时区偏移当时间戳写进去），
Windows 的 time.localtime(-28800) 抛 OSError [Errno 22]；
/api/results 逐文件调 human_time，一个坏值就抛出去 → handler 异常 →
连接被关 → 前端 fetch 直接失败 → 面板永远不渲染。
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
sys.path.insert(0, SRC)

from dedupe import util                                          # noqa: E402
from dedupe.server import group_payload                          # noqa: E402

FAIL = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAIL.append(msg)


def main():
    print("[1] 坏时间戳不能抛异常")
    for bad in (-28800, -1, 0, None, 1e18, 4102444801, "abc", float("nan")):
        try:
            got = util.human_time(bad)
            check(got == "-", "human_time(%r) => %r" % (bad, got))
        except Exception as e:
            check(False, "human_time(%r) 抛了 %s: %s" % (bad, type(e).__name__, e))

    print("[2] 正常时间戳照旧格式化")
    got = util.human_time(1793471738)
    check(got.startswith("2026-") or got.startswith("2027-"), "=> %s" % got)

    print("[3] 含坏 mtime 的组仍能序列化成 JSON")
    g = {"key": "123|abc", "size": 123, "kind": "video",
         "files": [{"path": "E:\\视频3\\坏包.mp4", "name": "坏包.mp4",
                    "size": 123, "mtime": -28800, "missing": False},
                   {"path": "F:\\副本\\坏包.mp4", "name": "坏包.mp4",
                    "size": 123, "mtime": 1793471738, "missing": False}]}
    try:
        p = group_payload(g)
        blob = json.dumps({"groups": [p]}, ensure_ascii=False).encode("utf-8")
        check(b'"mtime_h": "-"' in blob or '"mtime_h": "-"' in blob.decode("utf-8"),
              "mtime_h 落成 '-'，整组可序列化")
        check(p["alive_count"] == 2 and p["reclaimable"] == 123,
              "统计口径不受影响")
    except Exception as e:
        check(False, "group_payload 抛了 %s: %s" % (type(e).__name__, e))

    print("[4] 结果接口要有兜底，界面要能重试")
    srv = open(os.path.join(SRC, "dedupe", "server.py"), encoding="utf-8").read()
    seg = srv.split('if path == "/api/results":', 1)[-1][:900]
    check("except Exception" in seg and '"error"' in seg,
          "/api/results 包了 try/except 并回 error")
    ui = open(os.path.join(SRC, "dedupe", "ui.html"), encoding="utf-8").read()
    seg2 = ui.split("else if(!DONE_HANDLED){", 1)[-1][:800]
    check("await loadResults()" in seg2 and
          seg2.index("await loadResults()") < seg2.index("DONE_HANDLED=true"),
          "先拉结果、成功后才置 DONE_HANDLED（失败会自动重试）")
    check("LOAD_FAILS" in seg2, "失败次数会显示出来，不再静默")

    print("\nRESULT:", "PASS" if not FAIL else "FAIL(%d)" % len(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
