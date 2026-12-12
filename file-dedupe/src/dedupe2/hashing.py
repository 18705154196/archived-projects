# -*- coding: utf-8 -*-
"""渐进式哈希（三级漏斗）。

    第0级  按文件大小分组              —— 零 I/O
    第1级  采样哈希（头/中/尾三段）    —— 每个文件只读约 320KB
    第2级  全量 SHA256                —— 只对第1级仍存疑的组才算

与旧版（dedupe-tool）的差别：采样从"头+尾"改成"头+中+尾"。
原因是要把同一套漏斗复用到「目录签名」上 —— 头尾相同、中间不同的文件
（比如两个版本的同名资源包）在旧算法下要被硬算全量哈希才能区分，
加了中间点后第1级就能排除，目录判定也跟着快了一个量级。

哈希值统一带 size 前缀，避免极端碰撞误判。
"""
import hashlib
import os
import time

from .util import long_path

HEAD = 128 * 1024
MID = 64 * 1024
TAIL = 128 * 1024
SHORT_FILE = 512 * 1024     # 小于此值直接全文读，一次 syscall 更划算
CHUNK = 4 * 1024 * 1024

# ---------------------------------------------------------------- v2.1 视频层
# 下面 4 个函数供「视频归集」使用，与上面三级漏斗**互不影响**：
# sample_hash / full_hash / hash_key / tree_hash 一行未改，v2.0 回归不受影响。
#
# ★ 本层最关键的一条：head_fp 只对文件字节做摘要，**不得把 size 混进键**。
#   sample_hash 第 30 行的 h.update(b"%d|" % size) 正是反例 —— 未完整件与
#   完整件 size 必然不同，一旦混入 size，前缀关系就 100% 落空（ARCH §4.2 F2）。

HEAD_FP_LEN = 256 * 1024        # 候选指纹长度；必须 < PREFIX_MIN(1MB)，见 F1
TAIL_FP_LEN = 128 * 1024        # 对齐尾部块长度（PRD 5.3② 的"尾 128KB"）
ZERO_SCAN_MAX = 8 * 1024 * 1024  # PRD S1：末尾 min(8MB, size*5%)
ZERO_SCAN_PCT = 0.05
ZERO_MIN_RUN = 1024 * 1024      # PRD S1：连续 0 区 ≥ 1MB


