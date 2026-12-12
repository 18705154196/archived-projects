# -*- coding: utf-8 -*-
"""去重执行器：文件组 / 目录组 / 程序组 的处置。

安全设计（贯穿全程）：
  * 删除一律走 Windows 回收站（SHFileOperationW + FOF_ALLOWUNDO），不做永久删除。
  * 回收站 API 不可用时降级为"隔离区"（移动到 _quarantine），绝不 unlink。
  * 盘根、系统目录、扫描根本身一律拒绝处置。
  * 目录组按路径长度升序处理：删掉父目录后，子目录自然消失，不会重复删。
  * 每一步写审计日志，可回溯。
"""
import ctypes
import ctypes.wintypes as wt
import os
import shutil
import time

from .util import (human_size, is_remote_path, long_path, norm_key,
                   safe_filename)

FO_DELETE = 3
FOF_ALLOWUNDO = 0x0040
FOF_NOCONFIRMATION = 0x0010
FOF_NOERRORUI = 0x0400
FOF_SILENT = 0x0004
FOF_NOCONFIRMMKDIR = 0x0200
FOF_NO_UI = FOF_NOCONFIRMATION | FOF_NOERRORUI | FOF_SILENT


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
    """把文件/目录移入 Windows 回收站。返回 (成功数, 失败列表)。

    实测坑：SHFileOperationW 在部分情况下返回 2（ERROR_FILE_NOT_FOUND），
    但文件其实已经进了回收站（$RECYCLE.BIN 下能看到对应的 $I 记录）。
    所以判定以「文件是不是真的不在了」为准，返回码只用来记日志。
    """
    log = log or (lambda *a, **k: None)
    # v2.3：>260 字符的深路径 os.path.exists 会假阴性，导致"文件已移走"
    # 或根本没提交给回收站。统一走 long_path。
    paths = [os.path.abspath(p) for p in paths
             if p and os.path.exists(long_path(p))]
    if not paths:
        return 0, []
    if not recycle_bin_available():
        return 0, paths
    ok = 0
    failed = []
    for p in paths:
        if not os.path.exists(long_path(p)):
            continue
        try:
            # pFrom 必须是"双 \0 结尾的路径列表"。直接给 c_wchar_p 赋值会被
            # ctypes 截断到第一个 \0，必须显式造 buffer。
            s = p + "\x00"
            buf = ctypes.create_unicode_buffer(s, len(s) + 1)
            op = SHFILEOPSTRUCTW()
            op.hwnd = None
            op.wFunc = FO_DELETE
            op.pFrom = ctypes.cast(buf, ctypes.c_wchar_p)
            op.pTo = None
            op.fFlags = FOF_ALLOWUNDO | FOF_NO_UI
            res = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
            if not os.path.exists(long_path(p)):
                ok += 1
                if res != 0:
                    log("回收站：%s 已移入（API 返回 %d，以实际结果为准）"
                        % (p, res))
            else:
                failed.append(p)
                log("回收站失败：%s（返回 %d）" % (p, res))
        except Exception as e:
            failed.append(p)
            log("回收站异常：%s（%s）" % (p, e))
    return ok, failed


class Quarantine(object):
    """回收站不可用时的兜底隔离区。"""

    def __init__(self, root):
        self.root = root

    def put(self, path):
        try:
            stamp = time.strftime("%Y%m%d_%H%M%S")
            dest = os.path.join(self.root, stamp + "_" + safe_filename(
                os.path.basename(path.rstrip("\\"))))
            n = 1
            while os.path.exists(long_path(dest)):
                dest = os.path.join(self.root, "%s_%d_%s" % (
                    stamp, n, safe_filename(os.path.basename(
                        path.rstrip("\\")))))
                n += 1
            os.makedirs(self.root, exist_ok=True)
            shutil.move(long_path(path), long_path(dest))
            return dest
        except Exception as e:
            return {"error": str(e)}


# ---------------------------------------------------------------- 安全护栏

SYSTEM_GUARD = ("\\windows", "\\windows\\", "\\system32", "\\syswow64",
                "\\winsxs", "\\$recycle.bin",
                "\\system volume information", "\\recovery\\")


