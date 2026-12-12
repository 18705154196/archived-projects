# -*- coding: utf-8 -*-
"""端到端实证：常驻归集的一轮，真会把「刚点开的媒体」自动落盘且增量不重复。

完全隔离：模拟缓存、output、state / sessions / manifest 全在 _e2e_tmp 下。
绝不碰真实 QQ 缓存与 D:\\qq-local-agent\\state.json；不联网、不加载 UIA、
不发窗口消息、不重启 QQ、不删任何源缓存。

这是对「点开 QQ 之后，它是不是真的在自动干活」的回答：走的是 serve.one_round
这条真实调度路径，由它启动 media_sink.py --commit 子进程，不是模拟返回值。
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import ctypes
import hashlib
import json
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import serve  # noqa: E402
import run  # noqa: E402

ROOT = os.path.join(HERE, "_e2e_tmp")
UIN = "e2e0001"
CACHE = os.path.join(ROOT, "cache")
NT = os.path.join(CACHE, UIN, "nt_qq", "nt_data")
OUT = os.path.join(ROOT, "output")
STATE = os.path.join(ROOT, "state.json")
SESSIONS = os.path.join(ROOT, "sessions.jsonl")
MANIFEST = os.path.join(ROOT, "manifest.jsonl")
REAL_STATE = os.path.join(HERE, "state.json")
# 隔离哨兵：不能用模糊的 "e2e" 子串做断言 —— md5 缓存名里偶然就会出现
# （实测 ae2e03df…amr / c7c7e1046b…e2e826185.amr 都造成过假阳性）。
SENTINEL = "qqla_e2e_"

PASS = [0]
FAIL = [0]


def check(name, got, want, extra=""):
    if got == want:
        PASS[0] += 1
    else:
        FAIL[0] += 1
        print(f"  [FAIL] {name}: got={got!r} want={want!r} {extra}")


def native_remove_tree(p):
    """自建临时目录用原生删除（不进回收站、不覆写任何已有文件）。"""
    k = ctypes.windll.kernel32
    if not os.path.isdir(p):
        return
    for dp, dn, fn in os.walk(p, topdown=False):
        for f in fn:
            try:
                k.DeleteFileW(os.path.join(dp, f))
            except Exception:
                pass
        for d in dn:
            try:
                k.RemoveDirectoryW(os.path.join(dp, d))
            except Exception:
                pass
    try:
        k.RemoveDirectoryW(p)
    except Exception:
        pass


def put(rel, data):
    p = os.path.join(NT, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data)
    return p


def out_files():
    return [os.path.join(dp, f) for dp, _, fn in os.walk(OUT) for f in fn]


def sig(p):
    """真实状态文件的指纹，用于证明端到端验证没有污染它。"""
    if not os.path.isfile(p):
        return "none"
    b = open(p, "rb").read()
    return (len(b), hashlib.sha256(b).hexdigest()[:12])


# _sniff 要求 >20KB（--min-kb 20 默认），头必须真实，尾随数据不会被覆写既有文件
JPG = b"\xff\xd8\xff\xe0" + b"\x11" * (24 * 1024)
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x22" * (32 * 1024)

cfg = {
    "uin": UIN, "data_root": CACHE, "output": OUT,
    "state": STATE, "sessions": SESSIONS, "manifest": MANIFEST,
    "video_only": False,   # 这条链路测全类别（图片/语音都要收）
}

before = sig(REAL_STATE)
native_remove_tree(ROOT)
os.makedirs(NT, exist_ok=True)

# 隔离必须真的生效：参数里不能出现项目默认状态路径
argv_iso = run.sink_argv(cfg, dry_run=False)
check("隔离参数不含真实 state", REAL_STATE not in argv_iso, True)
check("隔离参数指向临时 state", STATE in argv_iso, True)

print("== 第 1 组：空缓存，一轮不应误报 ==")
rc, out, new = serve.one_round(cfg, dry_run=False)
check("退出码 0", rc, 0, out[-200:])
check("空缓存新增 0", new, 0)

print("== 第 2 组：模拟「点开一张图」，常驻一轮自动落盘 ==")
pic = put(os.path.join("Pic", "2026-11", "Ori", SENTINEL + "a_720.png"), JPG)  # 扩展名骗人，实为 JPEG
rc, out, new = serve.one_round(cfg, dry_run=False)
check("退出码 0", rc, 0, out[-200:])
check("自动抓到 1 个新增", new, 1)
files = out_files()
check("output 落盘 1 个", len(files), 1)
if files:
    check("伪扩展名按文件头纠正为 .jpg", os.path.splitext(files[0])[1].lower(), ".jpg")
check("源缓存未被删除", os.path.isfile(pic), True)
try:
    check("state 记 1 条", len(json.load(open(STATE, encoding="utf-8"))), 1)
except Exception as e:
    check("state 可读", False, True, str(e))

print("== 第 3 组：立刻复跑，增量游标应阻止重复 ==")
rc, out, new = serve.one_round(cfg, dry_run=False)
check("复跑新增 0", new, 0)
check("output 仍 1 个", len(out_files()), 1)

print("== 第 4 组：再「点开一个视频」，应只收新增那一个 ==")
vid = put(os.path.join("Video", "2026-11", "Ori", SENTINEL + "b.mp4"), MP4)
rc, out, new = serve.one_round(cfg, dry_run=False)
check("视频新增 1 个", new, 1)
files = out_files()
check("output 共 2 个", len(files), 2)
check("识别出 mp4", any(f.lower().endswith(".mp4") for f in files), True)
check("源视频未被删除", os.path.isfile(vid), True)
try:
    check("manifest 2 行", sum(1 for _ in open(MANIFEST, encoding="utf-8")), 2)
except Exception as e:
    check("manifest 可读", False, True, str(e))
try:
    check("同盘硬链接 st_nlink>=2", os.stat(vid).st_nlink >= 2, True)
except Exception as e:
    check("硬链接可查", False, True, str(e))

print("== 第 5 组：隔离性 —— 真实数据一个字节没被 e2e 碰过 ==")
# 常驻实例可能同时在正常写真实 state，故用语义断言（不混入 e2e 条目），
# 并额外校验内容指纹未变；两者任一被污染都算失败。
check("真实 state.json 内容未变", sig(REAL_STATE), before)
real = json.load(open(REAL_STATE, encoding="utf-8"))
check("真实 state 未混入 e2e 条目", any(SENTINEL in str(k) for k in real), False)
real_out = [f for dp, _, fn in os.walk(os.path.join(HERE, "output")) for f in fn]
check("真实 output 未混入 e2e 文件", any(SENTINEL in f for f in real_out), False)

native_remove_tree(ROOT)
check("临时目录已清理", os.path.exists(ROOT), False)

print("\n结果：%s/%s 通过" % (PASS[0], PASS[0] + FAIL[0]))
sys.exit(0 if FAIL[0] == 0 else 1)
