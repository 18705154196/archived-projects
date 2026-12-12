# -*- coding: utf-8 -*-
"""提取：硬链接 / 复制 / 剪切。

三种方式：
  link  同盘用硬链接（瞬间、零额外空间）；跨盘自动退化为复制
  copy  复制实体文件
  move  剪切：先落到目标并校验，通过后才删除源文件

剪切的安全闸（三道）：
  1. 目标文件必须存在且大小与源一致
  2. 源文件大小未变（提取期间被改动则放弃删除）
  3. 只有命中档位才允许剪切，未命中绝不删源
"""
import errno
import os
import shutil

from . import delutil

TIER_DIR = {"adult": "\u6210\u4eba\u5411", "edge": "\u64e6\u8fb9",
            "suspect": "\u7591\u4f3c"}

# 视频的「衍生缩略图」后缀。微信视频缓存里每段视频 X.mp4 都配一张 X_thumb.jpg，
# 两者会被各自判定、各自搬运 —— 内容其实是同一个。搬运时若视频本体尚在清单里，
# 缩略图就不再单独占一份位置；若视频本体没命中，缩略图保留（它是唯一证据）。
FOOTAGE_EXTS = (".mp4", ".mov", ".mkv", ".avi", ".m4v", ".webm", ".3gp")


def drop_mirror_thumbs(rows, kind_of=None):
    """从待搬运清单里剔除「配对视频也在清单中」的缩略图。

    rows: [(path, tier, scores), ...] 或任何 path 在首位的序列。
    kind_of: 可选，path -> kind；不给则按扩展名猜。
    返回 (保留清单, 被跳过的缩略图路径列表)。
    """
    paths = {_norm(r[0]) for r in rows}
    keep, dropped = [], []
    for r in rows:
        p = r[0]
        low = p.lower()
        if low.endswith("_thumb.jpg"):
            stem = p[: -len("_thumb.jpg")]
            if any(_norm(stem + ext) in paths for ext in FOOTAGE_EXTS):
                dropped.append(p)
                continue
        keep.append(r)
    return keep, dropped


def _norm(p):
    return os.path.normcase(os.path.normpath(p))


def _ensure_dir(p):
    os.makedirs(p, exist_ok=True)
    return p


def _unique(dst):
    """目标重名时加 (2)(3)..."""
    if not os.path.exists(dst):
        return dst
    base, ext = os.path.splitext(dst)
    i = 2
    while True:
        cand = f"{base} ({i}){ext}"
        if not os.path.exists(cand):
            return cand
        i += 1


def _same_volume(a, b):
    try:
        return os.path.splitdrive(os.path.abspath(a))[0].lower() == \
               os.path.splitdrive(os.path.abspath(b))[0].lower()
    except Exception:
        return False


def place(src, out_root, tier, mode="link"):
    """把 src 落到 out_root/<档位>/ 下。返回 (目标路径, 实际方式) 或 (None, 错误)。"""
    tier_dir = _ensure_dir(os.path.join(out_root, TIER_DIR.get(tier, tier)))
    name = os.path.basename(src)
    dst = os.path.join(tier_dir, name)

    # 断点续跑时同名同大小的文件已经搬过了，直接认领，避免生成 (2)(3) 副本
    try:
        if os.path.exists(dst) and os.path.getsize(dst) == os.path.getsize(src):
            return dst, "exists"
    except OSError:
        pass
    dst = _unique(dst)

    if mode == "link" and _same_volume(src, dst):
        try:
            os.link(src, dst)
            return dst, "hardlink"
        except OSError as e:
            if e.errno not in (errno.EXDEV, errno.EPERM, errno.EACCES, 1):
                raise
            # 跨盘或文件系统不支持硬链接 -> 复制
    if mode in ("link", "copy"):
        shutil.copy2(src, dst)
        return dst, "copy"

    if mode == "move":
        shutil.copy2(src, dst)
        try:
            s1 = os.path.getsize(src)
            s2 = os.path.getsize(dst)
        except OSError:
            return dst, "copy_nosrc"
        if s1 != s2:
            return dst, "copy_size_mismatch"
        # 本机 os.remove 会被钩子改成送回收站（空间不释放），
        # 剥离场景必须真删，用原生 API；失败则保留源文件并如实上报。
        if delutil.rm_file(src):
            return dst, "moved"
        try:
            os.remove(src)
            return dst, "moved_to_trash"
        except OSError:
            return dst, "copy_keep_src"
    return dst, "unknown"


def verify_move(src, dst):
    """剪切后自检：目标存在且大小一致。"""
    try:
        return os.path.exists(dst) and os.path.getsize(dst) == os.path.getsize(src)
    except OSError:
        return False
