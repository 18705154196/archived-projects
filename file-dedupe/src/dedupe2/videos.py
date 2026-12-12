# -*- coding: utf-8 -*-
"""视频归集层（v2.1）：角色分类 → 探针 → 候选 → 分层比对 → 状态机 → 归组。

对应设计文档：`docs/ARCH-v2.1.md` §3（数据结构）/§4（算法）/§6（角色与文案）。

四条必须守住的东西（改代码前先读）：

  F1  HEAD_FP_LEN(256KB) < PREFIX_MIN(1MB)
      够格做前缀判定的文件都能读满 256KB，头部指纹才可比。
  F2  head_fp 的输入只能是文件字节，**不得混入 size**
      （hashing.sample_hash 把 size 拼进键，未完整件用它 100% 落空）。
  F3  size < 1MB 的主视频不参与内容比对，单独成组、状态「无参照」。
  F4  io_budget >= 2 * cmp_cap
      全局读盘预算必须容得下"把一份上限内的份证完"，否则主场景（3.1GB 的
      未完整件）永远证明不出来，只能停在「疑似未完整」。
  空真陷阱  decide_status 第 5 条里 `len(group.parts) >= 2` 必须写在 and 最前面，
      否则单份组恒真 → 被判「已完整」，直接违反 P0-4③。

安全：本模块**只读**文件。全文件 grep 不到 os.remove / os.unlink / shutil.rmtree，
删除只在 executor.send_to_recycle 里发生（走回收站，I4）。
界面文案约束：所有面向用户的 text 字段不得出现「哈希 / SHA / 指纹 / 采样」等词
（ARCH 附录 B），统一说「内容核对 / 内容开头部分 / 逐字节核对」。
"""
import difflib
import json
import os
import re
import time

from . import hashing, util
from .scanner import is_bait, is_danger

# ================================================================ 常量（附录 A）
# 唯一真源：所有阈值集中在文件顶部，禁止散落在函数里。

MAIN_SHARE = 0.50                 # 5.1 主视频占夹内视频总体积的比例
AD_VIDEO_RATIO = 0.10             # 5.1 广告视频占主视频比例（严格小于）
AD_IMAGE_MAX = 20 * 1024 ** 2     # 5.1 广告图片上限（严格小于）
AD_TEXT_MAX = 1024 ** 2           # 5.1 广告文本上限（严格小于）

SUB_EXTS = {".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt", ".sup"}
VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".wmv", ".mov", ".flv", ".f4v", ".ts",
              ".m2ts", ".mts", ".rmvb", ".rm", ".webm", ".mpg", ".mpeg",
              ".m4v", ".3gp", ".vob", ".asf", ".divx", ".ogv"}
RESIDUE_SUFFIX = (".tmp", ".part", ".!ut", ".crdownload", ".downloading",
                  ".td", ".bc!", ".xltd", ".downloading!")

PREFIX_MIN = 1024 ** 2            # 5.2 U2：最小前缀长度
SIZE_RATIO_SUSPECT = 0.95         # 5.2 S2
ZERO_SCAN_MAX = 8 * 1024 ** 2     # S1 检查范围上限
ZERO_SCAN_PCT = 0.05              # S1 检查范围比例
ZERO_MIN_RUN = 1024 ** 2          # S1 连续 0 区下限
GROUP_LIMIT = 8                   # 5.3③ 单组份数上限默认值（可配 4~16）
SIM_THRESHOLD = 0.85              # 5.3① 名称相似度

HEAD_FP_LEN = hashing.HEAD_FP_LEN      # 256KB，必须 < PREFIX_MIN（F1）
TAIL_FP_LEN = hashing.TAIL_FP_LEN      # 128KB

# ★ 团队裁定（覆盖 ARCH §11 Q-A1）：单组比对上限 8 GiB / 90 秒
CMP_CAP_BYTES = 8 * 1024 ** 3
CMP_CAP_SECONDS = 90
# 整次扫描 L2+L3+L4 的读盘总预算。★ 必须 ≥ 2×CMP_CAP_BYTES（见 F4），
# 否则"主场景"（3.1GB 未完整件，需 2×3.1=6.2GiB 读盘）会被全局预算先拦下，
# 永远只能停在「疑似未完整」，裁定 Q-A1 把上限提到 8GiB 就白提了。
VIDEO_IO_BUDGET = 24 * 1024 ** 3

L3_MIN_SIZE = 8 * 1024 ** 2       # 小于此尺寸跳过 4×1MB 对齐抽样
L3_BLOCK = 1024 ** 2
L3_POSITIONS = (0.15, 0.40, 0.65, 0.90)

STATUS_RANK_VIEW = {"complete": 0, "suspect": 1, "noref": 2, "unknown": 3,
                    "incomplete": 4, "protected": 5}
STATUS_RANK_KEEP = {"complete": 4, "noref": 3, "suspect": 2, "unknown": 1,
                    "incomplete": 0, "protected": -1}

STATUS_TEXT = {
    "complete": "已完整",
    "incomplete": "没下完",
    "suspect": "可能没下完",
    "noref": "只有这一份",
    "unknown": "读不了",
    "protected": "受保护-不可处置",
}
STATUS_COLOR = {
    "complete": "green",
    "incomplete": "red",
    "suspect": "amber",
    "noref": "gray",
    "unknown": "gray",
    "protected": "gray",
}
LEVEL_ORDER = ["full", "prefix", "sample", "blocked", "name_only"]

# ---- v2.2（S3「合集只读组」）------------------------------------------
# 只读组的统一话术：**面向用户、不含任何术语**（ARCH 附录 B）。
# 必须出现在三处：组上的 readonly_reason、三个删除动作的 reason、组内醒目提示。
READONLY_REASON = ("这些视频来自合集/剧集文件夹（一个文件夹里有多部片子），"
                   "工具不判断哪份是正片")
READONLY_ACTION_TEXT = "只读提示：%s，不提供一键清理，请手动确认后自行处理"
READONLY_TAG = "[只读]"

# ---- v2.6：只读组里的「完全一致」组改为可执行 --------------------------
# 背景：只读组当初一律不给处置，是因为"合集夹里哪份是正片"工具判断不了。
# 但各份**逐字节完全一致**时不存在这个问题 —— 留哪份都一样，删的是纯副本。
# 所以这类组开放一个动作：保留一份，其余移入回收站（可还原）。
KEEP_ONE_ACTION = "keep_one"
KEEP_ONE_KEEPER_REASON = "各份内容完全一致，保留一份，其余移入回收站"
READONLY_KEEP_ONE_TEXT = ("组内各份内容完全一致：可保留一份，其余移入回收站"
                          "（回收站可还原）")

AD_KEYWORDS = ["更多", "最新地址", "扫码", "下载必看", "解压密码", "关注",
               "公众号", "www.", "推广", "最新电影", "获取", "资源", "站长",
               "加群"]

_DEFAULT_CFG = {
    "enable": True,
    "group_limit": GROUP_LIMIT,
    "cmp_cap": CMP_CAP_BYTES,
    "cmp_seconds": CMP_CAP_SECONDS,
    "io_budget": VIDEO_IO_BUDGET,
    "min_size": PREFIX_MIN,    # 参与内容比对的最小体积（只可抬高，不可低于 1MB）
    "tail_scope": "",          # ""=自动（n>2000 转 candidates）/ all / candidates
    "use_cache": True,
    "workers": 1,
    # v2.5：重算模式专用。True = 一个字节都不读盘：库里已有核对记录的直接用，
    # 没有的保持"未核对"（进无参照区），绝不为了凑组去读盘。
    "no_io": False,
}

READ_TEXT = {
    "locked": "读不了，可能是被下载器占用了（关闭下载器后可再试）",
    "denied": "没有读取权限，已跳过",
    "gone": "文件已不在（可能刚被移走）",
    "io": "读取失败（设备或路径异常）",
}


# ================================================================ 小工具

def _norm_dir(p):
    return util.norm_key(p or "")


def _dirname(path):
    return os.path.dirname(path or "")


def _pct(part, whole):
    if not whole:
        return 0
    return int(round((1.0 - float(part) / float(whole)) * 100.0))


def _weakest_level(levels):
    """组级证据强度 = 各份最弱值（full > prefix > sample > blocked > name_only）。"""
    worst = 0
    for lv in levels:
        i = LEVEL_ORDER.index(lv) if lv in LEVEL_ORDER else len(LEVEL_ORDER) - 1
        worst = max(worst, i)
    return LEVEL_ORDER[worst]


def _is_drive_root(p):
    s = p or ""
    return len(s) <= 3 and s[1:3] in (":\\", ":/")


# ================================================================ 纯函数：名称

# 顺序敏感：复合标记（final copy / final 副本 / final(1)）必须排在
# (副本|复件|copy|复制) 之前。否则 `_final copy$` 那一轮先被 copy 规则吃掉
# " copy"，串尾留下 "final"，下一轮循环就再也匹配不上了 ——
# "沙丘2_final copy.mkv" 会归一成 "沙丘2final"（QA 实测）。
# ARCH §6.7 步骤 3 的规则表本身也有同样的顺序问题，这里按结果优先修正。
_COPY_RES = [
    re.compile(r"\(\d{1,2}\)$"),
    re.compile(r"（\d{1,2}）$"),
    re.compile(r"[ _\-]*final[ _\-]*(?:copy|副本|复件|复制)$"),
    re.compile(r"[ _\-]*(副本|复件|copy|复制)$"),
]
_NEW_RE = re.compile(r"[ _\-]*new$")
_TAG_RE = re.compile(
    r"(?<![0-9a-z])(?:1080p|2160p|4k|8k|720p|480p|hd|uhd|fhd|bluray|blu-ray|"
    r"bdrip|brrip|web-dl|webrip|hdtv|dvdrip|remux|x264|x265|h264|h265|hevc|"
    r"avc|aac|ac3|dts|ddp|atmos|hdr|dv|10bit|8bit|60fps|50fps|25fps|ch|"
    r"5\.1|7\.1|hq)(?![0-9a-z])")
_DOMAIN_RE = re.compile(
    r"[a-z0-9][a-z0-9\-]*\.(?:com|net|org|cc|tv|me|xyz|top|vip|cn|la|info|io|co)"
    r"\b\S*")
_AT_RE = re.compile(r"@[\w.\-]+")
_WWW_RE = re.compile(r"www\.[^\s]+")
_BRACKET_RES = [re.compile(r"\[[^\]]*\]"), re.compile(r"\([^)]*\)"),
                re.compile(r"【[^】]*】"), re.compile(r"〔[^〕]*〕")]
_KEEP_RE = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")
_DIGIT_DOMAIN_RE = re.compile(r"\d{4,}\.[a-z]{2,8}\b")


def _stem_of(name):
    i = (name or "").rfind(".")
    return name[:i] if i > 0 else (name or "")


def norm_title(name):
    """文件名归一化（ARCH §6.7），用于组标题归并与相似度比较。

    "沙丘2 (1).mkv" 与 "沙丘2.mkv" 必须归一成同一个串；
    分辨率/编码/站名/括号内容全部剔除；结果为空时回退到"去空格的小写原名"。
    """
    if not name:
        return ""
    stem = _stem_of(name)
    s = stem.strip().lower()
    prev = None
    while prev != s:
        prev = s
        for rx in _COPY_RES:
            s = rx.sub("", s).strip()
        m = _NEW_RE.search(s)
        if m and len(s[:m.start()]) >= 6:
            s = s[:m.start()].strip()
    s = _TAG_RE.sub(" ", s)
    # 站名/域名：先吃 www.xxx 整体（否则 "www.abc.com" 只删掉 "abc.com"，
    # 会留下一个 "www"，ARCH §6.7 步骤 5 的顺序要求）
    s = _WWW_RE.sub(" ", s)
    s = _DOMAIN_RE.sub(" ", s)
    s = _AT_RE.sub(" ", s)
    for rx in _BRACKET_RES:
        s = rx.sub(" ", s)
    out = _KEEP_RE.sub("", s)
    if not out:
        out = _KEEP_RE.sub("", re.sub(r"\s+", "", stem.lower()))
    return out or "_"


def name_similarity(a, b):
    """归一化名称相似度（0~1）。带廉价剪枝：上界 < 阈值时直接 0.0。

    剪枝严格等价：SequenceMatcher.ratio() <= 2*min(la,lb)/(la+lb)。
    """
    a = a or ""
    b = b or ""
    la, lb = len(a), len(b)
    if not la or not lb:
        return 0.0
    if 2.0 * min(la, lb) / float(la + lb) < SIM_THRESHOLD:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def is_subtitle(ext):
    """字幕扩展名判定。**必须先于广告关键词判定**（裁定 3 / P0-2③）。"""
    return (ext or "").lower() in SUB_EXTS


