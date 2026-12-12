# -*- coding: utf-8 -*-
"""selftest_sources -- 缓存类别范围（收哪些、不收哪些）的隔离自测。

背景：2026-11-14 用户质疑「就一个？群里的媒体完全没抓到」→ 补齐 Ptt/File/Emoji。
2026-11-16 用户又说「不需要那些音频文件」「文档这个归类也去掉」→ 收窄回
图片 + 视频（表情仍默认不收）。本自测锁定新约定，并保留逃生门（--with-audio /
--with-docs）的验证，避免以后改代码的人把范围又扩大回去。
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import ctypes
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import media_sink as M  # noqa: E402
import report as R  # noqa: E402

ROOT = os.path.join(HERE, "_selftest_src_tmp")
UIN = "99900011"
NT = os.path.join(ROOT, UIN, "nt_qq", "nt_data")
OUT = os.path.join(ROOT, "out")
STATE = os.path.join(ROOT, "state.json")
MANIFEST = os.path.join(ROOT, "manifest.jsonl")

JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
GIF = b"GIF89a" + b"\x00" * 64
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64
SILK = b"\x02#!SILK_V3" + b"\x00" * 64

pass_n = 0
fail_n = 0


def check(name, got, want):
    global pass_n, fail_n
    ok = got == want
    if ok:
        pass_n += 1
    else:
        fail_n += 1
        print("  [FAIL] %s | got=%r want=%r" % (name, got, want))
    return ok


def put(rel, data, size=None):
    p = os.path.join(NT, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    body = data + b"\x00" * max(0, (size or len(data)) - len(data))
    with open(p, "wb") as f:
        f.write(body)
    return p


def cleanup():
    k = ctypes.windll.kernel32
    if not os.path.isdir(ROOT):
        return
    for dp, dn, fn in os.walk(ROOT, topdown=False):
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
        k.RemoveDirectoryW(ROOT)
    except Exception:
        pass


cleanup()
os.makedirs(NT, exist_ok=True)

# 原件（应被收）
put(r"Pic\2026-11\Ori\a.jpg", JPG, 30 * 1024)
put(r"Video\2026-11\Ori\v.mp4", MP4, 30 * 1024)
put(r"Ptt\2026-11\Ori\p.amr", SILK, 4 * 1024)          # 语音只有 4KB
put(r"File\Ori\uuid-1\doc.txt", b"hello group file", 30 * 1024)  # 无魔数，按扩展名
put(r"Emoji\2026-11\Ori\e.gif", GIF, 30 * 1024)
# 预览（默认应排除）
put(r"Pic\2026-11\Thumb\a_720.jpg", JPG, 5 * 1024)
put(r"Video\2026-11\Thumb\v_0.png", PNG, 5 * 1024)
put(r"File\Thumb\f_750.jpg", JPG, 5 * 1024)
put(r"Emoji\2026-11\Thumb\e_0.jpg", JPG, 5 * 1024)
# 小于 20KB 的图片（应被体积阈值跳过）
put(r"Pic\2026-11\Ori\tiny.jpg", JPG, 10 * 1024)

print("== 第 1 组：扫描范围（2026-11-16 收窄为 图片+视频） ==")
check("CACHE_SUBDIRS 只剩 Pic/Video/Emoji", M.CACHE_SUBDIRS,
      ("Pic", "Video", "Emoji"))
check("Ptt/File 在 DROP_SOURCES 里", M.DROP_SOURCES, ("Ptt", "File"))
rows, base = M.scan(ROOT, UIN, 0, False, False)
def norm(r):
    return r["rel"].replace("\\", "/")
rels = [norm(r) for r in rows]
check("默认只收原件不选预览", len(rows), 4)  # 图片/视频/表情/tiny
check("语音不再被扫到", any(x.startswith("Ptt/") for x in rels), False)
check("群文件本体不再被扫到", any(x.startswith("File/") for x in rels), False)
check("表情仍被扫到（默认不落盘）", any(x.startswith("Emoji/") for x in rels), True)
check("Video/Thumb 封面被排除", any("Video/Thumb" in x for x in rels), False)
check("图片与视频都在", (any(x.startswith("Pic/") for x in rels),
                      any(x.startswith("Video/") for x in rels)), (True, True))

print("== 第 1b 组：逃生门 --with-audio / --with-docs ==")
rows_gate, _ = M.scan(ROOT, UIN, 0, False, False,
                      categories=M.CACHE_SUBDIRS + ("Ptt", "File"),
                      drop_sources=(), drop_categories=())
grels = [norm(r) for r in rows_gate]
voice = [r for r in rows_gate if norm(r).startswith("Ptt/")][0]
check("开闸后语音被扫到", any(x.startswith("Ptt/") for x in grels), True)
check("语音类别为音频", voice["category"], "音频")
check("SILK 头纠正扩展名", voice["ext"], ".silk")
doc = [r for r in rows_gate if norm(r).startswith("File/Ori")][0]
check("无魔数文件按扩展名保留", doc["ext"], ".txt")
check("无魔数文件类别为文件", doc["category"], "文件")

print("== 第 2 组：体积阈值不误杀语音 ==")
check("音频阈值为 0", M.size_floor("音频", 20), 0)
check("图片阈值为 20KB", M.size_floor("图片", 20), 20 * 1024)
check("文件阈值跟随配置", M.size_floor("文件", 5), 5 * 1024)

print("== 第 3 组：--include-thumb 才收预览 ==")
rows2, _ = M.scan(ROOT, UIN, 0, True, False)
# 多出 Pic/Thumb/a_720、Video/Thumb/v_0、Emoji/Thumb/e_0（File/Thumb 不再扫）
check("含预览后多出 3 个", len(rows2) - len(rows), 3)
check("视频封面被单列", any(r["cover"] for r in rows2), True)

print("== 第 4 组：--since 时间窗 ==")
import time  # noqa: E402
newest = max(r["mtime"] for r in rows)
rows3, _ = M.scan(ROOT, UIN, newest + 1, False, False)
check("时间窗之后无候选", len(rows3), 0)

print("== 第 5 组：报告侧的类别与预览判定 ==")
check("_750 文件预览可解析", R.stem_of("d9898cde_750.jpg"), "d9898cde")
check("_0 视频封面仍可解析", R.stem_of("559c03ae_0.png"), "559c03ae")
check("语音类别", R.kind_of(r"Ptt\2026-11\Ori\p.amr"), "语音")
check("群文件本体类别", R.kind_of(r"File\Ori\uuid-1\doc.txt"), "群文件本体")
check("文件预览类别", R.kind_of(r"File\Thumb\f_750.jpg"), "文件预览")
check("表情类别", R.kind_of(r"Emoji\2026-11\Ori\e.gif"), "表情")
check("原有图片类别不回归", R.kind_of(r"Pic\2026-11\Ori\a.jpg"), "图片原件")

print("== 第 6 组：pending 只算真正会归集的类别 ==")
st = {}
pend = R.pending(rows, st, min_kb=20)
check("语音不进待收", any(norm(r).startswith("Ptt/") for r in pend), False)
check("群文件不进待收", any(norm(r).startswith("File/") for r in pend), False)
check("tiny 图片被阈值挡掉", any("tiny.jpg" in norm(r) for r in pend), False)
check("合格图片进入待收", any(norm(r).startswith("Pic/") for r in pend), True)

print("== 第 7 组：真实子进程 dry-run（端到端参数通路）==")
cmd = [sys.executable, os.path.join(HERE, "media_sink.py"), "--dry-run",
       "--all-categories",
       "--data-root", ROOT, "--uin", UIN, "--out", OUT,
       "--state", STATE, "--manifest", MANIFEST]
r = subprocess.run(cmd, cwd=HERE, capture_output=True, text=True,
                   errors="ignore", timeout=60)
out = (r.stdout or "") + (r.stderr or "")
check("子进程退出码 0", r.returncode, 0)
# 收窄后：合格原件只剩 图片 1 + 视频 1；表情默认跳过 1，tiny 太小跳过 1
check("试运行报告新增 2 个（只有图片+视频）", "新增 2" in out, True)
check("试运行报告表情跳过 1 个", "表情跳过 1" in out, True)
check("试运行报告太小跳过 1 个", "太小跳过 1" in out, True)
check("试运行未写 state", os.path.exists(STATE), False)
if "新增 2" not in out:
    print("    子进程输出尾部:", out.strip()[-500:])

# 逃生门：显式 --with-emoji / --with-audio / --with-docs 时对应类别要回来
cmd2 = cmd + ["--with-emoji"]
r2 = subprocess.run(cmd2, cwd=HERE, capture_output=True, text=True,
                    errors="ignore", timeout=60)
out2 = (r2.stdout or "") + (r2.stderr or "")
check("--with-emoji 时新增 3 个（表情也收）", "新增 3" in out2, True)
cmd3 = cmd + ["--with-audio", "--with-docs"]
r3 = subprocess.run(cmd3, cwd=HERE, capture_output=True, text=True,
                    errors="ignore", timeout=60)
out3 = (r3.stdout or "") + (r3.stderr or "")
check("--with-audio --with-docs 时新增 4 个", "新增 4" in out3, True)
if "新增 4" not in out3:
    print("    逃生门输出尾部:", out3.strip()[-500:])

cleanup()
print("\n结果：%s/%s 通过" % (pass_n, pass_n + fail_n))
sys.exit(0 if fail_n == 0 else 1)
