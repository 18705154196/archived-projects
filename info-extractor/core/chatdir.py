# -*- coding: utf-8 -*-
"""core/chatdir.py —— 聊天目录画像（QQ / 微信 应用数据树识别）。

手机或电脑里拷出来的聊天数据，其实是一层层「账号 → 会话 → 媒体类型」的目录树，
例如::

    tencent/MobileQQ/123456789/chatpic/2020-05/xxxx.jpg      ← QQ 聊天原图
    tencent/MobileQQ/123456789/ptt/2020-05/xxxx.amr          ← QQ 语音
    tencent/MicroMsg/4f2a...c1/image2/xx/xxxx.dat            ← 微信图片（加密 .dat）
    WeChat Files/wxid_ab12/FileStorage/Image/2021-01/a.dat   ← 微信 PC 版

本模块**只做判定，不碰磁盘写、不抛异常**：给一个绝对路径，返回
:class:`ChatTag`（平台 / 账号 / 区域），识别不了返回 ``None``。

区域（``area``）取值与落点约定：

============  ==========================================  ==========================
area          含义                                        典型目录
============  ==========================================  ==========================
``image``     聊天原图                                    ``chatpic`` / ``image2``
``video``     聊天视频                                    ``shortvideo`` / ``video``
``voice``     语音（amr/silk）                            ``ptt`` / ``voice2``
``thumb``     缩略图/预览图                               ``thumb`` / ``thumbnails``
``emoji``     表情/贴纸                                   ``emoji`` / ``sticker``
``avatar``    头像                                       ``avatar``
``file``      聊天收到的文件                              ``file_recv`` / ``FileStorage``
``db``        消息数据库                                   ``EnMicroMsg.db`` 等
``export``    导出的聊天记录（txt/mht/bak/csv）            ``聊天记录.txt``
============  ==========================================  ==========================

为什么把 thumb/emoji/avatar 单列：一台用了五年的手机，聊天目录里 80% 以上的
文件是缩略图和表情，它们会把真正的照片淹没，体积却很小。单列之后既不会误当
「重要照片」，也能一眼看出「这里有几万个垃圾小图」。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

__all__ = [
    "ChatTag", "detect", "area_by_ext", "is_chat_db_name", "is_chat_export_name",
    "PLATFORM_QQ", "PLATFORM_WX", "AREA_LABELS",
]

PLATFORM_QQ = "QQ"
PLATFORM_WX = "WX"

#: 区域 → 中文名（报告/日志用）
AREA_LABELS: Dict[str, str] = {
    "image": "聊天原图",
    "video": "聊天视频",
    "voice": "语音",
    "thumb": "缩略图",
    "emoji": "表情",
    "avatar": "头像",
    "file": "聊天文件",
    "db": "消息库",
    "export": "导出记录",
    "other": "其它",
}

#: 目录名关键词 → 区域。**按顺序匹配，先命中先算**（thumb 在 image 之前，
#: 否则 ``chatpic/thumb`` 会被当成原图）。
_AREA_RULES: Sequence[Tuple[str, Tuple[str, ...]]] = (
    # 注意：不要把 "cache" 当缩略图目录 —— QQ 聊天原图就叫 ``Cache_<hash>``，
    # 一个 30MB 的原图会被误判成缩略图整批丢掉。
    ("thumb", ("thumb", "thumbnails", "thumbnails_", "_thumb", "chatthumb", "pic_thumb",
               "smallimg", "small_img", "preview")),
    ("emoji", ("emoji", "emojis", "sticker", "stickers", "marketemoji", "emoticon",
               "emoticons", "face", "faces", "gif")),
    ("avatar", ("avatar", "avatars", "headimg", "head_img")),
    ("voice", ("ptt", "voice", "voices", "voice2", "audio", "silk", "sound")),
    ("video", ("video", "videos", "shortvideo", "short_video", "movie")),
    ("file", ("filerecv", "file_recv", "qqfile_recv", "receive", "file", "files",
              "filestorage", "download", "migrate")),
    ("image", ("chatpic", "chatimg", "chat_img", "image", "images", "image2", "photo",
               "photos", "camera", "screenshot", "screenshots", "attach")),
    # 注意：不要把 "msg"/"message" 当库目录 —— 微信 4.0 的 ``msg\`` 下是 attach/video/file
    # 等媒体内容，把 ``msg`` 算成库会让整棵树都判成“聊天数据库”。
    ("db", ("databases", "database", "db_storage", "old_backup", "backup")),
)

#: 文件名层面的缩略图标记（微信 4.0 用 ``<md5>_t_W.dat`` 表示缩略图，
#: 3.x 视频目录用 ``<md5>_thumb.jpg``）
_NAME_THUMB_MARKS: Tuple[str, ...] = ("_t_w.dat", "_t_w.jpg", "_thumb.", "th_w.dat",
                                      "_t_nw.dat", "_t_nw.jpg", "_t_n.jpg")

#: 扩展名 → 区域（目录名判不出来时的兜底）
_EXT_AREA: Dict[str, str] = {
    ".silk": "voice", ".slk": "voice", ".amr": "voice", ".aud": "voice", ".slk3": "voice",
    ".mp4": "video", ".mov": "video", ".3gp": "video", ".avi": "video", ".mkv": "video",
    ".jpg": "image", ".jpeg": "image", ".png": "image", ".gif": "image", ".webp": "image",
    ".heic": "image", ".bmp": "image",
    ".dat": "image",          # 微信加密图，解密前统一按图片待定
}

#: 明显的消息库名（不含过于宽泛的 *.db，避免误判普通数据库）
_DB_STRONG = ("enmicromsg", "micromsg", "msg3.0", "msgs.db", "message.db", "msg0.db",
              "msg1.db", "msg2.db", "msg3.db", "msg4.db", "msg5.db", "msg6.db",
              "msg7.db", "msg8.db", "msg9.db", "qqmsg", "message.sdb")

#: 导出的聊天记录文件名
_EXPORT_RE = re.compile(
    r"(聊天记录|聊天訊息|chatlog|chat_log|chat history|history\.txt|"
    r"msg.*export|导出.*消息|消息记录)", re.I)

_EXPORT_EXTS = frozenset({".txt", ".mht", ".mhtml", ".html", ".htm", ".csv", ".bak", ".eml"})

#: 32 位十六进制（微信 MicroMsg 目录名是 md5(imei+uin)）
_HEX32 = re.compile(r"^[0-9a-f]{32}$", re.I)
#: QQ 号：5~12 位纯数字
_UIN = re.compile(r"^\d{5,12}$")
#: 微信账号目录（wxid_xxx / 自定义微信号）
_WXID = re.compile(r"^(wxid_[0-9a-zA-Z_-]+|[a-zA-Z][-_a-zA-Z0-9]{5,30})$")


@dataclass(frozen=True)
class ChatTag:
    """一条「这是聊天数据」的判定结果。"""

    platform: str                 # QQ | WX
    account: str = ""             # UIN / wxid / MicroMsg 的 md5 前 8 位
    area: str = "other"           # 见 AREA_LABELS
    anchor: str = ""              # 命中的目录段（便于排错）

    @property
    def label(self) -> str:
        """``QQ-123456789`` / ``WX-4f2a1c8b``，给目录名与报告用。"""
        if not self.platform:
            return "未识别平台"
        return f"{self.platform}-{self.account or '默认账号'}"

    @property
    def dir_tag(self) -> str:
        """只含安全字符的目录标签（防止账号名带非法字符）。"""
        raw = self.label
        return re.sub(r"[^0-9A-Za-z_\u4e00-\u9fa5-]+", "_", raw)[:40] or "chat"


# ---------------------------------------------------------------- 名字判定

def is_chat_db_name(name: str) -> bool:
    """是不是 QQ/微信 的消息数据库文件（只看文件名）。"""
    low = os.path.basename(str(name or "")).lower()
    if not low:
        return False
    if low in _DB_STRONG:
        return True
    if low.endswith("-wal") or low.endswith("-shm") or low.endswith("-journal"):
        low = low.rsplit("-", 1)[0]
    return any(low == s or low.startswith(s) for s in _DB_STRONG)


def is_chat_export_name(name: str) -> bool:
    """是不是导出的聊天记录文件（txt/mht/csv/bak 且名字带「聊天记录」之类）。"""
    base = os.path.basename(str(name or ""))
    ext = os.path.splitext(base)[1].lower()
    if ext not in _EXPORT_EXTS:
        return False
    return bool(_EXPORT_RE.search(base))


def area_by_ext(ext: str) -> str:
    """扩展名兜底区域（判不出来返回 ``other``）。"""
    return _EXT_AREA.get(str(ext or "").lower(), "other")


# ---------------------------------------------------------------- 主入口

def _segments(path: str) -> List[str]:
    p = str(path or "").replace("/", "\\")
    return [s for s in p.split("\\") if s and s not in (".", "..")]


def _area_of(segments: Sequence[str], start: int, name: str) -> str:
    """在 ``start`` 之后的目录段里找区域关键词；找不到再看扩展名。

    **从最深的目录往前找**：离文件最近的那层才说明它是什么。
    例如 ``FileStorage/Image/2021-01/a.dat`` 应该判成图片，而不是被更浅的
    ``FileStorage`` 判成聊天文件。
    """
    # 文件名本身就是缩略图 → **必须先判**：微信 4.0 把原图与缩略图放在同一目录
    # （``<md5>_W.dat`` / ``<md5>_t_W.dat``），只看目录会把缩略图当原图算进“重要”。
    low_name = name.lower()
    if any(mark in low_name for mark in _NAME_THUMB_MARKS):
        return "thumb"
    # 只扫**目录段**：最后一段是文件名，不能拿它当目录关键词
    # （``Cache_xxx`` 这类 QQ 缓存名会被 "cache" 误判成缩略图）。
    for seg in reversed(list(segments[start:-1])):
        low = seg.lower()
        for area, keys in _AREA_RULES:
            if any(k in low for k in keys):
                return area
    ext = os.path.splitext(name)[1].lower()
    if ext in _EXT_AREA:
        return _EXT_AREA[ext]
    if is_chat_db_name(name):
        return "db"
    if is_chat_export_name(name):
        return "export"
    return "other"


def _account_after(segments: Sequence[str], idx: int) -> str:
    """在 ``MobileQQ`` / ``MicroMsg`` / ``WeChat Files`` 之后取账号段。"""
    if idx + 1 >= len(segments):
        return ""
    cand = segments[idx + 1]
    # "chatpic"/"thumb"/"image2" 这类是**区域目录**，不是账号，别把目录名当 QQ 号
    low = cand.lower()
    for _area, keys in _AREA_RULES:
        if any(low == k for k in keys):
            return ""
    if low in ("tencent", "files", "file", "default", "common", "all_users",
               "old_backup", "backup", "wmpf", "applet"):
        return ""
    if _HEX32.match(cand):
        return cand[:8].lower()
    if _UIN.match(cand):
        return cand
    if _WXID.match(cand):
        return cand[:24]
    return ""


def detect(path: str) -> Optional[ChatTag]:
    """判定一个文件路径是否属于聊天数据目录；是则返回 :class:`ChatTag`。

    识别范围（不区分大小写，任意深度）：

    * Android QQ：``tencent/MobileQQ/<uin>/...``
    * Android 微信：``tencent/MicroMsg/<32位hex>/...``
    * 微信其它壳：``tencent/Weixin``、``com.tencent.mm``、``WeChat``
    * 电脑版 QQ：``Tencent Files/<qq号>/...``
    * 电脑版微信：``WeChat Files/<wxid>/...``
    """
    segs = _segments(path)
    if not segs:
        return None
    name = segs[-1]
    low_all = [s.lower() for s in segs]

    def _find(*names: str) -> int:
        for i, s in enumerate(low_all):
            if s in names:
                return i
        return -1

    # ---- Android QQ
    i = _find("mobileqq", "com.tencent.mobileqq")
    if i >= 0:
        acct = _account_after(segs, i)
        return ChatTag(PLATFORM_QQ, acct, _area_of(segs, i + 1, name), segs[i])
    # ---- 电脑版 QQ
    i = _find("tencent files")
    if i >= 0:
        acct = _account_after(segs, i)
        return ChatTag(PLATFORM_QQ, acct, _area_of(segs, i + 1, name), segs[i])
    # ---- Android 微信
    i = _find("micromsg", "com.tencent.mm")
    if i >= 0:
        acct = _account_after(segs, i)
        return ChatTag(PLATFORM_WX, acct, _area_of(segs, i + 1, name), segs[i])
    # ---- 电脑版微信 / 其它壳（xwechat_files 是微信 4.0 的数据目录名）
    i = _find("wechat files", "xwechat_files", "weixin", "wechat")
    if i >= 0:
        acct = _account_after(segs, i)
        return ChatTag(PLATFORM_WX, acct, _area_of(segs, i + 1, name), segs[i])
    # ---- 只有 tencent 大目录 + 已知区域目录（如 tencent/QQfile_recv）
    i = _find("tencent")
    if i >= 0:
        area = _area_of(segs, i + 1, name)
        if area in ("image", "video", "voice", "file", "thumb", "emoji"):
            return ChatTag(PLATFORM_QQ, "", area, segs[i])
    # ---- 任何位置出现「聊天记录」导出文件（不限目录）
    if is_chat_export_name(name):
        return ChatTag("", "", "export", "")
    return None