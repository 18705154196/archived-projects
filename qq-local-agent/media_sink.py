# -*- coding: utf-8 -*-
"""media_sink -- NTQQ 本地媒体缓存增量归集器（纯标准库 / 零网络 / 零登录）

原理（2026-11-13 本机实测）：
  官方 QQNT 客户端在界面上点开群聊、私聊、合并转发（聊天记录）时，会自己把
  媒体下载到 <数据目录>/<uin>/nt_qq/nt_data/{Pic,Video,Ptt,File,Emoji}/<月>/{Ori,Thumb}/。
  本工具只做收尾：增量发现新文件 -> 按文件头嗅探真实格式 -> 内容指纹去重 ->
  硬链接/复制归集到输出目录 -> 写 manifest。

  2026-11-16 收窄范围（用户：「不需要那些音频文件」「文档这个归类也去掉」）：
  归集只做 图片 + 视频。Ptt（语音）与 File（群文件本体）两个目录整个不扫，
  文件头层面再兜一道 DROP_CATEGORIES，保证不会因为目录改名又冒出来。
  表情（Emoji）仍默认不收，--with-emoji 才收。要恢复用 --with-audio / --with-docs。
  Thumb 预览/封面默认排除。

  * 不需要 NapCat、不需要机器人、不需要小号、不需要扫码。
  * 不读 QQ 进程内存、不解密数据库、不发任何网络请求、不改 QQ 数据目录一个字节。
  * 默认 --dry-run（只报告不写盘）；要真正落盘必须显式 --commit。

已知边界（诚实标注）：
  - 缓存文件名是 md5，不含群号/发送者/消息 id。会话归因靠 UIA 层写的
    sessions.jsonl 时间窗近似匹配，匹配不上就归入「未归因」，不猜。
  - 只有客户端「已经下载」的媒体才在缓存里；没点开过的转发不会自动出现。
  - 视频 mp4 需要客户端点开播放才落 Ori；只点开转发卡片通常只有封面 Thumb。

用法：
  python media_sink.py --dry-run                       # 只报告
  python media_sink.py --commit                       # 真正落盘
  python media_sink.py --dry-run --since 2026-11-01   # 限定时间窗
  python media_sink.py --dry-run --include-thumb      # 连缩略图/大图一起收
  python media_sink.py --prune-dropped                # 看看有哪些语音/文档该清（试运行）
  python media_sink.py --prune-dropped --commit --delete-files   # 真删（不动 QQ 缓存）
  python media_sink.py --prune-missing --commit       # manifest 剔除文件已不在的行
"""
import argparse
import hashlib
import json
import os
import shutil
import sys
import time
from datetime import datetime, date

BASE = os.path.dirname(os.path.abspath(__file__))


def load_config(path=None):
    """读 config.json（缺失/损坏时返回空 dict，绝不让归集因为配置崩掉）。"""
    p = path or os.path.join(BASE, "config.json")
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

# ------------------------------------------------------------------ 格式嗅探

# (magic 判定函数, 类别, 真实扩展名)
def _sniff(head):
    """按文件头返回 (类别, 扩展名)。类别: 图片/视频/音频/文档/未知"""
    if not head:
        return ("未知", "")
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ("图片", ".png")
    if head.startswith(b"\xff\xd8\xff"):
        return ("图片", ".jpg")
    if head.startswith(b"GIF87a") or head.startswith(b"GIF89a"):
        return ("图片", ".gif")
    if head.startswith(b"BM"):
        return ("图片", ".bmp")
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ("图片", ".webp")
    if head.startswith(b"II*\x00") or head.startswith(b"MM\x00*"):
        return ("图片", ".tif")
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12].lower()
        if brand.startswith(b"hei") or brand.startswith(b"mif"):
            return ("图片", ".heic")
        if brand.startswith(b"qt"):
            return ("视频", ".mov")
        return ("视频", ".mp4")
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return ("视频", ".webm")
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return ("视频", ".avi")
    if head.startswith(b"\x00\x00\x00\x1c") or head.startswith(b"FLV"):
        return ("视频", ".flv")
    # MPEG-TS：QQ 偶尔把 TS 流直接命名成 .mp4（2026-11-16 实测 594 MB 一例）。
    # 188 字节定长包，连取 3 个包首都必须是同步字节 0x47 才认，
    # 否则一个以字母 G 开头的文本也会被误判成视频。
    if len(head) >= 377 and head[0] == 0x47 and head[188] == 0x47 \
            and head[376] == 0x47:
        return ("视频", ".ts")
    if head.startswith(b"#!AMR"):
        return ("音频", ".amr")
    if head.startswith(b"#!SILK") or head.startswith(b"\x02#!SILK"):
        return ("音频", ".silk")
    if head.startswith(b"OggS"):
        return ("音频", ".ogg")
    if head.startswith(b"ID3") or head[:2] == b"\xff\xfb":
        return ("音频", ".mp3")
    if head.startswith(b"%PDF"):
        return ("文档", ".pdf")
    if head.startswith(b"PK\x03\x04"):
        return ("文档", ".zip")
    return ("未知", "")


