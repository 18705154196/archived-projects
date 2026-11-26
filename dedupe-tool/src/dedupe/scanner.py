# -*- coding: utf-8 -*-
"""扫描引擎：遍历磁盘 -> 渐进式哈希 -> 聚成重复组。

只处理视频和图片（按扩展名白名单）。
三级漏斗（见 hashing.py）：
    大小分组 -> 采样哈希 -> 全量 SHA256（仅对存疑组）
"""
import os
import queue
import threading
import time

from .hashing import (DEEP_PREFIX, deep_sample, full_hash, hash_key,
                      sample_hash)
from .util import drive_of, human_size, long_path, norm_key, volume_id

# ------------------------------------------------------------ 扩展名白名单

IMAGE_EXT = {
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff",
    ".heic", ".heif", ".avif", ".ico", ".tga", ".psd", ".raw", ".cr2",
    ".nef", ".arw", ".dng", ".orf", ".raf", ".rw2", ".pef", ".srw", ".jfif",
}

VIDEO_EXT = {
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v",
    ".mpg", ".mpeg", ".mts", ".m2ts", ".ts", ".3gp", ".vob", ".rmvb",
    ".rm", ".asf", ".f4v", ".ogv", ".divx", ".xvid", ".mxf", ".dat",
}

ALL_EXT = IMAGE_EXT | VIDEO_EXT

# Windows 目录属性：重解析点（符号链接 / junction / 挂载点）
FILE_ATTRIBUTE_REPARSE_POINT = 0x400

# 系统/临时目录，默认跳过
DEFAULT_SKIP_DIRS = {
    "$recycle.bin", "system volume information", "windows",
    "program files", "program files (x86)", "programdata",
    "appdata", "$windows.~bt", "$windows.~ws", "recovery",
    "perflogs", "msocache", "oneDriveTemp",
}


def is_target(ext):
    e = ext.lower()
    if e not in ALL_EXT:
        return False
    # .dat 既是视频也可能是别的，太泛，默认排除
    if e == ".dat":
        return False
    return True


def ext_of(name):
    i = name.rfind(".")
    return name[i:].lower() if i > 0 else ""


def display_path(p):
    """去掉 \\\\?\\ 长路径前缀，只用于展示（实际 I/O 仍用长路径）。"""
    if p.startswith("\\\\?\\UNC\\"):
        return "\\\\" + p[8:]
    if p.startswith("\\\\?\\"):
        return p[4:]
    return p


class FileRec(object):
    """一个待比对文件。"""

    __slots__ = ("path", "name", "ext", "size", "mtime", "inode", "nlink",
                 "drive", "serial", "sample", "full", "kind", "vol", "dirty")

    def __init__(self, path, name, ext, size, mtime, inode, nlink,
                 drive, serial, vol):
        self.path = path
        self.name = name
        self.ext = ext
        self.size = size
        self.mtime = mtime
        self.inode = inode
        self.nlink = nlink
        self.drive = drive
        self.serial = serial
        self.vol = vol
        self.sample = None
        self.full = None
        # 有新算出来的指纹还没落库？中途续存只写这些，避免每 45 秒整表重写
        self.dirty = False
        self.kind = "image" if ext in IMAGE_EXT else "video"

    def __getitem__(self, key):
        """支持 f["path"] 写法，方便和 dict 形态的跨盘结果统一处理。"""
        try:
            return getattr(self, key)
        except AttributeError:
            raise KeyError(key)

    def get(self, key, default=None):
        return getattr(self, key, default)

    def keys(self):
        return ("path", "name", "ext", "size", "mtime", "drive", "vol",
                "kind", "nlink", "inode")

    def to_dict(self):
        return {
            "path": display_path(self.path), "name": self.name,
            "ext": self.ext,
            "size": self.size, "mtime": self.mtime, "drive": self.drive,
            "vol": self.vol, "kind": self.kind, "nlink": self.nlink,
            "inode": self.inode,
        }


class ScanResult(object):
    def __init__(self):
        self.groups = []          # 重复组
        self.stats = {}
        self.dupe_files = 0
        self.reclaimable = 0
        self.scanned = 0
        self.skipped = 0