# ================================================================ 纯函数：角色

def keyword_hit(name):
    """广告关键词命中，返回命中词；未命中返回 ""。

    只看去扩展名后的主体，避免 "电影2024.mkv" 里的 "2024.mkv" 被当成域名。
    """
    if not name:
        return ""
    low = _stem_of(name).lower()
    for kw in AD_KEYWORDS:
        if kw in low:
            return kw
    m = _DOMAIN_RE.search(low)
    if m:
        return m.group(0)[:40]
    m = _DIGIT_DOMAIN_RE.search(low)
    if m:
        return m.group(0)[:40]
    return ""


def ad_reason(f, main, total=0):
    """广告判定（PRD 5.1 顺序，命中即止）。返回原因串；不是广告返回 ""。

    f / main 需提供 name / ext / size / kind。字幕在这里恒返回 ""（裁定 3）。
    """
    if f is None:
        return ""
    if is_subtitle(getattr(f, "ext", "")):
        return ""
    msize = int(getattr(main, "size", 0) or 0) if main is not None else 0
    kind = getattr(f, "kind", "") or ""
    size = int(getattr(f, "size", 0) or 0)
    if kind == "video":
        # ① 视频 < 主视频 10%（严格小于，10.0% 不算广告）
        if msize > 0 and size < msize * AD_VIDEO_RATIO:
            return "video_small"
        return ""
    if kind == "image":
        # ② 图片 < 20MB
        return "image" if size < AD_IMAGE_MAX else ""
    ext = (getattr(f, "ext", "") or "").lower()
    # ③ 文本/网页 < 1MB
    if ext in (".txt", ".url", ".htm", ".html") and size < AD_TEXT_MAX:
        return "text"
    # ④ 快捷方式
    if ext in (".lnk", ".url"):
        return "link"
    # ⑤ 推广特征词 / 域名样式
    kw = keyword_hit(getattr(f, "name", ""))
    if kw:
        return "keyword:" + kw
    return ""


def classify_folder(files, ctx):
    """夹级角色分类（零 I/O）。返回 (roles, main, multi_main, protect_reason)。

    顺序即优先级：受保护 → 字幕 → 主视频 → 广告 → 其他。
    **字幕必须早于广告关键词**，否则名字带站名的 .srt 会被判成广告（P0-2③）。
    """
    roles = {}
    folder = (ctx or {}).get("folder") or ""
    roots = (ctx or {}).get("roots") or ()
    files = list(files or [])

    protect_reason = ""
    fd = _norm_dir(folder)
    for r in roots:
        if fd and fd == _norm_dir(r):
            protect_reason = "扫描根目录，不参与处置"
            break
    if not protect_reason and _is_drive_root(folder):
        protect_reason = "盘根，不参与处置"
    if not protect_reason and is_danger(folder):
        protect_reason = "系统目录，不参与处置"
    if not protect_reason and any(is_bait(f.name) for f in files):
        # S-2：一个诱饵文件保护整个夹
        protect_reason = "该文件夹含终端防护诱饵文件"
    if not protect_reason:
        # F5：夹**自身路径**里有以 !!! 开头的一段（祖先夹也算），同样按受保护
        # 处理。executor.video_guard 在执行层也会拦，但三个删除类动作不应该
        # 先把它列出来再拒 —— 用户看到的应当是"这组不可删，只能导出"。
        for seg in (folder or "").replace("/", "\\").split("\\"):
            if is_bait(seg):
                protect_reason = "路径中含终端防护诱饵文件"
                break

    # P1 字幕（先于广告）
    for f in files:
        if is_subtitle(f.ext):
            roles[f.path] = "sub"

    videos = [f for f in files if f.kind == "video"]
    total = sum(v.size for v in videos)
    main = None
    multi_main = False
    if videos:
        vmax = max(videos, key=lambda x: (x.size, -len(x.path)))
        if total > 0 and vmax.size >= total * MAIN_SHARE:
            main = vmax
        else:
            multi_main = True

    if protect_reason:
        for f in files:
            roles[f.path] = "protected"
        return roles, main, multi_main, protect_reason

    if not videos:
        for f in files:
            roles.setdefault(f.path, "other")
        return roles, None, False, ""

    if multi_main:
        for f in files:
            roles.setdefault(f.path, "other")
        return roles, None, True, ""

    roles[main.path] = "main"
    for f in files:
        if f is main:
            continue
        if roles.get(f.path) == "sub":
            continue
        if ad_reason(f, main, total):
            roles[f.path] = "ad"
        else:
            roles[f.path] = "other"
    return roles, main, False, ""


def zero_run_of(buf):
    """buffer 末尾连续 0x00 的长度（见 hashing.zero_run_of）。"""
    return hashing.zero_run_of(buf)


# ================================================================ 数据结构

class VideoFolder(object):
    """一个夹的归集上下文（受保护 / 多正片 / 网络盘都在这里定）。"""

    __slots__ = ("path", "key", "drive", "n_video", "video_bytes",
                 "multi_main", "protected", "protect_reason", "remote",
                 "related_dirs")

    def __init__(self, path, drive="", n_video=0, video_bytes=0,
                 multi_main=False, protected=False, protect_reason="",
                 remote=False):
        self.path = path
        self.key = _norm_dir(path)
        self.drive = drive or util.drive_of(path)
        self.n_video = int(n_video or 0)
        self.video_bytes = int(video_bytes or 0)
        self.multi_main = bool(multi_main)
        self.protected = bool(protected)
        self.protect_reason = protect_reason or ""
        self.remote = bool(remote)
        self.related_dirs = []

    def note(self):
        """给界面看的一句话说明（不含任何术语）。"""
        if self.protected:
            return self.protect_reason or "受保护，不可处置"
        if self.multi_main:
            # v2.2：多正片夹不再"未纳入归集"，而是夹内每个视频各自成为
            # 只读候选 —— 提示语必须跟着改，否则界面在说谎。
            return ("该文件夹有多个正片，夹内每个视频都单独列出"
                    "（只读提示，不判断哪份是正片）")
        if self.remote:
            return "网络位置，仅可导出清单"
        return ""


class VideoFile(object):
    """一份视频文件（或其夹内成员）的缓存化视图。`__slots__` 省内存。"""

    __slots__ = ("path", "name", "stem", "ext", "size", "mtime", "serial",
                 "vol", "drive", "role", "folder", "head_fp", "tail_fp",
                 "zero_run", "read_err", "read_why", "remote", "ad_reason",
                 "kind", "rec")

    def __init__(self, rec, role="other", folder=""):
        self.rec = rec
        self.path = rec.path
        self.name = rec.name
        stem, ext = util.split_name_ext(rec.name)
        self.stem = stem
        self.ext = (ext or "").lower()
        self.size = int(rec.size or 0)
        self.mtime = rec.mtime
        self.serial = rec.serial
        self.vol = rec.vol or ""
        self.drive = util.drive_of(rec.path) or (rec.vol or "")
        self.role = role
        self.folder = folder or _dirname(rec.path)
        self.head_fp = None
        self.tail_fp = None
        self.zero_run = 0
        self.read_err = False
        self.read_why = ""
        self.remote = util.is_remote_path(rec.path)
        self.ad_reason = ""
        self.kind = rec.kind

    def to_dict(self):
        return {"path": self.path, "name": self.name, "size": self.size,
                "ext": self.ext, "drive": self.drive, "role": self.role}


class VideoPart(object):
    """一份主视频 + 它的夹上下文 + 判定结果。"""

    __slots__ = ("id", "main", "folder", "status", "status_text", "evidence",
                 "evidence_level", "ads", "subtitles", "residue",
                 "selectable", "protected", "occupied", "also_complete",
                 "read_err", "blocked", "capped", "overflowed", "too_small",
                 "is_prefix_of", "contains", "same_as", "capped_with",
                 "full_verified")

    def __init__(self, main, folder, ads=None, subtitles=None, residue=None):
        self.id = ""
        self.main = main
        self.folder = folder
        self.status = "noref"
        self.status_text = STATUS_TEXT.get("noref", "")
        self.evidence = []
        self.evidence_level = "sample"
        self.ads = list(ads or [])
        self.subtitles = list(subtitles or [])
        self.residue = list(residue or [])
        self.selectable = True
        self.protected = bool(folder.protected if folder else False)
        self.occupied = 0
        self.also_complete = False
        self.read_err = bool(main.read_err)
        self.blocked = False
        self.capped = False
        self.overflowed = False
        self.too_small = False
        # 关系（保持对象引用，避免中途改 id 带来的耦合）
        self.is_prefix_of = []      # 本份是这些份的**逐字节已证**前缀
        self.contains = []          # 这些份是本份的逐字节已证前缀
        self.same_as = []           # 同尺寸、头尾一致（互为见证）
        self.capped_with = []       # 只做到抽样一致，未逐字节核对
        # 深度校验把同尺寸对逐字节核过一遍 → True（快扫盲区已消除）。
        # 必须单独留标记：_part_level 每次 _decide 都会重算，光改
        # evidence_level 会被覆盖掉。
        self.full_verified = False

    # ---------------------------------------------------------- 展示

    def name(self):
        return self.main.name

    def to_dict(self, keeper_id=""):
        ads = [{"path": a["path"], "name": a["name"], "size": a["size"],
                "reason": a.get("reason", "")} for a in self.ads]
        subs = [{"path": a["path"], "name": a["name"], "size": a["size"]}
                for a in self.subtitles]
        res = [{"path": a["path"], "name": a["name"]} for a in self.residue]
        return {
            "id": self.id,
            "path": self.main.path,
            "name": self.main.name,
            "dir": _dirname(self.main.path),
            "drive": self.main.drive,
            "vol": self.main.vol,
            "size": self.main.size,
            "size_h": util.human_size(self.main.size),
            "status": self.status,
            "status_text": self.status_text,
            "status_color": STATUS_COLOR.get(self.status, "gray"),
            "evidence": [{"code": e.get("code", ""),
                          "text": e.get("text", "")} for e in self.evidence],
            "evidence_level": self.evidence_level,
            "selectable": bool(self.selectable),
            "protected": bool(self.protected),
            # ★ 注意：份级的 readonly 是「网络位置只读」的旧语义；
            #   组级的 readonly 才是 v2.2 的「合集只读组」。两者不同，别混用。
            "readonly": bool(self.main.remote),
            "occupied": self.occupied,
            "occupied_h": util.human_size(self.occupied),
            "ads": ads,
            "ads_count": len(ads),
            "ads_bytes": sum(a["size"] for a in ads),
            "subtitles": subs,
            "residue": res,
            "folder_id": self.folder.key if self.folder else "",
            "also_complete": bool(self.also_complete),
            "keeper": bool(keeper_id) and self.id == keeper_id,
        }


class VideoGroup(object):
    """一组同源视频（1~N 份已比对 + 若干未比对）。

    v2.2（S3）：`readonly=True` 表示这是「合集只读组」——
      * 组内至少一份来自「多正片夹」（一天一夹、夹内几十条互不相关的视频）；
      * 工具**不判断哪份是正片**，所以只报告、只导出，三个删除动作一律禁用；
      * `reclaim` / `reclaim_unique` 恒为 0，也不计入 `stats.reclaim_video`
        （颜色是承诺：顶部「视频可回收」里出现的数字必须真能删）；
      * 证据默认 `sample`（同尺寸 + 内容开头一致即可成组），用户点「深度核对」
        才升 `full` —— **但升级证据不等于授权删除**，这是硬规则。
    """

    __slots__ = ("id", "key", "title", "parts", "overflow", "keeper_id",
                 "total_bytes", "overflow_bytes", "reclaim_raw",
                 "reclaim_unique", "status_count", "warnings", "overlap_dir",
                 "evidence_level", "deep_verified", "max_size", "actions",
                 "protected", "overlap_cut", "readonly", "readonly_reason",
                 "readonly_source")

    def __init__(self, parts=None, overflow=None):
        self.id = ""
        self.key = ""
        self.title = ""
        self.parts = list(parts or [])
        self.overflow = list(overflow or [])
        self.keeper_id = None
        self.total_bytes = 0
        self.overflow_bytes = 0
        self.reclaim_raw = 0
        self.reclaim_unique = 0
        self.status_count = {"complete": 0, "incomplete": 0, "suspect": 0,
                             "noref": 0, "unknown": 0}
        self.warnings = []
        self.overlap_dir = False
        self.evidence_level = "sample"
        self.deep_verified = False
        self.max_size = 0
        self.actions = {}
        self.protected = False
        # 与「重复文件夹/重复文件」重叠、被扣掉的体积（I5：同一处空间只算一次）
        self.overlap_cut = 0
        # ---- v2.2 S3：合集只读组
        self.readonly = False
        self.readonly_reason = ""
        # 来源副行（PRD 6.3.1）：单夹 = 「合集夹 <路径>」；跨夹 = 「跨 M 个合集夹」
        # 由服务端算好、界面原样展示 —— 前端不写"哪个算合集夹"这类判定表。
        self.readonly_source = ""

    def status_summary(self):
        return dict(self.status_count)

    def to_dict(self):
        return {
            "id": self.id,
            "title": self.title,
            "count": len(self.parts),
            "overflow": len(self.overflow),
            "overflow_bytes": self.overflow_bytes,
            "total_bytes": self.total_bytes,
            "total_h": util.human_size(self.total_bytes),
            "reclaim": self.reclaim_raw,
            "reclaim_h": util.human_size(self.reclaim_raw),
            "reclaim_unique": self.reclaim_unique,
            "reclaim_unique_h": util.human_size(self.reclaim_unique),
            "keeper_id": self.keeper_id,
            "status_count": dict(self.status_count),
            "evidence_level": self.evidence_level,
            "deep_verified": bool(self.deep_verified),
            "overlap_dir": bool(self.overlap_dir),
            "protected": bool(self.protected),
            # ---- v2.2 S3：界面据此渲染灰蓝「只读」徽标 + 三个动作置灰
            "readonly": bool(self.readonly),
            "readonly_reason": self.readonly_reason or "",
            # 来源副行（PRD 6.3.1）：用户看到「[只读] ep01.mkv 等 2 个视频」的
            # 第一反应是"这 2 个在哪"，所以列表层就得给出处。
            "readonly_source": self.readonly_source or "",
            "warnings": [{"code": w["code"], "text": w["text"]}
                         for w in self.warnings],
            "actions": self.actions,
            "parts": [p.to_dict(self.keeper_id) for p in self.parts],
            "overflow_parts": [p.to_dict(self.keeper_id) for p in self.overflow],
        }


