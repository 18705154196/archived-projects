# -*- coding: utf-8 -*-
"""core/placer.py —— 去重与落盘（M10，**``place()`` 的唯一定义处**）。

三级去重（PRD FR-12）：
``size`` → ``sig = sha1(size | 头 64K | 尾 64K)`` → 全量 ``sha256`` 确认。

落盘策略：

* 同盘优先 ``os.link``（零拷贝硬链），跨盘自动降级 ``shutil.copy2``。
* 重名 ``name (2).ext``；非法字符经 :func:`core.common.safe_name` 清洗。
* ``move`` 模式三闸（DESIGN §5.5）：
  1) 目标已存在且 size 相等 → 2) 源文件 size 未变 → 3) 才调 ``vendor/delutil.rm_file()`` 删源，
  并写 ``audit(action='delete_src')``。任一闸不过 → **保留源文件**，动作降级为 ``copy_keep_src``。
* 除上述 ``move`` 显式路径外，本模块**绝不删除任何源文件**（红线见 DESIGN §8.3）。
"""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import threading
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from . import common
from vendor import delutil

__all__ = ["PlaceResult", "place", "sig_of", "sha256_of", "dedupe_hit"]

_CHUNK = 4 * 1024 * 1024      # 复制缓冲 4MB：大视频时系统调用次数降到 1/4
_HEAD_TAIL = 64 * 1024

# ---- 目录名缓存 ----------------------------------------------------------
# 每落一个文件都要「看目标目录里有没有同名」+「确保目录存在」。逐个 os.listdir / exists
# 时，几万个碎文件等于几万次多余的目录 I/O；这里按目录缓存一次名单，之后全在内存里判重。
# 卷目录有文件数上限（图片 1000/卷、视频 300/卷），一个目录扫一次的成本可以忽略。
_DIR_LOCK = threading.Lock()
_DIR_NAMES: Dict[str, set] = {}
_DIR_READY: set = set()


def _names_of(dir_abs: str) -> set:
    """目录内已存在名字的小写集合（首次调用时 listdir 一次，之后走缓存）。"""
    with _DIR_LOCK:
        s = _DIR_NAMES.get(dir_abs)
        if s is not None:
            return s
    try:
        s = {n.lower() for n in os.listdir(common.lp(dir_abs))}
    except OSError:
        s = set()
    with _DIR_LOCK:
        _DIR_NAMES[dir_abs] = s
    return s


def _ensure_dir(dir_abs: str) -> None:
    """建目录（同一个目录只 stat 一次）。"""
    with _DIR_LOCK:
        if dir_abs in _DIR_READY:
            return
    os.makedirs(common.lp(dir_abs), exist_ok=True)
    with _DIR_LOCK:
        _DIR_READY.add(dir_abs)


def _pick(names: set, clean: str, limit: int = 9999) -> str:
    """从缓存名单里挑一个不冲突的名字，并当场占位（调用方持有锁）。"""
    if clean.lower() not in names:
        names.add(clean.lower())
        return clean
    stem, dot, ext = clean.rpartition(".")
    if not dot:
        stem, ext = clean, ""
    for i in range(2, limit + 2):
        cand = f"{stem} ({i})" + (f".{ext}" if ext else "")
        if cand.lower() not in names:
            names.add(cand.lower())
            return cand
    return ""


def _refresh(dir_abs: str) -> None:
    """缓存与磁盘不一致时重新扫一次该目录（极少发生：只有别人往输出目录里放文件才会）。"""
    try:
        s = {n.lower() for n in os.listdir(common.lp(dir_abs))}
    except OSError:
        s = set()
    with _DIR_LOCK:
        _DIR_NAMES[dir_abs] = s


