# -*- coding: utf-8 -*-
"""core/pipeline.py —— 主流水线（T10）：阶段 A ``scan``（不落盘）+ 阶段 B ``run``（逐条记账）。
铁律：``files.state`` 唯一写入口在本文件；压缩包三次 sha256（源=落盘=回读）不等即
``tampered``（任务 failed、保留 temp）；微信 V2 无 key/key 错归 ``加密待解/``（enc_pending），
``_failed/`` 只收 E_PERM/E_LOCK/E_IO/E_CORRUPT/E_PATHLONG；单条异常不拖死整批。
"""
from __future__ import annotations
import hashlib
import json
import os
import shutil
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence
from . import adb as adb_mod
from . import archiver, classify, common, creds as creds_mod, placer, scanner, store, typer, wechat
from vendor import delutil
__all__ = ["Pipeline", "normalize_roots", "MANIFEST_NAME"]
MANIFEST_NAME = "manifest.jsonl"


def _ls(path: str) -> List[str]:
    """``os.listdir`` 的静默版（目录不存在/无权限 → 空表，卷基线不该因此炸）。"""
    try:
        return os.listdir(common.lp(path))
    except OSError:
        return []


def normalize_roots(roots: Sequence[Any]) -> List[Dict[str, Any]]:
    """用户给的根（字符串或 dict）→ ``[{"kind":"dir","root":...}]``。"""
    out: List[Dict[str, Any]] = []
    for r in roots or []:
        if isinstance(r, dict):
            kind = str(r.get("kind", "dir") or "dir")
            if kind == "adb":
                out.append({"kind": "adb", "serial": str(r.get("serial", "")), "root": str(r.get("root", "/sdcard") or "/sdcard")})
            else:
                out.append({"kind": "dir", "root": os.path.abspath(common.unlp(str(r.get("root", ""))))})
        elif str(r).strip():
            out.append({"kind": "dir", "root": os.path.abspath(common.unlp(str(r)))})
    return out
