# -*- coding: utf-8 -*-
"""扫描引擎：遍历 -> 文件三级漏斗 -> 目录签名 -> 程序身份。

与旧版（只管视频图片）的关键区别：
  * 全文件类型（可配置排除），因为"文件夹重复"要求看到目录里的每一个文件，
    包括 .ini / .dll / 0 字节占位文件 —— 漏一个，签名就对不上。
  * 遍历时顺手攒目录结构（DirBag），目录签名因此几乎不要额外 I/O。
  * 单文件重复报告仍受 min_size 过滤，但目录判定不受影响。
"""
import os
import threading
import time

from .dirtree import DirBag, DirIndex
from .hashing import full_hash, hash_key, sample_hash
from .progid import identify_dir
from .util import (drive_of, human_size, long_path, strip_long, volume_id)

# ---------------------------------------------------------------- 目录排除

# 永不进入的目录（系统私有区，扫了没意义，还有风险）
SYSTEM_SKIP = {
    "$recycle.bin", "system volume information", "windows",
    "$winreagent", "recovery", "perflogs", "msocache", "config.msi",
    "$sysreset", "$windows.~bt", "$windows.~ws", "$windows.~pbt",
    "onedrivetemp", "$av_aswcaches", "$av_recyclebin",
    "dumpstack", "esd", "servicing",
}

# 默认也跳过（界面里可关掉）：程序私有数据，重复量巨大但删了会坏事。
# 注意：node_modules / .git / __pycache__ / venv 之类**不默认跳过** ——
# 那恰恰是用户常想清理的空间大户，默认屏蔽等于把最有价值的场景藏起来。
DEFAULT_SKIP = SYSTEM_SKIP | {"appdata", "programdata"}

# 无法读取/无意义的系统文件
SYS_FILES = {
    "pagefile.sys", "hiberfil.sys", "swapfile.sys", "dumpstack.log.tmp",
    "ntuser.dat", "ntuser.dat.log1", "ntuser.dat.log2", "ntuser.ini",
    "bootmgr", "bootnxt", "bootsect.bak", "desktop.ini",
}

# 扩展名 -> 类别
_EXT_KIND = {}
for _e in ("jpg jpeg png gif bmp webp tif tiff heic heif avif ico tga psd "
           "raw cr2 nef arw dng svg jfif").split():
    _EXT_KIND[_e] = "image"
for _e in ("mp4 mkv avi mov wmv flv webm m4v mpg mpeg mts m2ts ts 3gp vob "
           "rmvb rm asf f4v ogv").split():
    _EXT_KIND[_e] = "video"
for _e in ("mp3 flac wav aac ogg wma m4a ape opus aiff mid").split():
    _EXT_KIND[_e] = "audio"
for _e in ("doc docx xls xlsx ppt pptx pdf txt md rtf odt ods epub mobi "
           "csv wps et dps").split():
    _EXT_KIND[_e] = "doc"
for _e in ("zip rar 7z tar gz bz2 xz iso cab msi dmg img").split():
    _EXT_KIND[_e] = "archive"
for _e in ("exe dll sys ocx com bat cmd scr msi jar apk").split():
    _EXT_KIND[_e] = "program"
for _e in ("py js ts jsx tsx java c cpp h hpp cs go rs php rb lua sql html "
           "css json xml yml yaml ini cfg sh ps1").split():
    _EXT_KIND[_e] = "code"

DANGER_HINTS = ("\\windows\\", "\\system32\\", "\\syswow64\\", "\\winsxs\\",
                "\\program files", "\\programdata\\", "\\$recycle")

# EDR 勒索防护诱饵文件（深信服 aES 等会在各盘根投放 !!!xxx.asp/.doc/... ）。
# 这类文件内容高度雷同，天然会被判成"重复"，但只要被改动/删除，
# 终端防护会立刻判定为勒索行为并**杀掉操作进程**。
# 所以：仍计入目录签名（保持结构判定准确），但绝不出现在可处置清单里。
BAIT_PREFIX = "!!!"

