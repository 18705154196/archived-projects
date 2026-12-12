# -*- coding: utf-8 -*-
"""内容去重：搬运/剥离前先按内容认亲，同一份内容只保留一份。

为什么要做这件事：
  同一部片子常在多个文件夹里各放一份（转载、备份、广告合辑重复等）。
  「剥离」时如果不认亲，会搬出 N 份副本，删源时又逐个删一遍，白费时间和空间。

三级渐进指纹（先用便宜的筛，再用贵的确认）：
  1. 文件大小   —— 不同大小直接排除，读完目录属性即可，零 IO
  2. 头尾采样   —— 读前 256KB + 后 256KB 算 SHA1，绝大多数不同内容在这里就分开
  3. 全量 SHA256 —— 只有头尾相同才做，保证「同内容不同前缀」也能认出来

只读不删：本模块只给分组结论，删不删由调用方（extract/搬运流程）决定。
"""
import hashlib
import os

HEAD = 256 * 1024
TAIL = 256 * 1024


def _read_chunk(f, n):
    try:
        return f.read(n) or b""
    except OSError:
        return b""


def _sample_sig(path, size):
    """头尾采样指纹（同名大小不同的文件几乎不可能撞）。"""
    h = hashlib.sha1()
    h.update(str(size).encode())
    with open(path, "rb") as f:
        h.update(_read_chunk(f, HEAD))
        if size > HEAD + TAIL:
            try:
                f.seek(-TAIL, os.SEEK_END)
                h.update(_read_chunk(f, TAIL))
            except OSError:
                pass
    return h.hexdigest()


def _full_sig(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def group_duplicates(paths, log=None):
    """输入一批路径，返回「内容完全相同」的分组列表（每组 >=2 个，只返回有重复的）。

    返回 [[path1, path2, ...], ...]，组内第一个建议作为保留项。
    """
    # 1) 按大小分桶
    by_size = {}
    for p in paths:
        try:
            sz = os.path.getsize(p)
        except OSError:
            continue
        by_size.setdefault(sz, []).append(p)
    cand = [v for v in by_size.values() if len(v) > 1]

    # 2) 头尾采样
    groups = []
    for bucket in cand:
        by_sig = {}
        for p in bucket:
            try:
                sig = _sample_sig(p, os.path.getsize(p))
            except OSError:
                continue
            by_sig.setdefault(sig, []).append(p)
        for v in by_sig.values():
            if len(v) > 1:
                groups.append(v)

    # 3) 全量确认（只对采样相同的小组做）
    confirmed = []
    for g in groups:
        by_full = {}
        for p in g:
            try:
                full = _full_sig(p)
            except OSError:
                continue
            by_full.setdefault(full, []).append(p)
        for v in by_full.values():
            if len(v) > 1:
                confirmed.append(sorted(v))
    if log and confirmed:
        extra = sum(len(g) - 1 for g in confirmed)
        log(f"内容认亲：{len(confirmed)} 组重复，可省下 {extra} 份副本")
    return confirmed


def pick_keeper(group):
    """组内选一个保留：优先路径短的（通常更靠近整理后的位置），其次字典序。"""
    return sorted(group, key=lambda p: (len(p), p))[0]
