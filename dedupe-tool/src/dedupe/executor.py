# -*- coding: utf-8 -*-
"""去重执行器。

两种用户可选的处置方式：
  1) keep_newest  —— 只留最新的一份，其余移入回收站（可恢复）
  2) backup_copy  —— 除了保留最新的一份，还在指定位置多留一个备份副本

安全设计（贯穿全程）：
  * 默认「只保留最新」按 mtime 判定，"最新"= 修改时间最新；
    若 mtime 相同，用 inode/路径做稳定排序，保证结果可复现。
  * 删除一律走 Windows 回收站（SHFileOperationW + FOF_ALLOWUNDO），
    不做永久删除。回收站 API 不可用时降级为"隔离区"（移动到 _quarantine 目录），
    绝不做 unlink 级永久抹除。
  * 每一步都写审计日志，可回溯。
"""
import ctypes
import ctypes.wintypes as wt
import os
import shutil
import time

from .hashing import full_hash
from .util import (DRIVE_READY, human_size, human_time, long_path,
                   safe_filename, strip_long)

# ---------------------------------------------------------------- 回收站

FO_DELETE = 3
FOF_ALLOWUNDO = 0x0040
FOF_NOCONFIRMATION = 0x0010
FOF_NOERRORUI = 0x0400
FOF_SILENT = 0x0004
FOF_NOCONFIRMMKDIR = 0x0200


class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", wt.HWND),
        ("wFunc", wt.UINT),
        ("pFrom", ctypes.c_wchar_p),
        ("pTo", ctypes.c_wchar_p),
        ("fFlags", wt.WORD),
        ("fAnyOperationsAborted", wt.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", ctypes.c_wchar_p),
    ]


def recycle_bin_available():
    if os.name != "nt":
        return False
    try:
        ctypes.windll.shell32.SHFileOperationW
        return True
    except Exception:
        return False


def send_to_recycle(paths, log=None):
    """把文件移入 Windows 回收站。返回 (成功数, 失败列表)。

    三个关键点（都是实测踩出来的）：
      1. 不能给 SHFileOperationW 传 \\\\?\\ 长路径前缀 —— 加了会返回
         rc=124（ERROR_SHARING_VIOLATION），文件根本进不了回收站。
         所以这里用普通路径，个别超长路径再降级到隔离区。
      2. 一次传多个路径时，只要有一个失败就整批返回非 0，导致其它
         本可删除的文件被误判为失败。所以先批量试，失败项再逐个重试。
      3. FOF_NOCONFIRMATION 在部分系统上会连带 FOF_NOERRORUI 一起出问题，
         批量阶段用最小 flag 组合最稳。
    """
    if not paths:
        return 0, []
    if not recycle_bin_available():
        return 0, [{"path": p, "error": "回收站不可用"} for p in paths]

    def _do(batch):
        """对一批路径执行回收站删除，返回 (rc, aborted)。"""
        buf = "\0".join(p.replace("/", "\\") for p in batch) + "\0\0"
        op = SHFILEOPSTRUCTW()
        op.wFunc = FO_DELETE
        op.pFrom = ctypes.c_wchar_p(buf)
        op.fFlags = FOF_ALLOWUNDO | FOF_NOERRORUI | FOF_SILENT | \
            FOF_NOCONFIRMMKDIR
        try:
            rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
            return rc, bool(op.fAnyOperationsAborted)
        except Exception as e:
            return -1, str(e)

    ok = 0
    failed = []
    CHUNK = 40
    for i in range(0, len(paths), CHUNK):
        part = paths[i:i + CHUNK]
        rc, aborted = _do(part)
        if rc == 0 and not aborted:
            ok += len(part)
            if log:
                for p in part:
                    log("已移入回收站: %s" % p)
            continue
        # 批量失败 -> 逐个重试，隔离个别坏文件
        for p in part:
            rc1, aborted1 = _do([p])
            if rc1 == 0 and not aborted1:
                ok += 1
                if log:
                    log("已移入回收站: %s" % p)
            else:
                failed.append({"path": p,
                               "error": "SHFileOperationW rc=%s" % rc1})
    return ok, failed


# ---------------------------------------------------------------- 隔离区

class Quarantine(object):
    """回收站不可用时的兜底：移动到隔离目录（不删除数据）。"""

    def __init__(self, root):
        self.root = os.path.abspath(root)
        os.makedirs(self.root, exist_ok=True)

    def put(self, path):
        """移入隔离区。目标已存在时自动改名，绝不覆盖已有文件。"""
        rel = path.lstrip("\\/").replace(":", "_")
        # 150 而不是 200：隔离区本身路径已经很长，再叠 200 字符很容易顶到
        # MAX_PATH，导致 move 失败、文件既没删也没进隔离区。
        rel = safe_filename(rel, 150)
        dest = os.path.join(self.root, rel)
        try:
            os.makedirs(long_path(os.path.dirname(dest)), exist_ok=True)
            if os.path.exists(long_path(dest)):
                base, ext = os.path.splitext(dest)
                n = 1
                while os.path.exists(long_path("%s_%d%s" % (base, n, ext))):
                    n += 1
                dest = "%s_%d%s" % (base, n, ext)
            shutil.move(long_path(path), long_path(dest))
            return dest
        except Exception as e:
            return {"error": str(e)}