def _is_drive_root(p):
    s = os.path.abspath(p)
    return len(s) <= 3 and s[1:3] in (":\\", ":/")


def _has_bait(path):
    """目录里是否有 EDR 诱饵文件（!!! 前缀）。有就绝对不动这个目录。"""
    try:
        with os.scandir(long_path(path)) as it:
            for e in it:
                if e.name.startswith("!!!"):
                    return True
    except OSError:
        pass
    return False


def guard(path, roots=()):
    """处置前的硬性拦截。返回 (ok, 原因)。"""
    if not path:
        return False, "空路径"
    p = os.path.abspath(path)
    low = p.lower()
    if _is_drive_root(p):
        return False, "盘根目录不允许处置"
    if len(low) < 8:
        return False, "路径过短，疑似系统目录"
    for g in SYSTEM_GUARD:
        if g in low:
            return False, "系统目录不允许处置（%s）" % g.strip("\\")
    for r in roots:
        if norm_key(p) == norm_key(r):
            return False, "扫描根目录本身不允许处置"
    # v2.5：链接目录（junction/符号链接）绝不处置 —— 删它等于删被指向的
    # 真实数据。即使遍历已经不跟联接，历史库里仍可能留着联接路径的旧记录
    # （重算会带出来），这道是删除前的最后一道闸。
    try:
        rp = os.path.realpath(p)
        if os.path.normcase(rp) != os.path.normcase(p):
            return False, "这是链接目录（指向 %s），不参与处置" % rp
    except OSError:
        pass
    if os.path.isdir(long_path(p)) and _has_bait(p):
        return False, "目录内含终端防护诱饵文件，处置会触发安全告警"
    return True, ""


# ---------------------------------------------------------------- 执行

def _pick_keeper(items, key_path, key_mtime, mode):
    """从一组里选出要保留的那个。

    mode: shortest 保留路径最短（更像原始位置）
          newest   保留修改时间最新
          oldest   保留修改时间最早
          smart    智能（v2.6）：优先程序安装目录内、避开整理/输出/备份目录
                   —— 具体规则唯一实现在 util.pick_keeper，这里只做适配。
    """
    if mode == "smart":
        import os as _os
        from . import util as _u
        files = [{"path": key_path(x), "mtime": key_mtime(x),
                  "prog": getattr(x, "get", lambda *a: "")("prog", "")
                  if isinstance(x, dict) else getattr(x, "prog", "")}
                 for x in items]
        i = _u.pick_keeper(files, "keep_smart")
        return items[i] if i >= 0 else items[0]
    if mode == "newest":
        items.sort(key=lambda x: (-key_mtime(x), len(key_path(x))))
    elif mode == "oldest":
        items.sort(key=lambda x: (key_mtime(x), len(key_path(x))))
    else:
        items.sort(key=lambda x: (len(key_path(x)), key_path(x)))
    return items[0]