class VideoPlan(object):
    """一次处置计划（preview 产出、execute 消费）。units 已过 I1 与视频守卫。"""

    __slots__ = ("plan_id", "token", "group_id", "action", "units", "bytes",
                 "skipped", "dry_run", "ok", "reason")

    def __init__(self, plan_id="", token="", group_id="", action="export_only",
                 units=None, bytes=0, skipped=None, dry_run=True, ok=True,
                 reason=""):
        self.plan_id = plan_id
        self.token = token
        self.group_id = group_id
        self.action = action
        self.units = list(units or [])
        self.bytes = int(bytes or 0)
        self.skipped = list(skipped or [])
        self.dry_run = bool(dry_run)
        self.ok = bool(ok)
        self.reason = reason or ""

    def to_dict(self):
        return {"plan_id": self.plan_id, "token": self.token,
                "group_id": self.group_id, "action": self.action,
                "units": list(self.units), "bytes": self.bytes,
                "bytes_h": util.human_size(self.bytes),
                "skipped": list(self.skipped), "dry_run": self.dry_run,
                "ok": self.ok, "reason": self.reason}


# ================================================================ 纯函数：判定

def _read_text(part):
    why = getattr(part.main, "read_why", "") or ""
    return READ_TEXT.get(why, READ_TEXT["io"])


def _is_max_and_all_prefix(part, group):
    """本份是组内最大，且其余每一份都是它的（逐字节已证）前缀或同内容。"""
    if len(group.parts) < 2:
        return False
    if part.main.size != group.max_size:
        return False
    others = [p for p in group.parts if p is not part]
    if not others:
        return False
    for o in others:
        if o not in part.contains and o not in part.same_as:
            return False
    return True


def decide_status(part, group):
    """完整度状态机（ARCH §4.6）。返回 (status, evidence:list[dict])。

    ★ 第 5 条的 `len(group.parts) >= 2` 必须写在 and 的**最前面**：
      组内只有 1 份时"其余份均为其前缀"是空真（vacuously true），
      会把单份组判成「已完整」，直接违反 P0-4③。
    """
    # 1) 受保护（不参与 5 状态统计）
    if part.protected:
        return "protected", [{"code": "P1",
                              "text": part.folder.protect_reason
                              or "受保护-不可处置"}]
    # 2) 读不了 / 未比对
    if part.read_err:
        return "unknown", [{"code": "R1", "text": _read_text(part)}]
    if not part.main.head_fp:
        # 扫描被中断，或探针根本没跑（不能因此说「只有这一份」）
        return "unknown", [{"code": "R1",
                            "text": "这一份未完成内容核对（扫描被中断或文件读不了）"}]
    if part.overflowed:
        return "unknown", [{"code": "L1", "text": "超出单组比对上限，未做内容核对"}]
    if part.blocked:
        return "unknown", [{"code": "C1",
                            "text": "未验证（超出比对上限），建议点『深度校验』"}]
    # 3) 未完整（确定性证据）
    if part.residue:
        return "incomplete", [{"code": "U1",
                               "text": "同目录有下载残留 %s"
                                       % part.residue[0]["name"]}]
    if part.is_prefix_of:
        big = part.is_prefix_of[0]
        return "incomplete", [{"code": "U2",
                               "text": "是「%s」那份的前 %s"
                                       % (big.main.name,
                                          util.human_size(part.main.size))}]
    # 4) 疑似未完整（弱证据）
    if part.main.zero_run >= ZERO_MIN_RUN:
        return "suspect", [{"code": "S1",
                            "text": "尾部 %s 为空白，常见于预分配未下完"
                                    % util.human_size(part.main.zero_run)}]
    if part.capped:
        return "suspect", [{"code": "C1",
                            "text": "已核对的内容完全一致，但文件太大没做整份核对"
                                    "（超出比对上限），建议点『深度校验』"}]
    if (len(group.parts) >= 2 and group.max_size > 0
            and part.main.size < group.max_size * SIZE_RATIO_SUSPECT):
        return "suspect", [{"code": "S2",
                            "text": "比组内最大份小 %d%%，但没找到逐字节证据"
                                    % _pct(part.main.size, group.max_size)}]
    # 5) 已完整（★ len >= 2 先短路，防空真）
    if len(group.parts) >= 2 and (part.contains or part.same_as
                                  or _is_max_and_all_prefix(part, group)):
        return "complete", [{"code": "C", "text": "内容最完整的一份"}]
    # 6) 无参照
    if len(group.parts) == 1:
        if part.too_small:
            # F3：< 1MB 不参与内容比对（PRD 5.2 U2 的下限）
            return "noref", [{"code": "V1",
                              "text": "体积过小（不足 1MB），不参与内容比对"}]
        return "noref", [{"code": "N", "text": "只有这一份，无法判断是否下完"}]
    # 7) 其余：只有部分内容对上
    return "unknown", [{"code": "M1",
                        "text": "与其他份只有部分内容一致，未逐字节核对"}]


def _keeper_obj(group, readonly_ok=False):
    """保留者的对象引用（pick_keeper 的内核；全 protected / 全 unknown → None）。

    v2.2 S3：只读组**不产出 keeper** —— 工具不判断合集夹里哪份是正片，
    所以"建议保留哪一份"这句话在这里是错的，宁可不给（前端也不渲染这一列）。
    返回值同时是执行层重算 keeper 的唯一依据，这里返回 None 意味着
    任何删除单元都会被 video_guard / assert_keep_invariant 拦住。

    v2.6：readonly_ok=True 时不再短路 —— 只给 `KEEP_ONE_ACTION` 用，前提是
    组内各份完全一致（all_parts_identical 把关），此时"留哪份都一样"。
    """
    if getattr(group, "readonly", False) and not readonly_ok:
        return None
    pool = [p for p in group.parts if not p.protected and p.status != "unknown"]
    if not pool:
        return None
    pool.sort(key=lambda p: (-STATUS_RANK_KEEP.get(p.status, 0),
                             -p.main.size, len(p.main.path), p.main.path))
    return pool[0]


def keeper_by_id(group):
    """按 group.keeper_id 找份对象（用户手选/上次计划定的那一份）。"""
    for p in group.parts:
        if p.id and p.id == group.keeper_id:
            return p
    return None


def all_parts_identical(group):
    """组内每份内容都完全一致吗？（只读组开放「保留一份」的唯一前提）

    五个条件缺一不可：
      1. ≥2 份，且没有受保护 / 网络位置的份；
      2. 每份体积相同；
      3. 每份状态都是 complete（有确定性证据说"内容完整"）；
      4. 组与每份的证据级别都是 full（**整份逐字节核对过** —— 只核头尾的
         sample 级看不见中段差异，实测反例：同尺寸同头尾、中段差 1 字节）；
      5. 每份都至少与组内另一份建立了内容一致的边（same_as / contains）。
    """
    ps = list(group.parts or [])
    if not ps or not identical_except_evidence(group):
        return False
    # 证据门槛只看**份级** evidence_level：组级 g.evidence_level 是在统计阶段
    # 才由各份汇总出来的，`_reclaim` 比它早跑，取组级会读到旧值（实测：深度核对
    # 后 keep_one 已解锁，可回收却还是 0）。
    for p in ps:
        if p.evidence_level not in ("full", "prefix"):
            return False
    return True


def identical_except_evidence(group):
    """除"证据级别"以外的"完全一致"判定（给界面区分失败原因用）。

    返回 True 表示"看起来完全一致，只是还没做整份核对" —— 这类组只差
    一步「深度核对」，核完就能保留一份，界面必须把这个出口说出来，
    而不是笼统写"内容不一致，只能导出"。
    """
    ps = list(group.parts or [])
    if len(ps) < 2:
        return False
    if any(p.protected or p.main.remote for p in ps):
        return False
    if len(set(int(p.main.size or 0) for p in ps)) != 1:
        return False
    if any(p.status != "complete" for p in ps):
        return False
    ids = set(p.id for p in ps)
    for p in ps:
        linked = set(q.id for q in list(p.same_as or []) + list(p.contains or []))
        if not (linked & (ids - set([p.id]))):
            return False
    return True


def pick_keeper(group):
    """选出该组的保留者 id。全 protected / 全 unknown → None（全组动作禁用）。"""
    p = _keeper_obj(group)
    return p.id if p is not None else None


def _unit_sets(units):
    files, dirs = set(), set()
    for u in units or []:
        if isinstance(u, dict):
            kind = u.get("kind", "file")
            path = u.get("path", "")
        else:
            kind, path = "file", str(u)
        if not path:
            continue
        if kind == "dir":
            dirs.add(_norm_dir(path))
        else:
            files.add(util.norm_key(path))
    return files, dirs


def is_readonly_src(part):
    """这份视频是否来自「多正片夹」（合集/剧集夹）。零 I/O，只看夹上下文。"""
    folder = getattr(part, "folder", None)
    return bool(folder is not None and getattr(folder, "multi_main", False))


def readonly_split(parts):
    """把一个同源分量拆成 [(子列表, 是否只读组)]（v2.2 S3 口径，纯函数）。

    三条规则，顺序即优先级：

    1. **归属冲突归可处置组**：同一个分量里既有「正常夹的份」（≥2 份）又有
       「多正片夹的份」时，正常夹那几份必须留在**可处置组**里 —— 否则合集夹里
       多出来的那一份会把本来能删的两个副本一起拖进只读，用户就白等了
       （这是 S3 明确裁定的口径）。多正片夹那几份另起一个只读组。
    2. **单份的只读候选照样产出组**（不是"没有重复就不显示"）：S3 口径 (a)
       "不选代表"要求合集夹里每一集都能被数到；这类组在界面落进「无参照」
       折叠区，默认不展开，所以不会变成噪音。
    3. 其余情况整份量原样成组，是否只读由"有没有多正片夹的份"决定。
    """
    parts = list(parts or [])
    if not parts:
        return []
    if len(parts) < 2:
        return [(parts, is_readonly_src(parts[0]))]
    ro = [p for p in parts if is_readonly_src(p)]
    if not ro:
        return [(parts, False)]
    nm = [p for p in parts if not is_readonly_src(p)]
    if len(nm) >= 2:
        return [(nm, False), (ro, True)]
    return [(parts, True)]


def readonly_group_by(parts):
    """整组是否按「只读提示」处理（v2.2 S3 判定，纯函数）。

    定义（team-lead 二次裁定）：**≥ 2 份 且 其中至少一份来自多正片夹**。

    为什么单份不算只读组：只读组要回答的问题是"这个视频在盘上有几份"；
    只有一份时答案是"就这一份"，那就该走 v2.1 的「无参照」口径
    （状态=只有这一份、没有可删动作、reclaim=0），而不是给它戴「只读」帽子 ——
    真实数据里 268 个视频绝大多数在盘上只有一份，全标只读等于让徽标失效。
    """
    parts = list(parts or [])
    return len(parts) >= 2 and any(is_readonly_src(p) for p in parts)