# ---------------------------------------------------------------- 逐字节复核

# 快速校验模式下，指纹只是"头尾 + 12 个采样点"的哈希：两个同大小、采样点
# 恰好一样（批量转码、同片源不同剪辑）的视频会被判成重复。删之前必须把
# 真正要删的字节比一遍，这是"绝不误删"的最后一层。
_BV_CHUNK = 4 << 20


def _is_full_sha(h):
    """是不是 64 位十六进制的全量 SHA256（只有这种指纹可以无条件信任）。"""
    if not h or len(h) != 64:
        return False
    return all(c in "0123456789abcdef" for c in h.lower())


def _hash_of_file(f):
    """取组内文件记录的指纹（FileRec 与跨盘 dict 两种形态）。"""
    if isinstance(f, dict):
        return f.get("full") or f.get("full_hash") or \
            f.get("sample") or f.get("sample_hash") or ""
    return getattr(f, "full", None) or getattr(f, "sample", None) or ""


def same_content(a, b):
    """逐块比较两个文件是否逐字节相同。不同则尽早返回 False。

    只用于"即将删除 vs 保留方"这一对，且由界面开关控制，所以顺序读两块
    的效率差异可以接受；比全量 SHA256 好的地方是一发现差异立刻停。
    """
    la, lb = long_path(a), long_path(b)
    try:
        if os.path.getsize(la) != os.path.getsize(lb):
            return False
        with open(la, "rb") as fa, open(lb, "rb") as fb:
            while True:
                x = fa.read(_BV_CHUNK)
                y = fb.read(_BV_CHUNK)
                if x != y:
                    return False
                if not x:
                    return True
    except OSError:
        return False


# ---------------------------------------------------------------- 空目录清理

def cleanup_empty_dirs(start_dirs, stop_at=None, dry_run=False, log=None,
                       limit=20000):
    """自底向上删除空目录，直到遇到非空目录或走到 stop_at（扫描根）为止。

    为什么不干脆 os.walk 整盘扫一遍：用户目录里很多"本来就应该空"的目录
    （挂载点、待用目录），全盘清会把它们一起清掉。这里只清理"因为这次删
    文件才变空"的那条链路，范围可控。

    参数：
      start_dirs  被删文件原来所在的目录（会向上递归）
      stop_at     递归的边界，一般是扫描根；到了这一层就不再往上删
    """
    stops = []
    for s in (stop_at or []):
        if s:
            stops.append(os.path.normcase(os.path.normpath(s)).rstrip("\\"))

    def _at_stop(d):
        """到这里就停 —— 扫描根本身不删，也不再往它上面走。"""
        n = os.path.normcase(os.path.normpath(d)).rstrip("\\")
        return n in stops

    removed = []
    seen = set()
    pending = set()           # dry_run 时"已判定会删掉"的目录，用来判断上级是否变空
    for d in start_dirs:
        # 保留原始大小写：normcase 出来的全小写路径虽然能用，但日志里
        # "c:\存储测试区\..." 看着像另一个地方，排查时容易犯迷糊。
        cur = os.path.normpath(d)
        while cur and os.path.normcase(cur) not in seen:
            seen.add(os.path.normcase(cur))
            if _at_stop(cur):
                break
            if len(cur.rstrip("\\")) <= 2:
                break         # 盘根，到此为止
            try:
                if dry_run:
                    left = set(os.path.join(cur, e)
                               for e in os.listdir(long_path(cur)))
                    if left - pending:
                        break
                    removed.append(cur)
                    pending.add(cur)
                else:
                    # 深目录必须走 \\?\，否则 rmdir 恒失败、空壳一直留着
                    os.rmdir(long_path(cur))  # 非空时抛 OSError，正好用来终止
                    removed.append(cur)
                    if log:
                        log("已删除空文件夹: %s" % cur)
            except OSError:
                break
            parent = os.path.dirname(cur)
            if not parent or parent == cur:
                break
            cur = parent
    return removed


# ---------------------------------------------------------------- 执行器

def _path_of(f):
    return f["path"] if isinstance(f, dict) else f.path


def _mtime_of(f):
    v = f["mtime"] if isinstance(f, dict) else f.mtime
    return v or 0


def _size_of(f):
    return f["size"] if isinstance(f, dict) else f.size