def sniff(path):
    # 读 512 字节：MPEG-TS 的第二个/第三个同步字节在偏移 188 / 376，
    # 只读 64 字节判不出来（旧版就是这样把 594 MB 的 TS 视频判成了「未知」）。
    with open(path, "rb") as f:
        head = f.read(512)
    return _sniff(head)


def size_floor(category, min_kb):
    """体积阈值（纯函数）。语音 amr/silk 只有几 KB，不受图片/视频阈值限制。"""
    return 0 if category == "音频" else min_kb * 1024


def fingerprint(path, size):
    """size + 头 64K + 尾 64K 的 sha256。大文件不全量读，避免 400MB 视频拖慢。"""
    h = hashlib.sha256()
    h.update(str(size).encode("ascii"))
    with open(path, "rb") as f:
        h.update(f.read(65536))
        if size > 131072:
            f.seek(-65536, os.SEEK_END)
            h.update(f.read(65536))
    return h.hexdigest()


EXT_KIND = {"图片": "图片", "视频": "视频", "音频": "音频", "文档": "文档"}


def classify(relpath, kind_from_header):
    """按缓存目录名给一个保底类别；文件头优先。"""
    p = relpath.replace("\\", "/")
    if "/Video/" in "/" + p or p.startswith("Video/"):
        return "视频"
    if "/Pic/" in "/" + p or p.startswith("Pic/"):
        return "图片"
    return kind_from_header or "未知"


# ------------------------------------------------------------------ 会话归因

def load_sessions(path):
    """UIA 层写的 sessions.jsonl: {"ts": 秒, "name": 会话名, "chat": "群聊"/"私聊"}"""
    rows = []
    if not os.path.isfile(path):
        return rows
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
                if isinstance(d.get("ts"), (int, float)) and d.get("name"):
                    rows.append(d)
            except Exception:
                continue
    rows.sort(key=lambda r: r["ts"])
    return rows


def safe_name(s):
    """会话名做文件名安全化，保留中文。"""
    bad = '<>:"/\\|?*\x00'
    out = "".join(("_" if c in bad else c) for c in str(s)).strip(" .")
    return out[:60] or "未命名"


def attribute(ts, sessions, window):
    """按时间窗归因：取 ts 之前最近的一条，且间隔不超过 window 秒。"""
    best = None
    for r in sessions:
        if r["ts"] <= ts and (best is None or r["ts"] > best["ts"]):
            best = r
    if best is None or ts - best["ts"] > window:
        return "未归因", "无会话标记或超出时间窗"
    tag = "群聊" if best.get("chat") == "群聊" else "私聊"
    return f"{tag}_{safe_name(best['name'])}", "时间窗近似匹配"


# ------------------------------------------------------------------ 扫描

# 2026-11-16 用户明确：语音不要、文档（群文件本体）不要。
#   缓存目录层面（DROP_SOURCES）直接不扫，省 IO；文件头层面（DROP_CATEGORIES）
#   再兜一道 —— 万一某天 QQ 把语音塞进 Pic 目录，也不会漏成「图片」。
#   要恢复：命令行加 --with-audio / --with-docs（代码不用动）。
DROP_SOURCES = ("Ptt", "File")
DROP_CATEGORIES = ("音频", "文档", "文件")

# 2026-11-14 实测补齐：原版只扫 Pic/Video，语音 Ptt、文件 File、表情 Emoji
# 三类缓存一直没进归集范围（群里消息其实一直在写这些目录）。
# 2026-11-16 起只保留 Pic/Video（+ Emoji 占位，默认不收）。
CACHE_SUBDIRS = ("Pic", "Video", "Emoji")

# 2026-11-15 10:50 用户要求细分（实测数据支撑，不是拍脑袋）：
#   state.json 里 844 条 = Emoji 611 条 / Ptt 157 / Pic 61 / Video 15。
#   也就是说「图片」bucket 里的 656 张有 611 张其实是**群签到表情包**，
#   真正的图片（转发内图、私聊图）只有 61 个。所以按缓存目录做来源分档：
#     Pic   → 用户要的图片（转发内图、私聊图都落这里）
#     Emoji → 表情包/系统表情资源 → 默认不收（--with-emoji 才收）
#   Emoji 下 `BaseEmojiSyastems` 是 QQ 自带表情资源包，永远不是用户消息，恒跳过。
EMOJI_SOURCE = "Emoji"
SYSTEM_EMOJI_MARK = "BaseEmojiSyastems"


def is_system_emoji(relpath):
    """纯函数：是不是 QQ 自带的系统表情资源（永远不该进归集）。"""
    return SYSTEM_EMOJI_MARK.lower() in str(relpath or "").replace("\\", "/").lower()