class Scanner(object):
    """扫描器。线程安全，可被 UI 线程调用。"""

    def __init__(self, library, log=None):
        self.lib = library
        self.log = log or (lambda *a, **k: None)
        self._stop = threading.Event()
        self.lock = threading.Lock()
        self.last_records = []      # 本次扫描的全部记录，供跨盘匹配复用
        self.progress = {"phase": "idle", "current": "", "done": 0,
                         "total": 0, "message": ""}
        # 快速校验模式（多点采样代替全量读盘）
        self.fast_verify = False
        # 全量/采样校验阶段的字节级进度
        self._bl = threading.Lock()
        self._bytes_done = 0
        self._bytes_total = 0
        self._bytes_last = 0.0
        self._phase_t0 = 0.0
        self._cur_file = ""
        # 长扫描中途落库（中断后可续扫）
        self._persist_lock = threading.Lock()

    def stop(self):
        self._stop.set()

    @property
    def stopped(self):
        return self._stop.is_set()

    def reset(self):
        self._stop.clear()
        with self.lock:
            self.progress = {"phase": "idle", "current": "", "done": 0,
                             "total": 0, "message": ""}

    def _set_progress(self, **kw):
        with self.lock:
            self.progress.update(kw)

    # ------------------------------------------------------------ 遍历

    def walk(self, root, skip_dirs=None, min_size=0):
        """遍历目录，产出 FileRec。跳过系统目录与零字节文件。"""
        skip = set(DEFAULT_SKIP_DIRS)
        if skip_dirs:
            for d in skip_dirs:
                skip.add(os.path.basename(d.rstrip("\\/")).lower())
        serial, label, fstype = volume_id(root)
        drive = drive_of(root)
        out = []
        stack = [root]
        # 用 os.scandir 迭代，比 os.walk 快很多
        while stack:
            if self._stop.is_set():
                break
            d = stack.pop()
            try:
                with os.scandir(long_path(d)) as it:
                    for e in it:
                        if self._stop.is_set():
                            break
                        try:
                            if e.is_dir(follow_symlinks=False):
                                if e.name.lower() in skip:
                                    continue
                                # 跳过 reparse point（符号链接 / junction / 挂载点），
                                # 防环。★ 只判 is_symlink() 是不够的：Windows 的
                                # junction 在 Python 里 is_symlink() 返回 False，
                                # 但遍历时会真的进去，同一个文件因此被记录多条路径。
                                try:
                                    if e.is_symlink():
                                        continue
                                    if getattr(e.stat(follow_symlinks=False),
                                               "st_file_attributes", 0) & \
                                            FILE_ATTRIBUTE_REPARSE_POINT:
                                        continue
                                except OSError:
                                    pass
                                stack.append(e.path)
                            elif e.is_file(follow_symlinks=False):
                                ext = ext_of(e.name)
                                if not is_target(ext):
                                    continue
                                # ★ 必须用 os.stat()：Windows 上 DirEntry.stat()
                                #   返回的 st_ino 恒为 0，取不到文件索引号，
                                #   就无法识别硬链接（同一份数据的多个路径）。
                                try:
                                    st = os.stat(long_path(e.path),
                                                 follow_symlinks=False)
                                except OSError:
                                    continue
                                if st.st_size < min_size:
                                    continue
                                out.append(FileRec(
                                    path=display_path(e.path), name=e.name,
                                    ext=ext,
                                    size=st.st_size, mtime=st.st_mtime,
                                    inode=st.st_ino, nlink=st.st_nlink,
                                    drive=drive, serial=serial, vol=label))
                        except OSError:
                            continue
            except OSError:
                continue
        return out, serial, label, fstype

    # ------------------------------------------------------------ 主流程

    def scan(self, roots, skip_dirs=None, min_size=0, use_cache=True,
             hash_workers=2, full_verify=True, fast_verify=False):
        """扫描多个根目录，返回 ScanResult。

        fast_verify=True 时用「多点采样」代替全量 SHA256：
        只读每个文件均匀分布的 12 个 128KB 块（1.5MB），
        600MB 的视频从「读 600MB」降到「读 1.5MB」，快几十上百倍。
        """
        self.reset()
        self.fast_verify = bool(fast_verify)
        result = ScanResult()
        all_recs = []
        t0 = time.time()

        # ---- 阶段1：遍历
        self._set_progress(phase="walk", message="正在遍历目录...")
        for root in roots:
            if self._stop.is_set():
                break
            self._set_progress(current=root)
            recs, serial, label, fstype = self.walk(root, skip_dirs, min_size)
            self.lib.touch_volume(serial or root, label or "", fstype or "",
                                   drive_of(root))
            for r in recs:
                r.vol = label or r.vol
            all_recs.extend(recs)
            self._set_progress(message="已遍历 %s" % root)

        result.scanned = len(all_recs)
        self.last_records = all_recs
        self._set_progress(phase="walk", done=len(all_recs),
                           total=len(all_recs), message="遍历完成")

        if self._stop.is_set():
            return result

        # ---- 阶段2：按大小分组（零 I/O）
        self._set_progress(phase="group", message="按大小分组...")
        by_size = {}
        for r in all_recs:
            by_size.setdefault(r.size, []).append(r)
        cands = [g for g in by_size.values() if len(g) > 1]
        self.log("按大小分组：%d 个候选组" % len(cands))

        if not cands:
            # ★ 即使没有重复候选，也要把本轮记录写回库：否则上一轮删掉/
            #   移走的文件永远不会被标成 missing，跨盘比对会一直拿幽灵记录
            #   出来凑"重复"。
            self._set_progress(phase="save", message="写入指纹库...")
            self._persist(all_recs)
            result.stats = self._summarize(result, t0)
            self._set_progress(phase="done", message="没有发现重复文件")
            return result

        # ---- 阶段3：采样哈希（复用库中已有结果 = 增量）
        self._set_progress(phase="sample", total=len(cands),
                           message="计算采样哈希...")
        todo = []
        for grp in cands:
            for r in grp:
                cached = None
                if use_cache:
                    cached = self.lib.find_reusable(r.serial, r.path,
                                                    r.size, r.mtime)
                if cached and cached.get("sample"):
                    r.sample = cached["sample"]
                    f = cached.get("full") or ""
                    # 上次用的是另一种校验模式，指纹不能混着比：
                    # 采样值和 SHA256 永远不会相等，混用会把真正重复的文件
                    # 判成不同（或者让增量命中错的结果），所以这里直接作废重算。
                    if f.startswith(DEEP_PREFIX) != self.fast_verify:
                        f = ""
                    r.full = f
                else:
                    todo.append(r)

        self.log("需要计算采样哈希：%d 个（其余从库中复用）" % len(todo))
        self._hash_pool(todo, self._fill_sample, hash_workers)

        if self._stop.is_set():
            return result

        # ---- 阶段4：采样哈希后再分组
        by_sample = {}
        for r in all_recs:
            if r.sample:
                by_sample.setdefault(hash_key(r.size, r.sample), []).append(r)
        cands2 = [g for g in by_sample.values() if len(g) > 1]
        self.log("采样哈希后剩余候选组：%d 个" % len(cands2))

        # ---- 阶段5：全量哈希（只对仍存疑的组）
        need_full = []
        for grp in cands2:
            for r in grp:
                if not r.full:
                    need_full.append(r)
        if full_verify and need_full:
            total_bytes = sum(r.size for r in need_full)
            self._reset_bytes(total_bytes)
            self._set_progress(
                phase="full", total=len(need_full),
                bytes_total=total_bytes, bytes_done=0,
                done=0,
                message=("快速校验（多点采样，读 1.5MB/文件）..."
                         if self.fast_verify else
                         "全量校验（逐字节 SHA256）..."))
            self.log("需要%s校验：%d 个文件，共 %s" % (
                "快速" if self.fast_verify else "全量", len(need_full),
                human_size(total_bytes)))
            # 长扫描边跑边落库，中断后能续上（以前只在最后写一次，白扫几小时）
            guard = self._persist_periodically(all_recs)
            try:
                self._hash_pool(need_full, self._fill_full, hash_workers)
            finally:
                guard.set()
        else:
            for r in need_full:
                r.full = ""

        if self._stop.is_set():
            return result

        # ---- 阶段6：最终分组 + 硬链接识别
        final = {}
        for r in all_recs:
            if r.sample:
                final.setdefault(hash_key(r.size, r.sample, r.full), []).append(r)

        groups = []
        for key, grp in final.items():
            if len(grp) < 2:
                continue
            # ★ 硬链接去重：同一 (卷, inode) 的多个路径 = 同一份物理数据，
            #   不是"重复文件"，必须排除，否则会误删用户数据。
            #   inode 单独不够——不同卷的 inode 可能撞号，所以必须带上卷序列号。
            by_inode = {}
            for r in grp:
                if r.inode:
                    by_inode.setdefault((r.serial, r.inode), []).append(r)
                else:
                    by_inode.setdefault((r.serial, "path:" + r.path),
                                        []).append(r)
            real = []
            hardlinked = 0
            for (serial, ino), items in by_inode.items():
                if len(items) > 1:
                    hardlinked += len(items) - 1
                    real.append(items[0])   # 硬链接簇只留代表
                else:
                    real.append(items[0])
            if len(real) < 2:
                continue
            real.sort(key=lambda x: (-x.size, x.mtime))
            groups.append({
                "key": key,
                "size": real[0].size,
                "files": real,
                "hardlink_skipped": hardlinked,
                "kind": real[0].kind,
            })

        # 按大小降序（用户要求"按大小罗列"）
        groups.sort(key=lambda g: -g["size"])
        result.groups = groups
        for g in groups:
            result.dupe_files += len(g["files"])
            result.reclaimable += g["size"] * (len(g["files"]) - 1)

        # ---- 阶段7：写回库（供下次增量）
        # 批量事务后这一步只要 1~2 秒；仍然报进度，免得界面在最后一秒像卡住
        self._set_progress(phase="save", message="写入指纹库...",
                           done=0, total=len(all_recs))
        self._persist(all_recs, on_progress=(
            lambda d, t: self._set_progress(phase="save", message="写入指纹库...",
                                            done=d, total=t)))

        result.stats = self._summarize(result, t0)
        self._set_progress(phase="done", message="扫描完成")
        return result

    # ------------------------------------------------------------ 辅助

    def _hash_pool(self, items, worker, n):
        """并行计算哈希。

        ★ 必须用「谁空谁抢」的共享队列，不能按连续切段分给线程。
          切段分配下，某一段里大文件扎堆的话，那个线程要一个人收尾到底，
          其余线程早早退出干等。实测扫大视频库时 3 个线程全部空转，
          只剩 1 个线程在爬剩下的 2TB —— 进度条看着像卡死，其实是被
          自己的任务分配算法拖住了。
        """
        if not items:
            return
        total = len(items)
        self._phase_t0 = time.time()
        q = queue.Queue()
        for it in items:
            q.put(it)
        done = [0]
        dl = threading.Lock()
        last = [0.0]

        def run():
            while True:
                if self._stop.is_set():
                    return
                try:
                    it = q.get_nowait()
                except queue.Empty:
                    return
                try:
                    worker(it)
                except Exception as e:      # 单个文件出错不能拖垮整轮
                    self.log("哈希失败 %s: %s"
                             % (getattr(it, "path", it), e))
                show = False
                d = 0
                with dl:
                    done[0] += 1
                    d = done[0]
                    now = time.time()
                    # 每 0.3 秒刷一次，而不是"每 20 个文件"——大视频一个就能
                    # 跑几分钟，按文件数刷的话界面上会长时间纹丝不动。
                    if d == total or now - last[0] >= 0.3:
                        last[0] = now
                        show = True
                if show:
                    self._set_progress(done=d, total=total)

        n = max(1, min(int(n or 1), total))
        threads = [threading.Thread(target=run, daemon=True)
                   for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    def _fill_sample(self, r):
        r.sample = sample_hash(r.path, r.size)
        r.dirty = True

    def _fill_full(self, r):
        """算「确认内容一致」用的指纹：全量 SHA256 或 多点采样。"""
        self._cur_file = r.path
        if self.fast_verify:
            val = deep_sample(r.path, r.size)
            self._add_bytes(r.size)
        else:
            last = [0]

            def cb(done_in_file):
                d = done_in_file - last[0]
                last[0] = done_in_file
                self._add_bytes(d)

            val = full_hash(r.path, r.size, progress=cb)
        r.full = val or ""
        r.dirty = True

    # ---- 字节级进度（给界面显示真实进度和剩余时间）

    def _reset_bytes(self, total):
        with self._bl:
            self._bytes_done = 0
            self._bytes_total = total
            self._bytes_last = 0.0

    def _add_bytes(self, n):
        if not n or n <= 0:
            return
        with self._bl:
            self._bytes_done += n
            now = time.time()
            if now - self._bytes_last < 0.3:
                return
            self._bytes_last = now
            done = self._bytes_done
        elapsed = max(0.001, time.time() - (self._phase_t0 or time.time()))
        rate = done / elapsed if elapsed > 0 else 0
        left = max(0, self._bytes_total - done)
        eta = int(left / rate) if rate > 1024 else 0
        self._set_progress(bytes_done=done, bytes_total=self._bytes_total,
                           rate=int(rate), eta=eta,
                           current=self._cur_file)

    def _persist_periodically(self, recs, interval=45):
        """长扫描期间定时把已算好的指纹落库。

        以前只在扫描全部结束时写一次：扫几 TB 视频要几小时，中途关窗口、
        断电、或者实在等不下去点了停止，前面的活全部作废。现在每 45 秒
        存一次（不标 missing，避免把还没走到的文件误判成"已消失"），
        中断后重启能直接跳过已算过的文件继续。
        """
        stop = threading.Event()

        def loop():
            while not stop.wait(interval):
                if self._stop.is_set():
                    return
                with self._persist_lock:
                    try:
                        # 只写这一轮新算出哈希的记录：以前是整表重写，
                        # 5.9 万条 × 每行一次 commit，每 45 秒卡一次扫描
                        n = self._persist(recs, mark_missing=False,
                                          only_dirty=True)
                        if n:
                            self.log("已把 %d 条新指纹存入库，可随时中断续扫"
                                     % n)
                    except Exception as e:
                        self.log("中途落库失败：%s" % e)

        t = threading.Thread(target=loop, daemon=True)
        t.start()
        return stop

    def _persist(self, recs, mark_missing=True, only_dirty=False,
                 on_progress=None):
        """写回指纹库。

        mark_missing=False 用于扫描中途落库：此时 recs 只是完整清单的一部分，
        拿它去标 missing 会把还没走到的文件全打成"已消失"，跨盘比对就会
        拿幽灵记录出来凑重复。

        only_dirty=True 用于中途落库：只写这一轮新算出哈希的记录。
        以前每 45 秒把 5.9 万条整表重写一遍（每行一次 commit），
        续存开销把整个扫描拖慢一倍。
        """
        by_vol = {}
        for r in recs:
            by_vol.setdefault(r.serial or "", []).append(r)
        rows = []
        marks = []
        for serial, items in by_vol.items():
            if not serial:
                continue
            write = [r for r in items if not only_dirty or r.dirty]
            for r in write:
                rows.append((serial, r.path, r.name, r.ext, r.size, r.mtime,
                             r.inode, r.nlink, r.sample, r.full, r.kind))
            marks.append((serial, set(r.path for r in items), write))
        if rows:
            self.lib.upsert_many(rows, on_progress=on_progress)
            for _serial, _present, write in marks:
                for r in write:
                    r.dirty = False
        if mark_missing:
            for serial, present, _write in marks:
                try:
                    self.lib.mark_missing(serial, present)
                except Exception:
                    pass
        return len(rows)

    def _summarize(self, result, t0):
        elapsed = max(0.001, time.time() - t0)
        return {
            "scanned": result.scanned,
            "groups": len(result.groups),
            "dupe_files": result.dupe_files,
            "reclaimable": result.reclaimable,
            "seconds": round(elapsed, 2),
            "speed": int(result.scanned / elapsed),
        }