class Executor(object):
    def __init__(self, library, quarantine_root=None, log=None):
        self.lib = library
        self.log = log or (lambda *a, **k: None)
        self.quarantine = Quarantine(quarantine_root) if quarantine_root \
            else None

    # -------------------------------------------------------- 文件组

    def execute_file_group(self, group, mode="keep_newest", dry_run=False,
                           backup_dir=None, roots=()):
        files = list(group.get("files") or [])
        if len(files) < 2:
            return {"ok": False, "error": "组内文件不足 2 个"}

        def gp(f):
            return f["path"] if isinstance(f, dict) else f.path

        def gm(f):
            return f["mtime"] if isinstance(f, dict) else f.mtime

        def gs(f):
            return f["size"] if isinstance(f, dict) else f.size

        keep_mode = {"keep_newest": "newest",
                     "keep_oldest": "oldest",
                     "keep_smart": "smart"}.get(mode, "shortest")
        # v2.6：用户在界面上点过「保留这一份」就以用户为准；路径必须真在组里
        # （不信任前端，防止借改请求体把 keeper 指到组外 → 等于全删）。
        keep_path = group.get("keep_path") or ""
        if keep_path and any(gp(f) == keep_path for f in files):
            keeper = next(f for f in files if gp(f) == keep_path)
        else:
            keeper = _pick_keeper(files, gp, gm, keep_mode)
        keep_path = gp(keeper)
        others = [f for f in files if gp(f) != keep_path]

        actions = []
        reclaimed = 0
        for f in others:
            src = gp(f)
            size = gs(f)
            ok_g, why = guard(src, roots)
            if not ok_g:
                actions.append({"action": "delete", "src": src, "size": size,
                                "result": "blocked", "detail": why})
                continue
            if dry_run:
                actions.append({"action": "delete", "src": src, "size": size,
                                "result": "dry"})
                reclaimed += size
                continue
            n, failed = send_to_recycle([src], self.log)
            if n:
                actions.append({"action": "delete", "src": src, "size": size,
                                "result": "ok", "detail": "已移入回收站"})
                reclaimed += size
                self.lib.log_action("delete", src, "回收站", size,
                                    group.get("key", ""), "ok")
            else:
                dest = self.quarantine.put(src) if self.quarantine else None
                if isinstance(dest, dict):
                    actions.append({"action": "delete", "src": src,
                                    "size": size, "result": "error",
                                    "detail": dest.get("error", "回收站不可用")})
                    self.lib.log_action("delete", src, "", size,
                                        group.get("key", ""), "error",
                                        dest.get("error", ""))
                else:
                    actions.append({"action": "quarantine", "src": src,
                                    "dst": dest, "size": size,
                                    "result": "ok", "detail": "已移入隔离区"})
                    self.lib.log_action("quarantine", src, dest, size,
                                        group.get("key", ""), "ok")
                    reclaimed += size
        self.lib.commit()
        return {"ok": True, "keeper": keep_path, "actions": actions,
                "reclaimed": reclaimed}

    # -------------------------------------------------------- 目录组

    def execute_dir_group(self, group, mode="keep_shortest", dry_run=False,
                          roots=()):
        """处置重复文件夹：保留一份，其余整目录移入回收站。"""
        dirs = list(group.get("dirs") or [])
        if len(dirs) < 2:
            return {"ok": False, "error": "组内目录不足 2 个"}

        def dp(d):
            return d["path"] if isinstance(d, dict) else d.path

        def dm(d):
            try:
                d["mtime"] if isinstance(d, dict) else d.mtime
            except Exception:
                pass
            try:
                return os.path.getmtime(long_path(dp(d)))
            except OSError:
                return 0

        mode_ = {"keep_newest": "newest", "keep_oldest": "oldest",
                 "keep_shortest": "shortest"}.get(mode, "shortest")
        keeper = _pick_keeper(dirs, dp, dm, mode_)
        keep_path = dp(keeper)
        others = [d for d in dirs if dp(d) != keep_path]

        # 父目录优先删：先删外层，里层的自然没了，避免重复操作
        others.sort(key=lambda d: len(dp(d)))

        actions = []
        reclaimed = 0
        for d in others:
            src = dp(d)
            size = d["size"] if isinstance(d, dict) else getattr(d, "total", 0)
            ok_g, why = guard(src, roots)
            if not ok_g:
                actions.append({"action": "delete_dir", "src": src,
                                "size": size, "result": "blocked",
                                "detail": why})
                continue
            if not os.path.isdir(long_path(src)):
                actions.append({"action": "delete_dir", "src": src,
                                "size": size, "result": "skip",
                                "detail": "目录已不存在（可能已被父目录带走）"})
                continue
            if dry_run:
                actions.append({"action": "delete_dir", "src": src,
                                "size": size, "result": "dry"})
                reclaimed += size
                continue
            n, failed = send_to_recycle([src], self.log)
            if n:
                actions.append({"action": "delete_dir", "src": src,
                                "size": size, "result": "ok",
                                "detail": "整个目录已移入回收站"})
                reclaimed += size
                self.lib.log_action("delete_dir", src, "回收站", size,
                                    group.get("sig", ""), "ok")
            else:
                dest = self.quarantine.put(src) if self.quarantine else None
                if isinstance(dest, dict):
                    actions.append({"action": "delete_dir", "src": src,
                                    "size": size, "result": "error",
                                    "detail": dest.get("error", "回收站不可用")})
                    self.lib.log_action("delete_dir", src, "", size,
                                        group.get("sig", ""), "error",
                                        dest.get("error", ""))
                else:
                    actions.append({"action": "quarantine", "src": src,
                                    "dst": dest, "size": size,
                                    "result": "ok",
                                    "detail": "已移入隔离区"})
                    self.lib.log_action("quarantine", src, dest, size,
                                        group.get("sig", ""), "ok")
                    reclaimed += size
        self.lib.commit()
        return {"ok": True, "keeper": keep_path, "actions": actions,
                "reclaimed": reclaimed}

    # -------------------------------------------------------- 批量

    def execute(self, items, kind="file", mode="keep_newest", dry_run=False,
                roots=(), progress=None):
        """items: list[group]。kind: file | dir"""
        results = []
        total = 0
        for i, g in enumerate(items):
            try:
                if kind == "dir":
                    r = self.execute_dir_group(g, mode=mode, dry_run=dry_run,
                                               roots=roots)
                else:
                    r = self.execute_file_group(g, mode=mode, dry_run=dry_run,
                                                roots=roots)
            except Exception as e:
                r = {"ok": False, "error": str(e), "actions": [],
                     "reclaimed": 0}
            results.append(r)
            total += r.get("reclaimed", 0)
            if progress:
                progress(i + 1, len(items))
        return {"results": results, "reclaimed": total,
                "groups": len(items), "dry_run": dry_run}


