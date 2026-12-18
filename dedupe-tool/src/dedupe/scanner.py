# -*- coding: utf-8 -*-
"""扫描引擎：遍历磁盘 -> 渐进式哈希 -> 聚成重复组。

只处理视频和图片（按扩展名白名单）。
三级漏斗（见 hashing.py）：
    大小分组 -> 采样哈希 -> 全量 SHA256（仅对存疑组）
"""
import os
import threading
import time

from .hashing import (DEEP_PREFIX, deep_sample, full_hash, hash_key,
                      read_cost, sample_hash)
from .util import (drive_of, human_size, long_path, parallel_map, strip_long,
                   volume_id)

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

# 长扫描中途落库间隔（秒）。模块级便于回归测试改小，产品行为不变。
PERSIST_INTERVAL = 45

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


# ★ v2.0.23：程序资源目录里的图标/小图不参与去重。
# 参考「重要信息提取器」v2.8 的"程序包不拆散 / 永不往程序容器递归"规则。
# 判定用「路径片段 + 图片 + <8KB」三条同时满足，取交集而不是任一命中：
#   - 只看路径片段会把 QQPlayer Lottie 的上万张动画帧也跳掉（虽然确实是
#     程序资源，但用户没要求，且万一是用户自己的 img 目录就误伤了）；
#   - 只看 <8KB 会把工作文档里 14KB 以下的扫描图（现状图.jpg 等）也跳掉，
#     H:\...\out\图片\239 里就有这种，实测会误伤。
# 两段首尾都带反斜杠，避免把文件名正好叫 img.png 的用户照片误判。
APP_RESOURCE_DIRS = (
    "\\resources\\", "\\res\\", "\\assets\\", "\\static\\", "\\img\\",
    "\\images\\", "\\imgs\\", "\\gui\\", "\\theme\\", "\\skins\\",
    "\\textures\\", "\\ui\\", "\\www\\", "\\plugins\\", "\\node_modules\\",
    "\\game\\", "\\content\\", "\\media\\", "\\font\\", "\\icons\\",
)
APP_ICON_MAX_BYTES = 8192          # 8 KB，与提取器 select.min_size_kb 一致
_APP_RES_SET = frozenset(APP_RESOURCE_DIRS)


def is_app_resource(path, size, ext):
    """程序资源目录里的小图片（图标/UI 贴图）判定。

    三条同时满足才算：
      1. 扩展名是图片（视频不算——视频不会是软件图标）
      2. 文件 < 8 KB（工作文档里的小扫描图通常 > 20KB，不会误伤）
      3. 路径里含已知程序资源目录片段（首尾带 \\，避免匹配文件名）

    返回命中的目录片段（便于日志说明），不命中返回 ""。
    """
    e = ext.lower()
    if e not in IMAGE_EXT or size >= APP_ICON_MAX_BYTES:
        return ""
    # 首尾补反斜杠，让 \img\ 这种片段能匹配到目录中间；
    # 正斜杠（跨平台测试用）统一成反斜杠。
    low = "\\" + str(path).lower().replace("/", "\\") + "\\"
    for frag in _APP_RES_SET:
        if frag in low:
            return frag.strip("\\")
    return ""


def ext_of(name):
    i = name.rfind(".")
    return name[i:].lower() if i > 0 else ""


def display_path(p):
    """去掉 \\\\?\\ 长路径前缀，只用于展示（实际 I/O 仍用长路径）。"""
    return strip_long(p)