class Pipeline:
    def __init__(self, cfg: Optional[Dict[str, Any]] = None, *, db_path: Optional[str] = None) -> None:
        self.cfg: Dict[str, Any] = cfg or common.load_config()
        self.store: store.Store = store.Store(db_path, self.cfg)
        self.paths: Dict[str, str] = common.ensure_dirs(self.cfg)
        self.judge: classify.IdCardJudge = classify.IdCardJudge(self.cfg)
        self.archiver: archiver.Archiver = archiver.Archiver(self.cfg)
        self.key: Optional[bytes] = wechat.load_key(self.cfg)
        self.out_root: str = ""
        self.mode: str = "copy"
        self._cancel = threading.Event()
        self._pause = threading.Event()
        self._busy: Dict[int, bool] = {}
        self._processed: Dict[int, int] = {}
        self._current: int = 0
    def close(self) -> None: self.store.close()

    def __enter__(self) -> "Pipeline": return self

    def __exit__(self, *exc: Any) -> None: self.close()
    def _work_root(self) -> str:
        wd = str((self.cfg.get("app") or {}).get("work_dir", "work"))
        return wd if os.path.isabs(wd) else os.path.join(common.project_root(), wd)
    def _temp(self, task_id: int, *parts: str) -> str:
        p = os.path.join(self._work_root(), "temp", str(int(task_id)), *parts)
        os.makedirs(common.lp(p), exist_ok=True)
        return p
    def _scan_out_base(self) -> Dict[str, Any]:
        """扫 ``out/<类别>/<NNN>/`` → ``{类别: (最大卷号, 该卷已用数)}`` —— base 的唯一产出口。

        只认三位数字目录；``used`` 只数该目录内**常规文件**（不递归、不数子目录）。
        整数基线丢掉了「最后一卷装了多少」，拿它复用会把满卷当空卷灌；``_failed/`` 无卷概念，跳过。
        """
        res: Dict[str, Any] = {}
        root = common.unlp(self.out_root)
        for cat in _ls(root):
            if cat == common.Category.FAILED.value:
                continue
            vols = sorted((v for v in _ls(os.path.join(root, cat))
                           if v.isdigit() and int(v) >= 1), key=lambda s: int(s))
            if vols:
                last = os.path.join(root, cat, vols[-1])
                res[cat] = (int(vols[-1]), sum(1 for f in _ls(last) if os.path.isfile(os.path.join(last, f))))
        return res
    def _init_volumes(self) -> Dict[str, Any]:
        """**每轮 scan 开头必调**：唯一 base 产出口 → ``store.init_volumes``（唯一重置点，allocate 前置）。"""
        base = self._scan_out_base()
        self.store.init_volumes(base, self.cfg.get("limits") or {})
        return base
    def _take_volume(self, cat: common.Category, row: Optional[Dict[str, Any]] = None) -> str:
        """**全工程唯一取号入口**：一律按磁盘基线现场取号，**绝不复用** ``row["volume"]``。

        ``row["volume"]`` 是 scan 期 ``allocate_volumes`` 的**预览值**。预览链与执行期现场链
        若混用，两条计数互不知情，同一个卷目录会被灌两遍（实测：5 个散装图片复用 001，
        压缩包内 5 张图现场取号又从 001 起，落成 ``001=7 > limit=5``）。因此执行期只认
        ``store.next_volume`` 一条链；``row`` 参数保留仅为调用点签名稳定，不参与取号。
        """
        return str(self.store.next_volume(self._current, cat.value))
    def _settle_volume(self, cat: common.Category, pr: Any) -> None:
        """只有落盘失败才回退名额；``placed``/``dup_merged`` 都保留已消耗的号。"""
        if pr.state == "failed":
            self.store.release_volume(cat.value)
    def cancel(self) -> None: self._cancel.set()
    def pause(self) -> None: self._pause.set()
    def create_task(self, mode: str, roots: Sequence[Any], out_root: str, config_json: Optional[str] = None) -> int:
        self.out_root = os.path.abspath(common.unlp(out_root)) if out_root else self.paths["out"]
        os.makedirs(common.lp(self.out_root), exist_ok=True)
        return self.store.create_task(str(mode), normalize_roots(roots), self.out_root, config_json)
    # -------------------------------------------------- 阶段 A
    def scan(self, task_id: int, *, progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None) -> Dict[str, Any]:
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"任务不存在: {task_id}")
        self.out_root = os.path.abspath(common.unlp(str(task.get("out_root") or self.paths["out"])))
        roots = json.loads(str(task.get("roots") or "[]"))
        self.store.update_task(task_id, state="scanning", started_at=common.now_ts(), pid=os.getpid())
        sc = scanner.Scanner(self.cfg, audit_cb=lambda a, t, r, d: self.store.audit(task_id, a, t, r, d), task_id=task_id)
        keep: List[int] = []
        degraded: List[str] = []
        for root in roots:
            if str(root.get("kind")) == "adb":
                keep.extend(self._scan_adb(task_id, root, degraded))
                continue
            for item in sc.scan(str(root.get("root", ""))):
                keep.append(self._scan_one(task_id, item))
                if progress_cb and len(keep) % 200 == 0:
                    progress_cb({"phase": "scan", "files": len(keep)})
        self.store.prune_pending(task_id, keep)
        # 顺序固定：init（按磁盘重算基线）→ allocate（真消耗号）；执行期 next 接续其后
        self._init_volumes()
        self.store.allocate_volumes(task_id, self.cfg.get("limits") or {})
        eq = self.store.verify_equations(task_id)
        counters = {"scanned": eq["total"], "by_category": eq["by_category"], "by_state": eq["by_state"], "degraded": degraded}
        self.store.set_counters(task_id, counters)
        self.store.update_task(task_id, state="pending")
        common.logx("INFO", "阶段A扫描完成", task_id=task_id, files=eq["total"], closed=eq["closed"])
        return counters
    def _scan_one(self, task_id: int, item: scanner.RawItem) -> int:
        res = typer.sniff(item.path)
        cat = (common.Category.CRED
               if bool((self.cfg.get("creds") or {}).get("enabled", False))
               and creds_mod.is_login_data(item.path)
               else classify.decide_from_sniff(res, item.path, cfg=self.cfg, judge=self.judge))
        if cat is None:                       # wechat_dat：有 key 才试解，无 key 直接待解
            if self.key is not None:
                dr = wechat.decrypt_file(item.path, self.key, cfg=self.cfg)
                cat = (classify.decide(dr.kind, path=item.path, name=item.name, cfg=self.cfg, judge=self.judge) if dr.ok else common.Category.ENC_PENDING)
            else:
                cat = common.Category.ENC_PENDING
        return self.store.upsert_file(
            task_id=task_id, src_kind=item.src_kind, src_root=item.root, src_path=item.path,
            rel_path=item.rel_path, size=item.size, mtime=item.mtime, magic=res.magic,
            typer_kind=res.kind, category=cat.value if cat else "",
            ext_mismatch=int(res.ext_mismatch), state="pending")
    def run(self, task_id: int, *, mode: str = "copy", progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None) -> Dict[str, Any]:
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"任务不存在: {task_id}")
        self.out_root = os.path.abspath(common.unlp(str(task.get("out_root") or self.paths["out"])))
        self.mode = mode if mode in ("copy", "link", "move") else "copy"
        self._busy[task_id] = True
        self._processed[task_id] = 0
        self._current = int(task_id)
        # 执行期**一律按磁盘重算基线**再逐条取号：scan 预分配的 `files.volume` 只作预览，
        # 落盘时不复用（类别可能在执行期变更、进程也可能重启，复用陈旧号会灌满卷）。
        self._init_volumes()
        self.store.update_task(task_id, state="executing", started_at=common.now_ts(), pid=os.getpid())
        rows = [r for r in self.store.iter_files(task_id, states=["pending"], order_by="id") if not int(r.get("from_archive") or 0)]   # 内层行只在展开父包时处理
        total = len(rows)
        failed_task, processed = False, 0
        common.logx("INFO", "阶段B开始", task_id=task_id, pending=total, mode=self.mode)
        for row in rows:
            if self._pause.is_set() or self._cancel.is_set():
                break
            try:
                if self._process_one(row):
                    failed_task = True
                    break                      # tampered：立即停，保留 temp
            except Exception as exc:  # noqa: BLE001 - 单条崩了不拖死整批
                fid = int(row["id"])
                self.store.mark_state(fid, "failed", errcode=common.E_IO, reason=f"未预期异常:{exc.__class__.__name__}")
                self._manifest(fid)
                common.logx("ERROR", "单条处理异常", file_id=fid, err=f"{exc.__class__.__name__}: {str(exc)[:80]}")
            processed += 1
            self._processed[task_id] = processed
            if processed % 100 == 0:
                eq = self.store.verify_equations(task_id)
                common.logx("INFO", "等式中间核对", task_id=task_id, processed=processed, closed=eq["closed"], unhandled=eq["unhandled"])
            if progress_cb:
                progress_cb({"phase": "run", "processed": processed, "total": total})
        eq = self.store.verify_equations(task_id)
        if self._cancel.is_set():
            self.store.update_task(task_id, state="cancelled", finished_at=common.now_ts())
        elif self._pause.is_set():
            self.store.update_task(task_id, state="paused")
        else:
            self.store.update_task(task_id, state="failed" if failed_task else "done", finished_at=common.now_ts())
        by = eq["by_state"]
        can = bool(eq["closed"] and eq["unhandled"] == 0 and not by.get("pending") and not by.get("failed") and not by.get("enc_pending") and not by.get("skipped"))
        common.logx("INFO", "等式闭合结论", task_id=task_id, closed=eq["closed"], unhandled=eq["unhandled"], can_format=can)
        counters = {"scanned": eq["total"], "processed": processed, "by_state": eq["by_state"],
                    "by_category": eq["by_category"], "closed": eq["closed"],
                    "unhandled": eq["unhandled"], "unhandled_by_code": eq["unhandled_by_code"],
                    "cancelled": self._cancel.is_set(), "paused": self._pause.is_set()}
        self.store.set_counters(task_id, counters)
        self._busy[task_id] = False
        common.logx("INFO", "阶段B结束", task_id=task_id, processed=processed, closed=eq["closed"], unhandled=eq["unhandled"])
        return counters
    # -------------------------------------------------- 单条分派
    def _process_one(self, row: Dict[str, Any]) -> bool:
        fid = int(row["id"])
        src = str(row["src_path"] or "")
        name = (str(row.get("rel_path") or "").replace("/", "\\").rsplit("\\", 1)[-1] or os.path.basename(src))
        if str(row.get("src_kind")) == "adb":
            local = self._pull_adb(row)
            if not local:
                self.store.mark_state(fid, "failed", errcode=common.E_ADB_OFFLINE, reason="ADB 拉取失败（设备离线/未授权）")
                self._manifest(fid)
                return False
            return self._dispatch(fid, local, row, name)
        return self._dispatch(fid, src, row, name)
    def _dispatch(self, fid: int, local: str, row: Dict[str, Any], name: str) -> bool:
        kind = str(row.get("typer_kind") or "")
        cat = str(row.get("category") or "")
        if kind == "wechat_dat" or (cat == common.Category.ENC_PENDING.value and name.lower().endswith(".dat")):
            return self._process_dat(fid, local, row, name)
        if cat == common.Category.ARCHIVE.value:
            return self._process_archive(fid, local, row)
        return self._place_plain(fid, local, row)
    # -------------------------------------------------- 普通文件
    def _place_plain(self, fid: int, src: str, row: Dict[str, Any], cat_override: Optional[common.Category] = None) -> bool:
        cat = cat_override or common.CATEGORY_BY_NAME.get(str(row.get("category") or ""), common.Category.DOC)
        vol = self._take_volume(cat, row)
        pr = placer.place(src, out_root=self.out_root, category=cat, volume=vol, mode=self.mode, task_id=int(row["task_id"]), db=self.store, cfg=self.cfg)
        if pr.action == "dup_merged":
            # 兜底：库里 (size,sig) 命中不等于 dst 字节真等于 src；不等就降级为正常复制
            h_src = self.archiver.sha256_file(src)
            if not h_src or not pr.dst or self.archiver.sha256_file(pr.dst) != h_src:
                self.store.audit(int(row["task_id"]), "dup_index_stale", src, "fail", f"dst={common.unlp(pr.dst)} 字节与源不一致，已降级复制")
                pr = placer.place(src, out_root=self.out_root, category=cat, volume=vol, mode=self.mode, task_id=int(row["task_id"]), db=None, cfg=self.cfg)
        self._settle_volume(cat, pr)
        if pr.state in ("placed", "dup_merged"):
            self.store.mark_state(fid, pr.state, dst_path=pr.dst, sha256=pr.sha256, sig=pr.sig, category=cat.value, volume=vol)
        else:
            self.store.mark_state(fid, "failed", errcode=pr.errcode or common.E_IO, reason=pr.reason or "落盘失败", category=cat.value)
        self._manifest(fid)
        return False
    # -------------------------------------------------- 微信 .dat
    def _process_dat(self, fid: int, src: str, row: Dict[str, Any], name: str) -> bool:
        task_id = int(row["task_id"])
        tmp_dir = self._temp(task_id, "dat")
        stem = common.safe_name(os.path.splitext(os.path.basename(name or src))[0] or "dat")
        copy_path = os.path.join(tmp_dir, f"{stem}.{fid}.copy.dat")
        plain_path = ""
        dr = wechat.DecryptResult(False, errcode=common.E_IO, reason="复制源文件失败")
        try:
            shutil.copy2(common.lp(src), common.lp(copy_path))
            dr = wechat.decrypt_file(copy_path, self.key, cfg=self.cfg)
            if dr.ok:
                plain_path = os.path.join(tmp_dir, f"{stem}.{fid}{dr.ext or '.bin'}")
                with open(common.lp(plain_path), "wb") as fh:
                    fh.write(dr.data)
                cat = classify.decide(dr.kind, path=src, name=name, cfg=self.cfg, judge=self.judge) or common.Category.IMAGE
                vol = self._take_volume(cat)
                pr = placer.place(plain_path, out_root=self.out_root, category=cat, volume=vol, mode="copy", name_hint=f"{stem}{dr.ext or '.bin'}", task_id=task_id, db=self.store, cfg=self.cfg)
                self._settle_volume(cat, pr)
                if pr.state in ("placed", "dup_merged"):
                    self.store.mark_state(fid, pr.state, dst_path=pr.dst, sha256=pr.sha256, sig=pr.sig, category=cat.value, volume=vol, reason=f"微信{dr.method}解密")
                else:
                    self.store.mark_state(fid, "failed", errcode=pr.errcode or common.E_IO, reason=pr.reason or "解密产物落盘失败")
                self._manifest(fid)
                return False
        finally:
            delutil.rm_file(copy_path)
            if plain_path:
                delutil.rm_file(plain_path)
        if dr.errcode == common.E_NO_KEY:
            # 加密待解类：等人给 key；原样归档，强制 copy（不删源）
            vol = self._take_volume(common.Category.ENC_PENDING)
            pr = placer.place(src, out_root=self.out_root, category=common.Category.ENC_PENDING, volume=vol, mode="copy", task_id=task_id, db=self.store, cfg=self.cfg)
            self._settle_volume(common.Category.ENC_PENDING, pr)
            self.store.mark_state(fid, "enc_pending", dst_path=pr.dst, sha256=pr.sha256, sig=pr.sig,
                                  category=common.Category.ENC_PENDING.value, volume=vol,
                                  errcode=common.E_NO_KEY, reason=dr.reason or "缺少微信 4.x key")
            self.store.audit(task_id, "decrypt", src, "waiting", "E_NO_KEY 原样归档")
        else:
            vol = self._failed_volume(row)
            pr = placer.place(src, out_root=self.out_root, category=common.Category.FAILED, volume=vol, mode="copy", task_id=task_id, db=self.store, cfg=self.cfg)
            self.store.mark_state(fid, "failed", dst_path=pr.dst, sha256=pr.sha256, sig=pr.sig,
                                  category=common.Category.FAILED.value, volume=vol,
                                  errcode=dr.errcode or common.E_DECRYPT, reason=dr.reason or "解密失败")
        self._manifest(fid)
        return False
    def _failed_volume(self, row: Dict[str, Any]) -> str:
        parts = [common.safe_name(p) for p in str(row.get("rel_path") or "").replace("/", "\\").split("\\")[:-1]]
        parts = [p for p in parts if p and p not in (".", "..")]
        return common.Category.FAILED.value + ("/" + "/".join(parts[-6:]) if parts else "/001")
    # -------------------------------------------------- 压缩包
    def _process_archive(self, fid: int, src: str, row: Dict[str, Any]) -> bool:
        task_id, size = int(row["task_id"]), int(row.get("size") or 0)
        src_sha = self.archiver.sha256_file(src)
        if not src_sha:
            self.store.mark_state(fid, "failed", errcode=common.E_IO, reason="源包无法读取")
            self._manifest(fid)
            return False
        lst = self.archiver.list_entries_safe(src)
        pw: Optional[str] = None
        tried = 0
        if (lst.ok and lst.encrypted) or (not lst.ok and lst.errcode == common.E_PWD_FAIL):
            pw, tried = self._try_passwords(src, lst)
            if pw:
                lst = self.archiver.list_entries_safe(src, password=pw)
        if (lst.ok and lst.encrypted and not pw) or (not lst.ok and lst.errcode == common.E_PWD_FAIL):
            return self._to_enc_archive(fid, src, row, src_sha, size, tried)
        cat = common.Category.ARCHIVE
        vol = self._take_volume(cat, row)
        # 硬链会让副本与源同 inode：三次哈希退化成自证，写副本还会改源。必须显式 copy。
        assert self.mode in ("copy", "link", "move")
        pr = placer.place(src, out_root=self.out_root, category=cat, volume=vol, mode="copy", task_id=task_id, db=self.store, cfg=self.cfg)
        if not pr.ok:
            self.store.release_volume(cat.value)
            self.store.mark_state(fid, "failed", errcode=pr.errcode or common.E_IO, reason=pr.reason or "原包落盘失败", category=cat.value)
            self._manifest(fid)
            return False
        h1 = self.archiver.sha256_file(pr.dst)      # 对实际落盘文件现场重算，不采信 pr.sha256
        if not h1 or h1 != src_sha:
            return self._tampered(fid, task_id, reason="落盘后 sha256 与源包不一致", dst=pr.dst, sha=h1, src_path=src, size=size)
        self._settle_volume(cat, pr)
        if not lst.ok:
            status = "tool_missing" if lst.errcode == common.E_TOOL_MISSING else "broken"
            self.store.upsert_archive(task_id=task_id, src_path=src, sha256=src_sha, size=size, fmt=typer.sniff(src).kind, dst_path=pr.dst, status=status, reason=lst.reason)
            self.store.mark_state(fid, "placed", dst_path=pr.dst, sha256=h1, sig=pr.sig, category=cat.value, volume=vol, errcode=lst.errcode, reason=f"未解包:{lst.reason}")
            self._manifest(fid)
            return False
        ok, code, reason = self.archiver.check_bomb(lst, size)
        if not ok:
            self.store.upsert_archive(task_id=task_id, src_path=src, sha256=src_sha, size=size,
                                      fmt=lst.fmt, dst_path=pr.dst, entries=len(lst.entries),
                                      unpacked_bytes=lst.total_unpacked, status="bomb", reason=reason)
            self.store.mark_state(fid, "failed", dst_path=pr.dst, sha256=h1, sig=pr.sig, category=cat.value, volume=vol, errcode=code, reason=reason)
            self._manifest(fid)
            return False
        res, severe = self._expand(pr.dst, src_sha, int(row.get("depth") or 0), "", pw, self._temp(task_id, src_sha[:8]), row)
        if severe:
            self.store.update_task(task_id, state="failed")
            self.store.mark_state(fid, "failed", dst_path=pr.dst, sha256=h1, sig=pr.sig, category=cat.value, volume=vol, errcode=common.E_TAMPERED, reason="内层处理中断（tampered）")
            self._manifest(fid)
            return True
        if not res.get("ok"):
            self.archiver.purge_temp(task_id, src_sha[:8])
            code = res.get("errcode") or common.E_CORRUPT
            self.store.upsert_archive(task_id=task_id, src_path=src, sha256=src_sha, size=size,
                                      fmt=lst.fmt, dst_path=pr.dst, entries=len(lst.entries),
                                      unpacked_bytes=lst.total_unpacked, status="broken",
                                      reason=res.get("reason", ""))
            self.store.mark_state(fid, "placed", dst_path=pr.dst, sha256=h1, sig=pr.sig, category=cat.value, volume=vol, errcode=code, reason=f"解压失败:{res.get('reason', '')}")
            self._manifest(fid)
            return False
        h2 = self.archiver.sha256_file(pr.dst)       # 解压动作有没有碰过副本
        if not h2 or h2 != src_sha:
            return self._tampered(fid, task_id, reason="解压后回读落盘包 sha256 不一致", dst=pr.dst, sha=h2, src_path=src, size=size)
        self.archiver.purge_temp(task_id, src_sha[:8])
        h3 = self.archiver.sha256_file(pr.dst)       # 清理动作有没有碰过副本
        if not h3 or h3 != src_sha:
            return self._tampered(fid, task_id, reason="清理 temp 后回读 sha256 不一致", dst=pr.dst, sha=h3, src_path=src, size=size)
        self.store.upsert_archive(task_id=task_id, src_path=src, sha256=src_sha, size=size,
                                  fmt=lst.fmt, dst_path=pr.dst, entries=len(lst.entries),
                                  unpacked_bytes=lst.total_unpacked, pw_tried=tried,
                                  pw_hit_sha8=(hashlib.sha1(str(pw).encode()).hexdigest()[:8] if pw else ""), status="extracted")
        self.store.mark_state(fid, "placed", dst_path=pr.dst, sha256=h1, sig=pr.sig, category=cat.value, volume=vol, reason=f"解出 {len(res.get('files', []))} 个条目")
        self._manifest(fid)
        return False
    def _try_passwords(self, src: str, lst: archiver.Listing) -> Any:
        vault = archiver.load_password_book(self.cfg)
        if vault is None:
            return None, 0
        try:
            return self.archiver.try_passwords(src, vault, listing=lst)
        except Exception:  # noqa: BLE001 - 密码本坏了当没命中
            return None, 0
    def _to_enc_archive(self, fid: int, src: str, row: Dict[str, Any], src_sha: str, size: int, tried: int) -> bool:
        task_id = int(row["task_id"])
        cat = common.Category.ENC_ARCHIVE
        vol = self._take_volume(cat)
        pr = placer.place(src, out_root=self.out_root, category=cat, volume=vol, mode="copy", task_id=task_id, db=self.store, cfg=self.cfg)
        if not pr.ok:
            self.store.release_volume(cat.value)
            self.store.mark_state(fid, "failed", errcode=pr.errcode or common.E_IO, reason=pr.reason or "加密包落盘失败")
            self._manifest(fid)
            return False
        h1 = self.archiver.sha256_file(pr.dst)
        if not h1 or h1 != src_sha:
            return self._tampered(fid, task_id, reason="加密包落盘后 sha256 与源包不一致", dst=pr.dst, sha=h1, src_path=src, size=size)
        self._settle_volume(cat, pr)
        self.store.upsert_archive(task_id=task_id, src_path=src, sha256=src_sha, size=size, fmt=typer.sniff(src).kind, dst_path=pr.dst, pw_tried=int(tried), status="encrypted", reason="密码本未命中，原样归档")
        self.store.mark_state(fid, "placed", dst_path=pr.dst, sha256=h1, sig=pr.sig, category=cat.value, volume=vol, errcode=common.E_PWD_FAIL, reason="加密压缩包：密码本未命中，需人工提供密码")
        self._manifest(fid)
        return False
    def _expand(self, path: str, sha: str, depth: int, prefix: str, password: Optional[str], temp_root: str, outer_row: Dict[str, Any]) -> Any:
        lst = self.archiver.list_entries_safe(path, password=password)
        if not lst.ok:
            return {"ok": False, "errcode": lst.errcode, "reason": lst.reason}, False
        try:
            size = max(1, os.path.getsize(common.lp(path)))
        except OSError:
            size = 1
        ok, code, reason = self.archiver.check_bomb(lst, size)
        if not ok:
            return {"ok": False, "errcode": code, "reason": reason}, False
        er = self.archiver.extract(path, temp_root, password=password, listing=lst)
        if not er.ok:
            return {"ok": False, "errcode": er.errcode, "reason": er.reason}, False
        for rel in er.files:
            full = os.path.join(temp_root, rel)
            if not os.path.isfile(common.lp(full)):
                continue
            inner_rel = (prefix + rel.replace("/", "\\")).strip("\\")
            if self._process_inner(full, inner_rel, depth + 1, outer_row, sha):
                return {"ok": False, "errcode": common.E_TAMPERED, "reason": "内层 tampered"}, True
        return {"ok": True, "files": er.files, "errcode": common.E_OK}, False
    def _process_inner(self, full: str, inner_rel: str, depth: int, outer_row: Dict[str, Any], outer_sha: str) -> bool:
        task_id = int(outer_row["task_id"])
        max_depth = int((self.cfg.get("app") or {}).get("max_depth", 3) or 3)
        res = typer.sniff(full)
        name = os.path.basename(full)
        is_arch = typer.family_of(res.kind) == "archive"
        cat = common.Category.ARCHIVE if is_arch else ( classify.decide_from_sniff(res, full, cfg=self.cfg, judge=self.judge) or common.Category.DOC)
        fid = self.store.upsert_file(
            task_id=task_id, src_kind="archive_inner", src_root=str(outer_row.get("src_root", "")),
            src_path=str(outer_row["src_path"]), rel_path=inner_rel, size=res.size, mtime=0.0,
            magic=res.magic, typer_kind=res.kind, category=cat.value, volume="", from_archive=1,
            archive_sha256=outer_sha, inner_path=inner_rel, depth=depth,
            ext_mismatch=int(res.ext_mismatch), state="pending")
        row = self.store.get_file(fid) or dict(outer_row)
        row["task_id"] = task_id
        state = str(row.get("state") or "pending")
        if not is_arch:
            if state != "pending":
                return False               # 已落盘/已跳过：续跑不重复复制
            vol = self._take_volume(cat)
            pr = placer.place(full, out_root=self.out_root, category=cat, volume=vol, mode="copy", name_hint=name, task_id=task_id, db=self.store, cfg=self.cfg)
            if pr.state in ("placed", "dup_merged"):
                self.store.mark_state(fid, pr.state, dst_path=pr.dst, sha256=pr.sha256, sig=pr.sig, category=cat.value, volume=vol)
            else:
                self.store.mark_state(fid, "failed", errcode=pr.errcode or common.E_IO, reason=pr.reason or "内层文件落盘失败")
            self._settle_volume(cat, pr)
            self._manifest(fid)
            return False
        sha, dst = str(row.get("sha256") or ""), str(row.get("dst_path") or "")
        h0i = self.archiver.sha256_file(full) or sha
        if state == "pending":
            vol = self._take_volume(common.Category.ARCHIVE)
            pr = placer.place(full, out_root=self.out_root, category=common.Category.ARCHIVE, volume=vol, mode="copy", name_hint=name, task_id=task_id, db=self.store, cfg=self.cfg)
            if pr.state not in ("placed", "dup_merged"):
                self.store.release_volume(common.Category.ARCHIVE.value)
                self.store.mark_state(fid, "failed", errcode=pr.errcode or common.E_IO, reason=pr.reason or "内层包落盘失败")
                self._manifest(fid)
                return False
            h1i = self.archiver.sha256_file(pr.dst)
            if not h1i or h1i != h0i:
                return self._tampered(fid, task_id, reason="内层包落盘后 sha256 不一致", dst=pr.dst, sha=h1i, src_path=str(outer_row["src_path"]), size=res.size)
            self._settle_volume(common.Category.ARCHIVE, pr)
            sha, dst = h1i, pr.dst
            self.store.mark_state(fid, pr.state, dst_path=dst, sha256=sha, sig=pr.sig, category=common.Category.ARCHIVE.value, volume=vol)
            self._manifest(fid)
            if depth > max_depth:
                self.store.mark_state(fid, "skipped", errcode=common.E_DEPTH, reason=f"depth={depth} 超过 max_depth={max_depth}，不再解")
                self._manifest(fid)
                return False
        elif depth > max_depth or not sha:
            return False
        else:
            prev = self.store.find_archive(task_id, sha, depth)
            if prev and str(prev.get("status")) == "extracted":
                return False               # 这个内层包之前已完整展开过：不重解
        sub, severe = self._expand(dst, sha, depth, inner_rel, None, self._temp(task_id, sha[:8]), row)
        if not severe:
            h2i = self.archiver.sha256_file(dst) if state == "pending" else sha
            if h2i != h0i:
                return self._tampered(fid, task_id, reason="内层包解压后回读 sha256 不一致", dst=dst, sha=h2i, src_path=str(outer_row["src_path"]), size=res.size)
            self.archiver.purge_temp(task_id, sha[:8])
        self.store.upsert_archive(task_id=task_id, src_path=str(outer_row["src_path"]), sha256=sha,
                                  size=res.size, fmt=res.kind, dst_path=dst, entries=0,
                                  status="extracted" if sub.get("ok") else "broken", depth=depth,
                                  parent_sha256=outer_sha, reason=sub.get("reason", ""))
        return bool(severe)
    def _tampered(self, fid: int, task_id: int, reason: str, *, dst: str = "", sha: str = "", src_path: str = "", size: int = 0) -> bool:
        if src_path and sha:
            self.store.upsert_archive(task_id=task_id, src_path=src_path, sha256=sha, size=size, fmt="", dst_path=dst, status="tampered", reason=reason)
        self.store.mark_state(fid, "failed", errcode=common.E_TAMPERED, reason=reason, dst_path=dst, sha256=sha)
        self.store.update_task(task_id, state="failed")
        self.store.audit(task_id, "extract", reason[:80], "tampered", reason)
        self._manifest(fid)
        common.logx("ERROR", "压缩包不可变校验失败，任务终止并保留 temp", task_id=task_id, reason=reason)
        return True
    # -------------------------------------------------- ADB 拉取 / manifest
    def _pull_adb(self, row: Dict[str, Any]) -> str:
        src = str(row.get("src_path") or "")
        if not src.startswith("adb://"):
            return ""
        serial, _, remote = src[len("adb://"):].partition("/")
        local = os.path.join(self._temp(int(row["task_id"]), "adb"), f"{hashlib.sha1(src.encode()).hexdigest()[:8]}_" f"{common.safe_name(os.path.basename('/' + remote))}")
        if adb_mod.Adb(self.cfg).pull_one(serial, "/" + remote, local, expected_size=int(row.get("size") or -1)):
            self.store.mark_state(int(row["id"]), "pulled", reason="已拉取到临时区")
            return local
        return ""
    def _manifest(self, fid: int) -> None:
        f = self.store.get_file(fid)
        if not f:
            return
        rec = {k: f.get(k) for k in ("task_id", "src_kind", "src_root", "src_path", "rel_path",
                                     "category", "volume", "dst_path", "size", "sha256",
                                     "archive_sha256", "inner_path", "depth", "state", "reason",
                                     "errcode")}
        rec["from_archive"] = bool(f.get("from_archive"))
        rec["archive_sha256"] = f.get("archive_sha256") or None
        rec["inner_path"] = f.get("inner_path") or None
        rec["ext_mismatch"] = bool(f.get("ext_mismatch"))
        rec["ts"] = common.now_iso()
        try:
            with open(common.lp(os.path.join(self.out_root, MANIFEST_NAME)), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass                            # manifest 写不进不能影响主流程
    # -------------------------------------------------- 凭证 / 查询
    def collect_creds(self, task_id: int) -> Dict[str, Any]:
        rows = self.store.iter_files(task_id, states=["placed", "dup_merged"], category="凭证")
        paths = [str(r.get("src_path")) for r in rows if str(r.get("src_path"))]
        outcome = creds_mod.collect(paths, task_id=task_id, cfg=self.cfg, temp_root=self._temp(task_id, "cred"))
        for rec in outcome.records:
            self.store.add_cred(task_id=task_id, source=rec.source, kind=rec.kind, url=rec.url,
                                user=rec.user, secret=rec.secret, secret_state=rec.secret_state,
                                file_path=rec.file_path, line=rec.line, note=rec.note)
        if paths:
            delutil.rmtree(self._temp(task_id, "cred"))
        return {"disabled": outcome.disabled, "records": len(outcome.records), "errcodes": outcome.errcodes, "notes": outcome.notes}