def scan(root, uin, since_ts, include_thumb, include_unknown,
         categories=CACHE_SUBDIRS, drop_sources=DROP_SOURCES,
         drop_categories=DROP_CATEGORIES):
    """返回候选列表 [dict]。

    新版 NTQQ <root>/<uin>/nt_qq/nt_data/{Pic,Video,Ptt,File,Emoji}/<月>/{Ori,Thumb}/
    Thumb（预览/封面/文件预览图）默认排除，原件才归集。
    drop_sources 里的缓存目录整个跳过；drop_categories 里的文件头类别一律不收。
    """
    base = os.path.join(root, str(uin), "nt_qq", "nt_data")
    out = []
    if not os.path.isdir(base):
        return out, base
    for kinddir in categories:
        if kinddir in drop_sources:
            continue
        top = os.path.join(base, kinddir)
        if not os.path.isdir(top):
            continue
        for dirpath, dirnames, filenames in os.walk(top):
            rel_dir = os.path.relpath(dirpath, base).replace("\\", "/")
            is_thumb = "/Thumb" in "/" + rel_dir
            if is_thumb and not include_thumb:
                continue
            in_file_dir = rel_dir.startswith("File/") or "/File/" in "/" + rel_dir
            for fn in filenames:
                fp = os.path.join(dirpath, fn)
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                if not os.path.isfile(fp) or st.st_size == 0:
                    continue
                if st.st_mtime < since_ts:
                    continue
                rel = os.path.relpath(fp, base)
                if is_system_emoji(rel):
                    continue  # QQ 自带表情资源，不是用户消息
                try:
                    cat, ext = sniff(fp)
                except OSError:
                    continue
                if not ext and in_file_dir:
                    # 群文件本体（txt/zip/exe/7z…）没有统一魔数，按扩展名保留；
                    # 否则会被 include_unknown 全部过滤，等于「文件永远抓不到」。
                    cat, ext = "文件", (os.path.splitext(fn)[1].lower() or ".bin")
                elif not ext and not include_unknown:
                    continue
                elif not ext:
                    cat, ext = "未知", os.path.splitext(fn)[1].lower() or ".bin"
                if cat in drop_categories:
                    continue  # 2026-11-16：音频/文档（群文件）不再归集
                # 文件头说是图片但落在 Video/Thumb 下 = 视频封面，单列
                cover = ("/Video/" in "/" + rel_dir) and cat == "图片"
                out.append({
                    "abs": fp, "rel": rel, "size": st.st_size, "mtime": st.st_mtime,
                    "category": cat, "ext": ext, "cover": cover,
                    "source": kinddir,
                    "bucket": "封面" if cover else ("表情" if kinddir == EMOJI_SOURCE
                                                    else cat),
                })
    return out, base


def video_only_rows(rows):
    """只保留按文件头判定为视频的原件。

    纯函数，便于离线自测。Video/<月>/Thumb 下的封面图会被 scan 标成 bucket=「封面」，
    这里一并排除；用户明确说「只要视频，语音/图片/表情都不要」时走这条。
    """
    return [r for r in rows if r.get("bucket") == "视频"]


# ------------------------------------------------------ 老版 QQ（QQ9 内核）布局
#
# 2026-11-15 用户提问「我挂着两个号，7531 那个是老版本，你做的归集是否两个号都收」——
# 原版只认 <uin>/nt_qq/nt_data（新版 NTQQ 专属），老号一个文件都收不到。
# 实测本机 <UIN2> 的结构（无 nt_qq）：
#   Video/*.mp4            视频原件（明文！比新版还好拿）
#   Video/*.png            同名封面（60KB 左右）
#   Image/C2C/*            私聊图（明文 jpg/png，3974 个）
#   Image/Group2/<群编码>/<xx>/<文件>   群图（2304 个群目录）
#   Image/PhotoWall/*      相册
#   Image/PicFileThumbnails/*  小缩略图 —— 永远不收
#   Audio/*                语音（amr/silk）—— 2026-11-16 起不收
#   FileRecv/*             另存的接收文件 —— 2026-11-16 起不收

LEGACY_SOURCES = (
    ("Video", "Video"),
    ("Image/C2C", "Pic"),
    ("Image/Group2", "Pic"),
    ("Image/PhotoWall", "Pic"),
)

LEGACY_SKIP_PARTS = ("PicFileThumbnails", "Thumbnails", "/Thumb")

_BAD_NAME_CHARS = '<>:"/\\|?*'


def safe_stem(name):
    """把缓存文件名变成合法的 Windows 文件名主体（老号文件名带 $%(]) 之类）。"""
    s = "".join("_" if (c in _BAD_NAME_CHARS or ord(c) < 32) else c for c in str(name or ""))
    s = s.strip(" .")
    return (s[:80] or "file")


def has_nt_layout(root, uin):
    """该号是不是新版 NTQQ（有 nt_qq/nt_data）。"""
    return os.path.isdir(os.path.join(root, str(uin), "nt_qq", "nt_data"))