def sample_hash(path, size):
    """采样哈希：头 128KB + 中 64KB + 尾 128KB。失败返回 None。"""
    h = hashlib.blake2b(digest_size=16)
    h.update(b"%d|" % size)
    try:
        with open(long_path(path), "rb") as f:
            if size <= SHORT_FILE:
                while True:
                    b = f.read(CHUNK)
                    if not b:
                        break
                    h.update(b)
            else:
                h.update(f.read(HEAD))
                f.seek((size - MID) // 2)
                h.update(f.read(MID))
                f.seek(-TAIL, os.SEEK_END)
                h.update(f.read(TAIL))
    except (OSError, ValueError):
        return None
    return h.hexdigest()


def full_hash(path, size=None, progress=None):
    """全量 SHA256。失败返回 None。"""
    h = hashlib.sha256()
    done = 0
    try:
        with open(long_path(path), "rb") as f:
            while True:
                b = f.read(CHUNK)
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
    """统一格式的指纹键。"""
    if full:
        return "%d:%s:%s" % (size, sample, full)
    return "%d:%s" % (size, sample)


def tree_hash(items):
    """目录级签名（Merkle 化的平铺版）。

    items 是 (kind, name_lower, value) 的可迭代对象：
      kind='F' 时 value 是文件内容指纹，kind='D' 时 value 是子目录签名。
    排序后再喂进 blake2b，保证与文件系统枚举顺序无关。
    """
    h = hashlib.blake2b(digest_size=20)
    for kind, name, value in sorted(items):
        h.update(kind.encode("ascii", "ignore"))
        h.update(b"\0")
        h.update(name.encode("utf-8", "replace"))
        h.update(b"\0")
        h.update((value or "").encode("ascii", "ignore"))
        h.update(b"\n")
    return h.hexdigest()


# ================================================================ 视频层原语
# 说明：这 4 个函数是 v2.1 新增，v2.0 的四个函数保持原样（回归红线 R3）。


def head_fp(path, size):
    """文件头部指纹：只对前 min(size, HEAD_FP_LEN) 字节做 blake2b(16)。

    ★ 与 size **无关**：不把 size 写进哈希输入。这样才能让「未完整件」与
      「完整件」的头部指纹直接可比（未完整件就是完整件的前缀）。
    读失败返回 None（调用方据此判定 read_err）。
    """
    n = min(max(int(size or 0), 0), HEAD_FP_LEN)
    h = hashlib.blake2b(digest_size=16)
    try:
        with open(long_path(path), "rb") as f:
            left = n
            while left > 0:
                b = f.read(min(CHUNK, left))
                if not b:
                    break
                h.update(b)
                left -= len(b)
    except (OSError, ValueError):
        return None
    return h.hexdigest()


def zero_run_of(buf):
    """buffer **末尾**连续 0x00 的字节数（0 表示末尾不是 0）。

    语义是"文件尾部是不是一片空白"，所以锚定在末尾：
      b"\\0"*N              -> N        （整块空白 → 调用方可继续向前扩展）
      b"\\0"*N + b"\\1"      -> 0        （末尾不是 0，中间有 0 也不算）
    用 rstrip 在 C 层完成，8MB 缓冲区也只需毫秒级。
    """
    if not buf:
        return 0
    return len(buf) - len(buf.rstrip(b"\0"))


def tail_probe(path, size, scan_max=ZERO_SCAN_MAX, pct=ZERO_SCAN_PCT):
    """一次打开完成两件事：末 128KB 指纹 + 末尾连续 0 区长度。

    返回 {"tail_fp", "zero_run", "read_bytes"}；读失败返回 None。

    读量控制：先读末 min(size, 1MB)。只有"末 1MB 全 0"才按 1MB 步长向前扩展
    （最多到 min(8MB, size*5%)），否则末尾 0 区必然 < 1MB，无需扩展。
    因此单文件读量 ≤1MB，可疑文件 ≤8MB（ARCH §2.2(1)）。
    """
    size = int(size or 0)
    if size <= 0:
        return {"tail_fp": hashlib.blake2b(b"", digest_size=16).hexdigest(),
                "zero_run": 0, "read_bytes": 0}
    scope = min(int(scan_max), int(size * pct))
    step = 1024 * 1024
    want = min(size, max(step, min(size, TAIL_FP_LEN)))
    buf = b""
    read_total = 0
    try:
        with open(long_path(path), "rb") as f:
            f.seek(max(0, size - want))
            buf = f.read(want) or b""
            read_total += len(buf)
            zero = zero_run_of(buf)
            limit = min(size, int(scan_max))
            # 只有整块都空白时才继续向前找（用于把证据里的 MB 数说准）
            while zero == len(buf) and len(buf) < limit:
                nxt = min(step, limit - len(buf))
                pos = size - len(buf) - nxt
                if nxt <= 0 or pos < 0:
                    break
                f.seek(pos)
                blk = f.read(nxt)
                if not blk:
                    break
                read_total += len(blk)
                buf = blk + buf
                zero = zero_run_of(buf)
    except (OSError, ValueError):
        return None
    tail_src = buf[-TAIL_FP_LEN:] if len(buf) > TAIL_FP_LEN else buf
    return {
        "tail_fp": hashlib.blake2b(tail_src, digest_size=16).hexdigest(),
        # 检查范围是 min(8MB, size*5%)：范围外的空白不计入，避免放宽 PRD 阈值
        "zero_run": int(min(zero, scope)) if zero > 0 else 0,
        "read_bytes": read_total,
    }


def aligned_block(path, offset, length):
    """读取 [offset, offset+length) 的原始字节（长路径安全）。失败返回 None。"""
    offset = int(offset or 0)
    length = int(length or 0)
    if offset < 0 or length <= 0:
        return None
    try:
        with open(long_path(path), "rb") as f:
            f.seek(offset)
            return f.read(length)
    except (OSError, ValueError):
        return None


def _first_diff(a, b):
    """返回 a/b 第一个不同字节的下标（相同则返回 min(len)）。二分定位，避免逐字节循环。"""
    m = min(len(a), len(b))
    if m == 0:
        return 0
    if a[:m] == b[:m]:
        return m
    lo, hi = 0, m
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if a[lo:mid] == b[lo:mid]:
            lo = mid
        else:
            hi = mid
    return lo


def cmp_prefix(small_path, big_path, nbytes, cap_bytes=None, deadline_ts=None,
               chunk=CHUNK):
    """逐字节比较 small[0:nbytes] 与 big[0:nbytes]。

    返回 {"verdict": "same"|"diff"|"cap"|"error", "compared": int,
          "at": int|None, "reason": str}

    verdict=cap 表示触及 cap_bytes 或 deadline_ts（保守降级：调用方只能把结论
    推到「疑似」，绝不判「未完整」，见 ARCH §4.3）。
    """
    nbytes = int(nbytes or 0)
    cap = int(cap_bytes) if cap_bytes is not None else nbytes
    if cap <= 0:
        cap = nbytes
    out = {"verdict": "same", "compared": 0, "at": None, "reason": ""}
    if nbytes <= 0:
        out["reason"] = "无需比较（0 字节）"
        return out
    fs = fb = None
    try:
        fs = open(long_path(small_path), "rb")
        fb = open(long_path(big_path), "rb")
    except (OSError, ValueError) as e:
        for h in (fs, fb):
            if h is not None:
                try:
                    h.close()
                except Exception:
                    pass
        return {"verdict": "error", "compared": 0, "at": None,
                "reason": "打开失败：%s" % e}
    try:
        while out["compared"] < nbytes:
            if deadline_ts and time.time() > deadline_ts:
                out["verdict"] = "cap"
                out["reason"] = "超出时间上限"
                return out
            if out["compared"] >= cap:
                out["verdict"] = "cap"
                out["reason"] = "超出字节上限"
                return out
            want = min(int(chunk), nbytes - out["compared"])
            capped = False
            if out["compared"] + want > cap:
                want = cap - out["compared"]
                capped = True
            if want <= 0:
                out["verdict"] = "cap"
                out["reason"] = "超出字节上限"
                return out
            a = fs.read(want)
            b = fb.read(want)
            if not a or not b or len(a) != len(b):
                m = min(len(a), len(b))
                k = _first_diff(a, b)
                if k < m:
                    out["verdict"] = "diff"
                    out["at"] = out["compared"] + k
                    out["compared"] += k
                    out["reason"] = "内容不同"
                    return out
                # 一方读到文件尾：无法完成全量核对，保守降级
                out["verdict"] = "cap"
                out["compared"] += m
                out["reason"] = "文件短于预期"
                return out
            if a != b:
                k = _first_diff(a, b)
                out["verdict"] = "diff"
                out["at"] = out["compared"] + k
                out["compared"] += k
                out["reason"] = "内容不同"
                return out
            out["compared"] += len(a)
            if capped:
                out["verdict"] = "cap"
                out["reason"] = "超出字节上限"
                return out
    except (OSError, ValueError) as e:
        return {"verdict": "error", "compared": out["compared"], "at": None,
                "reason": "读取失败：%s" % e}
    finally:
        for h in (fs, fb):
            try:
                h.close()
            except Exception:
                pass
    out["verdict"] = "same"
    return out
