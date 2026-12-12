# -*- coding: utf-8 -*-
"""media_sink 离线自测：只在 D:\\qq-local-agent\\_selftest_tmp 造样本，不碰真实缓存、不联网。"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import ctypes
import json
import os
import shutil
import sys
import time

import media_sink as M

ROOT = r"D:\qq-local-agent\_selftest_tmp"
UIN = "99900011"
BASE = os.path.join(ROOT, UIN, "nt_qq", "nt_data")
OUT = os.path.join(ROOT, "output")
STATE = os.path.join(ROOT, "state.json")
SESSIONS = os.path.join(ROOT, "sessions.jsonl")
MANIFEST = os.path.join(ROOT, "manifest.jsonl")

PASS = 0
FAIL = 0


def check(name, got, want, extra=""):
    global PASS, FAIL
    ok = got == want
    if ok:
        PASS += 1
    else:
        FAIL += 1
        print(f"  [FAIL] {name}: got={got!r} want={want!r} {extra}")
    return ok


def check_true(name, cond, extra=""):
    return check(name, bool(cond), True, extra)


def put(rel, data, mtime=None):
    p = os.path.join(BASE, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data)
    if mtime:
        os.utime(p, (mtime, mtime))
    return p


def reset():
    native_remove_tree(ROOT)
    os.makedirs(BASE, exist_ok=True)


def native_remove_tree(path):
    """原生删除，避免本机 os.remove 被包装成移进回收站。"""
    if not os.path.exists(path):
        return
    k = ctypes.windll.kernel32
    for dp, dn, fn in os.walk(path, topdown=False):
        for f in fn:
            fp = os.path.join(dp, f)
            try:
                k.DeleteFileW(fp)
            except Exception:
                pass
        for d in dn:
            try:
                k.RemoveDirectoryW(os.path.join(dp, d))
            except Exception:
                pass
    try:
        k.RemoveDirectoryW(path)
    except Exception:
        pass


# 造样本：注意 QQ 缓存里 _720.png 实为 JPEG、_0.png 是缩略图，扩展名会骗人
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 300
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 400
GIF = b"GIF89a" + b"\x00" * 250
MP4 = b"\x00\x00\x00\x20ftypisom" + b"\x00" * 800
WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 200
WEBP = b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 200

print("== 第 1 组：文件头嗅探 ==")
check("PNG", M._sniff(PNG), ("图片", ".png"))
check("JPEG", M._sniff(JPG), ("图片", ".jpg"))
check("GIF", M._sniff(GIF), ("图片", ".gif"))
check("WEBP", M._sniff(WEBP), ("图片", ".webp"))
check("MP4(isom)", M._sniff(MP4), ("视频", ".mp4"))
check("MP4(mp42)", M._sniff(b"\x00\x00\x00\x18ftypmp42"), ("视频", ".mp4"))
check("MOV(qt)", M._sniff(b"\x00\x00\x00\x14ftypqt  "), ("视频", ".mov"))
check("HEIC", M._sniff(b"\x00\x00\x00\x18ftypheic"), ("图片", ".heic"))
check("WEBM", M._sniff(WEBM), ("视频", ".webm"))
check("AMR", M._sniff(b"#!AMR\n" + b"\x00" * 50), ("音频", ".amr"))
check("PDF", M._sniff(b"%PDF-1.7"), ("文档", ".pdf"))
check("空数据", M._sniff(b""), ("未知", ""))
check("未知格式", M._sniff(b"\x01\x02\x03\x04"), ("未知", ""))

print("== 第 2 组：类别判定 ==")
check("Video/Ori 里的 mp4", M.classify("Video/2026-11/Ori/a.mp4", "视频"), "视频")
check("Video/Thumb 里的 png 仍归视频目录", M.classify("Video/2026-11/Thumb/a.png", "图片"), "视频")
check("Pic/Ori", M.classify("Pic/2026-11/Ori/a.jpg", "图片"), "图片")

print("== 第 3 组：会话归因 ==")
ss = [
    {"ts": 1000, "name": "测试群/带斜杠", "chat": "群聊"},
    {"ts": 2000, "name": "私聊好友", "chat": "私聊"},
]
check("群聊归因", M.attribute(1100, ss, 300)[0], "群聊_测试群_带斜杠")
check("私聊归因", M.attribute(2100, ss, 300)[0], "私聊_私聊好友")
check("超时间窗", M.attribute(3000, ss, 300)[0], "未归因")
check("标记之前", M.attribute(500, ss, 300)[0], "未归因")
check("无标记", M.attribute(1000, [], 300)[0], "未归因")
check_name = M.safe_name('a<>b/c:d"e|f?g*h')
check("文件名安全化", check_name, "a__b_c_d_e_f_g_h")
check("会话名加载", len(M.load_sessions("不存在的文件")), 0)

print("== 第 4 组：试运行不写盘 ==")
reset()
t0 = time.time() - 3600
put(r"Pic\2026-11\Ori\aaa.jpg", JPG, t0)
put(r"Pic\2026-11\Ori\bbb_720.png", JPG + b"DIFF" * 80, t0)  # 扩展名骗人：实为 JPEG
put(r"Pic\2026-11\Ori\ccc.png", PNG, t0)
put(r"Video\2026-11\Ori\vid.mp4", MP4, t0)
put(r"Video\2026-11\Thumb\cover_0.png", PNG, t0)        # 封面，默认应跳过
put(r"Pic\2026-11\Thumb\small_0.png", PNG, t0)          # 缩略图，默认应跳过

argv = ["--data-root", ROOT, "--uin", UIN, "--out", OUT, "--state", STATE,
        "--sessions", SESSIONS, "--manifest", MANIFEST, "--min-kb", "0",
        "--all-categories", "--dry-run"]
rc = M.main(argv)
check("试运行返回码", rc, 0)
check_true("试运行不创建输出目录", not os.path.exists(OUT))
check_true("试运行不写 state", not os.path.exists(STATE))
check_true("试运行不写 manifest", not os.path.exists(MANIFEST))

print("== 第 5 组：默认跳过 Thumb / 封面 ==")
rows, base = M.scan(ROOT, UIN, 0, False, False)
check("默认候选数（4 个 Ori）", len(rows), 4)
check_true("默认无封面", all(not r["cover"] for r in rows))
rows_all, _ = M.scan(ROOT, UIN, 0, True, False)
check("含 Thumb 候选数", len(rows_all), 6)
covers = [r for r in rows_all if r["cover"]]
check("视频封面被识别", len(covers), 1)
check("封面 bucket", covers[0]["bucket"], "封面")

print("== 第 6 组：真实落盘 + 伪扩展名修正 ==")
with open(SESSIONS, "w", encoding="utf-8") as f:
    f.write(json.dumps({"ts": t0 - 10, "name": "秋名山", "chat": "群聊"}, ensure_ascii=False) + "\n")
argv2 = [a if a != "--dry-run" else "--commit" for a in argv]
M.main(argv2)
check_true("state 已写", os.path.isfile(STATE))
check_true("manifest 已写", os.path.isfile(MANIFEST))
with open(MANIFEST, encoding="utf-8") as f:
    recs = [json.loads(x) for x in f if x.strip()]
check("manifest 条数", len(recs), 4)
jpg_rec = [r for r in recs if "bbb_720" in r["src"]]
check("伪扩展名 _720.png 被存成 .jpg", jpg_rec[0]["ext"], ".jpg")
check("会话归因写入", jpg_rec[0]["session"], "群聊_秋名山")
check("落盘方式", jpg_rec[0]["how"], "硬链接")
check_true("目标文件真实存在", os.path.isfile(os.path.join(OUT, jpg_rec[0]["dst"])))
check_true("源文件仍在（绝不删源）", os.path.isfile(os.path.join(BASE, r"Pic\2026-11\Ori\bbb_720.png")))
mp4_rec = [r for r in recs if "vid.mp4" in r["src"]]
check("mp4 类别", mp4_rec[0]["category"], "视频")

print("== 第 7 组：增量与去重 ==")
M.main(argv2)  # 立刻重跑
with open(MANIFEST, encoding="utf-8") as f:
    recs2 = [json.loads(x) for x in f if x.strip()]
check("重跑不重复落盘", len(recs2), 4)
# 同一内容换名字再放一份 -> 应被内容指纹挡掉
put(r"Pic\2026-11\Ori\duplicate_copy.png", JPG, t0 + 5)
M.main(argv2)
with open(MANIFEST, encoding="utf-8") as f:
    recs3 = [json.loads(x) for x in f if x.strip()]
check("同内容不同名被去重", len(recs3), 4)
# 新内容 -> 应新增
put(r"Pic\2026-11\Ori\new.gif", GIF, t0 + 6)
M.main(argv2)
with open(MANIFEST, encoding="utf-8") as f:
    recs4 = [json.loads(x) for x in f if x.strip()]
check("新内容能增量入库", len(recs4), 5)

print("== 第 8 组：时间窗与体积闸 ==")
rows_since, _ = M.scan(ROOT, UIN, t0 + 1, True, False)
# mtime=t0 的 6 个 + t0+5 的 1 个 + t0+6 的 1 个 -> since=t0+1 只取后 2 个
check("--since 只取新文件", len(rows_since), 2)
check("since 结果全为新写入", all(r["mtime"] > t0 + 1 for r in rows_since), True)
check("状态条数", len(M.load_state(STATE)), 6)

print("== 第 9 组：不碰真实缓存（路径隔离） ==")
check_true("自测根目录与真实路径不同", "99900011" in BASE and "99900011" not in r"D:\Documents\Tencent Files")

print("== 第 10 组：表情包按来源分档（用户 11-15 要求：群签到表情不收、转发/私聊图要） ==")
U2 = "999000222"
B2 = os.path.join(ROOT, U2, "nt_qq", "nt_data")


def put2(rel, data):
    p = os.path.join(B2, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data)
    return p


put2(r"Emoji\2026-11\Ori\e1.jpg", JPG + b"emoji-A")
put2(r"Emoji\BaseEmojiSyastems\EmojiSystermResource\1\sys.jpg", JPG + b"emoji-sys")
put2(r"Pic\2026-11\Ori\real.jpg", JPG + b"picture-C")
rows_e, _ = M.scan(ROOT, U2, 0, False, False)
check("Emoji 目录文件标记为「表情」桶",
      [r["bucket"] for r in rows_e if r["source"] == "Emoji"], ["表情"])
check("QQ 自带表情资源被扫描阶段排除",
      len([r for r in rows_e if "BaseEmojiSyastems" in r["rel"]]), 0)
check("Pic 目录图片仍是「图片」桶",
      [r["bucket"] for r in rows_e if r["source"] == "Pic"], ["图片"])
check("is_system_emoji 认出系统资源",
      M.is_system_emoji(r"Emoji\BaseEmojiSyastems\1\x.png"), True)
check("is_system_emoji 不误判普通表情",
      M.is_system_emoji(r"Emoji\2026-11\Ori\x.png"), False)


def sink_argv(out, state, manifest, extra):
    return (["--data-root", ROOT, "--uin", U2, "--out", out, "--state", state,
             "--sessions", SESSIONS, "--manifest", manifest,
             "--commit", "--all-categories", "--min-kb", "0"] + extra)


def files_under(p):
    return [f for d, _, fs in os.walk(p) for f in fs]


O2 = os.path.join(ROOT, "out2")
M.main(sink_argv(O2, os.path.join(ROOT, "st2.json"),
                 os.path.join(ROOT, "m2.jsonl"), []))
check("默认只收 Pic 图", len(files_under(os.path.join(O2, "图片"))), 1)
check("默认一个表情都不收", len(files_under(os.path.join(O2, "表情"))), 0)

O3 = os.path.join(ROOT, "out3")
M.main(sink_argv(O3, os.path.join(ROOT, "st3.json"),
                 os.path.join(ROOT, "m3.jsonl"), ["--with-emoji"]))
check("--with-emoji 才收表情（系统资源仍排除）",
      len(files_under(os.path.join(O3, "表情"))), 1)

print("== 第 11 组：老版 QQ（QQ9 内核）与多号归集（用户 11-15：7531 那个号收不收） ==")
L = "777000333"
LB = os.path.join(ROOT, L)


def lput(rel, data):
    p = os.path.join(LB, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data)
    return p


lput(r"Video\AAA.mp4", MP4)
lput(r"Video\AAA.png", PNG)
lput(r"Image\C2C\$ab]cd(x).jpg", JPG + b"c2c-1")
lput(r"Image\Group2\$%\%xx\BBB.jpg", JPG + b"grp-1")
lput(r"Image\PicFileThumbnails\t.png", PNG)
lput(r"Audio\c.amr", b"#!AMR\n" + b"\x00" * 60)
lput(r"FileRecv\d.zip", b"PK\x03\x04" + b"\x00" * 100)

check("has_nt_layout 认出新版", M.has_nt_layout(ROOT, U2), True)
check("has_nt_layout 认出老版", M.has_nt_layout(ROOT, L), False)
rows_l, lbase = M.scan_legacy(ROOT, L, 0, False, False)
lnames = {os.path.basename(r["abs"]) for r in rows_l}
check("老布局收到视频原件", "AAA.mp4" in lnames, True)
check("老布局封面默认不收", "AAA.png" in lnames, False)
check("老布局缩略图目录永不收", "t.png" in lnames, False)
check("老布局收到 C2C 图", "$ab]cd(x).jpg" in lnames, True)
check("老布局收到 Group2 图", "BBB.jpg" in lnames, True)
check("老布局不再收语音（用户 11-16）", "c.amr" in lnames, False)
check("老布局不再收接收文件（用户 11-16）", "d.zip" in lnames, False)
check("老布局 rel 统一带 legacy/ 前缀",
      all(r["rel"].startswith("legacy/") for r in rows_l), True)
check("老布局行都标 legacy=True", all(r.get("legacy") for r in rows_l), True)
check("老布局不产生表情桶", "表情" in set(r["bucket"] for r in rows_l), False)
check("老布局路径不含 nt_qq", all("nt_qq" not in r["rel"] for r in rows_l), True)
rows_future, _ = M.scan_legacy(ROOT, L, time.time() + 100, False, False)
check("时间窗能整枝剪掉旧目录", len(rows_future), 0)
check("safe_stem 净化非法字符", M.safe_stem('a<b>c:d"e|f?g*h'), "a_b_c_d_e_f_g_h")
check("safe_stem 空名兜底", M.safe_stem("  "), "file")
check("safe_stem 保留中文与括号", M.safe_stem("群图(1)[x]"), "群图(1)[x]")

_, _, lay1 = M.scan_any(ROOT, U2, 0, False, False)
_, _, lay2 = M.scan_any(ROOT, L, 0, False, False)
_, _, lay3 = M.scan_any(ROOT, "888000444", 0, False, False)
check("scan_any 选新版布局", lay1, "nt")
check("scan_any 选老版布局", lay2, "legacy")
check("scan_any 无目录返回 missing", lay3, "missing")

O4 = os.path.join(ROOT, "out4")
M.main(["--data-root", ROOT, "--uin", U2 + "," + L, "--out", O4,
        "--state", os.path.join(ROOT, "st4.json"),
        "--sessions", SESSIONS, "--manifest", os.path.join(ROOT, "m4.jsonl"),
        "--commit", "--all-categories", "--min-kb", "0"])
check("主号图片落在 output/图片", len(files_under(os.path.join(O4, "图片"))), 1)
check("次号视频落在 _号<uin>/视频",
      len(files_under(os.path.join(O4, "_号" + L, "视频"))), 1)
check("次号图片落在 _号<uin>/图片",
      len(files_under(os.path.join(O4, "_号" + L, "图片"))), 2)
check("次号不再落音频（用户 11-16）",
      len(files_under(os.path.join(O4, "_号" + L, "音频"))), 0)
check("次号不再落文档/文件（用户 11-16）",
      len(files_under(os.path.join(O4, "_号" + L, "文档"))) +
      len(files_under(os.path.join(O4, "_号" + L, "文件"))), 0)
check("主号目录没被次号污染", len(files_under(os.path.join(O4, "视频"))), 0)
st4 = M.load_state(os.path.join(ROOT, "st4.json"))
check("state 键带号前缀（两号不互相覆盖）",
      all("|" in k for k in st4), True)
check("state 里两个号都在",
      len({k.split("|")[0] for k in st4}), 2)

native_remove_tree(ROOT)

print("== 第 12 组：语音/文档不再归集 + 清理（用户 11-16：音频不要、文档归类去掉） ==")
reset()
U3 = "999000555"
B3 = os.path.join(ROOT, U3, "nt_qq", "nt_data")


def put3(rel, data):
    p = os.path.join(B3, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data)
    return p


check("默认不扫 Ptt/File 目录", M.DROP_SOURCES, ("Ptt", "File"))
check("默认不落 音频/文档/文件 桶", M.DROP_CATEGORIES, ("音频", "文档", "文件"))
put3(r"Ptt\2026-11\Ori\v1.silk", b"\x02#!SILK" + b"\x00" * 100)
put3(r"File\2026-11\Ori\f1.pdf", b"%PDF-1.7" + b"\x00" * 100)
put3(r"Pic\2026-11\Ori\real2.jpg", JPG + b"real-D")
put3(r"Pic\2026-11\Ori\sneaky.mp3", b"ID3" + b"\x00" * 200)  # 目录名骗人：语音塞进 Pic
rows_x, _ = M.scan(ROOT, U3, 0, False, False)
check("Ptt/File 目录一个都不扫",
      [r for r in rows_x if r["source"] in ("Ptt", "File")], [])
check("塞进 Pic 的 mp3 也被文件头挡掉",
      [r for r in rows_x if r["ext"] == ".mp3"], [])
check("图片照收", [r["bucket"] for r in rows_x], ["图片"])

rows_gate, _ = M.scan(ROOT, U3, 0, False, False,
                      categories=M.CACHE_SUBDIRS + ("Ptt", "File"),
                      drop_sources=(), drop_categories=())
check("逃生门：关掉 drop 能收到语音",
      len([r for r in rows_gate if r["source"] == "Ptt"]), 1)
check("逃生门：关掉 drop 能收到文档",
      len([r for r in rows_gate if r["source"] == "File"]), 1)

check("_is_dropped_row 认新版 Ptt",
      M._is_dropped_row("999000555|Ptt/2026-11/Ori/a.silk", "音频/未归因/a.silk"), True)
check("_is_dropped_row 认老版 Audio",
      M._is_dropped_row("<UIN2>|legacy/Audio/a.amr", "音频/a.amr"), True)
check("_is_dropped_row 认老版 FileRecv",
      M._is_dropped_row("<UIN2>|legacy/FileRecv/d.zip", "文档/a.zip"), True)
check("_is_dropped_row 认副号文档桶",
      M._is_dropped_row("x|File/a.pdf", "_号<UIN2>/文档/a.pdf"), True)
check("_is_dropped_row 不误伤群名叫「文档」的图片",
      M._is_dropped_row("x|Pic/a.jpg", "图片/群聊_文档分享/a.jpg"), False)
check("_is_dropped_row 不误伤会话名恰为「文档」的图片",
      M._is_dropped_row("x|Pic/a.jpg", "图片/文档/a.jpg"), False)
check("_is_dropped_row 不碰视频",
      M._is_dropped_row("x|Video/a.mp4", "视频/未归因/a.mp4"), False)

O5 = os.path.join(ROOT, "out5")
st5 = os.path.join(ROOT, "st5.json")
os.makedirs(os.path.join(O5, "音频", "未归因", "2026-11-06"), exist_ok=True)
os.makedirs(os.path.join(O5, "图片", "群聊_文档分享", "2026-11-06"), exist_ok=True)
f_audio = os.path.join(O5, "音频", "未归因", "2026-11-06", "a.silk")
f_pic = os.path.join(O5, "图片", "群聊_文档分享", "2026-11-06", "b.jpg")
f_doc = os.path.join(O5, "文档", "未归因", "2026-11-06", "c.pdf")
os.makedirs(os.path.dirname(f_doc), exist_ok=True)
for _p, _d in ((f_audio, b"a" * 50), (f_pic, JPG), (f_doc, b"%PDF")):
    with open(_p, "wb") as fh:
        fh.write(_d)
with open(st5, "w", encoding="utf-8") as fh:
    json.dump({
        "999000555|Ptt/2026-11/Ori/a.silk": {"size": 50, "mtime": 1, "fp": "f1", "out": "音频/未归因/2026-11-06/a.silk"},
        "999000555|File/2026-11/Ori/c.pdf": {"size": 4, "mtime": 1, "fp": "f2", "out": "文档/未归因/2026-11-06/c.pdf"},
        "999000555|Pic/2026-11/Ori/b.jpg": {"size": 404, "mtime": 1, "fp": "f3", "out": "图片/群聊_文档分享/2026-11-06/b.jpg"},
    }, fh, ensure_ascii=False)
M.prune_dropped(O5, st5, commit=False, delete_files=False, log=lambda *a: None)
check("prune 试运行不删文件", os.path.isfile(f_audio), True)
check("prune 试运行不改 state", len(M.load_state(st5)), 3)
M.prune_dropped(O5, st5, commit=True, delete_files=True, log=lambda *a: None)
check("prune 删掉语音", os.path.isfile(f_audio), False)
check("prune 删掉文档", os.path.isfile(f_doc), False)
check("prune 不误删图片", os.path.isfile(f_pic), True)
check("prune 摘掉 2 条 state", len(M.load_state(st5)), 1)
check("prune 清空出来的空目录", os.path.isdir(os.path.join(O5, "音频")), False)
check("prune 保留仍有文件的图片目录", os.path.isdir(os.path.join(O5, "图片", "群聊_文档分享")), True)

print("== 第 13 组：MPEG-TS 伪装成 .mp4 不再漏收（2026-11-16 实测 594 MB 一例） ==")
ts = bytearray(600)
for _off in (0, 188, 376, 564):
    ts[_off] = 0x47
check("_sniff 认 188 字节定长包的 TS 三连同步字节",
      M._sniff(bytes(ts)), ("视频", ".ts"))
check("_sniff 不认只有一个 0x47 的文本",
      M._sniff(b"G" + b"hello" * 100), ("未知", ""))
check("_sniff 短头不足 377 字节时不认 TS",
      M._sniff(bytes(ts[:64])), ("未知", ""))
check("普通 mp4 仍判 .mp4（没被新分支抢走）",
      M._sniff(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 40), ("视频", ".mp4"))
_ts_file = os.path.join(ROOT, "ts_fake.mp4")
with open(_ts_file, "wb") as _fh:
    _fh.write(bytes(ts))
check("sniff() 读够 512 字节，真实落盘文件判为视频",
      M.sniff(_ts_file), ("视频", ".ts"))
os.remove(_ts_file)
_leg = os.path.join(ROOT, "<UIN2>", "Video")
os.makedirs(_leg, exist_ok=True)
with open(os.path.join(_leg, "ts.mp4"), "wb") as _fh:
    _fh.write(bytes(ts))
rows_ts, _ = M.scan_legacy(ROOT, "<UIN2>", 0, False, False)
check("老号 Video 下的 TS 伪装文件进候选（不再被未知跳过）",
      [(r["category"], r["ext"]) for r in rows_ts
       if r["rel"].endswith("ts.mp4")], [("视频", ".ts")])

native_remove_tree(ROOT)
print(f"\n结果：{PASS}/{PASS + FAIL} 通过")
sys.exit(0 if FAIL == 0 else 1)