def scan_legacy(root, uin, since_ts, include_thumb, include_unknown, categories=None,
                drop_categories=DROP_CATEGORIES):
    """扫老版 QQ（QQ9 内核）的媒体缓存，返回 (rows, base)。

    rows 的字段与 scan() 完全一致，额外带 legacy=True；
    rel 统一前缀 "legacy/" 以便与新版 state 键区分，绝不互相覆盖。
    """
    base = os.path.join(root, str(uin))
    out = []
    if not os.path.isdir(base):
        return out, base
    want_video_only = bool(categories and tuple(categories) == ("Video",))
    want_pic_only = bool(categories and tuple(categories) == ("Pic",))
    for rel_top, source in LEGACY_SOURCES:
        if want_video_only and source != "Video":
            continue
        if want_pic_only and source != "Pic":
            continue
        top = os.path.join(base, *rel_top.split("/"))
        if not os.path.isdir(top):
            continue
        for dirpath, dirnames, filenames in os.walk(top):
            rel_dir = os.path.relpath(dirpath, base).replace("\\", "/")
            if any(p in ("/" + rel_dir + "/") for p in LEGACY_SKIP_PARTS):
                dirnames[:] = []
                continue
            if not include_thumb and "PicFileThumbnails" in rel_dir:
                dirnames[:] = []
                continue
            # 目录整体比时间窗还老一天 → 整枝剪掉
            # （Group2 有 2304 个群目录，不剪枝每轮要多花几秒）
            if since_ts:
                try:
                    if os.stat(dirpath).st_mtime < since_ts - 86400:
                        dirnames[:] = []
                        continue
                except OSError:
                    pass
            for fn in filenames:
                low = fn.lower()
                if low.endswith((".tmp", ".dat", ".db", ".db-journal")):
                    continue  # 未下完的 .tmp / 老版加密索引
                fp_ = os.path.join(dirpath, fn)
                try:
                    st = os.stat(fp_)
                except OSError:
                    continue
                if not os.path.isfile(fp_) or st.st_size == 0:
                    continue
                if st.st_mtime < since_ts:
                    continue
                rel = os.path.relpath(fp_, base).replace("\\", "/")
                try:
                    cat, ext = sniff(fp_)
                except OSError:
                    continue
                in_file_dir = rel.startswith("FileRecv/")
                if not ext and in_file_dir:
                    cat, ext = "文件", (os.path.splitext(fn)[1].lower() or ".bin")
                elif not ext and not include_unknown:
                    continue
                elif not ext:
                    cat, ext = "未知", os.path.splitext(fn)[1].lower() or ".bin"
                if cat in drop_categories:
                    continue  # 2026-11-16：语音/接收文件不再归集
                cover = (source == "Video") and cat == "图片"
                if not include_thumb and cover:
                    continue  # 老号封面是独立 .png，默认不收
                out.append({
                    "abs": fp_, "rel": "legacy/" + rel, "size": st.st_size,
                    "mtime": st.st_mtime, "category": cat, "ext": ext,
                    "cover": cover, "legacy": True,
                    "source": source,
                    "bucket": "封面" if cover else cat,
                })
    return out, base


def scan_any(root, uin, since_ts, include_thumb, include_unknown,
             categories=CACHE_SUBDIRS, legacy_always=False,
             drop_sources=DROP_SOURCES, drop_categories=DROP_CATEGORIES):
    """按该号的实际布局选扫描器。返回 (rows, base, 布局名)。

    有 nt_qq 就只扫新版布局（老布局里剩的多半是旧版本时期的历史残留，
    重复收只会把 output 灌满）；要连残留一起收用 legacy_always=True。
    纯函数式行为，便于离线自测用假目录验证。
    """
    if has_nt_layout(root, uin) and not legacy_always:
        rows, base = scan(root, uin, since_ts, include_thumb, include_unknown,
                          categories=categories, drop_sources=drop_sources,
                          drop_categories=drop_categories)
        return rows, base, "nt"
    if os.path.isdir(os.path.join(root, str(uin))):
        rows, base = scan_legacy(root, uin, since_ts, include_thumb,
                                 include_unknown, categories=categories,
                                 drop_categories=drop_categories)
        return rows, base, "legacy"
    return [], os.path.join(root, str(uin)), "missing"


# ------------------------------------------------------------------ 归集

def load_state(path):
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def unique_target(outdir, stem, ext):
    p = os.path.join(outdir, stem + ext)
    i = 2
    while os.path.exists(p):
        p = os.path.join(outdir, f"{stem} ({i}){ext}")
        i += 1
    return p


def link_or_copy(src, dst):
    """同盘优先硬链接（0 字节、不占空间），失败回退复制。绝不删源。"""
    try:
        os.link(src, dst)
        return "硬链接"
    except OSError:
        shutil.copy2(src, dst)
        return "复制"


def reorganize_emoji(out_root, commit=False, state_path=None, log=print):
    """把历史上误收进 output 的表情包挪到 output\\_不收_表情\\（只移动，绝不删除）。

    2026-11-15 用户明确「群里非常多的签到表情包啥的不收」。之前在 03:xx 一次把
    Emoji 目录整个收进来，611 个表情混在 output\\图片\\ 里。这个函数按 state.json
    的缓存来源（键以 `Emoji/` 开头）把它们挑出来移走，output 恢复干净、数据也不丢。
    """
    state_path = state_path or os.path.join(BASE, "state.json")
    state = load_state(state_path)
    moved, missing, kept = 0, 0, 0
    new_state = dict(state)
    for key, rec in sorted(state.items()):
        src = str(key).replace("\\", "/")
        if not src.startswith(EMOJI_SOURCE + "/"):
            continue
        out = (rec or {}).get("out") or ""
        if not out:
            kept += 1
            continue
        cur = os.path.join(out_root, out.replace("/", os.sep))
        if not os.path.isfile(cur):
            missing += 1
            continue
        dst = os.path.join(out_root, "_不收_表情", out.replace("/", os.sep))
        if commit:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            try:
                os.replace(cur, dst)  # 同盘重命名：原子、不进回收站
            except OSError:
                shutil.move(cur, dst)
            new_state[key] = dict(rec, out="_不收_表情/" + out.replace(os.sep, "/"))
        moved += 1
    if commit and moved:
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump(new_state, f, ensure_ascii=False, indent=0)
    log("[整理] 表情包 %s 移动 %d 个 → output\\_不收_表情\\（未找到 %d，无 out 记录 %d）"
        % ("已" if commit else "将要", moved, missing, kept))
    return 0


