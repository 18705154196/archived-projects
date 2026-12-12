# -*- coding: utf-8 -*-
"""目录扫描：把指定目录（或全盘）里的图片找出来，写成候选清单。

只读，绝不修改任何原文件。

性能要点（10-23 重写）：
1. 用 os.scandir 的 DirEntry 代替 os.walk + os.stat。
   Windows 上 DirEntry 的大小/时间/是否目录直接来自 FindFirstFile 的返回包，
   **不需要额外系统调用**；原实现每个文件多做一次 os.stat，
   全盘 45 万条目就是 45 万次多余调用。
2. 多个线程共享一个目录队列（线程处理完把子目录压回队列），
   天然工作窃取，负载自动均衡，不会出现"一个大目录卡住所有线程"。
3. 目录剪枝在入队前完成，不会进去再退出。
"""
import os
import csv
import string
import threading
from collections import deque

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tif", ".tiff",
             ".jfif", ".heic", ".avif", ".ico", ".psd", ".svg"}

# 系统/程序/缓存目录一律不进（这些地方没有用户的图，只会拖慢并污染结果）
SKIP_DIR_NAMES = {
    "windows", "windows.old", "$recycle.bin", "system volume information",
    "program files", "program files (x86)", "programdata", "appdata",
    "node_modules", "__pycache__", ".git", ".svn", "recovery", "perflogs",
    "msocache", "intel", "amd", "nvidia", "drivers", "temp", "tmp",
    "_backup", "backup", "cache", "caches", "logs", "crashpad", "crashdumps",
    "windowsapps", "microsoft", "common files", "installer", "softwaredistribution",
}

# 路径里出现这些片段就跳过（软件资源、我的项目内部产物）
EXCLUDE_SUBSTR = (
    "\\qq-video-collector\\", "\\image-sorter\\", "\\arcgis", "\\tencent\\qq\\qqapp\\",
    "\\cad2014\\", "\\crystaldiskinfo", "\\xnviewmp", "\\__macosx\\",
    "\\客户端本地数据目录\\emoji\\", "\\客户端本地数据目录\\onlinestatus\\", "\\客户端本地数据目录\\video\\",
    "\\qqguild\\客户端本地数据目录\\", "\\all users\\qq\\misc\\", "\\appwebcache\\",
    "\\tencent files\\[QQ号已脱敏]\\video\\", "\\tencent files\\[QQ号已脱敏]\\video\\",
)


def _drives():
    out = []
    for c in string.ascii_uppercase:
        d = f"{c}:\\"
        if os.path.exists(d):
            out.append(d)
    return out


def _source_of(path):
    """给每张图打一个来源标签，便于按来源筛选和统计。"""
    parts = path.replace("/", "\\").split("\\")
    if len(parts) >= 3:
        return "\\".join(parts[:3])
    return parts[0] if parts else "其他"


def _prune(name_low, cur_low, full_disk):
    """目录是否该跳过。name_low 是目录名小写，cur_low 是父路径小写。"""
    if name_low.startswith("$") or name_low in SKIP_DIR_NAMES:
        return True
    if full_disk:
        # 只看"父路径 + 目录名"这一截，避免把用户自己的路径误伤；
        # 补尾部反斜杠，因为排除串都以 \ 开头结尾（如 \客户端本地数据目录\emoji\）
        tail = cur_low + "\\" + name_low + "\\"
        for s in EXCLUDE_SUBSTR:
            if s in tail:
                return True
    return False


def _collect(roots, full_disk, nthreads, progress, stop_flag):
    """多线程遍历，返回 [(path, size, mtime, ext, source)]。"""
    queue = deque()
    for r in roots:
        r = os.path.abspath(r)
        if os.path.isdir(r):
            queue.append(r)

    out = []
    lock = threading.Lock()
    seen = set()
    counter = {"n": 0}
    done_flag = threading.Event()

    def worker():
        found = 0
        while not done_flag.is_set():
            if stop_flag is not None and stop_flag():
                done_flag.set()
                return
            with lock:
                if not queue:
                    return
                cur = queue.popleft()
            cur_low = cur.lower()
            with lock:
                key = os.path.normcase(cur)
                if key in seen:
                    continue
                seen.add(key)

            try:
                it = os.scandir(cur)
            except OSError:
                continue
            with it:
                for e in it:
                    try:
                        is_dir = e.is_dir(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_dir:
                        if not _prune(e.name.lower(), cur_low, full_disk):
                            with lock:
                                queue.append(e.path)
                        continue
                    ext = os.path.splitext(e.name)[1].lower()
                    if ext not in IMAGE_EXT:
                        continue
                    # DirEntry.stat 在 Windows 上直接复用 scandir 的结果，无额外 syscall
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if st.st_size == 0:
                        continue
                    found += 1
                    out.append((e.path, st.st_size, int(st.st_mtime), ext,
                                _source_of(cur)))

            if found >= 400:
                found = 0
                with lock:
                    counter["n"] += 400
                    n = counter["n"]
                if progress is not None:
                    progress(n, cur)

    threads = [threading.Thread(target=worker, daemon=True)
               for _ in range(max(1, nthreads))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def iter_images(roots, full_disk=False, progress=None, stop_flag=None, threads=None):
    """遍历目录，产出 (path, size, mtime, ext, source)。"""
    roots = list(_drives()) if full_disk else list(roots)
    if threads is None:
        # 扫描是 IO 密集，线程数给到核数即可；机械盘上再多也没用
        threads = min(8, max(2, (os.cpu_count() or 4)))
    rows = _collect(roots, full_disk, threads, progress, stop_flag)
    rows.sort(key=lambda r: r[0])
    for r in rows:
        yield r


def write_candidates(rows, out_csv):
    d = os.path.dirname(out_csv)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(out_csv, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["path", "size", "mtime", "ext", "source"])
        for r in rows:
            w.writerow(r)


def scan(roots, out_csv, full_disk=False, progress=None, stop_flag=None,
         threads=None):
    """扫描并落盘候选清单，返回张数。"""
    rows = list(iter_images(roots, full_disk=full_disk, progress=progress,
                            stop_flag=stop_flag, threads=threads))
    write_candidates(rows, out_csv)
    return len(rows)


def read_candidates(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8-sig") as f:
        return [(r["path"], int(r["size"]), int(r["mtime"]), r["ext"], r["source"])
                for r in csv.DictReader(f)]