def readonly_source_text(parts):
    """只读组的来源副行（PRD 6.3.1，纯函数）。

    单夹：``合集夹 <该夹路径>``；跨夹：``跨 M 个合集夹``。
    只统计**来自多正片夹**的那几份所在的文件夹（正常夹不参与），
    因为用户要判断的是"这批视频是我哪天从哪个合集文件夹里导出来的"。
    """
    dirs = []
    seen = set()
    for p in parts or []:
        if not is_readonly_src(p):
            continue
        d = _dirname(p.main.path)
        k = _norm_dir(d)
        if not k or k in seen:
            continue
        seen.add(k)
        dirs.append(d)
    if not dirs:
        return ""
    if len(dirs) == 1:
        return "合集夹 %s" % dirs[0]
    return "跨 %d 个合集夹" % len(dirs)


def readonly_level(part, group):
    """证据级别（v2.2 S3）：只读组**默认只报 sample**。

    为什么不能沿用 `_part_level`：前缀关系在只读组里意味着小份那段字节确实
    逐字节对上了，但那是"这份是别人前 N MB"的证据，不是"这一组是同一部片子"
    的证据 —— 合集夹里各集本来就各不相同。只读组对外只承诺"片段一致，
    仅供参考"，用户点了「深度核对」才会升到 `full`。
    注意：**升级证据不解锁删除动作**（`_action_state` 里只读分支无条件禁用）。
    """
    lv = _part_level(part)
    if getattr(group, "readonly", False) and lv != "blocked":
        return "full" if getattr(part, "full_verified", False) else "sample"
    return lv


def assert_keep_invariant(group, units, readonly_ok=False):
    """I1：任何处置后每组至少剩 1 份主视频。返回 (ok, reason)。

    纯函数（只做路径集合比较 + exists 检查），可在 T03/T05 直接单测。

    v2.2 S3：只读组直接放行 —— 它压根产不出删除单元（`_collect_units` 短路），
    而且 keeper_id 恒为 None，套用"有没有删掉唯一保留的正片"这套判定只会
    得出无意义的结论。执行层另有 `execute_video_plan` 的只读拦截兜底。

    v2.6：readonly_ok=True（只给 keep_one 用）时按普通组走同一套判定 ——
    此时 keeper_id 由 plan 算好，删的都是非 keeper 的份。
    """
    if getattr(group, "readonly", False) and not readonly_ok:
        return True, ""
    if not units:
        return True, ""
    files, dirs = _unit_sets(units)
    keeper = None
    for p in group.parts:
        if p.id and p.id == group.keeper_id:
            keeper = p
            break
    # 1) 删掉 keeper 文件
    if keeper is not None:
        if util.norm_key(keeper.main.path) in files:
            return False, "会删除唯一保留的正片"
        # 2) 删掉 keeper 所在文件夹
        if _norm_dir(_dirname(keeper.main.path)) in dirs:
            return False, "会删除保留正片所在文件夹"

    def covered(p):
        if util.norm_key(p.main.path) in files:
            return True
        d = _norm_dir(_dirname(p.main.path))
        if d in dirs:
            return True
        for u in dirs:
            if d.startswith(u + "\\"):
                return True
        return False

    # 3) 删完是否还有主视频存在
    remaining = [p for p in group.parts if not covered(p)]
    alive = [p for p in remaining if os.path.exists(util.long_path(p.main.path))]
    if not alive:
        return False, "该组将不剩任何主视频"
    # 4) 单份组
    if len(group.parts) == 1:
        return False, "组内只有一份"
    return True, ""


# ================================================================ 动作（计划）

def _cannot_delete(part, group, keep_one=False):
    """返还不可删的原因；可删返回 ""。逐条对应 PRD 6.2 的 6 个过滤条件。

    S1（裁定，v2.1 安全收紧）：逐份删除的资格 = **用户能手动勾选**
    （`part.selectable`），不再按 evidence_level 一刀切。

    理由：逐份删除是用户一条一条看过证据后自己勾的，预设按钮又永远不会选中
    「疑似未完整」；而整夹删除是引擎代理判断，标准必须更高（见 S2 的闸门）。
    旧口径用 `evidence_level not in ("full","prefix")` 把 suspect 份也挡了，
    但界面上它明明有复选框 → 口径自相矛盾，且顶部「视频可回收」偏低。
    """
    if part.protected or (part.folder and part.folder.protected):
        return "所在文件夹受保护，不可处置"
    if part.main.remote:
        return "位于网络位置，不支持回收站（仅可导出）"
    if part.read_err or part.blocked or part.overflowed:
        return "未参与内容核对，不作建议"
    if part.id and part.id == group.keeper_id:
        return "建议保留的那一份"
    if len(group.parts) == 1:
        return "组内只有这一份，不建议删"
    # v2.6：keep_one 是"各份完全一致"的整组处置（非逐份勾选），
    # 不受「只读组不出复选框 / 当前不可勾选」这条限制。
    if keep_one:
        return ""
    if part.capped or not _selectable(part, group):
        return "这一份当前不可勾选处置（%s）" % (part.status_text or "不可处置")
    return ""


def _folder_evidence_gate(group):
    """S2（裁定，v2.1 安全收紧）：动作 C「清整个多余文件夹」的证据闸门。

    为什么只卡 C 不卡 A/B：
      * 快扫对**同尺寸**两份只比头 256KB + 尾 128KB（PRD 5.3③ 的既定口径），
        于是「压制版 / 原盘版」这种同尺寸不同源的两份会被并成一组、都判已完整；
      * 逐份删（A）和删广告（B）都要用户逐条勾选、且有 status=incomplete 或
        广告清单这类确定性证据托底；
      * 而整夹删（C）一次性带走整个文件夹 —— 一旦组是"同尺寸撞车"，用户点一下
        就删掉了另一个版本，**这是本工具唯一有真·误删风险的路径**。

    所以：组内每份（受保护的不参与判断）都必须有 full / prefix 级证据。
    """
    weak = [p for p in group.parts
            if p.evidence_level not in ("full", "prefix") and not p.protected]
    if weak:
        return (False,
                "本组有 %d 份只做了片段核对，请先点「深度校验」确认后再整夹处置"
                % len(weak))
    return True, ""


def _dir_deletable(part, group, keeper, roots):
    """动作 C 的 4 条前置条件（PRD 7.2），返回不可删原因或 ""。"""
    ok, why_ev = _folder_evidence_gate(group)
    if not ok:
        return why_ev
    d = _dirname(part.main.path)
    # ① 不是保留者所在夹
    if keeper is not None and _norm_dir(d) == _norm_dir(_dirname(keeper.main.path)):
        return "这是保留正片所在的文件夹"
    # ② 组内另有 ≥1 份已完整
    if not any(p.status == "complete" for p in group.parts):
        return "组内没有已完整的一份"
    # ③ 该夹主视频不是全组"最完整的那一份"：必须存在另一份 complete 且
    #    体积 ≥ 本夹主视频（Q-A6 的落地口径）
    if not any(p.status == "complete" and p.main.size >= part.main.size
               and p is not part for p in group.parts):
        return "该夹主视频是全组最完整的一份"
    # ④ 不含受保护文件 / 不是系统位置或盘根 / 不是网络盘 / 不是扫描根
    if part.protected or (part.folder and part.folder.protected):
        return "含受保护文件，整夹不可处置"
    if _is_drive_root(d) or is_danger(d):
        return "系统位置或盘根，不可处置"
    if part.main.remote:
        return "位于网络位置，不支持回收站"
    for r in roots or ():
        if _norm_dir(d) == _norm_dir(r):
            return "扫描根目录本身不可处置"
    return ""


def _collect_units(group, action, selections=None, roots=()):
    """按动作收集删除单元（已过滤）。返回 (units, skipped)。

    v2.2 S3：只读组**一个单元都不产出** —— 必须在收单元这一步就短路，不能只靠
    `_action_state` 把按钮置灰。原因：`clean_folder` 的 `_dir_deletable` 在
    keeper 为 None 时会"顺着"判定通过（第 ① 条 `keeper is not None` 直接不成立），
    于是整夹删除单元会被算出来 —— 前端置灰只是 UI，服务端才是真闸门。
    """
    units, skipped = [], []
    parts = group.parts
    if action in ("", None, "export_only"):
        return units, skipped
    sel = set(selections) if selections else None

    if action == KEEP_ONE_ACTION:
        # v2.6：保留一份、其余移入回收站。对只读组也开放（前提 all_parts_identical
        # 已在 action_state 把关），因为"完全一致"时留哪份都一样。
        keeper = keeper_by_id(group)
        if keeper is None:
            keeper = _keeper_obj(group, readonly_ok=True)
        if keeper is None:
            return units, [{"path": "", "reason": "无法判定要保留哪一份"}]
        for p in parts:
            if p is keeper:
                continue
            why = _cannot_delete(p, group, keep_one=True)
            if why:
                skipped.append({"path": p.main.path, "reason": why})
                continue
            units.append({"kind": "file", "path": p.main.path,
                          "size": p.main.size,
                          "reason": "与保留的一份内容完全相同",
                          "part_id": p.id, "group_id": group.id})
        return units, skipped

    if getattr(group, "readonly", False):
        return units, skipped

    if action == "clean_incomplete":
        for p in parts:
            if p.status != "incomplete":
                continue
            if sel is not None and p.id not in sel:
                continue
            why = _cannot_delete(p, group)
            if why:
                skipped.append({"path": p.main.path, "reason": why})
                continue
            ev = p.evidence[0]["text"] if p.evidence else "没下完"
            units.append({"kind": "file", "path": p.main.path,
                          "size": p.main.size, "reason": "没下完：" + ev,
                          "part_id": p.id, "group_id": group.id})
    elif action == "clean_ads":
        for p in parts:
            if not p.ads:
                continue
            if p.protected or (p.folder and p.folder.protected):
                for a in p.ads:
                    skipped.append({"path": a["path"],
                                    "reason": "所在文件夹受保护，不可处置"})
                continue
            if p.status == "incomplete":
                # 正片本身会被动作 A 带走 → 广告随整夹一并处置，避免双重副作用
                for a in p.ads:
                    skipped.append({"path": a["path"],
                                    "reason": "该夹正片将被删除，广告随整夹一并处置"})
                continue
            if p.main.remote:
                for a in p.ads:
                    skipped.append({"path": a["path"],
                                    "reason": "位于网络位置，不支持回收站"})
                continue
            for a in p.ads:
                if sel is not None and a["path"] not in sel:
                    continue
                if util.is_remote_path(a["path"]):
                    skipped.append({"path": a["path"],
                                    "reason": "位于网络位置，不支持回收站"})
                    continue
                units.append({"kind": "file", "path": a["path"],
                              "size": int(a.get("size") or 0),
                              "reason": "广告：" + str(a.get("reason") or ""),
                              "part_id": p.id, "group_id": group.id})
    elif action == "clean_folder":
        keeper = None
        for p in parts:
            if p.id and p.id == group.keeper_id:
                keeper = p
                break
        seen = set()
        for p in parts:
            d = _dirname(p.main.path)
            k = _norm_dir(d)
            if k in seen:
                continue
            seen.add(k)
            why = _dir_deletable(p, group, keeper, roots)
            if why:
                skipped.append({"path": d, "reason": why})
                continue
            units.append({"kind": "dir", "path": d, "size": p.occupied,
                          "reason": "整个文件夹多余", "part_id": p.id,
                          "group_id": group.id})
    return units, skipped


def build_plan(group, action, selections=None, roots=(), plan_id="", token=""):
    """生成一次处置计划（preview 用；execute 会重算并二次校验）。

    units 已过 I1：若会删掉该组最后一份主视频，则清空 units 并给出原因，
    同时把被拒的单元放进 skipped（不能静默丢弃）。
    """
    # v2.6：keep_one 需要 keeper 才能收单元 —— 用户手选优先，否则按完整度+路径。
    # 只读组只有"各份完全一致"才给 keeper（否则保持 None，界面不显示建议保留）。
    keep_one = (action == KEEP_ONE_ACTION)
    if keep_one and keeper_by_id(group) is None:
        if (not getattr(group, "readonly", False)) or all_parts_identical(group):
            k = _keeper_obj(group, readonly_ok=True)
            if k is not None:
                group.keeper_id = k.id
    units, skipped = _collect_units(group, action, selections, roots)
    total = sum(int(u.get("size") or 0) for u in units)
    ok, reason = assert_keep_invariant(group, units, readonly_ok=keep_one)
    if not ok:
        for u in units:
            skipped.append({"path": u.get("path", ""), "reason": reason})
        units, total = [], 0
    return VideoPlan(plan_id=plan_id, token=token, group_id=group.id,
                     action=action, units=units, bytes=total,
                     skipped=skipped, dry_run=True, ok=ok, reason=reason)


