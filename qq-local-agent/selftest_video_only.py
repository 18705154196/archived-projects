# -*- coding: utf-8 -*-
"""离线自测：仅视频归集 / 启动器主进程判定 / 只读验证纯函数。不碰 QQ、不联网。"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import media_sink as M  # noqa: E402
import run as R  # noqa: E402
import launch_qq_accessible as L  # noqa: E402
import verify_ui as V  # noqa: E402

PASS = 0
FAIL = 0


def check(name, got, want):
    global PASS, FAIL
    if got == want:
        PASS += 1
    else:
        FAIL += 1
        print("  [FAIL] %s: got=%r want=%r" % (name, got, want))


# --- 1. 仅视频过滤（纯函数） ---
rows = [
    {"bucket": "视频", "category": "视频", "rel": "a.mp4"},
    {"bucket": "封面", "category": "图片", "rel": "a.jpg"},
    {"bucket": "音频", "category": "音频", "rel": "a.amr"},
    {"bucket": "图片", "category": "图片", "rel": "b.jpg"},
    {"bucket": "文档", "category": "文档", "rel": "x.txt"},
    {"bucket": "视频", "category": "视频", "rel": "b.mp4"},
]
check("只留视频原件", [r["rel"] for r in M.video_only_rows(rows)], ["a.mp4", "b.mp4"])
check("空输入", M.video_only_rows([]), [])
check("封面被排除", M.video_only_rows([rows[1]]), [])
check("视频封面 bucket 不等于视频", rows[1]["bucket"] == "视频", False)

# --- 2. 编排参数透传 ---
cfg = {"uin": "123", "data_root": "D:/x", "output": "D:/o",
       "state": "D:/s.json", "sessions": "D:/ss.jsonl",
       "manifest": "D:/m.jsonl", "video_only": True}
argv = R.sink_argv(cfg)
check("配置开启仅视频 -> 带参数", "--only-video" in argv, True)
check("仅视频仍保留 --commit", "--commit" in argv, True)
check("默认不带仅视频", "--only-video" in R.sink_argv(dict(cfg, video_only=False)), False)
check("普通配置不带仅视频", "--only-video" in R.sink_argv({}), False)
check("真实 config.json 已改为收全类别（2026-11-15 用户要图了）",
      R.load_cfg(os.path.join(BASE, "config.json")).get("video_only"), False)
check("真实 config.json 默认不收表情（群签到表情包）",
      R.load_cfg(os.path.join(BASE, "config.json")).get("emoji"), False)

# --- 3. QQNT 主进程判定（残留老版壳不能挡启动） ---
QQ = L.QQ_EXE
OLD = r"F:\Program Files (x86)\Tencent\QQ\Bin\QQ.exe"
check("QQNT 主进程", L.is_qqnt_main({"cmd": '"%s"' % QQ, "exe": QQ}), True)
check("QQNT 带开关", L.is_qqnt_main({"cmd": '"%s" %s' % (QQ, L.FLAG), "exe": QQ}), True)
check("exe 缺失但命令行可判", L.is_qqnt_main({"cmd": '"%s" %s' % (QQ, L.FLAG), "exe": ""}), True)
check("老版 IPC 壳", L.is_qqnt_main({"cmd": '"%s" /hosthwnd=131860' % OLD, "exe": OLD}), False)
check("renderer 子进程", L.is_qqnt_main({"cmd": '"%s" --type=renderer' % QQ, "exe": QQ}), False)
check("空行", L.is_qqnt_main({}), False)

# --- 4. 只读验证的门禁与判定 ---
check("带开关进程能被识别",
      len(V.flagged([{"pid": 1, "cmd": "QQ " + V.FLAG}, {"pid": 2, "cmd": "QQ"}])), 1)
check("无开关时拒绝",
      V.flagged([{"pid": 1, "cmd": "QQ"}, {"pid": 2, "cmd": "QQ --type=gpu"}]), [])
check("视频名命中", V.is_video_hint({"name": "视频消息", "class": "ml-item"}), True)
check("播放器类名命中", V.is_video_hint({"name": "", "class": "video-player"}), True)
check("下载入口命中", V.is_video_hint({"name": "下载原视频", "class": ""}), True)
check("无关节点不命中", V.is_video_hint({"name": "群公告", "class": "ml-item"}), False)
check("未就绪结论", "不通过" in V.summarize([], 0, 7), True)
check("就绪结论", "通过" in V.summarize([{"nodes": []}], 2, 120), True)
check("就绪结论带窗口数", "2 个" in V.summarize([{}, {}], 3, 120), True)

print("selftest_video_only: %d passed, %d failed" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