def _is_dropped_row(src_rel, out_rel):
    """纯函数：这条 state 记录是不是属于「2026-11-16 起不再归集」的类别。

    两个判据都用上，任一中即算：
      1) 缓存来源路径（src）第一段是 Ptt/File，或老版布局的 Audio/FileRecv；
      2) 归集落点（dst）的**桶名**是 音频/文档/文件。桶名取「跳过 _号<uin> 段之后的
         第一段」，不能拿整条路径做 in 判断 —— 否则会话名叫「文档」的群会连图片一起误删。
    """
    segs = [s for s in str(src_rel or "").replace("\\", "/").split("/") if s]
    if segs and segs[0] == "legacy":
        segs = segs[1:]
    if segs and (segs[0] in DROP_SOURCES or segs[0] in ("Audio", "FileRecv")):
        return True
    parts = [p for p in str(out_rel or "").replace("\\", "/").split("/") if p]
    while parts and parts[0].startswith("_号"):
        parts = parts[1:]
    return bool(parts) and parts[0] in DROP_CATEGORIES


def prune_dropped(out_root, state_path, commit=False, delete_files=False, log=print,
                  manifest_path=None):
    """清掉「音频/文档（群文件）」这两类历史归集记录。

    2026-11-16 用户：「这些归集的音频可以都删掉」「文档这个归类也去掉」。
      * 默认只报告（commit=False）。
      * commit=True 把 state 里这些条目摘掉，避免每轮扫描还带着它们。
      * delete_files=True 才真的删 output 下的文件（删前先统计，删后清空目录）。
      * manifest_path 给了就同步剔除对应行 —— 否则报告里的「manifest / output
        一致性」会永远显示不一致（manifest 还记着已删的文件）。
    绝不碰 QQ 缓存原件（output 里是硬链接，删链接不动源）。
    """
    state = load_state(state_path)
    hits, files, missing, bytes_ = [], [], 0, 0
    for key, rec in sorted(state.items()):
        rec = rec or {}
        src = str(key).split("|", 1)[-1]
        out_rel = rec.get("out") or ""
        if not _is_dropped_row(src, out_rel):
            continue
        hits.append(key)
        if not out_rel:
            continue
        cur = os.path.join(out_root, out_rel.replace("/", os.sep))
        if os.path.isfile(cur):
            try:
                bytes_ += os.path.getsize(cur)
            except OSError:
                pass
            files.append(cur)
        else:
            missing += 1

    log("[清理] 命中 %d 条（其中落盘文件 %d 个 / 约 %.2f MB，已不存在 %d 个）%s"
        % (len(hits), len(files), bytes_ / 1024.0 / 1024.0, missing,
           "" if commit else "  ← 试运行，未改动"))
    if not commit:
        for f in files[:8]:
            log("        将删除 " + os.path.relpath(f, out_root))
        if len(files) > 8:
            log("        ...（共 %d 个）" % len(files))
        return 0

    removed, failed = 0, 0
    if delete_files:
        for f in files:
            try:
                os.remove(f)  # 硬链接：只解开 output 这一份，QQ 缓存原件仍在
                removed += 1
            except OSError as e:
                failed += 1
                log("  [失败] 删除 %s: %s" % (f, e))
        # 自底向上清空目录（只删空目录，绝不递归删非空）
        roots = {os.path.dirname(f) for f in files}
        for d in sorted(roots, key=lambda x: -len(x)):
            cur = d
            while os.path.abspath(cur).startswith(os.path.abspath(out_root)) and cur != out_root:
                try:
                    os.rmdir(cur)
                except OSError:
                    break
                cur = os.path.dirname(cur)

    new_state = {k: v for k, v in state.items() if k not in set(hits)}
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump(new_state, f, ensure_ascii=False, indent=0)

    # manifest 是 append-only 流水，但删了文件还留着行会让报告的一致性检查永远报错。
    if manifest_path and delete_files and os.path.isfile(manifest_path):
        gone = {os.path.relpath(f, out_root).replace("\\", "/") for f in files}
        kept_lines, dropped = [], 0
        with open(manifest_path, encoding="utf-8") as f:
            for ln in f:
                s = ln.strip()
                if not s:
                    continue
                try:
                    if json.loads(s).get("dst") in gone:
                        dropped += 1
                        continue
                except Exception:
                    pass
                kept_lines.append(s)
        with open(manifest_path, "w", encoding="utf-8") as f:
            f.write("\n".join(kept_lines) + ("\n" if kept_lines else ""))
        log("[清理] manifest 剔除 %d 行 → 剩 %d 行" % (dropped, len(kept_lines)))

    log("[清理] 已删文件 %d 个（失败 %d），state 摘除 %d 条 → 剩 %d 条"
        % (removed, failed, len(hits), len(new_state)))
    return 0