def _action_state(group, action, roots):
    """V7：为界面预计算 4 个动作的可用性与规模。"""
    plan = build_plan(group, action, None, roots)
    n = len(plan.units)

    def pack(enabled, reason):
        return {"enabled": bool(enabled), "reason": reason or "",
                "units": n, "bytes": plan.bytes}

    if action == "export_only":
        return pack(True, "")
    if getattr(group, "readonly", False):
        # v2.6：只读组里"各份完全一致"的那些，开放「保留一份」——留哪份都一样，
        # 删的只是纯副本，不存在"判断哪份是正片"的问题。
        if action == KEEP_ONE_ACTION:
            if not all_parts_identical(group):
                if identical_except_evidence(group):
                    # 差一步：先深度核对（只读中间几块），核完就能保留一份
                    return {"enabled": False, "need_verify": True,
                            "reason": "组内各份看起来完全一致，但只做了片段核对："
                                      "先点「深度核对」（只读中间几块，几秒），"
                                      "核完就能保留一份、其余移入回收站",
                            "units": 0, "bytes": 0}
                return {"enabled": False,
                        "reason": "组内各份内容不完全一致，工具不判断合集夹里"
                                  "哪份是正片，只能导出清单后手动处理",
                        "units": 0, "bytes": 0}
            kobj = _keeper_obj(group, readonly_ok=True)
            if kobj is None:
                return {"enabled": False, "reason": "无法判定该保留哪一份",
                        "units": 0, "bytes": 0}
            return pack(n > 0, "保留「%s」，其余 %d 份移入回收站"
                        % (kobj.main.name, n))
        # S3：其余三个删除动作一律禁用，理由必须含「只读」且说清"为什么不能删"。
        # 「仅导出清单」是唯一允许的动作（零改动路径）—— 已在上面返回 True。
        return {"enabled": False,
                "reason": READONLY_ACTION_TEXT % (group.readonly_reason
                                                  or READONLY_REASON),
                "units": 0, "bytes": 0}
    if group.keeper_id is None:
        return pack(False, "无法判定该保留哪一份，已禁用所有处置动作")
    if action == "clean_incomplete":
        if not any(p.status in ("complete", "noref") for p in group.parts):
            return pack(False, "这一组没有下完的完整版本，删掉未完整的那份就"
                               "没得看了，建议先留着。")
    if action == "clean_ads":
        if not any(p.ads for p in group.parts):
            return pack(False, "这一组没有可清理的广告文件")
    if action == "clean_folder":
        # S2：证据闸门必须在 n<=0 之前判，否则用户只会看到
        # 「按当前判定没有可清理的对象」，看不到"先去做深度校验"这个出口
        ok_ev, why_ev = _folder_evidence_gate(group)
        if not ok_ev:
            return {"enabled": False, "reason": why_ev, "units": 0, "bytes": 0}
    if n <= 0:
        return pack(False, "按当前判定没有可清理的对象")
    return pack(True, "")


# ================================================================ 深度校验

MID_SAMPLE_POS = (0.33, 0.50, 0.75)   # 同尺寸对的中段抽样位置（裁定 §三）


def _mid_sample_equal(a, b, stop=None):
    """同尺寸两份的中段抽样（3 × 1MB）。返回 (是否一致|None, 读字节数)。

    只用于 deep_verify，**不进快扫**：快扫对同尺寸只做头/尾，中段差异看不见
    （PRD 5.3②③ 的已知盲区），深度校验用这 3 个块把盲区补上。
    """
    total = min(int(a.size or 0), int(b.size or 0))
    used = 0
    if total <= 0:
        return None, 0
    for pos in MID_SAMPLE_POS:
        if stop is not None and stop.is_set():
            return None, used
        off = int(total * pos)
        ln = min(L3_BLOCK, total - off)
        if ln <= 0:
            continue
        x = hashing.aligned_block(a.path, off, ln)
        y = hashing.aligned_block(b.path, off, ln)
        used += (len(x) if x else 0) + (len(y) if y else 0)
        if x is None or y is None:
            return None, used
        if x != y:
            return False, used
    return True, used


def _detach(part):
    """把一份从所有关系里摘出来（准备移出本组、转成单份 noref）。"""
    part.is_prefix_of = []
    part.contains = []
    part.same_as = []
    part.capped_with = []
    part.capped = False
    part.blocked = False
    part.full_verified = False


def _split_part(group, part):
    """把 part 从 group 移出，返回承载它的新单份组。

    v2.2 S3：拆出来的是一份单份组，按「单份不成只读组」的口径处理；
    它能不能被处置由 `_decide` 按成员重算（单份 → 本来就没有可删动作）。
    """
    if part in group.parts:
        group.parts.remove(part)
    if part in group.overflow:
        group.overflow.remove(part)
    _detach(part)
    g = VideoGroup(parts=[part])
    # 拆出来的单份组按「单份不成只读组」的裁定走：readonly_group_by 只有一个
    # 成员时恒为 False，这里显式写出来，免得以后有人以为漏了继承。
    g.readonly = readonly_group_by(g.parts)
    g.readonly_reason = READONLY_REASON if g.readonly else ""
    g.readonly_source = readonly_source_text(g.parts) if g.readonly else ""
    return g


def deep_verify_group(group, lib=None, log=None, stop=None, roots=(),
                      cap_bytes=CMP_CAP_BYTES, seconds=CMP_CAP_SECONDS,
                      full_hash=False):
    """对「只有抽样证据」的份做一次补充核对（ARCH §5.4）。

    做三件事：
      1. 同尺寸对补中段抽样（裁定 §三）：不一致 → 拆组，被拆出的份转 noref；
      2. `capped` 的份补全量逐字节：一致 → 升级为「已证前缀」（并写 R1 缓存），
         不一致 → 拆组；
      3. full_hash=True 时对同尺寸已证对再跑一次整份比对（用户显式要求才做）。
    只读、不删不改任何文件。返回 (report, new_groups)。
    """
    t0 = time.time()
    read = 0
    changed = []
    moved = []
    new_groups = []
    capped_left = 0

    def note(msg):
        if log:
            log(msg)

    # ---- 1) 同尺寸：中段抽样（快扫的盲区）
    seen = set()
    for p in list(group.parts):
        for q in list(p.same_as):
            if q not in group.parts:
                continue
            key = tuple(sorted([p.main.path, q.main.path]))
            if key in seen:
                continue
            seen.add(key)
            if p.main.size != q.main.size:
                continue
            same, used = _mid_sample_equal(p.main, q.main, stop)
            read += used
            if same is False:
                # 不同源：拆开（保留先出现的那份，另一份转独立 noref 组）
                p.same_as.remove(q)
                if p in q.same_as:
                    q.same_as.remove(p)
                g2 = _split_part(group, q)
                new_groups.append(g2)
                moved.append({"part_id": q.id, "path": q.main.path,
                              "reason": "中段内容不一致，不是同一份片子"})
                changed.append(q.id)
                note("深度校验：%s 与 %s 中段不一致，已拆出本组"
                     % (os.path.basename(p.main.path),
                        os.path.basename(q.main.path)))
            else:
                # 中段抽样通过 ≠ 内容一致：3 块 × 1MB 只覆盖 33/50/75% 三个
                # 窗口，差在 300KB 这种位置照样漏（QA 实测 H1/H2 5MB 同尺寸）。
                # 所以同尺寸对**一定**再跑一遍整份逐字节 —— 同尺寸时
                # `cmp_prefix(n=size)` 本身就是"全量比对"，与 full_hash 无关
                # （ARCH §5.4「full_hash=false 只补 L4 前缀逐字节」即此意；
                #  full_hash=true 只是额外再算一次全量摘要，属于冗余校验）。
                # 依旧受 cap_bytes / deadline 保护，超限只记 capped，不误判。
                if same is not True:
                    continue
                r = hashing.cmp_prefix(
                    p.main.path, q.main.path, p.main.size,
                    cap_bytes, time.time() + seconds)
                read += int(r.get("compared") or 0) * 2
                v = r.get("verdict")
                if v == "diff":
                    for x in (p, q):
                        if x in group.parts and len(group.parts) > 1:
                            new_groups.append(_split_part(group, x))
                            moved.append({"part_id": x.id,
                                          "path": x.main.path,
                                          "reason": "同尺寸但整份内容不一致"
                                                    "（快扫盲区，深度校验纠出）"})
                            changed.append(x.id)
                            note("深度校验：%s 与 %s 同尺寸但内容不同，已拆出本组"
                                 % (os.path.basename(p.main.path),
                                    os.path.basename(q.main.path)))
                            break
                elif v == "same":
                    # 真·同一份：两边都升级成"已比对到整份"
                    for x in (p, q):
                        x.full_verified = True
                        x.evidence_level = "full"
                    if p.id not in changed:
                        changed.append(p.id)
                elif v == "cap":
                    capped_left += 1
                    note("深度校验：%s 与 %s 未核对完（超出上限或读取失败）"
                         % (os.path.basename(p.main.path),
                            os.path.basename(q.main.path)))

    # ---- 2) capped：补全量逐字节
    for p in list(group.parts):
        if p not in group.parts or not p.capped or not p.capped_with:
            continue
        partner = p.capped_with[0]
        if partner not in group.parts:
            p.capped = False
            p.capped_with = []
            continue
        small, big = (p, partner) if p.main.size <= partner.main.size else \
            (partner, p)
        if stop is not None and stop.is_set():
            capped_left += 1
            continue
        r = hashing.cmp_prefix(small.main.path, big.main.path,
                               small.main.size, cap_bytes,
                               time.time() + seconds)
        read += int(r.get("compared") or 0) * 2
        v = r.get("verdict")
        if v == "same":
            if big not in small.is_prefix_of:
                small.is_prefix_of.append(big)
            if small not in big.contains:
                big.contains.append(small)
            small.capped = big.capped = False
            small.capped_with = []
            big.capped_with = []
            changed.append(small.id)
            if lib is not None and small.main.serial:
                try:
                    lib.add_prefix_proof(small.main.serial, small.main.path,
                                         small.main.size, small.main.mtime,
                                         big.main.path, big.main.size,
                                         big.main.mtime)
                    lib.commit()
                except Exception:
                    pass
            note("深度校验：%s 与 %s 逐字节一致，已确认为同一份片子的前缀"
                 % (os.path.basename(small.main.path),
                    os.path.basename(big.main.path)))
        elif v == "diff":
            moved.append({"part_id": small.id, "path": small.main.path,
                          "reason": "逐字节核对发现内容不同"})
            changed.append(small.id)
            new_groups.append(_split_part(group, small))
            note("深度校验：%s 内容不同，已拆出本组"
                 % os.path.basename(small.main.path))
        else:
            capped_left += 1
            note("深度校验：%s 仍未核对完（超出上限或读取失败）"
                 % os.path.basename(small.main.path))

    if not any(p.capped for p in group.parts):
        group.deep_verified = True
    report = {"group_id": group.id,
              "evidence_level": _weakest_level(
                  [p.evidence_level for p in group.parts] or ["sample"]),
              "changed": changed, "moved": moved,
              "capped_left": capped_left,
              "seconds": round(time.time() - t0, 2),
              "bytes_read": read}
    return report, new_groups



# ================================================================ 分析引擎

