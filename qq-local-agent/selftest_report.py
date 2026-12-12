# -*- coding: utf-8 -*-
"""selftest_report -- 接收报告纯函数离线自测，不碰真实缓存、不写盘。"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import report as R  # noqa: E402

PASS = [0]
FAIL = [0]


def check(name, got, want, extra=""):
    if got == want:
        PASS[0] += 1
    else:
        FAIL[0] += 1
        print("  [FAIL] %s: got=%r want=%r %s" % (name, got, want, extra))


print("== 第 1 组：路径分类 ==")
check("Thumb 目录判为预览", R.is_thumb(r"Pic\2026-11\Thumb\a_0.jpg"), True)
check("Ori 目录判为原件", R.is_thumb(r"Pic\2026-11\Ori\a.jpg"), False)
check("正斜杠同样生效", R.is_thumb("Video/2026-11/Thumb/a_0.png"), True)
check("图片原件类别", R.kind_of(r"Pic\2026-11\Ori\a.jpg"), "图片原件")
check("图片预览类别", R.kind_of(r"Pic\2026-11\Thumb\a_720.jpg"), "图片预览")
check("视频原件类别", R.kind_of(r"Video\2026-11\Ori\a.mp4"), "视频原件")
check("视频封面类别", R.kind_of(r"Video\2026-11\Thumb\a_0.png"), "视频封面")

print("== 第 2 组：缩略图 stem 提取 ==")
check("_0.png 提取", R.stem_of("559c03ae7650a903ce1aab382d55ce35_0.png"),
      "559c03ae7650a903ce1aab382d55ce35")
check("_720.jpg 提取", R.stem_of("84913e041795d15cbbbceb66d4958b80_720.jpg"),
      "84913e041795d15cbbbceb66d4958b80")
check("普通原件不提取", R.stem_of("7b0e20dabee63f7c26ecf4da43b43818.jpg"), "")
check("stem 含下划线保留", R.stem_of("a_b_0.png"), "a_b")
check("带路径也能提取", R.stem_of(r"C:\x\Thumb\abc_0.JPG"), "abc")

print("== 第 3 组：日志解析（含负例）==")
lines = [
    "[20:44:09] 启动（间隔 5s，模式 试运行）\n",
    "[20:56:15] 启动（间隔 20s，模式 落盘）\n",
    "[21:00:00] 第 12 轮：无新增（缓存没有新原件）\n",
    "[22:23:52] 第 258 轮：新增 1 个文件 → 已归入 output\\\n",
    "[22:24:12] 第 259 轮：新增 2 个文件 → 已归入 output\\\n",
    "[20:38:32] 第 4200 轮：无新增（缓存没有新原件）\n",
]
info = R.parse_log(lines)
check("最后启动取最新一条", "20:56:15" in info["last_start"], True)
check("最后新增取最新一条", "第 259 轮" in info["last_new"], True)
check("最后轮次", info["last_round"], "4200")
check("累计自动新增", info["new_total"], 3)
check("无新增不误计", R.parse_log([lines[2]])["new_total"], 0)
check("空日志不崩", R.parse_log([])["last_round"], "")

print("== 第 4 组：待收判定 ==")
rows = [
    {"rel": r"Pic\2026-11\Ori\a.jpg", "size": 30 * 1024},
    {"rel": r"Pic\2026-11\Ori\b.jpg", "size": 5 * 1024},
    {"rel": r"Pic\2026-11\Ori\c.jpg", "size": 100 * 1024},
]
check("过滤太小与已处理", len(R.pending(rows, {"Pic\\2026-11\\Ori\\c.jpg": {}})), 1)
check("待收项正是 a", R.pending(rows, {"Pic\\2026-11\\Ori\\c.jpg": {}})[0]["rel"], rows[0]["rel"])
check("全部已处理则为空", len(R.pending(rows, {r["rel"]: {} for r in rows})), 0)
em = [{"rel": "Emoji\\2026-11\\Ori\\e.jpg", "size": 90 * 1024, "category": "图片",
       "source": "Emoji"}]
check("表情默认不算待收（用户 11-15：群签到表情不收）", len(R.pending(em, {})), 0)
check("给了 with_emoji 才算待收", len(R.pending(em, {}, with_emoji=True)), 1)

print("== 第 5 组：只有预览没原件 ==")
t = time.time()
files = [
    {"rel": r"Pic\2026-11\Ori\has_ori.jpg", "mtime": t - 500},
    {"rel": r"Pic\2026-11\Thumb\has_ori_0.jpg", "mtime": t - 400},
    {"rel": r"Pic\2026-11\Thumb\only_preview_0.jpg", "mtime": t - 300},
    {"rel": r"Pic\2026-11\Thumb\only_preview_720.jpg", "mtime": t - 290},
    {"rel": r"Video\2026-11\Thumb\vid_0.png", "mtime": t - 100},
]
g = R.orphan_previews(files)
check("只报没有原件的组", len(g), 2)
check("组按最新时间倒序", g[0][0], "vid")
check("同组预览聚合", len(dict(g)["only_preview"]), 2)
check("有原件的组被排除", "has_ori" in dict(g), False)
check("视频封面被识别为孤立", "vid" in dict(g), True)

print("== 第 6 组：格式化 ==")
check("KB 格式", R.fmt_size(2048), "2.0 KB")
check("MB 格式", R.fmt_size(2 * 1024 * 1024), "2.00 MB")
check("零时间戳", R.fmt_time(0), "-")

print("\n结果：%s/%s 通过" % (PASS[0], PASS[0] + FAIL[0]))
sys.exit(0 if FAIL[0] == 0 else 1)