def prune_manifest_missing(out_root, manifest_path, commit=False, log=print):
    """剔除 manifest 里「dst 已经不在 output 下」的行。

    manifest 是流水账，但报告的一致性检查是拿它跟 output 实际文件数比的。
    一旦有人主动删了归集产物（2026-11-16 删语音、之前归档表情包），manifest
    就会永久多出一截，报告一直显示「不一致」，反而掩盖真问题。
    这个函数只做一件事：让流水只保留真实存在的文件。默认试运行。
    """
    if not os.path.isfile(manifest_path):
        log("[清理] 没有 manifest 文件：%s" % manifest_path)
        return 0
    kept, dropped = [], 0
    with open(manifest_path, encoding="utf-8") as f:
        for ln in f:
            s = ln.strip()
            if not s:
                continue
            try:
                d = json.loads(s).get("dst") or ""
            except Exception:
                kept.append(s)
                continue
            if d and os.path.isfile(os.path.join(out_root, d.replace("/", os.sep))):
                kept.append(s)
            else:
                dropped += 1
    log("[清理] manifest 失联 %d 行 / 保留 %d 行%s"
        % (dropped, len(kept), "" if commit else "  ← 试运行，未改动"))
    if commit:
        with open(manifest_path, "w", encoding="utf-8") as f:
            f.write("\n".join(kept) + ("\n" if kept else ""))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="NTQQ 本地媒体缓存增量归集器")
    ap.add_argument("--data-root", default=r"D:\Documents\Tencent Files")
    ap.add_argument("--uin", default="",
                    help="QQ 号，多个用逗号分隔；第一个是主号（落 output/<类别>/），"
                         "其余落 output/_号<uin>/<类别>/。留空则读 config.json 的 uins")
    ap.add_argument("--legacy-since-days", type=int, default=3,
                    help="老版 QQ 号首次只收最近 N 天（默认 3，避免一次灌几千张历史图）")
    ap.add_argument("--all-history", action="store_true",
                    help="老号也收全部历史缓存（配合 --since 使用更稳）")
    ap.add_argument("--legacy-always", action="store_true",
                    help="新版号也扫老布局残留（Image/C2C、Video 下旧版缓存）")
    ap.add_argument("--out", default=r"D:\qq-local-agent\output")
    ap.add_argument("--state", default=r"D:\qq-local-agent\state.json")
    ap.add_argument("--sessions", default=r"D:\qq-local-agent\sessions.jsonl")
    ap.add_argument("--manifest", default=r"D:\qq-local-agent\manifest.jsonl")
    ap.add_argument("--since", default="", help="YYYY-MM-DD，只处理该日期之后写入的缓存")
    ap.add_argument("--session-window", type=int, default=300, help="会话归因时间窗秒数")
    ap.add_argument("--include-thumb", action="store_true", help="连 Thumb 目录一起收（含视频封面）")
    ap.add_argument("--include-unknown", action="store_true", help="连格式不明的文件一起收")
    ap.add_argument("--min-kb", type=int, default=20, help="跳过小于该体积的文件（KB）")
    ap.add_argument("--only-video", action="store_true", default=None,
                    help="只归集视频原件（不收语音/图片/表情/文档/视频封面）")
    ap.add_argument("--all-categories", action="store_true",
                    help="强制收全部类别，忽略 config.json 的 video_only")
    ap.add_argument("--with-emoji", action="store_true",
                    help="连 Emoji 目录里的表情包一起收（默认不收：群里签到表情包太多）")
    ap.add_argument("--only-pic", action="store_true",
                    help="只收图片（Pic 目录，含转发内图与私聊图）")
    ap.add_argument("--reorganize", action="store_true",
                    help="把已归集到 output 里的表情包移到 output\\_不收_表情\\（不删除）")
    ap.add_argument("--with-audio", action="store_true",
                    help="恢复归集语音（Ptt/Audio）。2026-11-16 起默认不收")
    ap.add_argument("--with-docs", action="store_true",
                    help="恢复归集群文件本体（File/FileRecv）。2026-11-16 起默认不收")
    ap.add_argument("--prune-dropped", action="store_true",
                    help="清理已归集的语音/文档记录（配 --commit 生效；加 --delete-files 真删文件）")
    ap.add_argument("--delete-files", action="store_true",
                    help="配合 --prune-dropped：真的删除 output 下的语音/文档文件（不动 QQ 缓存）")
    ap.add_argument("--prune-missing", action="store_true",
                    help="剔除 manifest 里文件已不在 output 下的行（配 --commit 生效）")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="只报告不写盘（默认）")
    g.add_argument("--commit", action="store_true", help="真正落盘")
    ap.add_argument("--reset", action="store_true", help="忽略已有状态，重新处理（不删已归集文件）")
    args = ap.parse_args(argv)

    # 2026-11-15：直接调用本脚本时，`video_only` 曾经完全不生效（只有 run.py 会传
    # --only-video），结果一次不小心把 69 张图片收进了 output。现在改成三档：
    # 显式 --all-categories > 显式 --only-video > config.json 的 video_only。
    if args.all_categories:
        only_video = False
    elif args.only_video is not None:
        only_video = True
    else:
        only_video = bool(load_config().get("video_only"))
    args.only_video = only_video

    if not args.uin:
        _cfg = load_config()
        _us = _cfg.get("uins") or _cfg.get("uin") or ""
        args.uin = ",".join(str(x) for x in _us) if isinstance(_us, list) else str(_us)

    commit = args.commit
    if args.reorganize:
        return reorganize_emoji(args.out, commit=commit)
    if args.prune_dropped:
        return prune_dropped(args.out, args.state, commit=commit,
                             delete_files=args.delete_files,
                             manifest_path=args.manifest)
    if args.prune_missing:
        return prune_manifest_missing(args.out, args.manifest, commit=commit)

    if args.since:
        try:
            since_ts = time.mktime(datetime.strptime(args.since, "%Y-%m-%d").timetuple())
        except ValueError:
            print("[错误] --since 格式应为 YYYY-MM-DD")
            return 2
    else:
        since_ts = 0

    # 2026-11-16：默认不收语音与群文件。--with-audio / --with-docs 可单项恢复，
    # 代码不用改（用户明确「不需要音频」「文档归类去掉」，但保留逃生门）。
    drop_sources = tuple(s for s in DROP_SOURCES
                         if not (s == "Ptt" and args.with_audio)
                         and not (s == "File" and args.with_docs))
    drop_categories = tuple(c for c in DROP_CATEGORIES
                            if not (c == "音频" and args.with_audio)
                            and not (c in ("文档", "文件") and args.with_docs))

    categories = ("Video",) if args.only_video else CACHE_SUBDIRS
    if args.only_pic and not args.only_video:
        categories = ("Pic",)
    elif not args.only_video:
        extra = tuple(k for k, on in (("Ptt", args.with_audio), ("File", args.with_docs)) if on)
        if extra:
            categories = tuple(categories) + extra

    # ---- 多号：主号（列表第一个）落 output/<类别>/，其余号落 output/_号<uin>/<类别>/ ----
    uins = [u.strip() for u in str(args.uin or "").replace(";", ",").split(",") if u.strip()]
    if not uins:
        print("[错误] 没有可用的 QQ 号（--uin 为空）")
        return 2
    primary = uins[0]

    # 老号的历史缓存动辄几千张（<UIN2>: C2C 3974 张 + Group2 2304 个群目录），
    # 默认只收最近 N 天，避免第一次跑就把 output 灌满。要看历史用 --all-history。
    legacy_since_ts = since_ts
    if not args.since and not args.all_history:
        legacy_since_ts = time.time() - max(0, args.legacy_since_days) * 86400

    rows = []
    for u in uins:
        u_since = since_ts
        if u != primary or not has_nt_layout(args.data_root, u):
            u_since = max(since_ts, legacy_since_ts) if legacy_since_ts else since_ts
        rs, base, layout = scan_any(args.data_root, u, u_since,
                                    args.include_thumb, args.include_unknown,
                                    categories=categories,
                                    legacy_always=args.legacy_always,
                                    drop_sources=drop_sources,
                                    drop_categories=drop_categories)
        for r in rs:
            r["uin"] = u
            r["out_sub"] = "" if u == primary else os.path.join("_号" + u)
        rows.extend(rs)
        print(f"[扫描] {u}（{layout}）根: {base} → 候选 {len(rs)} 个")
        if layout == "missing":
            print(f"[提示] 号 {u} 在 {args.data_root} 下没有数据目录，跳过")
        elif layout == "nt" and os.path.isdir(os.path.join(args.data_root, u, "Image", "C2C")):
            print(f"[提示] 号 {u} 还有老版本时期的残留缓存，如需一并收请加 --legacy-always")
    if args.only_video:
        rows = video_only_rows(rows)
    print(f"[扫描] 合计候选 {len(rows)} 个文件（模式={'仅视频' if args.only_video else '全类别'}, "
          f"since={args.since or ('最近%s天(老号)' % args.legacy_since_days if legacy_since_ts else '全部')}, "
          f"thumb={'含' if args.include_thumb else '不含'}）")
    state = {} if args.reset else load_state(args.state)
    # 旧 state 的键是「相对 nt_data 的路径」，没有号前缀；补上主号前缀，
    # 否则升级到多号后会以为全是新文件，把已归集的 700 多个再收一遍。
    if state and any("|" not in k for k in state):
        state = {(k if "|" in k else f"{primary}|{k}"): v for k, v in state.items()}
    sessions = load_sessions(args.sessions)
    print(f"[状态] 已处理 {len(state)} 条 | 会话标记 {len(sessions)} 条 | 模式 {'落盘' if commit else '试运行'}")

    # 本批内容指纹去重（同一媒体可能被 QQ 以多个缓存名存了多份）
    # state 可能有几万条，用集合做 O(1) 查找，不能每文件全表扫描
    seen_fp = {v.get("fp") for v in state.values() if v.get("fp")}
    batch_fp = set()
    stats = {"新增": 0, "跳过_已处理": 0, "跳过_重复内容": 0, "跳过_太小": 0,
             "跳过_表情": 0, "失败": 0}
    stats_detail = {}
    manifest_lines = []
    new_state = dict(state)
    batch_bytes = 0

    for r in sorted(rows, key=lambda x: x["mtime"]):
        key = f"{r.get('uin', primary)}|{r['rel']}"
        # 表情包默认不收（用户 11-15：「群里非常多的签到表情包啥的不收」）。
        # 只在显式 --with-emoji 时放行；Pic 目录里的图（转发内图/私聊图）不受影响。
        if r.get("source") == EMOJI_SOURCE and not args.with_emoji:
            stats["跳过_表情"] += 1
            continue
        old = state.get(key)
        if old and old.get("size") == r["size"] and abs(old.get("mtime", 0) - r["mtime"]) < 2:
            stats["跳过_已处理"] += 1
            continue
        # 语音 .amr/.silk 只有 4~6KB，不能套用图片/视频的 20KB 阈值，
        # 否则群里最活跃的一类消息会被全部判成「太小」跳过。
        if r["size"] < size_floor(r["category"], args.min_kb):
            stats["跳过_太小"] += 1
            continue
        try:
            fp = fingerprint(r["abs"], r["size"])
        except OSError as e:
            stats["失败"] += 1
            print(f"  [失败] 指纹读取 {key}: {e}")
            continue
        if fp in seen_fp:
            stats["跳过_重复内容"] += 1
            # 重复也要记状态，避免每轮重算
            new_state[key] = {"size": r["size"], "mtime": r["mtime"], "fp": fp, "out": ""}
            continue
        seen_fp.add(fp)
        batch_fp.add(fp)
        batch_bytes += r["size"]

        session, why = attribute(r["mtime"], sessions, args.session_window)
        day = date.fromtimestamp(r["mtime"]).strftime("%Y-%m-%d")
        bucket = r["bucket"]
        out_root = os.path.join(args.out, r["out_sub"]) if r.get("out_sub") else args.out
        outdir = os.path.join(out_root, bucket, session, day)
        stem = safe_stem(os.path.splitext(os.path.basename(r["rel"]))[0]) + "_" + fp[:8]
        target = unique_target(outdir, stem, r["ext"]) if commit else os.path.join(outdir, stem + r["ext"])

        how = "试运行"
        if commit:
            try:
                os.makedirs(outdir, exist_ok=True)
                how = link_or_copy(r["abs"], target)
            except Exception as e:
                stats["失败"] += 1
                print(f"  [失败] 落盘 {key}: {e}")
                continue

        stats["新增"] += 1
        stats_detail[bucket] = stats_detail.get(bucket, 0) + 1
        rec = {
            "ts": round(time.time(), 3), "cache_mtime": round(r["mtime"], 3),
            "uin": r.get("uin", primary), "layout": "legacy" if r.get("legacy") else "nt",
            "src": r["rel"], "dst": os.path.relpath(target, args.out).replace("\\", "/"),
            "size": r["size"], "fp": fp, "category": bucket, "ext": r["ext"],
            "session": session, "attribution": why, "how": how,
        }
        manifest_lines.append(json.dumps(rec, ensure_ascii=False))
        new_state[key] = {"size": r["size"], "mtime": r["mtime"], "fp": fp,
                          "out": rec["dst"]}
        if stats["新增"] <= 12:
            print(f"  [新增] {bucket:<4} {r['size']/1024/1024:8.2f}MB  {session:<24} {os.path.basename(target)}")

    if commit:
        os.makedirs(os.path.dirname(args.state) or ".", exist_ok=True)
        with open(args.state, "w", encoding="utf-8") as f:
            json.dump(new_state, f, ensure_ascii=False, indent=0)
        if manifest_lines:
            with open(args.manifest, "a", encoding="utf-8") as f:
                f.write("\n".join(manifest_lines) + "\n")

    total_mb = batch_bytes / 1024 / 1024
    print(f"\n[结果] 新增 {stats['新增']} | 已处理跳过 {stats['跳过_已处理']} | "
          f"内容重复跳过 {stats['跳过_重复内容']} | 太小跳过 {stats['跳过_太小']} | "
          f"表情跳过 {stats['跳过_表情']} | 失败 {stats['失败']}")
    print(f"[结果] 本批体积约 {total_mb:.1f} MB | 分类 {stats_detail}")
    if not commit:
        print("[提示] 当前是试运行，未写任何文件。确认无误后加 --commit 真正落盘。")
    else:
        print(f"[完成] 输出根目录 {args.out}")
    return 0


if __name__ == "__main__":
    import procutil as _pu          # 输出编码兜底：文件名带 emoji / 怪字符时不许崩
    _pu.harden_stdio()
    sys.exit(main())