# ================================================================ v2.1 视频层
# 下面全部是**追加**代码，上面任何方法（含 guard / execute_file_group /
# execute_dir_group）一行未改。视频层与文件/目录层的差别：
#   * keeper 由内容完整度决定（videos.pick_keeper），前端不可指定；
#   * 单元可以是"文件"或"整个文件夹"，must 逐个过 video_guard；
#   * 单元之间互不连坐：一个被拒，其余照做；
#   * 执行前后都要过 I1（保留不变量），执行中每步还要复查（§6.8 L3/L4）。
# 安全：只调 send_to_recycle（回收站）/ Quarantine，**没有 os.remove / unlink**。

VIDEO_SYS_HINTS = SYSTEM_GUARD + ("\\program files", "\\programdata",
                                  "\\$recycle", "\\appdata\\")


def _bait_in_path(path):
    """路径任一段以 !!! 开头 → 命中 EDR 诱饵（祖先夹里也可能有）。"""
    p = os.path.abspath(path or "")
    for seg in p.replace("/", "\\").split("\\"):
        if seg.startswith("!!!"):
            return True
    return False


def video_guard(unit, roots=(), keep_paths=(), keeper_path=""):
    """视频处置单元的逐条硬校验（ARCH §6.2 过滤 ①~⑥ + 视频层新增项）。

    unit: {"kind":"file"|"dir", "path":..., "size":...} 或纯路径字符串。
    keep_paths: 执行后必须仍然存在的路径（通常是 keeper 的主视频）；
    keeper_path: 保留者主视频路径（等价于 keep_paths 里最特殊的那一个）。

    返回 (ok, reason)。任一条不满足即拒，**拒一个不影响其它单元**。
    """
    if isinstance(unit, dict):
        path = unit.get("path") or ""
        kind = (unit.get("kind") or "file").lower()
    else:
        path, kind = str(unit or ""), "file"
    if not path:
        return False, "空路径"

    # ① 盘根 / 系统目录 / 扫描根本身 / 目录内含诱饵（复用 v2.0 guard）
    ok, why = guard(path, roots)
    if not ok:
        return False, why

    # ② 路径任一段含 !!!（guard 只看"目录里有没有"，这里补"自己在不在诱饵路径下"）
    if _bait_in_path(path):
        return False, "路径中含终端防护诱饵文件，处置会触发安全告警"

    # ③ 网络位置只读（PRD P1-4）
    if is_remote_path(path):
        return False, "网络位置不支持回收站，仅可导出清单"

    # ④ 绝不包含将被保留的主视频
    np = norm_key(path)
    keeps = []
    for k in keep_paths or ():
        if k:
            keeps.append(norm_key(k))
    if keeper_path:
        keeps.append(norm_key(keeper_path))
    for k in keeps:
        if kind == "dir":
            if np == k or k.startswith(np + "\\") or np == os.path.dirname(k):
                return False, "该文件夹包含将被保留的主视频"
        else:
            if np == k:
                return False, "这是将被保留的那一份主视频"

    # ⑤ 系统目录二次确认（视频层不信任调用方传的 roots）
    low = np.lower()
    for g in VIDEO_SYS_HINTS:
        if g in low:
            return False, "系统目录不允许处置（%s）" % g.strip("\\")
    return True, ""