def normalize_roots(roots):
    """规范化扫描根：去重 + 剔除被别的根包含的根。

    ★ 这是会丢数据的一条：roots 里一旦有包含关系（E:\\ 和 E:\\视频，
      或命令行 `--scan E:\\ E:\\视频`），同一个文件会被遍历两次、记两条，
      按大小分组时"自己跟自己重复"，执行去重时保留一份、把另一份（其实
      是同一条路径）送进回收站 —— 唯一的那份就没了。
    """
    out = []
    seen = []
    for r in roots or []:
        s = str(r or "").strip()
        if not s:
            continue
        # 盘根统一成 "E:\\"：normpath("E:\\") 会变成 "E:"，后面拼前缀就对不上
        if len(s) == 2 and s[1] == ":":
            s = s + "\\"
        k = os.path.normcase(os.path.normpath(s)).rstrip("\\") or \
            os.path.normcase(s)
        dup = False
        for k0 in seen:
            if k == k0 or k.startswith(k0 + "\\"):
                dup = True
                break
        if dup:
            continue
        seen.append(k)
        out.append(s)
    return out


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
        self._seen_skip = {}
        with self.lock:
            self.progress = {"phase": "idle", "current": "", "done": 0,
                             "total": 0, "message": ""}

    def _mark_seen_skip(self, serial, path):
        """记录「本次遍历到了、但按规则不参与去重」的路径（v2.0.24）。

        ★ 这些文件必须算进 mark_missing 的 present 集合：
          mark_missing 的语义是「库里该卷有、本次遍历却没见到 ⇒ 文件真被删了」，
          而被 min_size / 程序资源图标规则跳过的是**见到了但不收**。
          不区分这两者，一次全盘扫描就会把几十万个仍然存在的文件标成 missing，
          它们从此不再作为历史副本参与跨盘匹配。
          实测 2026-12-13 全盘 31.7TB：J: 卷 727228 条里 401463 条被误标（55%），
          抽样中「存在=True 但 missing=1」的记录全部是 \\game\\ \\gui\\ 下的小图标。
        """
        if not serial:
            return
        s = getattr(self, "_seen_skip", None)
        if s is None:
            s = self._seen_skip = {}
        s.setdefault(serial, set()).add(display_path(path))

    def _set_progress(self, **kw):
        with self.lock:
            self.progress.update(kw)

    # ------------------------------------------------------------ 遍历

    def walk(self, root, skip_dirs=None, min_size=0,
             skip_app_resources=True):
        """遍历目录，产出 FileRec。跳过系统目录、零字节文件、程序资源图标。"""
        skip = set(DEFAULT_SKIP_DIRS)
        self._app_skipped = getattr(self, "_app_skipped", 0)
        self._app_skipped_samples = getattr(self, "_app_skipped_samples", {})
        if skip_dirs:
            for d in skip_dirs:
                skip.add(os.path.basename(d.rstrip("\\/")).lower())
        serial, label, fstype = volume_id(root)
        drive = drive_of(root)
        if not serial:
            # ★ 卷序列号取不到（部分 USB 桥接盒、exFAT 异常卷会这样）：
            #   以前 serial=None，_persist 里 "if not serial: continue" 会把
            #   整块盘的文件全部丢掉 —— 扫了几小时，库里一条都没有，增量
            #   永远失效。退化成按盘符标识，至少能落库、能增量；换盘符会
            #   认成新卷，但总比完全不记录强。
            serial = "drive:" + (drive or root).upper()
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
                                    continue                                # ★ 必须用 os.stat()：Windows 上 DirEntry.stat()
                                #   返回的 st_ino 恒为 0，取不到文件索引号，
                                #   就无法识别硬链接（同一份数据的多个路径）。
                                try:
                                    st = os.stat(long_path(e.path),
                                                 follow_symlinks=False)
                                except OSError:
                                    continue
                                if st.st_size < min_size:
                                    # ★ v2.0.24：跳过 ≠ 不存在，要记进 present
                                    self._mark_seen_skip(serial, e.path)
                                    continue
                                # ★ v2.0.23：程序资源目录里的小图标不参与去重。
                                #   截图里那批 icon_third / img\new / gui\phone\bar
                                #   全是 500~4KB 的软件/游戏 UI 贴图，和用户的
                                #   个人照片混在一起报重复，删错就是删掉软件资源。
                                if skip_app_resources:
                                    hit = is_app_resource(
                                        e.path, st.st_size, ext)
                                    if hit:
                                        self._app_skipped += 1
                                        self._app_skipped_samples[hit] = \
                                            self._app_skipped_samples.get(hit, 0) + 1
                                        # ★ v2.0.24：跳过 ≠ 不存在，要记进 present
                                        self._mark_seen_skip(serial, e.path)
                                        continue
                                out.append(FileRec(
                                    path=display_path(e.path), name=e.name,
                                    ext=ext,
                                    size=st.st_size, mtime=st.st_mtime,
                                    inode=st.st_ino, nlink=st.st_nlink,
                                    drive=drive, serial=serial, vol=label))
                                # ★ v2.0.14：遍历阶段也要让人看到"在动"。
                                #   USB 盘上走十几万个目录能花十几分钟，界面只写
                                #   "正在遍历目录..."，用户分不清是慢还是卡死
                                #   （实测被误判过一次，差点又当成 bug）。
                                if len(out) % 500 == 0:
                                    self._set_progress(
                                        done=len(out),
                                        message="正在遍历 %s（已发现 %d 个媒体文件）"
                                        % (display_path(d), len(out)))
                        except OSError:
                            continue
            except OSError:
                continue
        return out, serial, label, fstype

    # ------------------------------------------------------------ 主流程

    def scan(self, roots, skip_dirs=None, min_size=0, use_cache=True,
             hash_workers=2, full_verify=True, fast_verify=False,
             skip_app_resources=True):
        """扫描多个根目录，返回 ScanResult。

        fast_verify=True 时用「多点采样」代替全量 SHA256：
        只读每个文件均匀分布的 12 个 128KB 块（1.5MB），
        600MB 的视频从「读 600MB」降到「读 1.5MB」，快几十上百倍。

        skip_app_resources=True（默认）：软件/游戏资源目录里 <8KB 的图标
        不参与去重，避免把程序 UI 贴图当成"和个人照片重复"。
        """
        self.reset()
        self.fast_verify = bool(fast_verify)
        self.skip_app_resources = bool(skip_app_resources)
        self._app_skipped = 0
        self._app_skipped_samples = {}
        result = ScanResult()
        all_recs = []
        t0 = time.time()
        roots = normalize_roots(roots)
        if not roots:
            self._set_progress(phase="done", message="没有可扫描的目录")
            return result

        # ---- 阶段1：遍历
        self._set_progress(phase="walk", message="正在遍历目录...")
        for root in roots:
            if self._stop.is_set():
                break
            self._set_progress(current=root)
            recs, serial, label, fstype = self.walk(
                root, skip_dirs, min_size, self.skip_app_resources)
            # ★ v2.0.13：USB 接触不良掉盘时，walk 里的 OSError 是静默跳过的，
            #   用户只会看到"文件数怎么少了"却查不出原因。遍历完根目录还在
            #   才继续；根都不见了就直接点名，让人知道这轮结果不完整。
            if not os.path.exists(root):
                self.log("⚠ %s 在遍历过程中断开（盘掉了），本轮该盘结果不完整，"
                         "请插稳后单独重扫该盘" % root)
                self._set_progress(message="%s 遍历中断开，结果可能不完整" % root)
            # ★ v2.0.25：盘符可能变了（移动盘插拔/换口 → J: 变 K:）。历史记录
            #   的前缀还停在旧盘符上，不迁就会在下面 mark_missing 时全判"已移走"。
            #   必须在 touch_volume 之前迁，否则 volumes.drive 先被改成新盘符，
            #   就再也查不到旧盘符了。
            try:
                moved, merged = self.lib.rebind_drive(serial, drive_of(root))
            except Exception as e:              # 兜底：迁移失败也要能继续扫
                self.log("⚠ 盘符迁移失败（%s）：%s" % (root, e))
                moved = merged = 0
            if moved or merged:
                self.log("↺ %s 盘符已变化：历史记录前缀迁移 %d 条%s"
                         % (drive_of(root), moved,
                            "，合并同路径重复 %d 条" % merged if merged else ""))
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
        #   total 用"本轮要算的文件数"，不是候选组数、更不是库内总条数：
        #   以前先按组数写一次 total，界面会闪一下"0/98545"这种莫名其妙的数字。
        self._set_progress(phase="sample", total=0, done=0,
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

        # 候选文件总数 = 所有"同大小多份"组里的文件数；减去要算的就是复用数。
        # 这个数字单独报给界面，用户才看得懂进度条上的分母是怎么来的。
        n_files = sum(len(g) for g in cands)
        reused = max(0, n_files - len(todo))
        self.log("需要计算采样哈希：%d 个（其余 %d 个复用库中指纹）"
                 % (len(todo), reused))
        self._set_progress(phase="sample", total=len(todo), reused=reused,
                           done=0)
        # ★ v2.0.13：采样阶段也要边跑边落库。
        #   以前只有「全量校验」阶段包了定时落库，采样阶段算出的几万条指纹
        #   全在内存里：实测 3.5 万个候选文件跑到 90% 时点停止，全部作废，
        #   下次从零重算（USB 盘上一次就是二十分钟）。采样值本身就是可复用
        #   的增量指纹，没必要等全量校验才开始存。
        guard = self._persist_periodically(all_recs)
        try:
            self._hash_pool(todo, self._fill_sample, hash_workers)
        finally:
            guard.set()

        if self._stop.is_set():
            self._persist_stop(all_recs)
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
            total_bytes = sum(read_cost(r.size, self.fast_verify)
                              for r in need_full)
            self._reset_bytes(total_bytes)
            self._set_progress(
                phase="full", total=len(need_full),
                bytes_total=total_bytes, bytes_done=0,
                done=0,
                message=("快速校验（多点采样，读 1.5MB/文件）..."
                         if self.fast_verify else
                         "全量校验（逐字节 SHA256）..."))
            self.log("需要%s校验：%d 个文件，共%s %s" % (
                "快速" if self.fast_verify else "全量", len(need_full),
                "要读" if self.fast_verify else "共",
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
            self._persist_stop(all_recs)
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
          实现已抽到 util.parallel_map，跨盘匹配阶段共用同一份，不会一边
          改了另一边还是切段。
        """
        if not items:
            return
        total = len(items)
        self._phase_t0 = time.time()
        last = [0.0]

        def safe(it):
            try:
                worker(it)
            except Exception as e:      # 单个文件出错不能拖垮整轮
                self.log("哈希失败 %s: %s" % (getattr(it, "path", it), e))

        def on_done(d, t):
            now = time.time()
            # 每 0.3 秒刷一次，而不是"每 20 个文件"——大视频一个就能跑几分钟，
            # 按文件数刷的话界面上会长时间纹丝不动。
            if d == t or now - last[0] >= 0.3:
                last[0] = now
                self._set_progress(done=d, total=t)

        parallel_map(items, safe, n, stop=self._stop, on_done=on_done)

    def _fill_sample(self, r):
        r.sample = sample_hash(r.path, r.size)
        r.dirty = True

    def _fill_full(self, r):
        """算「确认内容一致」用的指纹：全量 SHA256 或 多点采样。"""
        self._cur_file = r.path
        if self.fast_verify:
            val = deep_sample(r.path, r.size)
            # 只记实际读掉的字节（大文件 1.5MB），不是文件大小
            self._add_bytes(read_cost(r.size, True))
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
        # ★ ETA 口径：快速校验每个文件只读 1.5MB，真正的瓶颈是"每文件的
        #   open/seek"，用字节速率会算得极乐观（报"还需 2 分钟"，实际 15 分钟）。
        #   所以快速模式按文件速率算，全量模式按字节速率算。
        p = self.progress or {}
        fd, ft = int(p.get("done") or 0), int(p.get("total") or 0)
        eta = 0
        if self.fast_verify:
            if fd > 0 and ft > fd:
                eta = int((ft - fd) * elapsed / fd)
        elif rate > 1024:
            eta = int(left / rate)
        self._set_progress(bytes_done=done, bytes_total=self._bytes_total,
                           rate=int(rate), eta=eta,
                           current=self._cur_file)

    def _persist_periodically(self, recs, interval=None):
        """长扫描期间定时把已算好的指纹落库。

        以前只在扫描全部结束时写一次：扫几 TB 视频要几小时，中途关窗口、
        断电、或者实在等不下去点了停止，前面的活全部作废。现在按时存一次
        （不标 missing，避免把还没走到的文件误判成"已消失"），
        中断后重启能直接跳过已算过的文件继续。
        """
        interval = PERSIST_INTERVAL if interval is None else interval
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

    def _persist_stop(self, recs):
        """用户点「停止」时补最后一次落库。

        定时落库是每 45 秒一次，停止时最后这几十秒算出的指纹原本直接丢掉
        （实测一次能丢 1~2 千条，机械盘上等于白扫十几分钟）。
        这里只写 dirty 记录、不标 missing —— 扫描没走完，不能判定文件已消失。
        """
        try:
            n = self._persist(recs, mark_missing=False, only_dirty=True)
            self.log("停止前补存：%s 条指纹已入库" % (n if n is not None else "?"))
        except Exception as e:
            self.log("停止前补存失败（不影响已入库的记录）：%s" % e)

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
                # ★ 空串必须转成 None：UPSERT 用 COALESCE 保留旧指纹，
                #   而空串不是 NULL —— 会把库里已经算好的 SHA256 覆盖成空，
                #   下次扫描白读一整遍盘（机械盘上就是几小时）。
                rows.append((serial, r.path, r.name, r.ext, r.size, r.mtime,
                             r.inode, r.nlink, r.sample or None,
                             r.full or None, r.kind))
            # ★ v2.0.24：present 必须是「本次见到的全部媒体文件」——
            #   包括按规则跳过、不写库的那些（见 _mark_seen_skip）。
            #   少了这一半，mark_missing 会把仍然存在的文件标成已消失。
            seen = set(r.path for r in items)
            skip_seen = (getattr(self, "_seen_skip", None) or {}).get(serial)
            if skip_seen:
                seen |= skip_seen
            marks.append((serial, seen, write))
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
        n_app = getattr(self, "_app_skipped", 0)
        if n_app:
            # 把跳过的数量和命中的目录片段写进日志，让用户能核对
            # "到底跳了什么"，而不只是一个语焉不详的数字。
            parts = sorted(getattr(self, "_app_skipped_samples", {}).items(),
                           key=lambda x: -x[1])[:6]
            self.log("已跳过 %d 个程序资源小图标（不参与去重）: %s"
                     % (n_app, ", ".join("\\%s\\×%d" % (k, v)
                                         for k, v in parts)))
        return {
            "scanned": result.scanned,
            "groups": len(result.groups),
            "dupe_files": result.dupe_files,
            "reclaimable": result.reclaimable,
            "seconds": round(elapsed, 2),
            "speed": int(result.scanned / elapsed),
            "app_skipped": n_app,
        }
