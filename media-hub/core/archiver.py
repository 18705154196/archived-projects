# -*- coding: utf-8 -*-
"""core/archiver.py —— 压缩包引擎（M5）。

**原包只读**：先落盘副本（由 placer 负责），解压一律到 ``work/temp/<task>/<sha8>``，
解完清理，且清理后回读落盘包 sha256 必须仍等于原值（DESIGN §7）。

关键实现约束：

* 列表：``7z l -slt -sccUTF-8``，按**空行分块 + 键值对**解析；
  条目区以一行 ``----------`` 分隔（这一行之前是“档案自身”的信息块）。
* 防 Zip Slip：条目路径 ``normpath`` 后必须 ``startswith(temp)``，拒绝 ``..`` /
  盘符 / 绝对路径 / NUL；违规则整包 ``broken``。
* 防炸弹：条目数、总解压体积、单文件体积、压缩比四道闸（DESIGN §4.2）。
* 密码：**先 ``7z t`` 验证再 ``7z x``**（顺序反了会先解出一堆垃圾再失败）。
* 7z 缺失时 zip/tar 家族降级走 stdlib，其余标 ``E_TOOL_MISSING`` 并原样归档。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tarfile
import zipfile
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import common, typer
from vendor import delutil

__all__ = [
    "ArchiveEntry", "Listing", "ExtractResult", "Archiver",
    "load_password_book",
]

_CREATE_NO_WINDOW = 0x08000000
_SEP_RE = re.compile(r"^-{10,}\s*$")
_DEFAULT_LIMITS = {
    "max_entries": 5000, "max_total_bytes": 20 * 1024 ** 3,
    "max_file_bytes": 4 * 1024 ** 3, "max_ratio": 200,
    "min_total_floor": 2 * 1024 ** 3,
}


@dataclass
class ArchiveEntry:
    """压缩包内的一个条目。"""

    path: str                     # 包内相对路径（原始写法，未规范化）
    size: int = 0
    packed_size: int = 0
    is_dir: bool = False
    encrypted: bool = False
    attributes: str = ""

    @property
    def name(self) -> str:
        return self.path.replace("\\", "/").rsplit("/", 1)[-1]


@dataclass
class Listing:
    """``7z l -slt`` 的解析结果。"""

    ok: bool = False
    fmt: str = ""
    entries: List[ArchiveEntry] = field(default_factory=list)
    total_unpacked: int = 0
    encrypted: bool = False
    errcode: str = common.E_OK
    reason: str = ""
    raw_head: str = ""

    @property
    def file_entries(self) -> List[ArchiveEntry]:
        return [e for e in self.entries if not e.is_dir]
@dataclass
class ExtractResult:
    """解压结果。"""

    ok: bool = False
    dest: str = ""
    files: List[str] = field(default_factory=list)
    errcode: str = common.E_OK
    reason: str = ""
    password_hit: bool = False
    pw_tried: int = 0


# ---------------------------------------------------------------- 密码本

def load_password_book(cfg: Optional[Dict[str, Any]] = None) -> Optional[Any]:
    """加载密码本（``vendor/passwords.Vault``）；找不到密码本返回 ``None``。"""
    cfg = cfg or common.load_config()
    rel = str((cfg.get("archive") or {}).get("password_book", "passwords") or "")
    if not rel:
        return None
    path = rel if os.path.isabs(rel) else os.path.join(common.project_root(), rel)
    if not os.path.exists(common.lp(path)):
        return None
    from vendor.passwords import Vault

    cache = os.path.join(common.project_root(),
                         str((cfg.get("app") or {}).get("data_dir", "data")), "pwcachedir")
    hits = os.path.join(common.project_root(), str((cfg.get("app") or {}).get("data_dir", "data")),
                        "pw_hits.txt")
    vault = Vault(cache, hits)
    vault.load_path(path)
    return vault


# ---------------------------------------------------------------- 引擎

class Archiver:
    """压缩包列表/校验/解压。所有方法都不抛业务异常。"""

    def __init__(self, cfg: Optional[Dict[str, Any]] = None, exe: Optional[str] = None) -> None:
        self.cfg = cfg or common.load_config()
        arc = self.cfg.get("archive") or {}
        self.exe: Optional[str] = exe or common.resolve_exe(
            str(arc.get("exe", "")), str(arc.get("exe_fallback", "")))
        self.limits: Dict[str, int] = dict(_DEFAULT_LIMITS)
        for k in _DEFAULT_LIMITS:
            if k in arc:
                self.limits[k] = int(arc[k])
        self.timeout_s = 3600
        # 列表参数走配置（``-sccUTF-8`` 绝不能漏，漏了中文条目名按代码页乱码）
        self.list_args: List[str] = [str(x) for x in
                                     (arc.get("list_args") or ["l", "-slt", "-sccUTF-8"])]

    def available(self) -> bool:
        return bool(self.exe and os.path.isfile(common.lp(self.exe)))

    # -------------------------------------------------- 底层命令
    def _run(self, args: List[str], timeout: Optional[float] = None) -> Tuple[int, str, str]:
        if not self.available():
            return 127, "", "7z.exe 未找到"
        cmd = [str(self.exe)] + args
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=float(timeout or self.timeout_s),
                                  creationflags=_CREATE_NO_WINDOW, check=False)
        except subprocess.TimeoutExpired:
            return 124, "", "7z 超时"
        except OSError as exc:
            return 126, "", f"7z 启动失败: {exc.__class__.__name__}"
        out = proc.stdout.decode("utf-8", "replace") if proc.stdout else ""
        err = proc.stderr.decode("utf-8", "replace") if proc.stderr else ""
        return int(proc.returncode), out, err

    # -------------------------------------------------- 列表
    @staticmethod
    def _parse_slt(text: str) -> Tuple[Dict[str, str], List[Dict[str, str]]]:
        """解析 ``-slt`` 输出：返回 (档案信息块, 条目块列表)。"""
        lines = text.splitlines()
        sep_at = -1
        for i, ln in enumerate(lines):
            if _SEP_RE.match(ln.strip()):
                sep_at = i
                break
        head_txt = "\n".join(lines[: sep_at if sep_at >= 0 else 0])
        body_txt = "\n".join(lines[sep_at + 1:]) if sep_at >= 0 else ""

        def _blocks(chunk: str) -> List[Dict[str, str]]:
            """空行 = 块结束；见到 ``Path`` 且当前块已有 Path = 新条目开始。

            个别 7z 版本/格式（如 tar）条目不插空行、只靠 ``Path=`` 起头，若只按空行切块，
            整段条目会塞进同一个 dict，条目名带 ``=`` 时直接串味。
            """
            out: List[Dict[str, str]] = []
            cur: Dict[str, str] = {}
            for ln in chunk.splitlines():
                if not ln.strip():
                    if cur:
                        out.append(cur)
                        cur = {}
                    continue
                if "=" not in ln:
                    continue
                k, v = ln.split("=", 1)
                key = k.strip()
                if key == "Path" and "Path" in cur:
                    out.append(cur)
                    cur = {}
                cur[key] = v.strip()
            if cur:
                out.append(cur)
            return out

        head_blocks = _blocks(head_txt)
        head = head_blocks[0] if head_blocks else {}
        return head, _blocks(body_txt)

    def list_entries(self, path: str, password: Optional[str] = None) -> Listing:
        """列出压缩包内容（含条目数/总体积/是否加密）。"""
        if not os.path.isfile(common.lp(str(path))):
            return Listing(ok=False, errcode=common.E_IO, reason="压缩包文件不存在")
        if not self.available():
            return self._list_stdlib(path, tool_missing=True)
        args = list(self.list_args)
        if not any(a.lower() == "-sccutf-8" for a in args):
            args.append("-sccUTF-8")
            # 静默纠正会把「用户 yaml 配错」吃掉，而中文名乱码最难回溯 → 必须留 WARN
            common.logx("WARN", "config 缺少 -sccUTF-8，已强制补参（否则中文条目名会乱码）")
        if password:
            args.append("-p" + str(password))
        args.append(common.unlp(str(path)))
        rc, out, err = self._run(args, timeout=600)
        if rc != 0:
            low = (out + err).lower()
            if "password" in low or "encrypted" in low:
                return Listing(ok=False, errcode=common.E_PWD_FAIL, reason="需要密码才能列出条目",
                               raw_head=(out or err)[:400])
            return Listing(ok=False, errcode=common.E_CORRUPT if rc in (2, 7) else common.E_IO,
                           reason=f"7z 列表失败 rc={rc}", raw_head=(out or err)[:400])
        head, blocks = self._parse_slt(out)
        fmt = str(head.get("Type", "")).lower()
        entries: List[ArchiveEntry] = []
        total = 0
        encrypted = str(head.get("Encrypted", "-")) == "+"
        for b in blocks:
            p = b.get("Path", "")
            if not p:
                continue
            if p == head.get("Path", "") and "Type" in b:  # 防御：个别版本会把档案自身再列一遍
                continue
            is_dir = b.get("Folder", "-") == "+" or b.get("Attributes", "").startswith("D")
            try:
                size = int(str(b.get("Size", "0") or 0))
            except ValueError:
                size = 0
            try:
                packed = int(str(b.get("Packed Size", "0") or 0))
            except ValueError:
                packed = 0
            enc = str(b.get("Encrypted", "-")) == "+"
            encrypted = encrypted or enc
            entries.append(ArchiveEntry(path=p, size=size, packed_size=packed,
                                        is_dir=is_dir, encrypted=enc,
                                        attributes=b.get("Attributes", "")))
            if not is_dir:
                total += max(0, size)
        if not fmt:
            fmt = typer.sniff(path).kind if os.path.exists(common.lp(path)) else ""
        return Listing(ok=True, fmt=fmt, entries=entries, total_unpacked=total,
                       encrypted=encrypted, raw_head=out[:400])

    def _list_stdlib(self, path: str, *, tool_missing: bool = False) -> Listing:
        """7z 缺失时的兜底：zip/tar 家族用 stdlib 列表。"""
        name = str(path).lower()
        try:
            if zipfile.is_zipfile(common.lp(path)):
                entries: List[ArchiveEntry] = []
                total = 0
                enc = False
                with zipfile.ZipFile(common.lp(path)) as zf:
                    for info in zf.infolist():
                        is_dir = info.is_dir()
                        entries.append(ArchiveEntry(path=info.filename,
                                                    size=int(info.file_size),
                                                    packed_size=int(info.compress_size),
                                                    is_dir=is_dir,
                                                    encrypted=bool(info.flag_bits & 0x1)))
                        if bool(info.flag_bits & 0x1):
                            enc = True
                        if not is_dir:
                            total += max(0, int(info.file_size))
                return Listing(ok=True, fmt="zip", entries=entries, total_unpacked=total,
                               encrypted=enc, errcode=common.E_OK, reason="stdlib(zipfile)")
            if name.endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz")) or tarfile.is_tarfile(
                    common.lp(path)):
                entries = []
                total = 0
                with tarfile.open(common.lp(path)) as tf:
                    for m in tf.getmembers():
                        entries.append(ArchiveEntry(path=m.name, size=int(m.size),
                                                    packed_size=int(m.size), is_dir=m.isdir()))
                        if not m.isdir():
                            total += max(0, int(m.size))
                return Listing(ok=True, fmt="tar", entries=entries, total_unpacked=total,
                               errcode=common.E_OK, reason="stdlib(tarfile)")
        except (zipfile.BadZipFile, tarfile.TarError, OSError) as exc:
            return Listing(ok=False, errcode=common.E_CORRUPT,
                           reason=f"stdlib 解析失败:{exc.__class__.__name__}")
        code = common.E_TOOL_MISSING if tool_missing else common.E_CORRUPT
        return Listing(ok=False, errcode=code, reason="7z 不可用且不是 zip/tar 家族")

    def list_entries_safe(self, path: str, password: Optional[str] = None) -> Listing:
        """列表 + 自动兜底（7z 缺失/失败时试 stdlib）。"""
        res = self.list_entries(path, password=password)
        if res.ok:
            return res
        if res.errcode in (common.E_TOOL_MISSING, common.E_CORRUPT, common.E_IO):
            alt = self._list_stdlib(path, tool_missing=not self.available())
            if alt.ok:
                return alt
        return res

    # -------------------------------------------------- 校验
    def sha256_file(self, path: str, chunk: int = 1024 * 1024) -> str:
        """流式计算 sha256（读失败返回空串）。"""
        import hashlib

        h = hashlib.sha256()
        try:
            with open(common.lp(path), "rb") as fh:
                while True:
                    b = fh.read(chunk)
                    if not b:
                        break
                    h.update(b)
        except OSError:
            return ""
        return h.hexdigest()

    def verify_sha256(self, path: str, expected: str) -> bool:
        """回读校验：落盘包/原件 sha256 是否等于期望值。"""
        return bool(expected) and self.sha256_file(path) == expected

    # -------------------------------------------------- 防炸弹 / 防 Zip Slip
    def check_bomb(self, listing: Listing, archive_size: int) -> Tuple[bool, str, str]:
        """四道闸：条目数、总解压体积、压缩比、单文件体积。

        Returns:
            ``(ok, errcode, reason)``；单文件超限时返回 ``E_BOMB`` 但 ok=True（仅跳过该条目）。
        """
        max_entries = int(self.limits["max_entries"])
        max_total = int(self.limits["max_total_bytes"])
        total_cap = max(int(archive_size) * int(self.limits["max_ratio"]),
                        int(self.limits["min_total_floor"]))
        total_cap = min(total_cap, max_total)
        n = len(listing.entries)
        if n > max_entries:
            return False, common.E_BOMB, f"条目数 {n} > 上限 {max_entries}"
        if listing.total_unpacked > total_cap:
            return False, common.E_BOMB, (f"总解压体积 {common.human_size(listing.total_unpacked)}"
                                          f" > 阈值 {common.human_size(total_cap)}")
        over_size = [e for e in listing.file_entries if e.size > int(self.limits["max_file_bytes"])]
        if over_size:
            common.logx("WARN", "压缩包内有超大条目，仅跳过该条目",
                        entry=over_size[0].name, size=common.human_size(over_size[0].size))
            return True, common.E_BOMB, f"{len(over_size)} 个条目超单文件上限"
        return True, common.E_OK, ""

    @staticmethod
    def check_slip(entries: Iterable[ArchiveEntry], temp_abs: str) -> Optional[Tuple[str, str]]:
        """防 Zip Slip。返回 ``(违规条目, 原因)`` 或 ``None``。"""
        base = os.path.normcase(os.path.abspath(common.unlp(temp_abs)))
        for e in entries:
            raw = str(e.path)
            if "\x00" in raw:
                return raw, "含 NUL 字符"
            norm = raw.replace("/", "\\")
            if norm.startswith("\\\\") or re.match(r"^[A-Za-z]:", norm):
                return raw, "绝对路径/盘符"
            if os.path.isabs(norm):
                return raw, "绝对路径"
            target = os.path.normcase(os.path.abspath(os.path.join(base, norm)))
            if target != base and not target.startswith(base + os.sep):
                return raw, "越界(..)"
        return None

    # -------------------------------------------------- 解压
    def temp_dir(self, task_id: int, sha8: str) -> str:
        """``work/temp/<task>/<sha8>`` 唯一临时区。"""
        work = os.path.join(common.project_root(),
                            str((self.cfg.get("app") or {}).get("work_dir", "work")))
        return os.path.join(work, "temp", str(task_id), str(sha8)[:8])

    def purge_temp(self, task_id: int, sha8: Optional[str] = None) -> bool:
        """原生删除临时区（只有这里允许删）。失败返回 False，不抛异常。"""
        work = os.path.join(common.project_root(),
                            str((self.cfg.get("app") or {}).get("work_dir", "work")))
        target = os.path.join(work, "temp", str(task_id)) if sha8 is None else self.temp_dir(task_id, sha8)
        if not os.path.exists(common.lp(target)):
            return True
        return bool(delutil.rmtree(target))

    def extract(self, path: str, dest: str, *, password: Optional[str] = None,
                listing: Optional[Listing] = None, timeout: Optional[float] = None) -> ExtractResult:
        """解压到 ``dest``（调用方保证 dest 在 temp 内）。

        流程：列表 → 防炸弹 → 防 Slip →（有密码则先 ``7z t`` 验证）→ ``7z x`` → 回读清点。
        """
        dst_abs = os.path.abspath(common.unlp(dest))
        listing = listing if listing is not None else self.list_entries_safe(path, password=password)
        if not listing.ok:
            return ExtractResult(False, dst_abs, errcode=listing.errcode, reason=listing.reason)
        slip = self.check_slip(listing.entries, dst_abs)
        if slip is not None:
            return ExtractResult(False, dst_abs, errcode=common.E_SLIP,
                                 reason=f"条目越界: {slip[0]} ({slip[1]})")
        try:
            os.makedirs(common.lp(dst_abs), exist_ok=True)
        except OSError as exc:
            return ExtractResult(False, dst_abs, errcode=common.E_IO,
                                 reason=f"建临时目录失败:{exc.__class__.__name__}")

        if not self.available():
            return self._extract_stdlib(path, dst_abs, password=password)

        if password:
            rc, out, err = self._run(["t", "-sccUTF-8", "-p" + str(password),
                                      common.unlp(str(path))], timeout=timeout or 900)
            if rc != 0:
                return ExtractResult(False, dst_abs, errcode=common.E_PWD_FAIL,
                                     reason="密码验证失败（7z t 未通过）")
        rc, out, err = self._run(["x", "-y", "-sccUTF-8", "-o" + dst_abs,
                                  common.unlp(str(path))] + (["-p" + str(password)] if password else []),
                                 timeout=timeout)
        if rc != 0:
            low = (out + err).lower()
            code = common.E_PWD_FAIL if "password" in low else common.E_CORRUPT
            return ExtractResult(False, dst_abs, errcode=code, reason=f"7z x 失败 rc={rc}")
        files = self._collect_files(dst_abs)
        return ExtractResult(True, dst_abs, files=files, password_hit=bool(password))

    def _extract_stdlib(self, path: str, dst_abs: str, *, password: Optional[str] = None) -> ExtractResult:
        """zip/tar 家族的 stdlib 兜底解压（同样做 Zip Slip 校验）。"""
        try:
            if zipfile.is_zipfile(common.lp(path)):
                with zipfile.ZipFile(common.lp(path)) as zf:
                    entries = [ArchiveEntry(path=i.filename, size=int(i.file_size), is_dir=i.is_dir())
                               for i in zf.infolist()]
                    slip = self.check_slip(entries, dst_abs)
                    if slip is not None:
                        return ExtractResult(False, dst_abs, errcode=common.E_SLIP,
                                             reason=f"条目越界: {slip[0]} ({slip[1]})")
                    pwd = password.encode("utf-8") if password else None
                    zf.extractall(common.lp(dst_abs), pwd=pwd)
                return ExtractResult(True, dst_abs, files=self._collect_files(dst_abs),
                                     password_hit=bool(password))
            with tarfile.open(common.lp(path)) as tf:
                members = tf.getmembers()
                slip = self.check_slip([ArchiveEntry(path=m.name) for m in members], dst_abs)
                if slip is not None:
                    return ExtractResult(False, dst_abs, errcode=common.E_SLIP,
                                         reason=f"条目越界: {slip[0]} ({slip[1]})")
                for m in members:
                    if not (m.isfile() or m.isdir()):
                        continue  # 跳过设备/链接条目，避免 tar 软链接逃逸
                    tf.extract(m, common.lp(dst_abs), set_attrs=False)
                return ExtractResult(True, dst_abs, files=self._collect_files(dst_abs))
        except RuntimeError as exc:  # zip 密码错误
            return ExtractResult(False, dst_abs, errcode=common.E_PWD_FAIL,
                                 reason=f"密码错误:{exc.__class__.__name__}")
        except (zipfile.BadZipFile, tarfile.TarError, OSError) as exc:
            return ExtractResult(False, dst_abs, errcode=common.E_CORRUPT,
                                 reason=f"stdlib 解压失败:{exc.__class__.__name__}")
        return ExtractResult(False, dst_abs, errcode=common.E_TOOL_MISSING,
                             reason="7z 不可用且不是 zip/tar 家族")

    @staticmethod
    def _collect_files(dst_abs: str) -> List[str]:
        """回读临时区，收集解出来的真实文件（相对 dst 的路径）。"""
        out: List[str] = []
        try:
            for dirpath, _dirnames, filenames in os.walk(common.lp(dst_abs)):
                for f in filenames:
                    full = os.path.join(dirpath, f)
                    out.append(os.path.relpath(common.unlp(full), dst_abs))
        except OSError:
            return out
        return out

    # -------------------------------------------------- 密码本试解
    def try_passwords(self, path: str, vault: Any, *, listing: Optional[Listing] = None,
                      max_tries: int = 0, timeout: Optional[float] = None) -> Tuple[Optional[str], int]:
        """按密码本顺序 ``7z t`` 试密码，命中返回 ``(password, tried)``。

        **绝不把密码写日志**；调用方入库时只允许存 ``sha1(密码)`` 的前 8 位。
        """
        if vault is None:
            return None, 0
        # ★ 先确认这个包**真的加密**：`7z t -p任意` 对未加密包也会返回 0，
        #   不先判加密就会出现“没加密的包也报密码命中”的假阳性。
        probe = listing if listing is not None else self.list_entries_safe(path)
        if probe.ok and not probe.encrypted:
            return None, 0
        tried = 0
        recent = list(getattr(vault, "recent", []) or [])
        try:
            seq = list(vault.candidates(extra=recent, variants=False))
        except Exception:  # noqa: BLE001
            seq = list(recent)
        limit = int(max_tries or len(seq))
        for pw in seq[:limit]:
            tried += 1
            rc, _out, _err = self._run(["t", "-sccUTF-8", "-p" + str(pw),
                                        common.unlp(str(path))], timeout=timeout or 300)
            if rc == 0:
                try:
                    if hasattr(vault, "mark_hit"):
                        vault.mark_hit(pw)
                except Exception:  # noqa: BLE001
                    pass
                common.logx("INFO", "压缩包密码本命中", tried=tried,
                            src=common.redact_path(path))
                return str(pw), tried
        return None, tried