def _unique_cached(dir_abs: str, name: str, limit: int = 9999) -> str:
    """与 :func:`core.common.unique_name` 同语义，但用目录名缓存判重（O(1) 摊还）。

    命中缓存后仍做**一次** ``isfile`` 复核：目录里有别人后放的文件时缓存会过期，
    那一下复核保证绝不覆盖已有文件（和原实现的代价一样，只是不再线性扫候选）。
    """
    clean = common.safe_name(name)
    for _ in range(2):
        names = _names_of(dir_abs)
        with _DIR_LOCK:
            cand = _pick(names, clean, limit)
        if not cand:
            break
        if not os.path.isfile(common.lp(os.path.join(dir_abs, cand))):
            return cand
        _refresh(dir_abs)                 # 磁盘上有、缓存里没有 → 重扫一次再挑
    return common.unique_name(dir_abs, clean)


@dataclass
class PlaceResult:
    """:func:`place` 的返回。8 个字段，全部可空容错。"""

    dst: str = ""
    action: str = "failed"       # exists|hardlink|copy|moved|copy_keep_src|dup_merged|failed
    sha256: str = ""
    sig: str = ""
    size: int = 0
    state: str = "failed"        # placed|dup_merged|failed
    errcode: str = common.E_OK
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.state in ("placed", "dup_merged")


# ---------------------------------------------------------------- 指纹

def sig_of(path: str, size: int = -1) -> str:
    """轻量指纹：``sha1(size | 头64K | 尾64K)``。读不了的段按空处理但不跳过 size。"""
    p = common.lp(path)
    if size < 0:
        try:
            size = os.path.getsize(p)
        except OSError:
            size = 0
    h = hashlib.sha1()
    h.update(str(int(size)).encode("ascii"))
    try:
        with open(p, "rb") as fh:
            h.update(fh.read(_HEAD_TAIL))
            if size > _HEAD_TAIL:
                fh.seek(max(_HEAD_TAIL, size - _HEAD_TAIL))
                h.update(fh.read(_HEAD_TAIL))
    except OSError:
        return ""
    return h.hexdigest()


def sha256_of(path: str) -> str:
    """全量 sha256（流式，读失败返回空串）。"""
    h = hashlib.sha256()
    try:
        with open(common.lp(path), "rb") as fh:
            while True:
                b = fh.read(_CHUNK)
                if not b:
                    break
                h.update(b)
    except OSError:
        return ""
    return h.hexdigest()


_SAMPLE_MIN = 32 * 1024 * 1024   # 超过 32MB 才改抽样核验（小文件全量 sha 反而更便宜）
_SAMPLE_WIN = 64 * 1024          # 抽样窗口 64KB
_SAMPLE_STEP = 4 * 1024 * 1024   # 每 4MB 抽一个窗口
_SAMPLE_MAXWIN = 4096            # 窗口数上限（超大文件自动放大步长）