def _plan_units(plan):
    """VideoPlan 或 dict 都吃。返回 (units, action, group_id)。"""
    if plan is None:
        return [], "", ""
    if isinstance(plan, dict):
        return (list(plan.get("units") or []), plan.get("action") or "",
                plan.get("group_id") or "")
    return (list(getattr(plan, "units", []) or []),
            getattr(plan, "action", "") or "",
            getattr(plan, "group_id", "") or "")


def execute_video_plan(self, plan, dry_run=False, roots=(), group=None):
    """执行一份视频处置计划（挂到 Executor 上：`executor.execute_video_plan`）。

    `plan` 来自 `videos.build_plan()`（VideoPlan 或其 to_dict()）。
    `group` 是同一组的活对象 —— **必须**传：执行前要重算 keeper 并复查 I1，
    这是"不能只信前端传的 plan"的最后一道（ARCH §6.8 L2/L3）。

    返回结构与 v2.0 `execute()` 同名同义（前端 showResult 可直接复用）：
      {"ok","units","reclaimed","results","skipped","failed","blocked",
       "invariant":{"checked","violated"},"dry_run","action","group_id"}
    """
    from . import videos as V

    units, action, group_id = _plan_units(plan)
    out = {"ok": True, "units": 0, "reclaimed": 0, "results": [],
           "skipped": [], "failed": [], "blocked": [],
           "invariant": {"checked": 0, "violated": 0},
           "dry_run": bool(dry_run), "action": action, "group_id": group_id}
    if not units:
        return out
    if group is None:
        out["ok"] = False
        out["skipped"] = [{"path": u.get("path", ""),
                           "reason": "缺少组上下文，无法复查保留不变量"}
                          for u in units]
        return out

    # ---- v2.2 S3：合集只读组在执行层再拦一道。
    # 前端置灰、服务端 _collect_units 短路都已经拦过，但这一段是"删除真正发生
    # 之前"的最后一道：只要 plan 里带了单元（比如旧客户端、手搓请求），一律拒绝。
    # v2.6：keep_one（只保留一份，其余移入回收站）是唯一允许的例外 ——
    # 前提是该组各份完全一致，服务端在 _action_state 已经把关。
    if getattr(group, "readonly", False) and action != "keep_one":
        reason = ("只读组不能删除：%s（只能导出清单，请手动确认后自行处理）"
                  % (getattr(group, "readonly_reason", "") or "合集/剧集文件夹"))
        out["ok"] = False
        out["skipped"] = [{"path": u.get("path", ""), "reason": reason}
                          for u in units]
        try:
            self.lib.log_action("video_blocked", "", "", 0, group_id,
                                "blocked", reason)
            self.lib.commit()
        except Exception:
            pass
        return out

    # ---- I1 最后一道：重算 keeper（不看前端传的 keeper_id）
    keep_one = (action == "keep_one")
    keeper_obj = V._keeper_obj(group)
    if keeper_obj is None and keep_one:
        keeper_obj = V.keeper_by_id(group) or V._keeper_obj(group,
                                                            readonly_ok=True)
    group.keeper_id = keeper_obj.id if keeper_obj is not None else None
    keeper_path = keeper_obj.main.path if keeper_obj is not None else ""
    # keep_paths 的语义是"执行后必须仍然存在的路径" —— 只有 keeper 的主视频。
    # （早期写法是"除 keeper 之外的每一份"，方向反了：那会把所有待删单元都
    #  当成保留对象拒掉，动作 A 永远删不动任何东西。）
    keep_paths = [keeper_path] if keeper_path else []
    ok_i, why_i = V.assert_keep_invariant(group, units, readonly_ok=keep_one)
    if not ok_i:
        out["ok"] = False
        out["skipped"] = [{"path": u.get("path", ""), "reason": why_i}
                          for u in units]
        try:
            self.lib.log_action("video_blocked", "", "", 0, group_id,
                                "blocked", why_i)
            self.lib.commit()
        except Exception:
            pass
        return out

    # ---- 逐单元执行（互不连坐：拒一个不影响其它）
    for idx, u in enumerate(units):
        path = u.get("path") or ""
        kind = (u.get("kind") or "file").lower()
        size = int(u.get("size") or 0)
        verb = "delete" if kind == "file" else "delete_dir"
        out["invariant"]["checked"] += 1

        ok_g, why_g = video_guard(u, roots, keep_paths, keeper_path)
        if not ok_g:
            out["skipped"].append({"path": path, "reason": why_g})
            out["results"].append({"action": verb, "src": path, "size": size,
                                   "result": "blocked", "detail": why_g})
            continue

        if dry_run:
            out["results"].append({"action": verb, "src": path, "size": size,
                                   "result": "dry",
                                   "detail": "干跑：未改动任何文件"})
            out["units"] += 1
            out["reclaimed"] += size
            continue

        if not os.path.exists(long_path(path)):
            out["skipped"].append({"path": path, "reason": "文件已不存在"})
            out["results"].append({"action": verb, "src": path, "size": size,
                                   "result": "skip",
                                   "detail": "已不存在（可能随父文件夹被移走）"})
            continue

        n, failed = send_to_recycle([path], self.log)
        if n:
            out["results"].append({"action": verb, "src": path, "size": size,
                                   "result": "ok", "detail": "已移入回收站"})
            out["units"] += 1
            out["reclaimed"] += size
            try:
                self.lib.log_action("video_delete", path, "回收站", size,
                                    group_id, "ok", u.get("reason", ""))
            except Exception:
                pass
        else:
            dest = self.quarantine.put(path) if self.quarantine else None
            if isinstance(dest, dict):
                out["failed"].append({"path": path,
                                      "reason": dest.get("error",
                                                         "回收站不可用")})
                out["results"].append({"action": verb, "src": path,
                                       "size": size, "result": "error",
                                       "detail": dest.get("error", "")})
                try:
                    self.lib.log_action("video_delete", path, "", size,
                                        group_id, "error",
                                        dest.get("error", ""))
                except Exception:
                    pass
            else:
                out["results"].append({"action": "quarantine", "src": path,
                                       "dst": dest, "size": size,
                                       "result": "ok",
                                       "detail": "已移入隔离区"})
                out["units"] += 1
                out["reclaimed"] += size
                try:
                    self.lib.log_action("video_quarantine", path, dest, size,
                                        group_id, "ok")
                except Exception:
                    pass

        # ---- L4 事后期：该组是否还剩主视频
        alive = [p for p in group.parts
                 if os.path.exists(long_path(p.main.path))]
        if len(group.parts) >= 2 and not alive:
            out["invariant"]["violated"] += 1
            out["ok"] = False
            try:
                self.lib.log_action("INVARIANT_BREACH", path, "", size,
                                    group_id, "breach",
                                    "该组已不剩任何主视频，停止后续单元")
            except Exception:
                pass
            for rest in units[idx + 1:]:
                out["skipped"].append({"path": rest.get("path", ""),
                                       "reason": "保留不变量被破坏，已停止"})
            break
    try:
        self.lib.commit()
    except Exception:
        pass
    return out


# 以函数形式追加，再挂到类上：Executor 类体一行未改（团队约束）
Executor.execute_video_plan = execute_video_plan