class VideoAnalyzer(object):
    """V0~V7 一条龙。全部只读；异常由 Scanner 兜住（不影响 v2.0 三层结果）。"""

    def __init__(self, library, log=None, cfg=None, stop=None, progress=None):
        self.lib = library
        self.log = log or (lambda *a, **k: None)
        self.cfg = dict(_DEFAULT_CFG)
        if cfg:
            for k, v in dict(cfg).items():
                if v is not None and k in self.cfg:
                    self.cfg[k] = v
        # ---- F4：全局读盘预算不得小于"单组上限的 2 倍"
        # 读一份 X 字节的份需要读 2X（两份各一遍）。若 io_budget < 2×cmp_cap，
        # 那么"上限之内本可以证明"的份会被全局预算先拦下，只能停在
        # 「疑似未完整 + 抽样一致但未全量核对」—— 与裁定 Q-A1 的意图相反。
        # 这里不是偷偷改用户的配置：抬高后一定在日志里说清楚。
        need = 2 * int(self.cfg["cmp_cap"])
        if int(self.cfg.get("io_budget") or 0) < need:
            self.log("视频归集：读盘预算 %s 不足以证完一份上限内的份"
                     "（需 ≥ 2×单组上限 = %s），已按 %s 执行"
                     % (util.human_size(self.cfg.get("io_budget") or 0),
                        util.human_size(need), util.human_size(need)))
            self.cfg["io_budget"] = need
        self._stop = stop
        self.progress = progress or (lambda **kw: None)
        self.io_used = 0
        self.cache_hits = 0
        self.probe_done = 0
        self.t0 = time.time()
        self.multi_main_dirs = []
        self._proofs = []          # [(small_part, big_part)] 待落库的已证前缀
        self.stats = {
            "video_groups": 0, "video_parts": 0, "video_incomplete": 0,
            "video_suspect": 0, "video_noref": 0, "video_unknown": 0,
            "video_protected_skip": 0, "video_multi_main": 0,
            "video_multi_main_folders": 0,
            "video_too_small": 0, "video_overflow": 0,
            "reclaim_video": 0, "video_overlap": 0, "video_io_bytes": 0,
            "video_seconds": 0, "video_deep_verified": 0,
            "video_probe_cached": 0, "video_l4_cached": 0,
            "video_groups_noref": 0,
            # F1：撞到全局读盘预算的组数 —— 让用户知道"还有 N 组没核完"，
            # 而不是只看到一堆「疑似」却不知道为什么
            "video_io_budget_hit": 0,
            # ---- v2.2 S3：只读提示（独立指标，不并入 reclaim_video）
            "video_readonly_groups": 0,
            "video_readonly_bytes": 0,
            "video_readonly_single": 0,
            # v2.5：重算模式里"库里没有核对记录"的份数 —— 界面要明说
            # 这批视频本轮没有参与分组，而不是让用户以为工具漏了。
            "video_no_fp": 0,
        }
        self._budget_events = 0

    # ------------------------------------------------------------ 入口

    def run(self, recs, index=None, dir_groups=None, file_groups=None,
            roots=()):
        roots = list(roots or ())
        parts, folders = self._folders(recs, roots)
        if not parts:
            self.stats["video_seconds"] = round(time.time() - self.t0, 2)
            self.stats["video_io_bytes"] = self.io_used
            return {"groups": [], "_groups": [], "_analyzer": self,
                    "multi_main": self.multi_main_dirs[:50],
                    "stats": dict(self.stats)}
        self._probe(parts)
        buckets = self._candidates(parts)
        groups = self._verify(buckets)
        self._decide(groups)
        self._space(groups)
        self._overlap(groups, dir_groups, file_groups)
        # F4：可回收体积要按"动作能落地多少"算，必须在 keeper/occuped/overlap
        # 都定好之后、_finalize 排序求和之前
        self._reclaim(groups, roots)
        self._finalize(groups)
        # 注意顺序：_plans 里的单元要带 group_id，必须等 _finalize 分配完 id
        self._plans(groups, roots)
        self.stats["video_seconds"] = round(time.time() - self.t0, 2)
        self.stats["video_io_bytes"] = self.io_used
        self.stats["video_probe_cached"] = self.cache_hits
        self.stats["video_multi_main"] = self.stats["video_multi_main_folders"]
        self.stats["video_groups_noref"] = sum(
            1 for g in groups if len(g.parts) == 1 and g.reclaim_unique == 0)
        # "groups" 是给前端/JSON 的成品字典；"_groups"/"_analyzer" 是给 T03
        # （预览/执行/深度校验）的活对象 —— build_plan / assert_keep_invariant /
        # pick_keeper / recompute 都要吃对象。服务端只取 "groups" 序列化。
        return {"groups": [g.to_dict() for g in groups],
                "_groups": groups,
                "_analyzer": self,
                "multi_main": self.multi_main_dirs[:50],
                "stats": dict(self.stats)}

    # ------------------------------------------------------------ 重算

    def recompute(self, groups, roots=(), dir_groups=None, file_groups=None):
        """深度校验/拆组之后重算派生字段（状态 → keeper → 空间 → 计划）。

        只重算，不重新读盘、不改任何文件。会重新分配 id（vg1..N/p1..pn），
        调用方必须用返回的列表与最新的 `groups` 字典刷新前端。
        """
        for k in ("video_groups", "video_incomplete", "video_suspect",
                  "video_noref", "video_unknown", "reclaim_video",
                  "video_overlap", "video_groups_noref",
                  "video_readonly_groups", "video_readonly_bytes"):
            self.stats[k] = 0
        groups = [g for g in groups if g.parts or g.overflow]
        if not groups:
            self.stats["video_groups"] = 0
            return groups
        self._decide(groups)
        self._space(groups)
        self._overlap(groups, dir_groups, file_groups)
        self._reclaim(groups, roots)
        self._finalize(groups)
        # _plans 依赖 _finalize 分配的 group id
        self._plans(groups, roots)
        self.stats["video_groups_noref"] = sum(
            1 for g in groups if len(g.parts) == 1 and g.reclaim_unique == 0)
        self.stats["video_deep_verified"] = sum(
            1 for g in groups if g.deep_verified)
        self.stats["video_multi_main"] = self.stats["video_multi_main_folders"]
        self.stats["video_seconds"] = round(time.time() - self.t0, 2)
        self.stats["video_io_bytes"] = self.io_used
        return groups

    # ------------------------------------------------------------ V0 分类

    def _folders(self, recs, roots):
        """按文件夹聚合 → 受保护 → 主视频/广告/字幕/其他（零 I/O）。"""
        by_dir = {}
        for r in recs:
            by_dir.setdefault(_dirname(r.path), []).append(r)
        self.progress(phase="video", message="视频夹分类…")

        parts = []
        folders = {}
        ctx_roots = roots
        for folder, files in by_dir.items():
            if not any(f.kind == "video" for f in files):
                continue
            roles, main, multi, reason = classify_folder(
                files, {"folder": folder, "roots": ctx_roots})
            n_video = sum(1 for f in files if f.kind == "video")
            vbytes = sum(f.size for f in files if f.kind == "video")
            vf = VideoFolder(folder, n_video=n_video, video_bytes=vbytes,
                             multi_main=multi, protected=bool(reason),
                             protect_reason=reason)
            folders[vf.key] = vf
            if multi:
                # R3：不猜主视频，但**绝不静默丢弃** —— 计数 + 具体路径都要能
                # 报给用户（真实数据里"一天一个夹、夹里几十条"极常见）
                self.stats["video_multi_main_folders"] += 1
                if len(self.multi_main_dirs) < 50:
                    self.multi_main_dirs.append({
                        "dir": folder, "n_video": n_video,
                        "bytes": vbytes})
            if reason:
                self.stats["video_protected_skip"] += 1 + sum(
                    1 for f in files if is_bait(f.name))
            if main is None and multi and not reason:
                # ---- v2.2 S3 的结构性改动：多正片夹**不再整夹丢弃**。
                # 旧行为：`main is None` → continue，一个候选都不上交，于是
                #   10 个视频夹里 6 个是多正片夹 → 268 个视频只入组 4 个（1.5%），
                #   而树里实际有 44.7% 的真重复永远看不见。
                # 新行为：夹内**每一个视频各自成为候选**（不是"选一个代表"），
                #   各自按 (size, 内容开头) 与其他夹的候选跨夹成组；成组后按
                #   只读组处理（不判断哪份是正片、不给删除动作）。
                # 注意：广告/字幕/残留**不做夹内归属**（没有主视频就无法归属），
                #   宁可少提示，也不能把别人的广告算到某一集头上。
                for f in files:
                    if f.kind != "video":
                        continue
                    mv = VideoFile(f, role="other", folder=folder)
                    parts.append(VideoPart(mv, vf))
                continue
            if main is None:
                continue
            ads, subs, residue = [], [], []
            for f in files:
                role = roles.get(f.path, "other")
                if role == "ad":
                    r = ad_reason(f, main, vbytes)
                    ads.append({"path": f.path, "name": f.name,
                                "size": int(f.size or 0), "reason": r})
                elif role == "sub":
                    subs.append({"path": f.path, "name": f.name,
                                 "size": int(f.size or 0)})
                elif role == "other" and _is_residue(f.name, main):
                    residue.append({"path": f.path, "name": f.name,
                                    "size": int(f.size or 0)})
            main_role = roles.get(main.path, "main")
            mv = VideoFile(main, role=main_role, folder=folder)
            p = VideoPart(mv, vf, ads, subs, residue)
            p.protected = bool(reason)
            parts.append(p)
        self.stats["video_parts"] = len(parts)
        return parts, folders

    # ------------------------------------------------------------ V1 探针

    def _probe(self, parts):
        """受控 I/O：head 256KB + tail ≤1MB。按 (serial, dir, name) 顺序读。

        机械盘上顺序 I/O 比随机快 3~4 倍（ARCH §4.8），所以**必须**先排序。
        每 200 个文件检查一次 stop；已算出的一律入缓存，中断后下次免费。
        """
        # 残留在探针前就已知（零 I/O），用于决定哪些份需要尾部检查
        order = sorted(parts, key=lambda p: (
            p.main.serial or "", _norm_dir(p.folder.path),
            util.norm_key(p.main.name)))
        total = len(order)
        self.progress(phase="video", total=total, done=0,
                      message="视频内容核对：0/%d" % total)

        use_cache = bool(self.cfg.get("use_cache", True))
        todo_head = []
        for i, p in enumerate(order):
            if self._stopped():
                break
            f = p.main
            row = None
            if use_cache and f.serial:
                try:
                    row = self.lib.get_video_fp(f.serial, f.path, f.size,
                                                f.mtime)
                except Exception:
                    row = None
            if row and row.get("head_fp"):
                f.head_fp = row["head_fp"]
                f.tail_fp = row.get("tail_fp")
                f.zero_run = int(row.get("zero_run") or 0)
                self.cache_hits += 1
            else:
                todo_head.append(p)

        # 1) 头部（顺序、单线程；同卷不打散以照顾机械盘）
        dirty = []
        # v2.5：重算模式（no_io）到这里就停 —— 库里有核对记录的已经用上，
        # 没有的保持 head_fp=None（进无参照区，界面诚实可见），绝不读盘。
        if self.cfg.get("no_io"):
            todo_head = []
            self.stats["video_no_fp"] = sum(
                1 for p in order if not p.main.head_fp)
        for i, p in enumerate(todo_head):
            if self._stopped():
                break
            self._probe_head(p)
            dirty.append(p)
            if i and i % 200 == 0:
                self._flush(dirty)
                dirty = []
                self.progress(phase="video", done=i, total=len(todo_head),
                              message="内容开头核对：%d/%d"
                                      % (i, len(todo_head)))
        self._flush(dirty)
        dirty = []

        # 2) 决定哪些份需要尾部检查
        scope = str(self.cfg.get("tail_scope") or "")
        if not scope:
            scope = "candidates" if total > 2000 else "all"
        if scope == "all":
            need_tail = [p for p in order
                         if not p.main.read_err and not p.main.tail_fp]
        else:
            bucket = {}
            for p in order:
                if p.main.head_fp:
                    bucket.setdefault(p.main.head_fp, []).append(p)
            hot = set(k for k, v in bucket.items() if len(v) > 1)
            need_tail = [p for p in order
                         if not p.main.read_err and not p.main.tail_fp
                         and (p.main.head_fp in hot or p.residue)]
        if self.cfg.get("no_io"):
            need_tail = []

        for i, p in enumerate(need_tail):
            if self._stopped():
                break
            self._probe_tail(p)
            dirty.append(p)
            if i and i % 200 == 0:
                self._flush(dirty)
                dirty = []
        self._flush(dirty)
        try:
            self.lib.commit()
        except Exception:
            pass
        self.progress(phase="video", done=total, total=total,
                      message="内容核对完成：%d 个" % total)

    def _stopped(self):
        return bool(self._stop is not None and self._stop.is_set())

    def _probe_head(self, part):
        f = part.main
        fp = hashing.head_fp(f.path, f.size)
        if fp is None:
            f.read_err = True
            f.read_why = _read_why(f.path)
            part.read_err = True
            return
        f.head_fp = fp
        self.io_used += min(f.size, HEAD_FP_LEN)

    def _probe_tail(self, part):
        f = part.main
        info = hashing.tail_probe(f.path, f.size, ZERO_SCAN_MAX, ZERO_SCAN_PCT)
        if info is None:
            f.read_err = True
            f.read_why = _read_why(f.path)
            part.read_err = True
            return
        f.tail_fp = info["tail_fp"]
        f.zero_run = int(info["zero_run"] or 0)
        self.io_used += int(info.get("read_bytes") or 0)

    def _flush(self, parts):
        """批量写指纹缓存：每 200 个 commit 一次（中断即已落盘，P0-14④）。"""
        n = 0
        for p in parts:
            f = p.main
            if not f.serial or f.read_err:
                continue
            try:
                self.lib.put_video_fp(f.serial, f.path, f.size, f.mtime,
                                      f.head_fp, f.tail_fp, f.zero_run, None)
                n += 1
            except Exception:
                pass
        if n:
            try:
                self.lib.commit()
            except Exception:
                pass

    # ------------------------------------------------------------ V2 候选

    def _candidates(self, parts):
        """按 head_fp 分桶（O(n)），桶内按体积降序切 group_limit。

        注意：头部指纹相同只是"必要条件"，是否真的同源要靠 V3 定论。
        """
        limit = max(2, int(self.cfg.get("group_limit") or GROUP_LIMIT))
        floor = max(PREFIX_MIN, int(self.cfg.get("min_size") or PREFIX_MIN))
        buckets = {}
        singles = []
        for p in parts:
            f = p.main
            if f.read_err or not f.head_fp:
                singles.append({"parts": [p], "overflow": []})
                continue
            if f.size < floor:
                p.too_small = True
                self.stats["video_too_small"] += 1
                singles.append({"parts": [p], "overflow": []})
                continue
            buckets.setdefault(f.head_fp, []).append(p)

        out = list(singles)
        for key, items in buckets.items():
            items.sort(key=lambda p: (-p.main.size, p.main.path))
            if len(items) <= limit:
                out.append({"parts": items, "overflow": []})
                continue
            keep, over = items[:limit], items[limit:]
            for p in over:
                p.overflowed = True
                p.selectable = False
            self.stats["video_overflow"] += len(over)
            out.append({"parts": keep, "overflow": over})
        return out

    # ------------------------------------------------------------ V3.5 落组

    def _push(self, groups, parts, overflow=None):
        """把一个同源分量按「只读/可处置」口径落成 1~2 个组，返回产出组数。

        只读判定进 `readonly_split`（纯函数，可单测）；这里只负责标记。

        为什么**单份的只读候选也要产出组**（而 v2.1 是"整夹丢弃"）：
          * S3 的口径 (a) 是"不选代表"—— 合集夹里每一集都要能被用户看见、
            能被数到，否则 4 集里 3 集永远消失，用户没法判断工具是不是漏了；
          * 这类单份组在界面上会落进「无参照」折叠区（`vNoise`），默认不展开，
            所以不会把列表塞满；但用户点开就能看到"合集夹里的这一集，盘上只有
            它一份"，这比"什么都不显示"诚实。
        """
        made = 0
        for sub, is_ro in readonly_split(parts):
            if is_ro and len(sub) < 2:
                # 诊断用：合集夹里"盘上没有第二份"的候选数（走 noref 口径）
                self.stats["video_readonly_single"] += 1
            g = VideoGroup(parts=sub)
            g.key = sub[0].main.head_fp or ""
            g.readonly = readonly_group_by(sub)
            g.readonly_reason = READONLY_REASON if g.readonly else ""
            g.readonly_source = readonly_source_text(sub) if g.readonly else ""
            groups.append(g)
            made += 1
        return made

    # ------------------------------------------------------------ V3 比对

    def _verify(self, buckets):
        """L1→L4 分层比对 + 连通分量归组。桶内对数 ≤ C(8,2)=28，不会 O(n²)。

        F1：**按"预计可省体积"降序**处理。全局读盘预算用完之后的组只能停在
        「疑似 + 深度校验」，那预算就该花在省空间最多的组上，而不是按目录
        遍历顺序撞运气。预估口径与最终 reclaim 同源（总和 - 最大一份）。
        """
        def _est(b):
            sizes = [p.main.size for p in b["parts"]]
            return sum(sizes) - max(sizes) if sizes else 0

        buckets = sorted(buckets, key=_est, reverse=True)
        groups = []
        for bucket in buckets:
            ev0 = self._budget_events
            items = bucket["parts"]
            overflow = bucket["overflow"]
            if len(items) < 2:
                # 单份桶：只有一份就"别无参照"；合集夹里那份照样成组（只读提示），
                # 免得用户数不到它（见 _push 的注释）。
                if self._push(groups, items):
                    groups[-1].overflow = list(overflow or [])
                continue
            deadline = time.time() + int(self.cfg.get("cmp_seconds")
                                         or CMP_CAP_SECONDS)
            edges = []
            n = len(items)
            for i in range(n):
                if self._stopped():
                    break
                for j in range(i + 1, n):
                    big, small = items[i], items[j]
                    if small.main.size > big.main.size:
                        big, small = small, big
                    kind = self._pair(big, small, deadline)
                    if kind:
                        edges.append((small, big, kind))
            # 并查集
            parent = dict((id(p), p) for p in items)

            def find(x):
                while id(parent[id(x)]) != id(x):
                    x = parent[id(x)]
                return x

            for small, big, _kind in edges:
                rs, rb = find(small), find(big)
                if id(rs) != id(rb):
                    parent[id(rs)] = rb
            comps = {}
            for p in items:
                comps.setdefault(id(find(p)), []).append(p)
            comp_list = list(comps.values())
            comp_list.sort(key=lambda g: (-max(p.main.size for p in g),
                                          -len(g)))
            for comp in comp_list:
                self._push(groups, comp)
            # 关系落到 part 上（用对象引用，id 稍后统一分配）
            for small, big, kind in edges:
                if kind == "prefix":
                    small.is_prefix_of.append(big)
                    big.contains.append(small)
                elif kind == "equal":
                    if big not in small.same_as:
                        small.same_as.append(big)
                    if small not in big.same_as:
                        big.same_as.append(small)
                else:  # sample（L1~L3 过、L4 超上限）
                    small.capped_with.append(big)
                    big.capped_with.append(small)
            # 超出单组上限的份：挂到"含最大份"的那一组，展示但不计入可回收
            if self._budget_events > ev0:
                self.stats["video_io_budget_hit"] += 1
            if overflow:
                target = None
                for g in groups:
                    if items[0] in g.parts:
                        target = g
                        break
                if target is None:
                    target = VideoGroup(parts=[], overflow=[])
                    groups.append(target)
                target.overflow.extend(overflow)
        self._flush_proofs()
        return groups

    def _pair(self, big, small, deadline):
        """判定 big 是否包含 small 的全部内容。返回 "prefix"/"equal"/"sample"/""

        "sample" = L1~L3 全过但 L4 触到上限（保守降级，只能判「疑似」）。
        """
        S, B = small.main, big.main
        if S.size == B.size:
            # 同尺寸特例（ARCH §4.5）：头 + 尾一致 → 互为见证
            if (S.head_fp and B.head_fp and S.head_fp == B.head_fp
                    and S.tail_fp and B.tail_fp and S.tail_fp == B.tail_fp):
                return "equal"
            return ""
        # v2.5：重算模式（no_io）不读盘。已证前缀（库内登记过的结论）直接采信；
        # 没有现成证据就不连边 —— 这两份在重算里当"未核对"，绝不假装核过。
        if self.cfg.get("no_io"):
            if self._proof_hit(S, B):
                self.stats["video_l4_cached"] += 1
                return "prefix"
            return ""
        # L1 已在分桶时完成（head_fp 相同）
        # L2 尾部对齐块：small 的末尾 128KB vs big 同偏移
        if S.size > TAIL_FP_LEN:
            off = S.size - TAIL_FP_LEN
            a = self._block(S.path, off, TAIL_FP_LEN)
            b = self._block(B.path, off, TAIL_FP_LEN)
            if a is None or b is None:
                return ""
            if a != b:
                return ""
        # L3 4×1MB 对齐抽样
        if S.size >= L3_MIN_SIZE:
            for pos in L3_POSITIONS:
                off = int(S.size * pos)
                ln = min(L3_BLOCK, S.size - off)
                if ln <= 0:
                    continue
                a = self._block(S.path, off, ln)
                b = self._block(B.path, off, ln)
                if a is None or b is None:
                    return ""
                if a != b:
                    return ""
        # L4 逐字节（受 cap / deadline / 全局预算三重约束）
        # R1：先查"已证前缀"结论（六元组：小份 path/size/mtime + 大份
        # path/size/mtime）。任一变化即视为未证，重算 —— 这是二次扫描能从
        # "几分钟"降到"几十秒"的关键，也是唯一允许跳过 L4 的路径。
        if self._proof_hit(S, B):
            self.stats["video_l4_cached"] += 1
            return "prefix"
        need = 2 * S.size
        if self.io_used + need > int(self.cfg.get("io_budget") or 0):
            self._budget_events += 1
            self._mark_capped(small, big)
            return "sample"
        r = hashing.cmp_prefix(S.path, B.path, S.size,
                               self.cfg.get("cmp_cap") or CMP_CAP_BYTES,
                               deadline)
        self.io_used += int(r.get("compared") or 0) * 2
        v = r.get("verdict")
        if v == "same":
            self._proofs.append((small, big))
            return "prefix"
        if v == "diff":
            return ""
        if v == "error":
            return ""
        self._mark_capped(small, big)
        return "sample"

    def _proof_hit(self, small_file, big_file):
        """六元组全等才算命中（大份 path/size/mtime 必须与登记时一致）。"""
        if not small_file.serial:
            return False
        try:
            rows = self.lib.get_prefix_proof(small_file.serial,
                                             small_file.path,
                                             small_file.size,
                                             small_file.mtime)
        except Exception:
            return False
        bp = util.norm_key(big_file.path)
        for it in rows:
            if (util.norm_key(it[0]) == bp
                    and int(it[1]) == int(big_file.size)
                    and float(it[2] or 0) == float(big_file.mtime or 0)):
                return True
        return False

    def _flush_proofs(self):
        """批量落库已证前缀（一次 commit，不按对写盘）。"""
        n = 0
        for small, big in self._proofs:
            S, B = small.main, big.main
            if not S.serial:
                continue
            try:
                self.lib.add_prefix_proof(S.serial, S.path, S.size, S.mtime,
                                          B.path, B.size, B.mtime)
                n += 1
            except Exception:
                pass
        self._proofs = []
        if n:
            try:
                self.lib.commit()
            except Exception:
                pass

    def _mark_capped(self, small, big):
        small.capped = True
        big.capped = True

    def _block(self, path, off, ln):
        data = hashing.aligned_block(path, off, ln)
        if data is not None:
            self.io_used += len(data)
        return data

    # ------------------------------------------------------------ V4/V5 定型

    def _decide(self, groups):
        for g in groups:
            allp = list(g.parts) + list(g.overflow)
            # v2.2 S3：只读标记按组内**当前成员**重算（深度校验拆组、执行后剪枝
            # 都会改动成员）。判据只有一条 readonly_group_by：≥2 份 且 组内有
            # 合集夹的份。两个方向都按"失败关死"走 —— 只要判据仍成立就继续只读，
            # 判据不再成立（拆到只剩 1 份）就退回 v2.1 的无参照口径。
            g.readonly = readonly_group_by(allp)
            if g.readonly:
                g.readonly_reason = g.readonly_reason or READONLY_REASON
                g.readonly_source = readonly_source_text(allp)
            else:
                g.readonly_reason = ""
                g.readonly_source = ""
            g.parts.sort(key=lambda p: (-p.main.size, p.main.path))
            g.overflow.sort(key=lambda p: (-p.main.size, p.main.path))
            for i, p in enumerate(g.overflow):
                p.id = "o%d" % (i + 1)
            g.max_size = max([p.main.size for p in allp] or [0])

            for p in allp:
                status, ev = decide_status(p, g)
                p.status = status
                p.status_text = STATUS_TEXT.get(status, "")
                p.evidence = ev
                # v2.2 S3：只读组默认只报 sample（见 readonly_level 的注释）
                p.evidence_level = readonly_level(p, g)
                p.selectable = _selectable(p, g)

            # 先按对象算出 keeper，再排序分配 id —— 顺序颠倒会让 keeper_id 指错人
            # （只读组的 _keeper_obj 恒为 None：工具不判断哪份是正片）
            keeper_obj = _keeper_obj(g)
            g.parts.sort(key=lambda p: (STATUS_RANK_VIEW.get(p.status, 9),
                                        -p.main.size))
            for i, p in enumerate(g.parts):
                p.id = "p%d" % (i + 1)
            g.keeper_id = keeper_obj.id if keeper_obj is not None else None
            # 裁定 2：多份「已完整」可共存（互不为前缀）；非 keeper 的完整份
            # 只作副标记，不获保留建议。
            for p in g.parts:
                p.also_complete = bool(p.status == "complete"
                                       and g.keeper_id
                                       and p.id != g.keeper_id)
            g.protected = bool(g.parts) and all(p.protected for p in g.parts)

    # ------------------------------------------------------------ V6 空间

    def _space(self, groups):
        for g in groups:
            for p in list(g.parts) + list(g.overflow):
                p.occupied = p.main.size + sum(int(a["size"] or 0)
                                               for a in p.ads)
            total = sum(p.occupied for p in g.parts)
            keeper = None
            for p in g.parts:
                if p.id and p.id == g.keeper_id:
                    keeper = p
                    break
            keeper_cut = keeper.occupied if keeper is not None else 0
            prot_cut = sum(p.occupied for p in g.parts if p.protected)
            g.total_bytes = total + sum(p.occupied for p in g.overflow)
            g.overflow_bytes = sum(p.occupied for p in g.overflow)
            g.reclaim_raw = max(0, total - keeper_cut - prot_cut)
            g.reclaim_unique = g.reclaim_raw

    def _overlap(self, groups, dir_groups, file_groups):
        """与「重复文件夹 / 重复文件」去重：同一处空间只算一次（I5）。"""
        dir_set = set()
        for dg in dir_groups or []:
            for d in dg.get("dirs", []) or []:
                p = d.get("path") if isinstance(d, dict) else None
                if p:
                    dir_set.add(_norm_dir(p))
        file_set = set()
        for fg in file_groups or []:
            for f in fg.get("files", []) or []:
                p = getattr(f, "path", None)
                if p is None and isinstance(f, dict):
                    p = f.get("path")
                if p:
                    file_set.add(util.norm_key(p))
        cut_total = 0
        for g in groups:
            cut = 0
            hit = False
            for p in g.parts:
                dk = _norm_dir(_dirname(p.main.path))
                if dk in dir_set or _under_any(dk, dir_set):
                    cut += p.occupied
                    hit = True
                elif util.norm_key(p.main.path) in file_set:
                    cut += p.main.size
                    hit = True
            g.overlap_dir = hit
            g.overlap_cut = cut
            g.reclaim_unique = max(0, g.reclaim_raw - cut)
            if not getattr(g, "readonly", False):
                # 只读组本来就有 0 可回收，重叠扣减不该记进「视频重叠」统计，
                # 否则那个数字会包含"根本不可回收"的体积。
                cut_total += cut
        self.stats["video_overlap"] = cut_total

    # ------------------------------------------------------------ S1 可回收

    def _reclaim(self, groups, roots):
        """可回收体积 = **用户实际能选中删除的体积**（裁定 S1，v2.1 定稿口径）：

            sum(p.occupied for p in group.parts
                if p.selectable and p.id != group.keeper_id)

        为什么不再用「三个动作里能落地的最大的那个」（F4 那版）：
          * action C 现在被 S2 的证据闸门收紧（同尺寸 sample 组禁用整夹删），
            如果用动作口径算，两个完全相同的文件（evidence_level 天然是
            sample，因为 same_as 不算已核）会算出 reclaim=0 —— 但用户明明
            可以逐份勾选删掉一份，顶部却显示 0，这比虚高更让人困惑；
          * 反过来，capped / protected / unknown / noref 这些份
            `selectable` 本来就是 False，S1 口径天然给 0，不会虚高
            （F4 当初要治的「超限组 reclaim=4MB 但四个动作全灰」照样被治住）。

        overflow 份不在 `group.parts` 里，天然不计入。
        再减去与「重复文件夹 / 重复文件」重叠的那部分（I5：同一处空间只算一次）。
        """
        for g in groups:
            if getattr(g, "readonly", False):
                # S3：只读组不贡献任何可回收体积（独立指标 video_readonly_bytes 另算）。
                # 注意 reclaim_raw 也要清零：`to_dict` 里 "reclaim" 取自 reclaim_raw，
                # 界面上「可回收」那一格显示的是 reclaim_unique，两者都不能有数字。
                # v2.6：各份完全一致的只读组现在可以「保留一份」——它们的
                # 可回收 = 除保留份外的占用之和，必须给数字（否则界面写 0 却在删东西）。
                if all_parts_identical(g):
                    total = sum(int(p.occupied or 0) for p in g.parts)
                    k = _keeper_obj(g, readonly_ok=True)
                    if k is not None:
                        total -= int(k.occupied or 0)
                    total = max(0, total)
                    g.reclaim_raw = total
                    g.reclaim_unique = max(0, total - int(g.overlap_cut or 0))
                else:
                    g.reclaim_raw = 0
                    g.reclaim_unique = 0
                continue
            total = 0
            for p in g.parts:
                if p.id and p.id == g.keeper_id:
                    continue
                if not p.selectable:
                    continue
                total += int(p.occupied or 0)
            g.reclaim_raw = total
            g.reclaim_unique = max(0, total - int(getattr(g, "overlap_cut", 0)))

    # ------------------------------------------------------------ V7 计划

    def _plans(self, groups, roots):
        for g in groups:
            acts = {}
            for act in ("clean_incomplete", "clean_ads", "clean_folder",
                        KEEP_ONE_ACTION, "export_only"):
                acts[act] = _action_state(g, act, roots)
            g.actions = acts
            self._warnings(g)

    def _warnings(self, g):
        ws = []
        if getattr(g, "readonly", False):
            # 组内固定说明（界面在展开区顶部单独渲染，见 ui.html 的 .vro）
            # v2.6：各份完全一致的组可以「保留一份」，文案必须跟着改，
            # 否则界面还在说"不能一键清理"。
            if all_parts_identical(g):
                ws.append({"code": "RO", "text": READONLY_KEEP_ONE_TEXT})
            else:
                ws.append({"code": "RO",
                           "text": READONLY_ACTION_TEXT % (g.readonly_reason
                                                           or READONLY_REASON)})
        has = {}
        for p in g.parts:
            has[p.status] = has.get(p.status, 0) + 1
        if has.get("incomplete") and not has.get("complete"):
            ws.append({"code": "NOFULL",
                       "text": "这一组没有下完的完整版本，删掉未完整的那份就"
                               "没得看了，建议先留着。"})
        if has.get("suspect"):
            ws.append({"code": "SUSPECT",
                       "text": "标橙色的那份可能是能正常播放的低码率版，"
                               "删之前请自己点开确认。"})
        if g.overlap_dir:
            ws.append({"code": "OVERLAP",
                       "text": "此处空间在「重复文件夹」里也算过一次，"
                               "实际节省不会叠加。"})
        if any(p.main.remote for p in g.parts):
            ws.append({"code": "REMOTE",
                       "text": "网络位置不支持回收站，这份只能导出清单，不能删。"})
        bad = [p for p in g.parts if p.read_err]
        if bad:
            ws.append({"code": "READ",
                       "text": "%s 正被下载器使用，本次跳过，关掉下载器后可再试。"
                               % bad[0].main.path})
        if any(p.capped for p in g.parts):
            ws.append({"code": "CAP",
                       "text": "这组内容比对超出上限，未逐字节核对，"
                               "建议点『深度校验』"})
        if g.overflow:
            ws.append({"code": "OVERFLOW",
                       "text": "还有 %d 份超出比对上限，未做内容核对，不作建议。"
                               % len(g.overflow)})
        g.warnings = ws

    # ------------------------------------------------------------ 收尾

    def _finalize(self, groups):
        for g in groups:
            g.title = _group_title(g)
        # 排序：先按"真能省多少"，再把只读提示组沉到同分段的后面 ——
        # 只读组 reclaim 恒 0，排在前面只会抢走用户对可处置组的注意力。
        groups.sort(key=lambda g: (-g.reclaim_unique,
                                   1 if g.readonly else 0,
                                   -len(g.parts), g.title or ""))
        cnt = {"complete": 0, "incomplete": 0, "suspect": 0, "noref": 0,
               "unknown": 0}
        ro_n = 0
        ro_bytes = 0
        for i, g in enumerate(groups):
            g.id = "vg%d" % (i + 1)
            sc = {"complete": 0, "incomplete": 0, "suspect": 0, "noref": 0,
                  "unknown": 0}
            for p in g.parts:
                if p.status in sc:
                    sc[p.status] += 1
            g.status_count = sc
            g.evidence_level = _weakest_level(
                [p.evidence_level for p in g.parts] or ["sample"])
            for k in cnt:
                cnt[k] += sc[k]
            if g.readonly:
                # S3：只读组只进独立指标「只读提示占用」，绝不进 reclaim_video。
                ro_n += 1
                ro_bytes += int(g.total_bytes or 0)
                # v2.6：各份完全一致的只读组可以「保留一份」了 ——
                # 它们的可回收必须计入视频可回收，否则顶部数字会骗人。
                if g.reclaim_unique > 0:
                    self.stats["reclaim_video"] += g.reclaim_unique
            else:
                self.stats["reclaim_video"] += g.reclaim_unique
        self.stats["video_readonly_groups"] = ro_n
        self.stats["video_readonly_bytes"] = ro_bytes
        self.stats["video_groups"] = len(groups)
        self.stats["video_incomplete"] = cnt["incomplete"]
        self.stats["video_suspect"] = cnt["suspect"]
        self.stats["video_noref"] = cnt["noref"]
        self.stats["video_unknown"] = cnt["unknown"]


