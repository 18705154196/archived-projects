# -*- coding: utf-8 -*-
"""渐进式哈希（借鉴 rmlint 的 shredder 思路）。

三级漏斗，逐级收敛，绝大多数文件在第一级就被排除，根本不用读：

    第0级  按文件大小分组        —— 零 I/O
    第1级  采样哈希（头+尾各128KB）—— 每个文件只读约 256KB
    第2级  全量 SHA256           —— 只对第1级仍存疑的组才算

对视频这种动辄几百 MB 的文件，第1级就把 99.9% 的文件排除了，
扫描速度比"每个文件都算全量哈希"快一个数量级。

哈希值形如  "<size>:<sample>"  或  "<size>:<sample>:<full>"，
把大小写进摘要可以避免极端情况下的碰撞误判。
"""
import hashlib
import os

from .util import long_path

SAMPLE_HEAD = 128 * 1024
SAMPLE_TAIL = 128 * 1024
FULL_CHUNK = 4 * 1024 * 1024

# 快速校验：在文件里均匀取 DEEP_POINTS 个 DEEP_BLOCK 大小的块
# 12 × 128KB = 1.5MB / 文件；600MB 的视频从"读 600MB"降到"读 1.5MB"
DEEP_POINTS = 12
DEEP_BLOCK = 128 * 1024
DEEP_PREFIX = "~"      # 前缀用来把"采样校验值"和"全量 SHA256"区分开

# 小于这个大小的文件直接整份读完，不做采样。
# 原因：采样有"空隙"，4MB 的文件 12 个点只覆盖 37%，照片这种"只改了 EXIF
# 或者压缩参数"的差异很可能落在空隙里，被误判成完全一样 —— 那就会删错文件。
# 8MB 以下的整读在机械盘上也就几十毫秒，值得。
DEEP_FULL_LIMIT = 8 * 1024 * 1024


def read_cost(size, fast=True):
    """校验这个文件实际会读多少字节 —— 用于进度条和剩余时间。

    ★ 不能直接用文件大小：快速校验下 600MB 的视频只读 1.5MB，按 600MB
      记进度的话速率会被算成几百 MB/s，界面报"还需 2 分钟"、实际要 15 分钟
      （v2.0.16 之前就是这样）。
    """
    if not size or size <= 0:
        return 0
    if not fast:
        return size
    if size <= DEEP_FULL_LIMIT:
        return size
    return min(size, DEEP_POINTS * DEEP_BLOCK)


def deep_sample(path, size):
    """多点采样哈希（快速校验模式用）。

    把文件按长度均匀切成 DEEP_POINTS-1 段，取每段起点各读 DEEP_BLOCK，
    连同大小一起做 blake2b。返回 "~<hex>"，失败返回 None。

    为什么加 "~" 前缀：库里 full_hash 字段既可能存全量 SHA256，也可能存
    采样值，两种值绝不能混在一起比较（采样值和 SHA256 永不相等，混用会
    让本来重复的文件被判成不同，甚至跨模式复用错误的指纹）。前缀是
    最省事的区分方式，读出来先看首字符就知道是哪种。
    """
    if size <= 0:
        return None
    h = hashlib.blake2b(digest_size=32)
    h.update(b"%d|%d|" % (size, DEEP_POINTS))
    try:
        with open(long_path(path), "rb") as f:
            if size <= DEEP_FULL_LIMIT:
                # 小文件整份读完：照片这类"只改了一点元数据"的差异全靠这一步
                while True:
                    b = f.read(FULL_CHUNK)
                    if not b:
                        break
                    h.update(b)
            else:
                span = size - DEEP_BLOCK
                for i in range(DEEP_POINTS):
                    f.seek(span * i // (DEEP_POINTS - 1))
                    h.update(f.read(DEEP_BLOCK))
    except OSError:
        return None
    return DEEP_PREFIX + h.hexdigest()


def sample_hash(path, size):
    """采样哈希：读文件头尾各 128KB。返回 hex 字符串，失败返回 None。"""
    h = hashlib.blake2b(digest_size=16)
    h.update(b"%d|" % size)
    try:
        with open(long_path(path), "rb") as f:
            if size <= SAMPLE_HEAD + SAMPLE_TAIL:
                # 小文件整体读入，一次搞定
                while True:
                    b = f.read(FULL_CHUNK)
                    if not b:
                        break
                    h.update(b)
            else:
                h.update(f.read(SAMPLE_HEAD))
                f.seek(-SAMPLE_TAIL, os.SEEK_END)
                h.update(f.read(SAMPLE_TAIL))
    except OSError:
        return None
    return h.hexdigest()


def full_hash(path, size=None, progress=None):
    """全量 SHA256。返回 hex 字符串，失败返回 None。"""
    h = hashlib.sha256()
    done = 0
    try:
        with open(long_path(path), "rb") as f:
            while True:
                b = f.read(FULL_CHUNK)
                if not b:
                    break
                h.update(b)
                done += len(b)
                if progress:
                    progress(done)
    except OSError:
        return None
    return h.hexdigest()


def hash_key(size, sample, full=None):
    """构造统一格式的指纹键。"""
    if full:
        return "%d:%s:%s" % (size, sample, full)
    return "%d:%s" % (size, sample)