def _norm_path(p):
    """统一成 Windows 规范形式，用于路径比较。

    界面传回来的路径可能用 / 分隔，扫描器给的是 \\，直接比较会"看着一样
    却不相等"，导致手工选的 keeper 被悄悄忽略。
    """
    return os.path.normcase(os.path.normpath(str(p).replace("/", "\\")))


class Executor(object):
    """按策略执行去重。"""

    def __init__(self, library, quarantine_root=None, log=None):
        self.lib = library
        self.log = log or (lambda *a, **k: None)
        self.quarantine = Quarantine(quarantine_root) if quarantine_root else None

    def _mark_gone(self, paths):
        """把已经离开原位置的文件在指纹库里标成 missing。

        ★ v2.0.11：这一步以前完全没有。删了文件库里还是 missing=0，
          跨盘匹配就把它当成"仍然存在的副本"再列出来一遍——界面上份数、
          可回收空间都是虚的，点「位置」还会提示文件不存在。
        """
        paths = [p for p in (paths or ()) if p]
        if not paths:
            return 0
        try:
            n = self.lib.mark_missing_paths(paths)
            if n:
                self.log("指纹库已标记 %d 条记录为「已移走」" % n)
            return n
        except Exception as e:
            self.log("更新指纹库失败（不影响删除结果）：%s" % e)
            return 0

    def _pick_keeper(self, group, mode="keep_newest", keeper_path=None):
        """选出要保留的那一份。

        兼容两种输入：FileRec 对象（扫描器直出）与 dict（跨盘匹配结果）。
        界面上一旦手工点过「保留这一份」，就以界面的选择为准；没点过才按
        "mtime 最新 -> 路径最短 -> 路径序"自动挑，保证结果可复现。

        ★ v2.0.1 关键修复：只在"此刻真的读得到"的文件里挑。
          跨盘组里混着历史库记录，盘没插上时路径照样存在（missing=0 只表示
          "上次扫描时还在"，不表示"现在在"）。以前纯按 mtime 排序，会挑中
          D 盘那条读不到的记录当保留方，然后把 E 盘**唯一能读到的**副本送进
          回收站 —— 用户以为留了一份，实际留了个打不开的路径。
        """
        files = list(group["files"])
        if keeper_path:
            want = _norm_path(keeper_path)
            for f in files:
                if _norm_path(_path_of(f)) == want and os.path.isfile(
                        long_path(_path_of(f))):
                    return f
        alive = [f for f in files if os.path.isfile(long_path(_path_of(f)))]
        pool = alive or files          # 全组都读不到时才退回原逻辑
        # mtime 最新优先；相同则路径短者优先（更可能是原始存放处），再按路径序
        pool.sort(key=lambda f: (-_mtime_of(f), len(_path_of(f)),
                                 _path_of(f)))
        return pool[0]

    def execute_group(self, group, mode="keep_newest", backup_dir=None,
                      dry_run=False, keeper_path=None, byte_verify=False):
        """处理一个重复组。

        mode:
          keep_newest  —— 保留最新一份，其余进回收站
          backup_copy  —— 保留最新一份 + 在 backup_dir 留一份备份副本，
                          其余进回收站
        keeper_path: 界面上手工指定的"要保留的那一份"，给了就优先用它。
        byte_verify: 删之前把待删文件与保留方逐字节比一遍。快速校验模式下
                     指纹只覆盖 1.5MB 采样点，这一步才是"绝不误删"的保障。
        返回处置明细。
        """
        files = group["files"]
        keeper_path_arg = keeper_path          # 界面传来的原始选择，下面会被覆盖
        keeper = self._pick_keeper(group, mode, keeper_path)
        keeper_path = _path_of(keeper)
        # ★ 两道硬闸门（v2.0.1）：保留方读不到就一组都不动。
        #   1) 用户手工选的保留方不在（盘拔了 / 路径变了）——不能偷偷换成别的，
        #      否则删掉的是用户没打算删的那份。
        #   2) 自动挑出来的保留方也不在 —— 说明这组此刻一个副本都读不到，
        #      再删下去就是纯丢数据。
        if keeper_path and not dry_run:
            # ★ v2.0.19：这里原来用普通路径判断，>260 字符的保留方恒为 False，
            #   于是"你选的保留方读不到"被误报、整组跳过 —— 用户会以为工具坏了。
            if keeper_path_arg and _norm_path(keeper_path_arg) != \
                    _norm_path(keeper_path) and not os.path.isfile(
                        long_path(keeper_path_arg)):
                return {"ok": False, "actions": [], "reclaimed": 0,
                        "error": "你选的保留方现在读不到（盘没插上？），本组已跳过：%s"
                                 % keeper_path_arg}
            if not os.path.isfile(long_path(keeper_path)):
                return {"ok": False, "actions": [], "reclaimed": 0,
                        "error": "本组没有一份副本读得到，已跳过（可能整组都在未插上的盘上）"}
        # 用规范化路径比较：否则 "/" 与 "\\" 的区别会让 keeper 同时进 others，
        # 把要保留的那份也送进回收站。
        keep_norm = _norm_path(keeper_path)
        others = [f for f in files if _norm_path(_path_of(f)) != keep_norm]
        key = group.get("key", "")
        actions = []
        reclaimed = 0
        gone = []                  # 成功离开原位置的文件，最后统一标 missing

        # ★ 逐字节复核开关：组内指纹只要有一个不是全量 SHA256（快速校验的
        #   "~" 采样值），就说明"相同"这个结论只覆盖了 1.5MB 采样点。删之前
        #   把保留方与每个待删文件逐字节比一遍，才敢动回收站。
        need_bv = byte_verify and not dry_run and bool(others) and not all(
            _is_full_sha(_hash_of_file(f)) for f in files)
        keeper_sha = None
        if need_bv:
            keeper_sha = full_hash(keeper_path)
            if not keeper_sha:
                return {"ok": False, "actions": [], "reclaimed": 0,
                        "error": "无法读取保留方做删除前复核，本组已跳过：%s"
                                 % keeper_path}
            self.log("逐字节复核：%s 与 %d 个副本比对" % (keeper_path, len(others)))

        if mode == "backup_copy":
            if not backup_dir:
                return {"ok": False, "error": "未指定备份目录"}
            # 备份副本从"其余"里挑一份（取最新的那份作为备份源）
            others_sorted = sorted(
                others, key=lambda f: (-_mtime_of(f), _path_of(f)))
            if not others_sorted:
                return {"ok": False, "error": "没有可备份的副本"}
            src = others_sorted[0]
            others = others_sorted[1:]
            try:
                dest = self._backup_copy(src, backup_dir, keeper, dry_run)
                actions.append({
                    "action": "backup", "src": _path_of(src), "dst": dest,
                    "size": _size_of(src),
                    "result": "ok" if not dry_run else "dry",
                })
                reclaimed += _size_of(src)
                if not dry_run:
                    gone.append(_path_of(src))      # 已被移动到备份目录
            except Exception as e:
                actions.append({"action": "backup", "src": _path_of(src),
                                "dst": "", "size": _size_of(src),
                                "result": "error", "detail": str(e)})

        for f in others:
            src = _path_of(f)
            size = _size_of(f)
            if dry_run:
                actions.append({"action": "delete", "src": src,
                                "dst": "", "size": size, "result": "dry"})
                reclaimed += size
                continue
            # 已经不在了（上一轮处理过、或被别的程序移走）：跳过而不是报错，
            # 免得界面上一句 [WinError 2] 把人吓一跳。
            #
            # ★ v2.0.18：这里以前不区分"盘没插"和"文件真没了"，一律标
            #   missing。移动硬盘拔掉时执行去重，整块盘的历史记录会被打成
            #   "已移走"，插回来之前跨盘比对全都看不到它们（用户以为没重复）。
            #   另外 os.path.exists 走普通路径，>260 字符的文件恒为 False ——
            #   深层目录的副本也会被误标。两处一起修。
            if not os.path.exists(long_path(src)):
                ready = DRIVE_READY.ready(src)
                actions.append({
                    "action": "delete", "src": src, "dst": "",
                    "size": size, "result": "skip",
                    "detail": ("文件已不存在（可能已处理过）" if ready
                               else "这块盘当前没插上，已跳过")})
                if ready:
                    # 盘插着、文件确实没了 → 真幽灵记录，标掉
                    gone.append(src)
                continue
            # ★ 逐字节复核：快速校验模式下的"重复"只是采样一致，
            #   这里逐个比对真正的字节。不一致 = 扫描判错了，保留它。
            if need_bv:
                src_sha = full_hash(src)
                if src_sha != keeper_sha:
                    actions.append({
                        "action": "delete", "src": src, "dst": "",
                        "size": size, "result": "skip",
                        "detail": "删除前逐字节复核：内容与保留方并不相同，已跳过"})
                    self.lib.log_action("delete_skip", src, keeper_path, size,
                                        key, "skip", "逐字节复核不一致")
                    continue
            ok, failed = send_to_recycle([src], log=self.log)
            if ok:
                actions.append({"action": "delete", "src": src,
                                "dst": "回收站", "size": size, "result": "ok"})
                reclaimed += size
                gone.append(src)
                self.lib.log_action("delete", src, "回收站", size, key, "ok")
            else:
                # 降级到隔离区：宁可多占空间，也绝不永久删除用户数据
                res = None
                if self.quarantine:
                    res = self.quarantine.put(src)
                if isinstance(res, dict) and "error" in res:
                    actions.append({"action": "delete", "src": src,
                                    "dst": "", "size": size,
                                    "result": "error", "detail": res["error"]})
                    self.lib.log_action("delete", src, "", size,
                                        key, "error", res["error"])
                else:
                    actions.append({"action": "quarantine", "src": src,
                                    "dst": res, "size": size,
                                    "result": "ok"})
                    gone.append(src)
                    self.lib.log_action("quarantine", src, res, size,
                                        key, "ok")
        if gone:
            self._mark_gone(gone)
        return {"ok": True, "keeper": keeper_path, "actions": actions,
                "reclaimed": reclaimed, "gone": gone}

    # ------------------------------------------------------------ 整目录处理
    def inspect_folder(self, drop):
        """列出待删目录里的文件，区分"媒体文件"和"夹带的其它文件"。

        库只登记了视频和图片；目录里可能还躺着 .srt 字幕、.pdf、.nfo 之类。
        整目录删会连它们一起送进回收站，所以删之前必须如实告诉用户。
        """
        from .folders import scan_dir_files, JUNK_EXT
        from .scanner import ALL_EXT
        files, truncated = scan_dir_files(drop)
        media, junk, others = [], [], []
        for p in files:
            ext = os.path.splitext(p)[1].lower()
            if ext in ALL_EXT:
                media.append(p)
            elif ext in JUNK_EXT:
                junk.append(p)
            else:
                others.append(p)
        return {"media": media, "junk": junk, "others": others,
                "truncated": truncated}

    def delete_folder(self, group, dry_run=False, force=False,
                      byte_verify=False):
        """把整个目录送进回收站（连里面的文件和子目录一起，不留空壳）。

        拒绝执行的情况：
          * drop 不存在 / 不是目录 / 为空
          * drop 与 keep 是同一个目录或互为父子
          * 目录里夹着非媒体文件（除非显式 force）
          * 保留方按指纹库复核时缺文件（一律拒绝，force 不放行）
          * byte_verify=True 且逐字节复核发现保留方没有同样的字节
        """
        drop = str(group.get("drop") or "").rstrip("\\/")
        keep = str(group.get("keep") or "").rstrip("\\/")
        # 盘根永远不能当删除目标：rstrip 之后 "E:\\" 会变成 "E:"，
        # os.path.isdir("E:") 仍然为真，再交给 SHFileOperationW 就是在删
        # "E 盘的当前目录"。这层判断在生成建议时也做了，这里是最后一道兜底。
        if not drop or (len(drop) == 2 and drop[1] == ":"):
            return {"ok": False, "error": "拒绝删除盘根", "drop": drop}
        if not os.path.isdir(long_path(drop)):
            return {"ok": False, "error": "目录不存在，可能已经处理过",
                    "drop": drop}
        if keep:
            nd, nk = _norm_path(drop), _norm_path(keep)
            if nd == nk or nd.startswith(nk + "\\") or nk.startswith(nd + "\\"):
                return {"ok": False, "error": "删除目标与保留目录重叠，已拒绝",
                        "drop": drop, "keep": keep}
            # ★ 保留方目录此刻不在（盘没插上）就没法确认"另一份真的还在"，
            #   删掉 drop 可能就是这个文件的最后一份。
            if not os.path.isdir(long_path(keep)) and not dry_run:
                return {"ok": False, "drop": drop, "keep": keep,
                        "error": "保留目录当前读不到（盘没插上？），已跳过"}
        info = self.inspect_folder(drop)
        n_files = len(info["media"]) + len(info["junk"]) + len(info["others"])
        if n_files == 0:
            return {"ok": False, "error": "目录是空的", "drop": drop}
        # ★ v2.0.19：scan_dir_files 到 20 万个文件就截断（truncated=True）。
        #   以前这个标志读了不用 —— 前 20 万个恰好都是视频、夹带的字幕/文档
        #   排在后面，就会被判成"没有夹带"直接整目录删掉。核对不完整就不删。
        if info.get("truncated") and not force:
            return {"ok": False, "drop": drop, "keep": keep,
                    "truncated": True, "blocker_count": -1,
                    "error": "这个目录的文件超过 20 万个，删前核对没能做完整"
                             "（后面可能还有字幕/文档）。已暂停；确认无误可"
                             "勾选「仍然删除」"}
        if info.get("truncated"):
            self.log("⚠ 目录文件数超过 20 万，核对不完整，按你的确认继续")
        if info["others"] and not force:
            sample = info["others"][:5]
            return {"ok": False, "drop": drop, "keep": keep,
                    "error": "目录里还有 %d 个非媒体文件（如字幕/文档），"
                             "整体删除会一并删掉，已暂停" % len(info["others"]),
                    "blockers": sample, "blocker_count": len(info["others"])}
        size = 0
        for p in info["media"] + info["junk"] + info["others"]:
            try:
                size += os.path.getsize(long_path(p))
            except OSError:
                pass
        # ★ 删除前按指纹库复核一次「保留方里真的还有这些文件」。
        #   整目录建议来自扫描那一刻的结论，但用户完全可能在那之后动过保留方
        #   （删了几个、移到别处、或那块盘没插）。只信旧结论就删掉 drop，
        #   等于把数据的最后一份也送走。核对用 (大小, 采样哈希) 多重集，
        #   与扫描分组的判据一致；发现缺文件就暂停，绝不静默继续。
        vok, vmissing, vnote = (True, [], "")
        if keep:
            try:
                vok, vmissing, vnote = self.lib.verify_contained(drop, keep)
            except Exception as e:
                vok, vmissing, vnote = (False, [], "复核出错：%s" % e)
        if not vok and not dry_run:
            # ★ 复核不通过一律不放行：force 是"夹带字幕/文档也照删"的确认，
            #   和"保留方里到底还有没有这些文件"是两回事。保留方缺文件时继续
            #   删 drop，等于把数据的最后一份也送走 —— 这条路径必须堵死。
            return {"ok": False, "drop": drop, "keep": keep,
                    "blockers": vmissing, "blocker_count": len(vmissing),
                    "error": "删除前复核没通过：%s。已暂停，请先确认保留方"
                             "完整（或重新扫描）再处理" % vnote}
        elif vnote:
            self.log(vnote)
        if dry_run:
            return {"ok": True, "dry": True, "drop": drop, "keep": keep,
                    "files": n_files, "bytes": size,
                    "verify_ok": vok, "verify_note": vnote,
                    "media": len(info["media"]), "junk": len(info["junk"]),
                    "others": len(info["others"])}

        # ★ 逐字节复核（快速校验模式下的最后一道保险）：指纹库只证明
        #   "采样点一致"，这里把 drop 的每个媒体文件在保留方子树里找到
        #   逐字节相同的一份。找不到就暂停 —— 宁可这一条不删。
        if byte_verify and keep:
            bv_ok, bv_bad, bv_checked = self._byte_verify_contained(
                info["media"], keep)
            if not bv_ok:
                return {"ok": False, "drop": drop, "keep": keep,
                        "blockers": bv_bad[:20],
                        "blocker_count": len(bv_bad),
                        "error": "逐字节复核没通过：%d 个文件在保留方里找不到"
                                 "一模一样的副本（已核对 %d 个）。已暂停"
                                 % (len(bv_bad), bv_checked)}
            self.log("逐字节复核通过：%d 个文件与保留方完全一致" % bv_checked)

        # ★ v2.0.19：SHFileOperationW 在"整目录太大、放不进回收站"时会弹一个
        #   模态框问是否永久删除（FOF_ALLOWUNDO 只对放得进的生效）。这时 HTTP
        #   请求会一直挂着，用户点了「是」就是永久删除 —— 和"绝不永久删除"的
        #   承诺相反。大目录先明确提示，别让人在弹窗上盲点。
        if size >= 50 * (1 << 30):
            self.log("⚠ 该目录 %.0f GB，可能超出回收站配额；若系统弹窗问"
                     "「是否永久删除」，请选「否」" % (size / float(1 << 30)))
        ok, failed = send_to_recycle([drop], log=self.log)
        if ok:
            self.lib.log_action("delete_dir", drop, "回收站", size,
                                group.get("key", ""), "ok")
            # 整个目录进回收站了：库里这些文件的记录必须一起标成 missing，
            # 否则它们下次还会以"历史副本"的身份出现在重复组里。
            try:
                self.lib.mark_missing_under(drop)
            except Exception as e:
                self.log("更新指纹库失败（不影响删除结果）：%s" % e)
            return {"ok": True, "drop": drop, "keep": keep, "files": n_files,
                    "bytes": size, "media": len(info["media"]),
                    "junk": len(info["junk"]), "others": len(info["others"])}
        err = failed[0]["error"] if failed else "未知错误"
        # ★ v2.0.19：删目录是"边删边失败"的 —— 树里有个文件被占用/权限不足，
        #   SHFileOperationW 删掉前面一批后返回非 0，目录已经不完整了。
        #   以前一律当"失败"：库里那批已经进了回收站的记录还挂着 missing=0，
        #   下次跨盘匹配又当真实副本捡回来；界面上也写"失败"，用户以为没删。
        #   现在按磁盘实况判定：整个没了=成功；少了一部分=部分成功并标库。
        all_paths = info["media"] + info["junk"] + info["others"]
        if not os.path.isdir(long_path(drop)):
            self.log("回收站接口报错，但目录实际已经不在了，按成功处理")
            self.lib.log_action("delete_dir", drop, "回收站", size,
                                group.get("key", ""), "ok")
            try:
                self.lib.mark_missing_under(drop)
            except Exception as e:
                self.log("更新指纹库失败（不影响删除结果）：%s" % e)
            return {"ok": True, "drop": drop, "keep": keep, "files": n_files,
                    "bytes": size, "media": len(info["media"]),
                    "junk": len(info["junk"]), "others": len(info["others"])}
        left, left_trunc = self._rescan_left(drop)
        gone_now = []
        if left is not None and not left_trunc:
            gone_now = [p for p in all_paths
                        if os.path.normcase(os.path.normpath(p)) not in left]
        if gone_now:
            try:
                self.lib.mark_missing_paths(gone_now)
            except Exception as e:
                self.log("更新指纹库失败（不影响删除结果）：%s" % e)
            self.lib.log_action("delete_dir", drop, "", size,
                                group.get("key", ""), "partial", err)
            return {"ok": False, "partial": True, "drop": drop, "keep": keep,
                    "error": "只删掉了一部分（%d/%d 个文件已进回收站），"
                             "剩余的可能被别的程序占用：%s"
                             % (len(gone_now), len(all_paths), err),
                    "deleted": len(gone_now),
                    "remain": len(all_paths) - len(gone_now),
                    "hint": "关掉正在使用这些文件的程序后重试；"
                            "已删掉的部分已在指纹库里标为「已移走」"}
        self.lib.log_action("delete_dir", drop, "", size,
                            group.get("key", ""), "error", err)
        return {"ok": False, "drop": drop, "keep": keep, "error": err,
                "hint": "如果目录太大放不进回收站，可以先清理回收站或"
                        "手动确认后删除"}

    def _rescan_left(self, drop):
        """失败后重新列一遍目录，返回 (仍存在的文件集合, 是否又截断)。"""
        try:
            from .folders import scan_dir_files
            files, truncated = scan_dir_files(drop)
            return (set(os.path.normcase(os.path.normpath(p)) for p in files),
                    truncated)
        except Exception:
            return None, False

    def _byte_verify_contained(self, drop_files, keep, limit=20000):
        """逐字节复核：drop 里每个文件在 keep 子树里都有完全一样的一份。

        按大小分桶再比对，同大小的候选才读；一发现差异立刻放弃该候选。
        返回 (ok, 找不到的文件列表, 已核对个数)。

        ★ 为什么整目录删除也要这一步：快速校验把 1.5MB 采样相同的两个视频
          判成重复，如果保留方里其实没有那段不同的内容，删掉 drop 就是
          丢数据。代价是读 drop + 部分 keep 的字节，由界面开关控制。
        """
        buckets = {}
        try:
            for dirpath, _dirnames, filenames in os.walk(long_path(keep)):
                for fn in filenames:
                    p = strip_long(os.path.join(dirpath, fn))
                    try:
                        sz = os.path.getsize(long_path(p))
                    except OSError:
                        continue
                    buckets.setdefault(sz, []).append(p)
        except OSError:
            return (False, list(drop_files)[:20], 0)
        bad = []
        checked = 0
        for p in drop_files:
            try:
                sz = os.path.getsize(long_path(p))
            except OSError:
                bad.append(p)
                continue
            hit = False
            for cand in buckets.get(sz, ()):
                if same_content(p, cand):
                    hit = True
                    break
            if not hit:
                bad.append(p)
            checked += 1
            if checked >= limit:
                break
        return (not bad, bad, checked)

    def execute_folders(self, groups, dry_run=False, progress=None,
                        force=False, byte_verify=False):
        """批量处理整目录重复。逐个独立执行，一个失败不影响其余。

        force: 用户已确认"夹带非媒体文件也照删"。以前这个参数从界面一路读到
        server，却漏了往 delete_folder 传，导致含字幕/文档的目录永远删不掉，
        界面上点了"仍然删除"也没反应。
        """
        results = []
        total_bytes = 0
        done = 0
        for g in groups:
            try:
                r = self.delete_folder(g, dry_run=dry_run, force=force,
                                       byte_verify=byte_verify)
            except Exception as e:
                r = {"ok": False, "error": str(e), "drop": g.get("drop", "")}
            # 回传原始 key：界面据此精确移除卡片。以前前端用 "d:"+r.drop
            # 重建 key，一旦 drop 与生成建议时做过规范化就不一致，删成功
            # 了卡片却还在（刷新后又复活）。由服务端原样带回最稳。
            r["key"] = g.get("key", "")
            results.append(r)
            if r.get("ok"):
                total_bytes += r.get("bytes", 0)
            done += 1
            if progress:
                progress(done, len(groups))
        return {"results": results, "bytes": total_bytes,
                "folders": len(groups),
                "ok_count": sum(1 for r in results if r.get("ok"))}

    def _backup_copy(self, src, backup_dir, keeper, dry_run=False):
        """把一份副本**移动**到 backup_dir 下，按"盘符_原路径"结构存放。

        用移动而非复制：去重的意义就是释放空间。复制的话原目录仍有两份，
        空间一点没省，还多占一份备份盘。
        """
        src_path = _path_of(src)
        drive = src_path[:2] if len(src_path) >= 2 and src_path[1] == ":" else "X"
        # ★ 去掉盘符再拼目录：以前这里 rel 还把 "D:" 换成 "D_"，外面又拼一次
        #   drive，结果备份出来是 backup\D_\D_\... 多套一层（还会顶到 MAX_PATH）。
        rel = src_path[2:].lstrip("\\/") if len(src_path) >= 2 and \
            src_path[1] == ":" else src_path.lstrip("\\/")
        dest = os.path.join(os.path.abspath(backup_dir),
                            safe_filename(drive, 8), rel)
        dest = os.path.normpath(dest)
        if dry_run:
            return dest
        # 深路径必须走 \\?\：备份目录叠上原路径很容易超过 260 字符，
        # 普通 makedirs/exists 会直接报"路径不存在"，备份整个失败。
        os.makedirs(long_path(os.path.dirname(dest)), exist_ok=True)
        if os.path.exists(long_path(dest)):
            base, ext = os.path.splitext(dest)
            n = 1
            while os.path.exists(long_path("%s_%d%s" % (base, n, ext))):
                n += 1
            dest = "%s_%d%s" % (base, n, ext)
        # 跨盘移动：先复制再删除原件（shutil.move 跨盘时会自动这样做）
        shutil.move(long_path(src_path), long_path(dest))
        return dest

    def execute(self, groups, mode="keep_newest", backup_dir=None,
                dry_run=False, progress=None, keepers=None,
                clean_empty=False, roots=None, byte_verify=False):
        """批量执行。groups 为列表（每个含 key/size/files）。

        keepers: {组 key: 要保留的那份路径}，来自界面上的单选框。
        clean_empty: 删完文件后，把这些文件原来所在的空文件夹一并删掉
                     （向上递归，碰到扫描根或非空目录就停）。
        roots: 扫描根，作为 clean_empty 的递归边界。
        """
        total = 0
        done = 0
        results = []
        keepers = keepers or {}
        touched_dirs = []
        gone_all = []
        for i, g in enumerate(groups):
            try:
                # 界面的 key 带 s:/x: 前缀，服务端下发的组 key 是裸的。
                # ★ 两种前缀都要试：跨盘组（x:）漏掉的话，用户在跨盘组里
                #   手选的"保留这份"会被静默忽略，回落到 mtime 最新 —— 等于
                #   删掉他明确想留的那份。
                kp = None
                k0 = g.get("key", "")
                for cand in (k0, "s:" + k0, "x:" + k0):
                    if cand in keepers:
                        kp = keepers[cand]
                        break
                r = self.execute_group(g, mode=mode, backup_dir=backup_dir,
                                       dry_run=dry_run, keeper_path=kp,
                                       byte_verify=byte_verify)
            except Exception as e:
                r = {"ok": False, "error": str(e), "actions": []}
            # 和 execute_folders 一样带回原始 key：服务端据此在删除成功后
            # 把已处理组从 st.groups/st.cross_groups 摘掉，否则 loadResults
            # 重新拉 /api/results 时它们会"复活"并继续显示旧勾选。
            r["key"] = g.get("key", "")
            # 记下"这一次真的离开了原位置"的文件，服务端据此精准裁剪结果集
            # （不能只按组 key 摘：同一份文件可能同时出现在同盘组和跨盘组里，
            #  只摘一个 key 会留下一条指向已删文件的残影）
            for p in (r.get("gone") or ()):
                gone_all.append(p)
            results.append(r)
            if r.get("ok"):
                total += r.get("reclaimed", 0)
                for a in r.get("actions", []):
                    if a.get("result") in ("ok", "dry") and a.get("action") in (
                            "delete", "quarantine"):
                        d = os.path.dirname(a.get("src") or "")
                        if d:
                            touched_dirs.append(d)
            done += 1
            if progress:
                progress(done, len(groups))

        empty_removed = []
        if clean_empty and touched_dirs and not dry_run:
            # ★ 没有扫描根就不清空目录：cleanup_empty_dirs 会从被删文件所在
            #   目录一路向上删空目录，没有上界时能删到盘根，把"本来就该是空的"
            #   挂载点/待用目录一起清掉。宁可少做，不可误删。
            if not roots:
                self.log("未记录扫描根，跳过空目录清理（避免误删无关空目录）")
            else:
                try:
                    empty_removed = cleanup_empty_dirs(
                        touched_dirs, stop_at=roots, log=self.log)
                except Exception as e:
                    self.log("清理空文件夹失败：%s" % e)

        return {"results": results, "reclaimed": total,
                "groups": len(groups),
                "gone": gone_all,
                "empty_dirs_removed": len(empty_removed),
                "empty_dirs": empty_removed[:200]}