# ================================================================ 内部小函数

def _read_why(path):
    """把 OSError 归成四类，供界面给出人话（ARCH §8.1）。"""
    try:
        with open(util.long_path(path), "rb") as f:
            f.read(1)
        return "io"
    except FileNotFoundError:
        return "gone"
    except PermissionError:
        return "locked"
    except OSError as e:
        win = getattr(e, "winerror", None)
        if win in (32, 33):
            return "locked"
        if win == 5:
            return "denied"
        return "io"
    except ValueError:
        return "io"


def _is_residue(name, main):
    """同目录、同主名、后缀命中下载残留 → True（U1，P0-5）。"""
    low = (name or "").lower()
    for suf in RESIDUE_SUFFIX:
        if not low.endswith(suf):
            continue
        base = low[:len(low) - len(suf)]
        mstem = _stem_of(main.name or "").lower()
        if base == mstem or base.endswith("." + mstem) or base == (main.name or "").lower():
            return True
        # "沙丘2.mkv.td" 这类：去掉残留后缀后正好是主视频全名
        if base == (main.name or "").lower():
            return True
        if _stem_of(base).lower() == mstem:
            return True
    return False


def _part_level(part):
    if part.read_err or part.blocked or part.overflowed:
        return "blocked"
    if getattr(part, "full_verified", False):
        return "full"
    if part.is_prefix_of or part.contains:
        return "prefix"
    return "sample"        # same_as 也只是"抽样一致"，不能算已核