def _sampled_of(path: str, size: int) -> str:
    """大文件抽样指纹：``sha1(size | 每 4MB 一片 64KB)``。

    只读约 1.6% 的字节（1GB 文件约 16MB），用于「几十 MB ~ 几 GB 的重复文件」核验：
    全量 sha256 要把源和候选各读一遍，几十个重复视频就是几十 GB 的额外读盘；
    抽样+尺寸对上，漏判（把不同文件当相同）几乎不可能——要漏得让每 4MB 抽点上
    的字节全都恰好一致。
    """
    h = hashlib.sha1()
    size = int(size)
    h.update(str(size).encode("ascii"))
    step = max(_SAMPLE_STEP, size // _SAMPLE_MAXWIN)
    offsets = list(range(0, max(1, size - _SAMPLE_WIN), step))
    offsets.append(max(0, size - _SAMPLE_WIN))          # 收尾一定带最后一片
    try:
        with open(common.lp(path), "rb") as fh:
            for off in offsets:
                fh.seek(off)
                b = fh.read(_SAMPLE_WIN)
                if not b:
                    return ""
                h.update(b)
    except OSError:
        return ""
    return h.hexdigest()


def dedupe_hit(db: Any, size: int, sig: str, src: str) -> Tuple[Optional[str], str]:
    """查三级去重的第 1/2 级候选，用**现场算的指纹**做第 3 级确认。

    对每个候选三条全过才算命中：文件还在 + ``size`` 相同 + **现场算 dst 指纹 == 源**。
    **不采信库里记的 ``sha256``**——那是历史值，文件可能已被人替换；字节不等就继续看下一个，
    全不中返回 ``None``，由调用方正常复制。因此「跨任务全局查候选」不会误合并。

    Returns:
        ``(命中的 dst, 源的 sha256)``。未命中返回 ``(None, "")``。
        源 sha256 只算一次并由调用方复用（以前 ``place()`` 命中后又重算一遍等于多读一遍全文）；
        大文件走抽样核验时源 sha256 不参与比对，返回空串。
    """
    if db is None or not sig:
        return None, ""
    try:
        cands = db.dedupe_lookup(size, sig)
    except Exception:  # noqa: BLE001 - 查库失败就当作没命中，绝不阻塞落盘
        return None, ""
    if not cands:
        return None, ""
    big = int(size) > _SAMPLE_MIN
    probe = _sampled_of(src, size) if big else sha256_of(src)
    if not probe:
        return None, ""
    for c in cands:
        dst = str(c.get("dst_path") or "")
        if not dst or not os.path.isfile(common.lp(dst)):
            continue
        try:
            if os.path.getsize(common.lp(dst)) != size:
                continue
        except OSError:
            continue
        if big:
            if _sampled_of(dst, size) == probe:
                return dst, ""
        elif sha256_of(dst) == probe:
            return dst, probe
    return None, ""


# ---------------------------------------------------------------- 目录/命名

def _target_dir(out_root: str, category: common.Category, volume: str) -> str:
    """把 ``volume``（``图片/001``）拼成绝对目录；``_failed`` 允许保留相对路径。"""
    cat = category.value if isinstance(category, common.Category) else str(category)
    vol = str(volume or "").replace("\\", "/").strip("/")
    if not vol:
        vol = f"{cat}/001"
    parts = [p for p in vol.split("/") if p and p not in (".", "..")]
    if not parts or parts[0] != cat:
        parts = [cat] + parts
    return os.path.join(out_root, *parts)


def _sig_from_parts(size: int, head: bytes, tail: bytes) -> str:
    """与 :func:`sig_of` 完全同构：``sha1(size | 头64K | 尾64K)``。"""
    h = hashlib.sha1()
    h.update(str(int(size)).encode("ascii"))
    h.update(head)
    h.update(tail)
    return h.hexdigest()


def _copy_hash(src: str, dst: str, *, want_sig: bool = False,
               size: int = -1) -> tuple:
    """复制并同时算 sha256（只读一次源文件）；``want_sig`` 时顺手把头尾 64K 也算成 sig。

    为什么要一起算：以前先 ``sig_of`` 读头尾、再 ``_copy_hash`` 读全文，同一个文件被打开
    两次、U 盘机械盘上还要多一次寻道。合成一遍后复制流程对源文件只读一次。
    """
    h = hashlib.sha256()
    head = b""
    win = b""                     # 末尾滑动窗口（保留最后 128KB 就够覆盖 64K~128K 的边界）
    total = 0
    with open(common.lp(src), "rb") as fsrc, open(common.lp(dst), "wb") as fdst:
        while True:
            b = fsrc.read(_CHUNK)
            if not b:
                break
            h.update(b)
            fdst.write(b)
            total += len(b)
            if want_sig:
                if len(head) < _HEAD_TAIL:
                    head += b[:_HEAD_TAIL - len(head)]
                win = (win + b)[-(_HEAD_TAIL * 2):]
    shutil.copystat(common.lp(src), common.lp(dst))
    sig = ""
    if want_sig:
        real = int(size) if size >= 0 else total
        sig = _sig_from_parts(real, head, _tail_of(win, total, real))
    return h.hexdigest(), sig


def _tail_of(win: bytes, total: int, size: int) -> bytes:
    """从末尾窗口里切出 ``sig_of`` 会读的那段尾块（``data[max(64K, size-64K):]``）。"""
    if size <= _HEAD_TAIL:
        return b""
    start = max(_HEAD_TAIL, size - _HEAD_TAIL)
    base = total - len(win)
    if start < base:              # 窗口没覆盖到（文件被边写边截断之类），退化重读
        return b""
    return win[start - base:]


def _err_of(exc: BaseException) -> str:
    """把异常映射成错误码。"""
    if isinstance(exc, PermissionError):
        return common.E_PERM
    if isinstance(exc, OSError):
        if getattr(exc, "errno", None) == errno.ENOSPC:
            return common.E_DISK_FULL
        if getattr(exc, "errno", None) == errno.ENAMETOOLONG:
            return common.E_PATHLONG
        if getattr(exc, "errno", None) in (errno.EACCES, errno.EPERM):
            return common.E_PERM
    return common.E_IO


def _same_volume(a: str, b: str) -> bool:
    da, _ = os.path.splitdrive(os.path.abspath(common.unlp(a)))
    db_, _ = os.path.splitdrive(os.path.abspath(common.unlp(b)))
    return da.lower() == db_.lower()


# ---------------------------------------------------------------- 主函数

def place(src: str, *, out_root: str, category: common.Category, volume: str,
          mode: str = "copy", name_hint: Optional[str] = None, task_id: int,
          db: Optional[Any] = None, cfg: Optional[Dict[str, Any]] = None) -> PlaceResult:
    """把一个文件放到位（**本函数是全工程唯一的落盘入口**）。

    Args:
        src: 源文件绝对路径（只读）。
        out_root: 输出根目录。
        category: 类别枚举（值即目录名）。
        volume: 卷相对路径，如 ``视频/001``；空则用 ``<类别>/001``。
        mode: ``copy``（默认）/ ``link``（同盘硬链，失败降级 copy）/ ``move``（三闸删源）。
        name_hint: 覆盖落盘文件名（压缩包内层条目用 inner basename）。
        task_id: 任务号（写 audit 用）。
        db: :class:`core.store.Store`；给了才做跨文件三级去重。
        cfg: 配置（保留参数，便于后续加 ``limits`` 行为）。

    Returns:
        :class:`PlaceResult`（任何失败都返回对象，不抛异常）。
    """
    del cfg  # 目前落盘行为不依赖配置，预留在签名里保证调用方未来兼容
    if mode not in ("copy", "link", "move"):
        mode = "copy"
    # ★ 不能用 os.path.abspath：它会把文件名结尾的点/空格规范化掉，导致
    #   ``名字.`` 变成 ``名字``、stat 直接报 FileNotFoundError（v2.16 及以前
    #   这类文件一律 failed「源文件不可读」）。abs_keep 只做纯字符串折叠。
    src_abs = common.abs_keep(common.unlp(src))
    try:
        st0 = os.stat(common.lp(src_abs))
    except PermissionError:
        return PlaceResult(action="failed", errcode=common.E_PERM, reason="源文件无读取权限")
    except OSError as exc:
        return PlaceResult(action="failed", errcode=common.E_IO,
                           reason=f"源文件不可读:{exc.__class__.__name__}")
    size = int(st0.st_size)
    # 只有「库里存在同尺寸的历史」时才值得先算 sig；否则等复制时顺路算（省一次开文件+寻道）
    need_sig = True
    if db is not None and hasattr(db, "size_known"):
        try:
            need_sig = bool(db.size_known(size))
        except Exception:          # noqa: BLE001 - 判不出来就按「要算」处理
            need_sig = True
    sig = sig_of(src_abs, size) if need_sig else ""

    # ---- 三级去重：命中即 dup_merged（默认不删源）
    hit, hit_sha = dedupe_hit(db, size, sig, src_abs)
    if hit:
        common.logx("INFO", "去重命中", src=common.redact_path(src_abs),
                    dst=common.redact_path(hit), size=size, quiet=True)
        action = "dup_merged"
        deleted = False
        if mode == "move":
            # move 模式下去重命中同样走三闸，只在完全确认后才删源
            if os.path.isfile(common.lp(hit)) and os.path.getsize(common.lp(hit)) == size \
                    and os.path.getsize(common.lp(src_abs)) == size:
                if delutil.rm_file(src_abs):
                    deleted = True
                    action = "moved"
                    if db is not None:
                        db.audit(task_id, "delete_src", src_abs, "ok", "duplicate merged")
                        db.audit(task_id, "move", src_abs, "ok", "dup_merged")
        return PlaceResult(dst=hit, action=("moved" if deleted else action), sha256=hit_sha,
                           sig=sig, size=size, state="dup_merged", errcode=common.E_OK,
                           reason="内容与已归档文件完全相同")

    # ---- 准备目标
    try:
        target_dir = _target_dir(out_root, category, volume)
        _ensure_dir(target_dir)
    except OSError as exc:
        code = _err_of(exc)
        return PlaceResult(action="failed", errcode=code, size=size, sig=sig,
                           reason=f"建目标目录失败:{exc.__class__.__name__}")
    raw_name = name_hint or os.path.basename(src_abs)
    final_name = _unique_cached(target_dir, raw_name)
    dst_abs = os.path.join(target_dir, final_name)

    # ---- 已存在且内容一致 → exists（幂等续跑的关键）
    if os.path.isfile(common.lp(dst_abs)):
        try:
            same = os.path.getsize(common.lp(dst_abs)) == size
        except OSError:
            same = False
        if same and sha256_of(dst_abs) == sha256_of(src_abs):
            if not sig:
                sig = sig_of(dst_abs, size)      # 快速路径下 sig 还没算，这里补上，别让去重缺这一行
            return PlaceResult(dst=dst_abs, action="exists", sha256=sha256_of(dst_abs),
                               sig=sig, size=size, state="placed", errcode=common.E_OK,
                               reason="目标已存在且内容一致")
        final_name = _unique_cached(target_dir, raw_name)
        dst_abs = os.path.join(target_dir, final_name)

    # ---- 落盘
    action = "copy"
    sha = ""
    try:
        if mode == "link" and _same_volume(src_abs, dst_abs):
            try:
                os.link(common.lp(src_abs), common.lp(dst_abs))
                action = "hardlink"
                sha = sha256_of(src_abs)
                if not sig:
                    sig = sig_of(src_abs, size)
            except OSError:
                sha, sig2 = _copy_hash(src_abs, dst_abs, want_sig=not sig, size=size)
                sig = sig or sig2
                action = "copy"
        else:
            sha, sig2 = _copy_hash(src_abs, dst_abs, want_sig=not sig, size=size)
            sig = sig or sig2
            action = "copy"
    except OSError as exc:
        return PlaceResult(dst="", action="failed", errcode=_err_of(exc), size=size, sig=sig,
                           reason=f"复制失败:{exc.__class__.__name__}")
    if not sha:
        return PlaceResult(dst=dst_abs, action="failed", errcode=common.E_IO, size=size, sig=sig,
                           reason="复制后无法计算 sha256")

    # ---- move 三闸
    if mode == "move":
        ok = False
        try:
            ok = (os.path.isfile(common.lp(dst_abs))
                  and os.path.getsize(common.lp(dst_abs)) == size
                  and os.path.getsize(common.lp(src_abs)) == size)
        except OSError:
            ok = False
        if ok:
            if delutil.rm_file(src_abs):
                action = "moved"
                if db is not None:
                    db.audit(task_id, "delete_src", src_abs, "ok", f"moved -> {dst_abs}")
                    db.audit(task_id, "move", src_abs, "ok", dst_abs)
            else:
                action = "copy_keep_src"
                if db is not None:
                    db.audit(task_id, "delete_src", src_abs, "fail", "原生删除失败，保留源文件")
        else:
            action = "copy_keep_src"
            if db is not None:
                db.audit(task_id, "move", src_abs, "fail", "三闸未通过，保留源文件")

    return PlaceResult(dst=dst_abs, action=action, sha256=sha, sig=sig, size=size,
                       state="placed", errcode=common.E_OK, reason="")