# ---------------------------------------------------------------- v2.3：程序资源小图
# 与「视频图片去重工具」v2.0.23 同源规则（参考「重要信息提取器」v2.8）：
# 程序包内的图标 / UI 贴图不是用户的照片，不该出现在「重复文件」清单里。
# 三条同时满足才算命中（取交集，不是任一命中）：
#   1. 图片扩展名（视频不算）
#   2. 路径含已知程序资源目录片段
#   3. 文件 < 8KB
# 只按路径会误伤用户自己的 img 目录 / Lottie 动画帧；只按体积会误伤
# 工作文档里的小图（如 out\图片\239）。两个条件必须同时成立。
APP_RESOURCE_DIRS = (
    "\\resources\\", "\\res\\", "\\assets\\", "\\static\\", "\\img\\",
    "\\images\\", "\\imgs\\", "\\gui\\", "\\theme\\", "\\skins\\",
    "\\textures\\", "\\ui\\", "\\www\\", "\\plugins\\", "\\node_modules\\",
    "\\game\\", "\\content\\", "\\media\\", "\\font\\", "\\icons\\",
)
APP_ICON_MAX_BYTES = 8192
_APP_RES_SET = frozenset(APP_RESOURCE_DIRS)

IMAGE_EXT = {
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff",
    ".heic", ".heif", ".avif", ".ico", ".tga", ".psd", ".raw", ".cr2",
    ".nef", ".arw", ".dng", ".orf", ".raf", ".rw2", ".pef", ".srw", ".jfif",
}


def is_app_resource(path, size, ext):
    """命中返回目录片段（便于日志说明），不命中返回 ""。"""
    e = (ext or "").lower()
    if e not in IMAGE_EXT or size >= APP_ICON_MAX_BYTES:
        return ""
    low = "\\" + str(path).lower().replace("/", "\\") + "\\"
    low = low.replace("\\\\", "\\")
    for frag in _APP_RES_SET:
        if frag in low:
            return frag.strip("\\")
    return ""


def is_bait(name):
    return name.startswith(BAIT_PREFIX)


def ext_of(name):
    i = name.rfind(".")
    return name[i:].lower() if i > 0 else ""


def kind_of(ext):
    return _EXT_KIND.get(ext.lstrip("."), "other")


def is_danger(path):
    low = path.lower()
    return any(h in low for h in DANGER_HINTS)


class FileRec(object):
    """一个文件记录。__slots__ 省内存（十万级对象）。"""

    __slots__ = ("path", "name", "ext", "size", "mtime", "inode", "nlink",
                 "serial", "vol", "sample", "full", "kind", "danger",
                 "zero", "bad", "bait", "app_res")

    def __init__(self, path, name, ext, size, mtime, inode, nlink,
                 serial, vol):
        self.path = path
        self.name = name
        self.ext = ext
        self.size = size
        self.mtime = mtime
        self.inode = inode
        self.nlink = nlink
        self.serial = serial
        self.vol = vol
        self.sample = None
        self.full = None
        self.kind = kind_of(ext)
        self.danger = is_danger(path)
        self.zero = size == 0
        self.bad = False
        self.bait = is_bait(name)
        self.app_res = ""

    def __getitem__(self, key):
        try:
            return getattr(self, key)
        except AttributeError:
            raise KeyError(key)

    def get(self, key, default=None):
        return getattr(self, key, default)

    def to_dict(self):
        return {
            "path": self.path, "name": self.name, "ext": self.ext,
            "size": self.size, "mtime": self.mtime, "kind": self.kind,
            "vol": self.vol, "danger": self.danger, "zero": self.zero,
            "inode": self.inode, "nlink": self.nlink,
        }


class ScanResult(object):
    def __init__(self):
        self.file_groups = []
        self.dir_groups = []
        self.prog_groups = []
        self.progs = {}          # dir_norm -> ProgInfo
        self.stats = {}
        self.scanned_files = 0
        self.scanned_dirs = 0
        self.reclaim_files = 0
        self.reclaim_dirs = 0
        self.reclaim_prog = 0
        # v2.1 视频归集（与上面三层完全独立，缺省为空，互不影响）
        self.video = {"groups": [], "stats": {}}
        self.reclaim_video = 0
        self.root_errors = {}