def _selectable(part, group=None):
    """前端是否渲染复选框。

    受保护 / 网络盘 / 读失败 / 超上限 / 无法判定 / 无参照 一律不出复选框；
    组内只有 1 份时也一律不出（I1：删了就没得看了，见 ARCH §4.6 坑 2）。
    「疑似未完整」保留复选框（PRD 6.3 线框图有 ☐，只能逐条手动勾，不进任何预设）。
    """
    if part.protected or part.main.remote or part.read_err:
        return False
    if part.blocked or part.overflowed or part.capped:
        return False
    if part.status in ("unknown", "noref", "protected"):
        return False
    # v2.2 S3：只读组内一份都不出复选框 —— 勾选是"我能处置"的承诺，
    # 只读组只能导出清单。
    if group is not None and getattr(group, "readonly", False):
        return False
    if group is not None and len(group.parts) <= 1:
        return False
    return True


def _under_any(norm_path, dir_set):
    if not norm_path:
        return False
    for d in dir_set:
        if norm_path.startswith(d + "\\"):
            return True
    return False


def _group_title(g):
    if getattr(g, "readonly", False):
        return _readonly_title(g)
    names = [norm_title(p.main.name) for p in g.parts]
    names = [n for n in names if n]
    if not names:
        return _stem_of(g.parts[0].main.name) if g.parts else ""
    if len(names) == 1:
        return names[0]
    prefix = os.path.commonprefix(names)
    if len(prefix) >= 2:
        return prefix
    # 全不同 → 取最大份的 stem（保留原写法，更贴近用户认知）
    big = max(g.parts, key=lambda p: p.main.size)
    return big.main.stem or names[0]


def _readonly_title(g):
    """只读组标题：`[只读] <组内体积最大那份的原始文件名> 等 N 个视频`。

    **刻意不做名称归一化**（不像可处置组那样取公共前缀）：合集夹里各集的名字
    本来就不同（ep01/ep02…或"第01集""EP02"混排），归一化会造出一个不存在的
    片名，比不归一化更容易误导。
    """
    parts = list(g.parts) + list(g.overflow)
    if not parts:
        return READONLY_TAG + " 合集文件夹里的视频"
    big = parts[0]
    for p in parts[1:]:
        if (p.main.size, p.main.mtime or 0) > (big.main.size, big.main.mtime or 0):
            big = p
    name = big.main.name or big.main.stem or "视频"
    if len(parts) >= 2:
        return "%s %s 等 %d 个视频" % (READONLY_TAG, name, len(parts))
    return "%s %s" % (READONLY_TAG, name)


def plan_to_json(plan):
    """调试用：计划 → JSON 串（T03 的 preview 响应用得到）。"""
    return json.dumps(plan.to_dict(), ensure_ascii=False)