class Scanner(object):
    def __init__(self, library, log=None):
        self.lib = library
        self.log = log or (lambda *a, **k: None)
        self._stop = threading.Event()
        self.index = DirIndex(log=self.log)
        self.progs = {}
        self.prog_lock = threading.Lock()
        self.lock = threading.Lock()
        self.progress = {"phase": "idle", "current": "", "done": 0,
                         "total": 0, "message": ""}
        self._ino_ok = True
        self._root_errors = {}

    # ------------------------------------------------------------ 控制

    def stop(self):
        self._stop.set()

    def reset(self):
        self._stop.clear()
        self.index = DirIndex(log=self.log)
        self.progs = {}
        self._ino_ok = True
        self._root_errors = {}
        with self.lock:
            self.progress = {"phase": "idle", "current": "", "done": 0,
                             "total": 0, "message": ""}

    def _set(self, **kw):
        with self.lock:
            self.progress.update(kw)

    # ------------------------------------------------------------ 遍历

    def walk(self, root, skip_names, collect_programs=True, prog_mode=False,
             skip_app_resources=True):
        """遍历一个根，把 DirBag 塞进索引，返回 FileRec 列表。

        v2.3：程序资源小图仍进 DirBag（目录签名要逐项准确），但打 app_res 标记，
        在文件漏斗里排除，不出现在「重复文件」清单。
        """
        recs = []
        root_abs = os.path.abspath(root)
        serial, label, fstype = volume_id(root_abs)
        if serial:
            self.lib.touch_volume(serial, label or "", fstype or "",
                                  drive_of(root_abs))
        stack = [(root_abs, None, 0)]
        n_dirs = 0
        vol_label = label or drive_of(root_abs)
        while stack:
            if self._stop.is_set():
                break
            dpath, parent, depth = stack.pop()
            bag = DirBag(dpath, parent, depth)
            bag.dev = serial
            self.index.add(bag)
            n_dirs += 1
            try:
                with os.scandir(long_path(dpath)) as it:
                    for e in it:
                        if self._stop.is_set():
                            break
                        try:
                            if e.is_symlink():
                                continue          # junction/符号链接不跟，防环
                            if e.is_dir(follow_symlinks=False):
                                nm = e.name.lower()
                                if nm in skip_names:
                                    continue
                                bag.subdirs.append(e.name)
                                stack.append((strip_long(e.path), dpath,
                                              depth + 1))
                            elif e.is_file(follow_symlinks=False):
                                nm = e.name.lower()
                                if nm in SYS_FILES:
                                    continue
                                st = e.stat(follow_symlinks=False)
                                ext = ext_of(e.name)
                                r = FileRec(
                                    path=strip_long(e.path), name=e.name,
                                    ext=ext, size=st.st_size,
                                    mtime=st.st_mtime, inode=st.st_ino,
                                    nlink=st.st_nlink, serial=serial,
                                    vol=vol_label)
                                if st.st_ino == 0:
                                    self._ino_ok = False
                                if skip_app_resources:
                                    r.app_res = is_app_resource(
                                        r.path, r.size, ext)
                                bag.files.append(r)
                                bag.nfiles += 1
                                bag.total += st.st_size
                                recs.append(r)
                        except OSError:
                            continue
            except OSError as e:
                bag.err = True
                # 根不可用要单独记下（P0-1④）：其余根照常出结果
                if dpath == root_abs:
                    self._root_errors[root] = str(e) or "设备未就绪"
                continue

            # 程序识别：只对"直接含 exe"的目录做，代价小
            if collect_programs:
                exes = [f.name for f in bag.files
                        if _EXT_KIND.get(f.ext.lstrip(".")) == "program"
                        and f.name.lower().endswith((".exe", ".com"))]
                if exes:
                    try:
                        pi = identify_dir(dpath, exes, self.lib, serial,
                                          self.log)
                        if pi:
                            with self.prog_lock:
                                self.progs[dpath.lower()] = pi
                    except Exception:
                        pass

            if n_dirs % 400 == 0:
                self._set(current=dpath, done=n_dirs,
                          message="已遍历 %d 个目录" % n_dirs)
        self._set(current=root_abs, done=n_dirs,
                  message="遍历完成：%d 个目录" % n_dirs)
        return recs

    # ------------------------------------------------------------ 主流程

    def scan(self, roots, skip_dirs=None, min_size=1024, use_cache=True,
             workers=2, full_verify=True, do_dirs=True,
             dir_min_files=3, dir_min_bytes=32 * 1024,
             collect_programs=True, video_opts=None,
             skip_app_resources=True):
        self.reset()
        t0 = time.time()
        res = ScanResult()
        # 视频层是否启用：None / enable=False 时行为与 v2.0 **完全一致**
        video_on = bool(video_opts and video_opts.get("enable"))

        skip = set(DEFAULT_SKIP)
        if skip_dirs:
            for d in skip_dirs:
                d = d.strip().strip('"')
                if d:
                    skip.add(os.path.basename(d.rstrip("\\/")).lower())

        # ---- 阶段1：遍历
        self._set(phase="walk", message="正在遍历目录…")
        recs = []
        for root in roots:
            if self._stop.is_set():
                break
            recs.extend(self.walk(root, skip,
                                  collect_programs=collect_programs,
                                  skip_app_resources=skip_app_resources))
            if root in self._root_errors:
                res.root_errors[root] = self._root_errors[root]
        res.scanned_files = len(recs)
        res.scanned_dirs = len(self.index)
        self.log("遍历完成：%d 个文件 / %d 个目录，用时 %.1fs"
                 % (len(recs), len(self.index), time.time() - t0))
        if res.root_errors:
            for k, v in res.root_errors.items():
                self.log("扫描源不可用：%s（%s）" % (k, v))
        if self._stop.is_set():
            res.stats = {"aborted": True}
            return res

        # ---- 阶段2：文件三级漏斗
        # 视频归集启用时，视频文件整体不进本漏斗：视频的 size 与全量摘要天然
        # 无法表达"前缀关系"，混进来只会产出基于采样摘要的假重复组。视频由
        # 阶段 4.7 的独立通道处理（ARCH §1.4 / 团队裁定）。
        res.file_groups = self._file_funnel(recs, min_size, use_cache,
                                            workers, full_verify,
                                            exclude_video=video_on,
                                            exclude_app_res=bool(skip_app_resources))
        for g in res.file_groups:
            res.reclaim_files += g["reclaim"]

        # ---- 阶段3：目录签名
        if do_dirs:
            self._set(phase="dir", message="比对目录结构…")
            try:
                dg = self.index.find_duplicate_dirs(
                    min_files=dir_min_files, min_bytes=dir_min_bytes)
                res.dir_groups = self._decorate_dirs(dg)
                for g in res.dir_groups:
                    res.reclaim_dirs += g["reclaim"]
            except Exception as e:
                self.log("目录比对失败：%s" % e)

        # ---- 阶段4：程序聚类
        if collect_programs and self.progs:
            res.progs = dict(self.progs)
            res.prog_groups = self._group_programs(res.progs)
            for g in res.prog_groups:
                res.reclaim_prog += g["reclaim"]

        # ---- 阶段4.5：标记"位于某个程序目录内部"的重复
        # 例：D:\proj\models 与 D:\proj\dist\App\_internal\models 完全相同，
        # 后者在打包产物内部，删了会让程序起不来。这个标记是给用户的决策依据。
        self._mark_in_program(res)

        # ---- 阶段4.7：视频归集（独立通道，绝不与上面三层混算）
        self._video_stage(res, recs, roots, video_opts)

        # ---- 阶段5：回写指纹库
        self._set(phase="save", message="保存核对记录…")
        self._persist(recs)

        elapsed = max(0.001, time.time() - t0)
        res.stats = {
            "scanned": len(recs),
            "dirs": len(self.index),
            "bait": sum(1 for r in recs if r.bait),
            "app_skipped": sum(1 for r in recs if r.app_res),
            "file_groups": len(res.file_groups),
            "dir_groups": len(res.dir_groups),
            "prog_groups": len(res.prog_groups),
            "reclaim_files": res.reclaim_files,
            "reclaim_dirs": res.reclaim_dirs,
            "reclaim_prog": res.reclaim_prog,
            "reclaim_video": res.reclaim_video,
            "video_groups": len(res.video.get("groups") or []),
            "video_incomplete": 0,
            "video_suspect": 0,
            "video_protected_skip": 0,
            "video_multi_main": 0,
            "video_io_bytes": 0,
            "root_errors": dict(res.root_errors),
            "seconds": round(elapsed, 2),
            "speed": int(len(recs) / elapsed),
        }
        res.stats.update(res.video.get("stats") or {})
        res.stats["root_errors"] = dict(res.root_errors)
        self._set(phase="done", message="扫描完成")
        self.log("扫描完成，用时 %.1fs" % elapsed)
        return res

    # ------------------------------------------------------------ 文件漏斗

    def _file_funnel(self, recs, min_size, use_cache, workers,
                     full_verify, exclude_video=False,
                     exclude_app_res=True):
        # 第0级：按大小分组（零 I/O）
        by_size = {}
        for r in recs:
            if r.size < max(1, min_size):
                continue
            if r.bait:
                continue          # EDR 诱饵：只参与目录签名，绝不进处置清单
            # 程序资源小图仍在候选里算指纹（<8KB，代价可忽略）：目录签名必须
            # 逐项准确；只在最后成组时排除它们，见下方 final 循环。
            if exclude_video and r.kind == "video":
                # 视频归集启用时，视频整体交给阶段 4.7。留在这里会因"size 相同
                # 才可能同组"而产出基于采样摘要的假重复组（团队裁定）。
                continue
            by_size.setdefault(r.size, []).append(r)
        cands = [g for g in by_size.values() if len(g) > 1]
        self._set(phase="size", total=len(cands),
                  message="按大小分组：%d 个候选组" % len(cands))
        self.log("按大小分组：%d 个候选组（涉及 %d 个文件）"
                 % (len(cands), sum(len(g) for g in cands)))
        if not cands:
            return []

        # 候选才补 inode（硬链接识别要它；全量 stat 太贵）
        if not self._ino_ok:
            for g in cands:
                for r in g:
                    try:
                        st = os.stat(long_path(r.path),
                                     follow_symlinks=False)
                        r.inode = st.st_ino
                        r.nlink = st.st_nlink
                    except OSError:
                        pass

        # 第1级：采样哈希（能用库里的就复用）
        todo = []
        for g in cands:
            for r in g:
                c = None
                if use_cache:
                    c = self.lib.find_reusable(r.serial, r.path, r.size,
                                               r.mtime)
                if c and c.get("sample"):
                    r.sample = c["sample"]
                    r.full = c.get("full")
                else:
                    todo.append(r)
        self._set(phase="sample", total=len(todo), done=0,
                  message="核对文件内容：%d 个（其余复用上次结果）" % len(todo))
        self._pool(todo, self._fill_sample, workers)

        if self._stop.is_set():
            return []

        by_sample = {}
        for r in recs:
            if r.sample is None:
                continue
            by_sample.setdefault(hash_key(r.size, r.sample), []).append(r)
        c2 = [g for g in by_sample.values() if len(g) > 1]
        self.log("内容核对后剩余候选组：%d 个" % len(c2))

        # 第2级：全量哈希
        need = [r for g in c2 for r in g if not r.full]
        if full_verify and need:
            self._set(phase="full", total=len(need), done=0,
                      message="全量校验：%d 个" % len(need))
            self._pool(need, self._fill_full, workers)
        else:
            for r in need:
                r.full = ""

        # 最终分组 + 硬链接合并
        final = {}
        for r in recs:
            if r.sample is None:
                continue
            if exclude_app_res and r.app_res:
                continue          # 程序图标：已算指纹供目录签名，但不进重复清单
            final.setdefault(hash_key(r.size, r.sample, r.full),
                             []).append(r)

        groups = []
        for key, grp in final.items():
            if len(grp) < 2:
                continue
            by_ino = {}
            for r in grp:
                if r.inode:
                    by_ino.setdefault((r.serial, r.inode), []).append(r)
                else:
                    by_ino.setdefault((r.serial, "p:" + r.path), []).append(r)
            real = []
            linked = 0
            for _, items in by_ino.items():
                if len(items) > 1:
                    linked += len(items) - 1
                real.append(items[0])
            if len(real) < 2:
                continue
            real.sort(key=lambda x: (-x.mtime, len(x.path), x.path))
            groups.append({
                "key": key,
                "size": real[0].size,
                "files": real,
                "hardlink_skipped": linked,
                "kind": real[0].kind,
                "danger": all(x.danger for x in real),
                "zero": real[0].size == 0,
                "reclaim": real[0].size * (len(real) - 1),
            })
        groups.sort(key=lambda g: -g["size"])
        return groups

    def _pool(self, items, worker, n):
        if not items:
            return
        total = len(items)
        done = [0]
        dl = threading.Lock()
        n = max(1, int(n))

        def run(it):
            if self._stop.is_set():
                return
            worker(it)
            with dl:
                done[0] += 1
                d = done[0]
            if d % 50 == 0 or d == total:
                self._set(done=d, total=total)

        threads = []
        chunk = (total + n - 1) // n
        for i in range(0, total, chunk):
            part = items[i:i + chunk]
            t = threading.Thread(target=lambda p=part: [run(x) for x in p])
            t.daemon = True
            t.start()
            threads.append(t)
        for t in threads:
            t.join()

    def _fill_sample(self, r):
        r.sample = sample_hash(r.path, r.size)
        if r.sample is None:
            r.bad = True

    def _fill_full(self, r):
        r.full = full_hash(r.path, r.size) or ""

    # ------------------------------------------------------------ 目录装饰

    def _decorate_dirs(self, raw_groups):
        """给目录组挂上程序身份、递归文件数等展示信息。"""
        out = []
        for g in raw_groups:
            dirs = []
            for b in g["dirs"]:
                pi = self.progs.get(b.path.lower())
                try:
                    mt = os.path.getmtime(long_path(b.path))
                except OSError:
                    mt = 0
                dirs.append({
                    "path": b.path,
                    "files": b.nfiles,
                    "size": b.total,
                    "mtime": mt,
                    "is_prog": bool(pi and not pi.is_pkg),
                    "is_pkg": bool(pi and pi.is_pkg),
                    "prog": pi.name if pi else "",
                    "company": pi.company if pi else "",
                    "version": pi.version if pi else "",
                    "danger": is_danger(b.path) or is_drive_root(b.path),
                })
            prog_names = sorted({d["prog"] for d in dirs if d["prog"]})
            out.append({
                "sig": g["sig"],
                "dirs": dirs,
                "size": g["size"],
                "files": g["files"],
                "copies": g["copies"],
                "covered": g.get("covered", 0),
                "reclaim": g["reclaim"],
                "prog": prog_names[0] if len(prog_names) == 1 else "",
                "is_prog": any(d["is_prog"] for d in dirs),
                "is_pkg": any(d["is_pkg"] for d in dirs),
                "danger": any(d["danger"] for d in dirs),
            })
        return out

    # ------------------------------------------------------------ 程序聚类

    def _mark_in_program(self, res):
        """标记位于某个程序目录内部的重复项（删了会让程序起不来）。"""
        if not self.progs:
            return
        from .util import norm_key as _nk
        prog = {}
        for d, pi in self.progs.items():
            if pi.is_pkg:
                continue
            prog[_nk(d)] = pi.name

        def find(path):
            p = _nk(os.path.dirname(path))
            while len(p) > 3:
                if p in prog:
                    return prog[p]
                i = p.rfind("\\")
                if i <= 2:
                    break
                p = p[:i]
            return None

        for g in res.file_groups:
            name = None
            for f in g["files"]:
                name = find(f.path)
                if name:
                    break
            if name:
                g["in_prog"] = name
        for g in res.dir_groups:
            for d in g["dirs"]:
                name = find(os.path.join(d["path"], "x"))
                if name:
                    d["in_prog"] = name
                    g["in_prog"] = name
                    break

    def _group_programs(self, progs):
        buckets = {}
        for d, pi in progs.items():
            if pi.is_pkg:
                continue
            if not (pi.product or pi.company):
                continue
            b = self.index.bags.get(pi.dir.lower())
            if b is not None:
                pi.files, pi.size = b.nfiles, b.total
            buckets.setdefault(pi.key, []).append(pi)

        groups = []
        for key, items in buckets.items():
            if len(items) < 2:
                continue
            # 目录签名相同 = 逐字节相同的整份程序
            sigs = {}
            for pi in items:
                b = self.index.bags.get(pi.dir.lower())
                if b is not None and b.sig2:
                    sigs.setdefault(b.sig2, []).append(pi)
            identical = [v for v in sigs.values() if len(v) > 1]
            versions = sorted({pi.version for pi in items if pi.version})
            reclaim = 0
            if identical:
                biggest = max(identical, key=len)
                reclaim = sum(pi.size for pi in biggest[1:])
            groups.append({
                "key": key,
                "name": items[0].name,
                "company": items[0].company,
                "items": [pi.to_dict() for pi in
                          sorted(items, key=lambda x: x.dir)],
                "copies": len(items),
                "versions": versions,
                "same_content": bool(identical),
                "identical_sets": [[p.dir for p in v] for v in identical],
                "reclaim": reclaim,
                "danger": any(is_danger(pi.dir) for pi in items),
            })
        groups.sort(key=lambda g: (-g["copies"], -len(g["items"])))
        return groups

    # ------------------------------------------------------------ 视频归集

    def _video_stage(self, res, recs, roots, opts):
        """阶段 4.7：视频归集（V0~V7）。

        整个阶段被 try/except 包住 —— 视频层任何异常都不允许影响 v2.0 三层
        结果，失败只写 stats.video_error（ARCH §8.2 降价原则 4）。
        `_persist` 一行不动：视频指纹由 VideoAnalyzer 自己按批落库。
        """
        opts = dict(opts or {})
        if not opts.get("enable"):
            res.video = {"groups": [], "stats": {}}
            res.reclaim_video = 0
            return
        try:
            from .videos import VideoAnalyzer      # 延迟导入，避免循环依赖
            cfg = {
                "group_limit": opts.get("group_limit"),
                "cmp_cap": opts.get("cmp_cap"),
                "cmp_seconds": opts.get("cmp_seconds"),
                "io_budget": opts.get("io_budget"),
                "min_size": opts.get("min_size"),
                "tail_scope": opts.get("tail_scope"),
                "use_cache": opts.get("use_cache", True),
                "workers": opts.get("workers", 1),
            }
            va = VideoAnalyzer(self.lib, self.log, cfg, self._stop, self._set)
            self._set(phase="video", message="视频归集分析…")
            res.video = va.run(recs, index=self.index,
                               dir_groups=res.dir_groups,
                               file_groups=res.file_groups, roots=roots)
            res.reclaim_video = int(
                (res.video.get("stats") or {}).get("reclaim_video") or 0)
            st = res.video.get("stats") or {}
            self.log("视频归集：%d 组 / 未完整 %d 份 / 读盘 %s，用时 %.1fs"
                     % (len(res.video.get("groups") or []),
                        st.get("video_incomplete", 0),
                        human_size(st.get("video_io_bytes", 0)),
                        st.get("video_seconds", 0)))
            # R3：含多个正片的夹（合集/剧集）是现实里的主要场景。
            # v2.2（S3）起口径变了：不再整夹排除，而是**夹内每个视频各自成为
            # 候选**，成组后按「只读提示」处理（可导出、不可一键清理）。
            n_multi = int(st.get("video_multi_main_folders") or 0)
            if n_multi:
                self.log("发现 %d 个含多个正片的文件夹（如合集/剧集）："
                         "夹内每个视频都已单独列为候选，成组的作只读提示"
                         "（可导出清单，不提供一键清理，请手动确认后自行处理）"
                         % n_multi)
            n_ro = int(st.get("video_readonly_groups") or 0)
            if n_ro:
                self.log("只读提示 %d 组 / %s（仅供参考，不计入「视频可回收」）"
                         % (n_ro, human_size(st.get("video_readonly_bytes") or 0)))
        except Exception as e:
            self.log("视频归集失败（不影响其它结果）：%s" % e)
            res.video = {"groups": [], "stats": {"video_error": str(e)}}
            res.reclaim_video = 0

    # ------------------------------------------------------------ 落库

    def _persist(self, recs):
        by_vol = {}
        for r in recs:
            if r.serial:
                by_vol.setdefault(r.serial, []).append(r)
        for serial, items in by_vol.items():
            present = set()
            for r in items:
                present.add(r.path)
                if r.bad and not r.sample:
                    continue
                self.lib.upsert(serial, r.path, r.name, r.ext, r.size,
                                r.mtime, r.inode, r.nlink, r.sample,
                                r.full, r.kind)
            try:
                self.lib.mark_missing(serial, present)
            except Exception:
                pass
        self.lib.commit()


def is_drive_root(p):
    s = (p or "")
    return len(s) <= 3 and s[1:3] in (":\\", ":/")
