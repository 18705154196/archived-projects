# -*- coding: utf-8 -*-
"""出口暂存区工具：审计 / 实体化硬链接 / 生成清单 / 移动硬盘核验。

背景
----
``F:\\媒体提取`` 只是生产暂存区，最终会整体剪切到移动硬盘。但该目录里有若干文件与
``F:\\视频整理``、``F:\\迅雷下载`` 等目录互为硬链接（同一份物理数据两个名字）。
剪切（跨卷复制 + 删除源）只会在本机释放"没有被其它目录引用"的那部分空间，
用户看到的现象就是"明明搬走了 71 GB，F 盘却只多了 21 GB"。

本工具把这件事讲清楚，并提供四个动作：

* ``audit``    只读盘点：文件数 / 逻辑体积 / 真实占用 / 跨根硬链接分布 / 结论。
               只扫描、不改动任何媒体文件；但会把 ``_出口报告.txt`` 与
               ``_出口报告.json`` 两份报告**同时重写**在目标目录里。
* ``unlink``   把跨根硬链接"实体化"（本目录这份变成独立文件，另一端不受影响），
               代价是本机额外占用同等空间，但剪切带走时能真正腾空。
* ``manifest`` 生成 CSV 清单（相对路径 / 字节数 / 修改时间 / sha256），支持断点续跑，
               用于到移动硬盘后核验。
* ``verify``   在移动硬盘上按清单逐条核对。

环境约束（务必遵守）
--------------------
1. 离线环境：只用标准库，不允许 pip install。
2. 删除只允许走 :func:`core.delutil.rm_file`（kernel32 DeleteFileW），
   禁止 ``os.remove`` / ``shutil.rmtree`` / ``send2trash``。

   但请注意下面这条**实测发现**，它决定了 ``unlink`` 为什么不用删除接口：
   在 WorkBuddy 会话里，Python 层的 ``os.remove`` / ``shutil.rmtree`` 会被
   **PYTHONPATH 注入的沙箱 shim**（``sitecustomize.py`` 换成 ``_safe_remove`` /
   ``_safe_shutil_rmtree``）接管成"先送回收站"——文件从原路径消失，
   ``$RECYCLE.BIN`` 却多出一条 ``$R`` 数据文件，且该文件仍是原 inode 的
   硬链接（``st_nlink`` 不减少），物理块仍被占用，``disk_usage`` 一分没涨。
   **这不是本机特性、也不是文件系统过滤驱动**：清空 ``PYTHONPATH`` 后
   ``os.remove`` 就是正常删除。
   而**原生 ``kernel32 DeleteFileW`` 不受 shim 影响，是真删**（名字消失的同时
   物理块当场释放，回收站不新增条目）。
   本模块的 ``unlink`` 用的是 ``os.replace`` 原子替换：``os.replace`` 是重命名
   语义，旧名字由文件系统直接解链，不经过任何删除接口，因此既不会进回收站、
   也不存在"文件短暂消失"的窗口（实测 nlink 2→1，回收站条目不变）。
   —— 该实现有效且已通过 QA，**保持不变**；此处只更正对成因的表述。
   ``rm_file`` 只用于清理本工具自己产生的 ``*.unlink_tmp`` 临时文件。
3. Windows 上 ``os.scandir()`` 返回的 ``DirEntry.stat()`` 来自 FindFirstFile，
   ``st_ino`` 恒为 0、``st_nlink`` 恒为 1，判断硬链接必须重新 ``os.stat()``。
4. ``fsutil hardlink list`` 输出为 GBK，返回路径相对盘符（如 ``\\媒体提取\\x.mp4``）。
   该命令每次约 20~50ms，只能对 ``st_nlink > 1`` 的文件调用。
5. 控制台不打 ANSI 颜色（本机 VT 关闭），只用纯文本 + ASCII 分隔线。
6. 报告/清单一律 ``utf-8-sig``，Excel 双击不乱码。
"""

from __future__ import annotations

import argparse
import csv
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #

#: 项目根目录（D:\media-extract），由本文件位置反推，避免把路径写死两次。
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: 默认暂存区根目录。
DEFAULT_ROOT = r"F:\媒体提取"

#: 清单日志目录。
LOG_DIR = os.path.join(BASE_DIR, "logs")

#: 报告 / 清单的固定文件名。
REPORT_TXT = "_出口报告.txt"
REPORT_JSON = "_出口报告.json"

#: 哈希分块大小（1 MiB）。
CHUNK = 1 << 20

#: 实体化时的空间余量系数。
SPACE_MARGIN = 1.05

#: 明细输出时每类问题最多列出的条数。
MAX_SHOW = 20

#: 超过这个体积的文件在计算哈希前先提示一句（避免大文件静默卡住观感）。
LARGE_FILE_NOTICE = 1 << 30

SEC_LINE = "=" * 78
SUB_LINE = "-" * 78


# --------------------------------------------------------------------------- #
# 磁盘删除能力（必须使用，绝不回退到 os.remove）
# --------------------------------------------------------------------------- #

RM_FILE = None          # type: Optional[object]
RM_IMPORT_ERROR = ""    # type: str

try:
    if BASE_DIR not in sys.path:
        sys.path.insert(0, BASE_DIR)
    from core.delutil import rm_file as _rm_file_impl  # noqa: WPS433 (运行时注入)

    RM_FILE = _rm_file_impl
except Exception as exc:  # pragma: no cover - 仅在环境异常时触发
    RM_IMPORT_ERROR = "%s: %s" % (type(exc).__name__, exc)


# --------------------------------------------------------------------------- #
# 路径 / 格式化 小工具
# --------------------------------------------------------------------------- #

def wp(path: str) -> str:
    """把路径转成 Windows 长路径形式（``\\\\?\\`` 前缀）。

    Args:
        path: 任意相对或绝对路径。

    Returns:
        带长路径前缀的绝对路径；UNC 路径会被转换成 ``\\\\?\\UNC\\server\\share``。
    """
    p = os.path.abspath(path)
    if len(p) > 3:
        p = p.rstrip("\\/")
    if p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


def normalize_root(path: str) -> str:
    """规范化根目录：绝对路径 + 去掉尾部反斜杠（盘符根 ``F:\\`` 保留）。

    Args:
        path: 用户传入的根目录。

    Returns:
        规范化后的根目录字符串。
    """
    p = os.path.abspath(os.path.expanduser(path))
    if len(p) > 3:
        p = p.rstrip("\\/")
    return p


def human(num: float) -> str:
    """把字节数格式化成自适应单位，保留两位小数。

    Args:
        num: 字节数。

    Returns:
        例如 ``71.63 GB`` / ``10.43 MB`` / ``512 B``。
    """
    value = float(num)
    sign = "-" if value < 0 else ""
    value = abs(value)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if value < 1024.0 or unit == "PB":
            if unit == "B":
                return "%s%d B" % (sign, int(round(value)))
            return "%s%.2f %s" % (sign, value, unit)
        value /= 1024.0
    return "%s%.2f PB" % (sign, value)


def fmt_count(num: int) -> str:
    """整数加千分位。"""
    return "{:,}".format(int(num))


def fmt_elapsed(seconds: float) -> str:
    """耗时格式化。"""
    seconds = float(seconds)
    if seconds < 60.0:
        return "%.1f 秒" % seconds
    minutes = int(seconds // 60)
    rest = seconds - minutes * 60
    return "%d 分 %.1f 秒" % (minutes, rest)


def fmt_mtime(ts: float) -> str:
    """把时间戳格式化成 ``YYYY-MM-DD HH:MM:SS``（本地时区）。"""
    try:
        return datetime.datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return "1970-01-01 00:00:00"


def _disp_width(text: str) -> int:
    """计算字符串在等宽控制台上的显示宽度（中文占 2 列）。"""
    width = 0
    for ch in text:
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def pad_right(text: str, width: int) -> str:
    """按显示宽度左对齐补空格。"""
    gap = width - _disp_width(text)
    return text + (" " * gap if gap > 0 else "")


def pad_left(text: str, width: int) -> str:
    """按显示宽度右对齐补空格。"""
    gap = width - _disp_width(text)
    return (" " * gap if gap > 0 else "") + text


def file_sha256(path: str) -> str:
    """流式计算文件的 sha256。

    Args:
        path: 文件路径。

    Returns:
        64 位小写十六进制摘要。

    Raises:
        OSError: 文件不可读时抛出。
    """
    digest = hashlib.sha256()
    with open(wp(path), "rb") as fh:
        while True:
            block = fh.read(CHUNK)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def file_digest(path: str, algo: str = "md5") -> str:
    """流式计算任意哈希（用于 ``--deep`` 的快速比对）。"""
    digest = hashlib.new(algo)
    with open(wp(path), "rb") as fh:
        while True:
            block = fh.read(CHUNK)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _is_output_artifact(rel_path: str) -> bool:
    """判断某个相对路径是否属于本工具自己的产物（扫描时跳过，避免自我污染）。

    覆盖三类：
    * ``_出口报告.txt`` / ``_出口报告.json``（audit 产物）；
    * ``_manifest_YYYYMMDD.csv``（manifest 产物）；
    * ``*.unlink_tmp``（unlink 的工作副本）、``*.compact_tmp``（清单整理的中转文件）。

    最后两类是"临时文件"而非"成品"：进程被杀、``os.replace`` 失败（例如用户正用
    Excel 打开那份 CSV、或杀软短暂锁文件）时会留在数据目录里，若不排除，下一次
    ``scan_tree`` 会把它当成真实媒体文件计入文件数与清单——正是"8302 变 8303"那类污染。

    Args:
        rel_path: 相对根目录的路径。

    Returns:
        是自产物返回 True。
    """
    name = os.path.basename(rel_path)
    if name.startswith("_出口报告"):
        return True
    if name.startswith("_manifest_") and name.endswith(".csv"):
        return True
    if name.endswith(".unlink_tmp"):
        return True
    if name.endswith(".unlink_tmp.part"):
        return True
    if name.endswith(".compact_tmp"):
        return True
    return False


# --------------------------------------------------------------------------- #
# 扫描
# --------------------------------------------------------------------------- #

@dataclass
class FileRec:
    """单个文件的记录（含真实 inode / 硬链接数）。"""

    path: str
    rel: str
    size: int
    mtime: float
    nlink: int
    dev: int
    ino: int
    top: str
    outside: List[str] = field(default_factory=list)
    group: str = ""


@dataclass
class ScanResult:
    """整棵目录树的扫描结果。"""

    root: str
    files: List[FileRec] = field(default_factory=list)
    tops: Dict[str, Dict[str, int]] = field(default_factory=dict)
    total_files: int = 0
    total_logical: int = 0
    total_real: int = 0
    errors: List[Tuple[str, str]] = field(default_factory=list)


def scan_tree(root: str, exclude_outputs: bool = True) -> ScanResult:
    """遍历目录树，产出文件记录与按一级子目录聚合的统计。

    真实占用按 ``(st_dev, st_ino)`` 去重，因此同一份物理数据被多个硬链接引用时只计一次。

    Args:
        root: 根目录（会被规范化）。
        exclude_outputs: 是否跳过本工具自己的报告/清单产物。

    Returns:
        :class:`ScanResult`。
    """
    root = normalize_root(root)
    result = ScanResult(root=root)
    seen_inodes: Dict[Tuple[int, int], int] = {}

    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                entries = list(it)
        except OSError as exc:
            result.errors.append((current, str(exc)))
            continue

        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue

                rel = os.path.relpath(entry.path, root)
                if exclude_outputs and _is_output_artifact(rel):
                    continue

                # 关键：DirEntry.stat() 的 st_ino/st_nlink 不可信（FindFirstFile 限制），
                # 必须用 os.stat() 拿真实的文件索引与链接数。
                st = os.stat(entry.path, follow_symlinks=False)

                top = rel.split(os.sep)[0] if os.sep in rel else "(根目录)"
                rec = FileRec(
                    path=os.path.abspath(entry.path),
                    rel=rel,
                    size=int(st.st_size),
                    mtime=float(st.st_mtime),
                    nlink=int(st.st_nlink),
                    dev=int(st.st_dev),
                    ino=int(st.st_ino),
                    top=top,
                )
                result.files.append(rec)

                bucket = result.tops.setdefault(
                    top, {"files": 0, "logical": 0, "real": 0, "hard": 0}
                )
                bucket["files"] += 1
                bucket["logical"] += rec.size
                if rec.nlink > 1:
                    bucket["hard"] += 1

                inode_key = (rec.dev, rec.ino)
                if inode_key not in seen_inodes:
                    seen_inodes[inode_key] = rec.size
                    bucket["real"] += rec.size
                    result.total_real += rec.size

                result.total_files += 1
                result.total_logical += rec.size
            except OSError as exc:
                result.errors.append((entry.path, str(exc)))

    result.files.sort(key=lambda r: r.rel)
    return result


# --------------------------------------------------------------------------- #
# 硬链接探测
# --------------------------------------------------------------------------- #

def hardlink_list(path: str) -> Optional[List[str]]:
    """调用 ``fsutil hardlink list`` 列出某文件的全部硬链接路径。

    Args:
        path: 文件绝对路径（不要加 ``\\\\?\\`` 前缀）。

    Returns:
        形如 ``['\\媒体提取\\成人向\\x.mp4', ...]`` 的相对盘符路径列表；
        ``None`` 表示命令调用失败（无权限 / 卷非 NTFS / fsutil 不可用）。
    """
    try:
        proc = subprocess.run(
            ["fsutil", "hardlink", "list", path],
            capture_output=True,
            text=True,
            encoding="gbk",
            errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    if proc.returncode != 0:
        return None

    links: List[str] = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if line.startswith("\\"):
            links.append(line)
    return links


def _group_key(norm_full_path: str) -> str:
    """取路径的"盘符 + 一级目录"作为聚合键，例如 ``f:\\视频整理``。"""
    if len(norm_full_path) <= 3:
        return norm_full_path
    parts = norm_full_path.split(os.sep)
    if len(parts) >= 2:
        return os.sep.join(parts[:2])
    return norm_full_path


@dataclass
class CrossReport:
    """跨根硬链接统计结果。"""

    records: List[FileRec] = field(default_factory=list)
    groups: Dict[str, Dict[str, object]] = field(default_factory=dict)
    fsutil_failed: List[FileRec] = field(default_factory=list)
    inside_only: int = 0
    hard_total: int = 0
    unsupported_reason: str = ""

    @property
    def total_bytes(self) -> int:
        """跨根硬链接合计体积（每个文件只计一次）。"""
        return sum(r.size for r in self.records)


def find_cross_root_links(root: str, files: Iterable[FileRec]) -> CrossReport:
    """找出与根目录之外的路径共享物理数据的文件。

    只对 ``st_nlink > 1`` 的文件调用 ``fsutil``，避免 8000+ 次外部进程调用。

    Args:
        root: 根目录。
        files: :func:`scan_tree` 产出的文件记录。

    Returns:
        :class:`CrossReport`。
    """
    root = normalize_root(root)
    root_norm = os.path.normcase(root)
    report = CrossReport()

    # fsutil 输出的是"相对卷"的路径（形如 \媒体提取\x.mp4），必须能还原出卷前缀。
    # 盘符卷（F:）直接拼；UNC 路径 / 挂载到目录的卷无法按此还原，此时宁可显式标注
    # "无法判定"，也不能算出一个看似精确实则错误的数字。
    drive = os.path.splitdrive(root)[0]
    if not (len(drive) == 2 and drive[1] == ":"):
        report.unsupported_reason = (
            "根目录不在盘符卷上（UNC 或挂载点「%s」），无法用 fsutil 还原硬链接另一端"
            % (drive or "无盘符")
        )
        for rec in files:
            if rec.nlink > 1:
                report.hard_total += 1
                report.fsutil_failed.append(rec)
        return report

    for rec in files:
        if rec.nlink <= 1:
            continue
        report.hard_total += 1

        links = hardlink_list(rec.path)
        if links is None:
            report.fsutil_failed.append(rec)
            continue

        self_norm = os.path.normcase(rec.path)
        others: List[str] = []
        for rel_line in links:
            try:
                full_norm = os.path.normcase(os.path.normpath(drive + rel_line))
            except (ValueError, OSError):
                continue
            if full_norm == self_norm:
                continue
            others.append(full_norm)

        outside = [
            o for o in others
            if not (o == root_norm or o.startswith(root_norm + os.sep))
        ]
        if not outside:
            report.inside_only += 1
            continue

        outside = sorted(set(outside))
        rec.outside = outside
        rec.group = _group_key(outside[0])
        report.records.append(rec)

        group = report.groups.setdefault(
            rec.group, {"files": 0, "bytes": 0, "samples": []}
        )
        group["files"] = int(group["files"]) + 1
        group["bytes"] = int(group["bytes"]) + rec.size
        samples = group["samples"]
        if isinstance(samples, list) and len(samples) < 3:
            samples.append(rec.path)

    report.records.sort(key=lambda r: r.rel)
    return report


# --------------------------------------------------------------------------- #
# 子命令 1：audit
# --------------------------------------------------------------------------- #

def build_audit_lines(scan: ScanResult, cross: CrossReport, generated_at: str) -> List[str]:
    """拼装审计报告正文（控制台与 txt 共用同一份文本）。

    Args:
        scan: 扫描结果。
        cross: 跨根硬链接结果。
        generated_at: 生成时间字符串。

    Returns:
        报告行列表。
    """
    lines: List[str] = []
    add = lines.append

    total_logical = scan.total_logical
    cross_bytes = cross.total_bytes
    release = max(0, total_logical - cross_bytes)

    add(SEC_LINE)
    add("出口审计报告（只读扫描，未改动任何媒体文件）")
    add("根目录      : %s" % scan.root)
    add("生成时间    : %s" % generated_at)
    add(SEC_LINE)
    add("")

    # ---- 总体 ----
    add("【一】总体")
    add("  文件数        : %s" % fmt_count(scan.total_files))
    add("  逻辑体积      : %s" % human(total_logical))
    add("  真实占用      : %s" % human(scan.total_real))
    add("  说明：真实占用按 (卷序列, 文件索引) 去重统计，多个硬链接指向同一份物理数据时只计一次。")
    if scan.total_real != total_logical:
        add("        本根目录内逻辑体积与真实占用相差 %s（根目录内部存在硬链接）。"
            % human(abs(total_logical - scan.total_real)))
    if scan.errors:
        add("  读取失败条目  : %d 个（无权限或被占用，已跳过）" % len(scan.errors))
    add("")

    # ---- 按一级子目录 ----
    add("【二】按一级子目录")
    add("  %s%s%s%s" % (
        pad_right("子目录", 26),
        pad_left("文件数", 10),
        pad_left("逻辑体积", 16),
        pad_left("真实占用", 16),
    ))
    add("  " + SUB_LINE)
    for name in sorted(scan.tops, key=lambda k: -scan.tops[k]["real"]):
        bucket = scan.tops[name]
        add("  %s%s%s%s" % (
            pad_right(name, 26),
            pad_left(fmt_count(bucket["files"]), 10),
            pad_left(human(bucket["logical"]), 16),
            pad_left(human(bucket["real"]), 16),
        ))
    add("  " + SUB_LINE)
    add("  %s%s%s%s" % (
        pad_right("合计", 26),
        pad_left(fmt_count(scan.total_files), 10),
        pad_left(human(total_logical), 16),
        pad_left(human(scan.total_real), 16),
    ))
    add("")

    # ---- 跨根硬链接 ----
    add("【三】跨根硬链接（剪切后本机仍占用空间的部分）")
    add("  多链接文件总数（st_nlink > 1）        : %s 个" % fmt_count(cross.hard_total))
    add("  另一端也在本根内（剪切后自动释放）    : %s 个" % fmt_count(cross.inside_only))
    add("  另一端在本根之外（剪切后本机仍占用）  : %s 个，合计 %s"
        % (fmt_count(len(cross.records)), human(cross_bytes)))
    if cross.unsupported_reason:
        add("  警告：%s" % cross.unsupported_reason)
        add("        下面的跨根统计为空，**不代表没有硬链接**，请改用盘符路径重跑。")
    if cross.fsutil_failed:
        add("  fsutil 查询失败                       : %s 个（未计入上面的统计）"
            % fmt_count(len(cross.fsutil_failed)))
        for rec in cross.fsutil_failed[:5]:
            add("      - %s" % rec.path)

    if cross.groups:
        add("  按另一端所在的一级目录聚合：")
        for key in sorted(cross.groups, key=lambda k: -int(cross.groups[k]["bytes"])):
            group = cross.groups[key]
            add("    %s  %s 个  %s" % (
                pad_right(key, 22),
                pad_left(fmt_count(int(group["files"])), 6),
                pad_left(human(int(group["bytes"])), 12),
            ))
            for idx, sample in enumerate(group["samples"], 1):
                add("        样例%d: %s" % (idx, sample))
    else:
        add("  未发现跨根硬链接（剪切带走后可以完整释放空间）。")
    add("")

    # ---- 结论 ----
    add("【四】结论")
    add("  1) 把该目录全部剪切到移动硬盘，目标盘需要约 %s 空间。" % human(total_logical))
    add("  2) 本机磁盘只会释放约 %s"
        "（= 总体积 %s - 跨根硬链接 %s）。"
        % (human(release), human(total_logical), human(cross_bytes)))
    if cross.unsupported_reason:
        add("  3) 跨根硬链接无法判定（见【三】的警告），因此上面的空间结论不完整，"
            "请改用盘符路径重跑。")
    elif release < total_logical and cross_bytes > 0:
        src_desc = "、".join(
            sorted(cross.groups, key=lambda k: -int(cross.groups[k]["bytes"]))[:3]
        )
        add("  3) 注意：有 %s 个文件与 %s 等目录共享数据（硬链接），"
            % (fmt_count(len(cross.records)), src_desc))
        add("     剪切走以后这 %s 的物理块仍被那些源目录持有。" % human(cross_bytes))
        add("     想彻底腾空，需要把这些源目录一并处理，或者先运行实体化：")
        add("       python tools\\export_stage.py unlink --go")
        add("     （实体化会让本机额外占用约 %s，但之后剪切能真正释放全部 %s）"
            % (human(cross_bytes), human(total_logical)))
        add("  4) 建议顺序：unlink --go 实体化 → 剪切到移动硬盘 → manifest 生成清单"
            " → 在移动硬盘上 verify 核验。")
    else:
        add("  3) 不存在跨根硬链接，剪切带走后空间可以完整释放，无需额外处理。")
    add("")
    add(SEC_LINE)
    return lines


def cmd_audit(args: argparse.Namespace) -> int:
    """``audit`` 子命令：只读盘点并输出报告。"""
    root = normalize_root(args.root)
    if not os.path.isdir(root):
        print("错误：目录不存在 -> %s" % root)
        return 2

    print("正在扫描：%s" % root)
    print("（只读扫描，不改动任何媒体文件；本命令会覆写本目录下的 %s 与 %s 两份报告）"
          % (REPORT_TXT, REPORT_JSON))
    started = time.time()
    scan = scan_tree(root)
    print("扫描完成：%s 个文件，用时 %s" % (fmt_count(scan.total_files), fmt_elapsed(time.time() - started)))

    print("正在解析硬链接另一端（仅对 nlink>1 的文件调用 fsutil）……")
    cross = find_cross_root_links(root, scan.files)

    generated_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = build_audit_lines(scan, cross, generated_at)
    text = "\n".join(lines)
    print("")
    print(text)

    # 报告文件（utf-8-sig，Excel 双击不乱码）
    # 两份报告**同源同刻**：txt 与 json 用同一份扫描结果、同一个生成时间，
    # 一起重写。历史上 json 要加 --json 才写，导致它常年是旧数据、
    # 与 txt 对不上（txt 12-06 / json 11-05）—— 那比没有更糟。
    report_path = os.path.join(root, REPORT_TXT)
    json_path = os.path.join(root, REPORT_JSON)
    try:
        with open(wp(report_path), "w", encoding="utf-8-sig", newline="\n") as fh:
            fh.write(text.replace("\n", "\r\n"))
        print("")
        print("报告已写入：%s" % report_path)
    except OSError as exc:
        print("")
        print("警告：报告写入失败（%s），以上内容仅供参考。" % exc)

    # JSON 报告**始终**与 txt 一起重写（同源同刻）：同一份扫描结果、同一个
    # generated_at，两份一起落盘。历史上 json 要加 --json 才写，导致它常年
    # 是旧数据、与 txt 对不上（txt 12-06 / json 11-05）—— 那比没有更糟。
    # --json 参数保留只为兼容旧命令行，不再控制是否输出。
    payload = {
        "root": scan.root,
        "generated_at": generated_at,
        "total": {
            "files": scan.total_files,
            "logical_bytes": scan.total_logical,
            "real_bytes": scan.total_real,
            "logical_human": human(scan.total_logical),
            "real_human": human(scan.total_real),
        },
        "top_dirs": [
            {
                "name": name,
                "files": scan.tops[name]["files"],
                "logical_bytes": scan.tops[name]["logical"],
                "real_bytes": scan.tops[name]["real"],
                "hardlink_files": scan.tops[name]["hard"],
            }
            for name in sorted(scan.tops, key=lambda k: -scan.tops[k]["real"])
        ],
        "hardlinks": {
            "total_multi_link_files": cross.hard_total,
            "inside_root_only": cross.inside_only,
            "cross_root_files": len(cross.records),
            "cross_root_bytes": cross.total_bytes,
            "cross_root_human": human(cross.total_bytes),
            "fsutil_failed": len(cross.fsutil_failed),
            "unsupported_reason": cross.unsupported_reason,
            "groups": [
                {
                    "other_dir": key,
                    "files": int(cross.groups[key]["files"]),
                    "bytes": int(cross.groups[key]["bytes"]),
                    "human": human(int(cross.groups[key]["bytes"])),
                    "samples": list(cross.groups[key]["samples"]),
                }
                for key in sorted(cross.groups, key=lambda k: -int(cross.groups[k]["bytes"]))
            ],
            "files": [
                {
                    "rel": rec.rel,
                    "bytes": rec.size,
                    "other_links": rec.outside,
                }
                for rec in cross.records
            ],
        },
        "conclusion": {
            "target_needs_bytes": scan.total_logical,
            "local_release_bytes": max(0, scan.total_logical - cross.total_bytes),
            "vanish_needs_unlink": cross.total_bytes > 0,
            "scan_errors": len(scan.errors),
        },
    }
    try:
        with open(wp(json_path), "w", encoding="utf-8-sig", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        print("JSON 已写入：%s" % json_path)
    except OSError as exc:
        print("警告：JSON 写入失败（%s）。" % exc)

    return 0


# --------------------------------------------------------------------------- #
# 子命令 2：unlink
# --------------------------------------------------------------------------- #

def _cleanup_temp(tmp: str) -> None:
    """清理本工具自己的临时文件。

    只走 ``core.delutil.rm_file``（原生 kernel32 ``DeleteFileW``）。它**不受**
    WorkBuddy 沙箱 shim 影响，是真删：名字消失的同时物理块当场释放，
    ``$RECYCLE.BIN`` 不新增条目。所以这里不需要再提示用户清空回收站。
    """
    if not os.path.exists(wp(tmp)):
        return
    if RM_FILE is not None:
        RM_FILE(tmp)


def unlink_one(path: str, deep: bool = False) -> Tuple[bool, str, int]:
    """把单个硬链接实体化（本目录这份变成独立文件，另一端不受影响）。

    流程：复制到 ``<path>.unlink_tmp`` → 校验大小（``--deep`` 时再比 md5）
    → ``os.replace(tmp, path)`` 原子替换 → 复核 ``st_nlink == 1`` 与大小。

    为什么不用"先删原文件再改名"：在 WorkBuddy 会话里，Python 层的
    ``os.remove`` / ``shutil.rmtree`` 会被 PYTHONPATH 注入的沙箱 shim 接管成
    "先送回收站"（删除只会把名字挪进 ``$RECYCLE.BIN``，物理块仍在，空间不释放，
    还会凭空多一份 50 GB 的回收站垃圾）。``os.replace`` 是重命名语义，旧名字被
    直接解链，不经过删除接口，既干净又没有"文件短暂消失"的窗口。

    Args:
        path: 待实体化的文件绝对路径。
        deep: 是否追加内容级 md5 比对。

    Returns:
        ``(是否成功, 失败原因, 涉及的字节数)``。
    """
    if RM_FILE is None:
        return False, "无法导入 core.delutil.rm_file（%s），拒绝改动文件" % RM_IMPORT_ERROR, 0

    tmp = path + ".unlink_tmp"

    try:
        before = os.stat(wp(path))
    except OSError as exc:
        return False, "无法读取原文件属性: %s" % exc, 0

    if before.st_nlink <= 1:
        return True, "已是独立文件，跳过", 0

    # 上次异常中断可能留下临时文件，先清掉
    if os.path.exists(wp(tmp)):
        _cleanup_temp(tmp)
        if os.path.exists(wp(tmp)):
            return False, "临时文件已存在且无法清除: %s" % tmp, 0

    try:
        shutil.copy2(wp(path), wp(tmp))
    except OSError as exc:
        _cleanup_temp(tmp)
        return False, "复制失败: %s" % exc, 0

    try:
        after = os.stat(wp(tmp))
    except OSError as exc:
        _cleanup_temp(tmp)
        return False, "无法读取临时文件属性: %s" % exc, 0

    if int(after.st_size) != int(before.st_size):
        _cleanup_temp(tmp)
        return False, "复制后大小不一致（原 %d / 新 %d）" % (before.st_size, after.st_size), 0

    if deep:
        try:
            if file_digest(path, "md5") != file_digest(tmp, "md5"):
                _cleanup_temp(tmp)
                return False, "复制后内容 md5 不一致", 0
        except OSError as exc:
            _cleanup_temp(tmp)
            return False, "哈希校验失败: %s" % exc, 0

    # 原子替换：destination 存在时是"替换"语义，旧目录项被文件系统解链，
    # 原 inode 只留下另一端（另一端不受任何影响）。
    try:
        os.replace(wp(tmp), wp(path))
    except OSError as exc:
        _cleanup_temp(tmp)
        return False, "替换失败（原文件未受影响）: %s" % exc, 0

    try:
        final = os.stat(wp(path))
    except OSError as exc:
        return False, "替换后无法读取属性: %s" % exc, 0

    if int(final.st_nlink) != 1:
        return False, "实体化后 st_nlink=%d（预期 1），旧链接可能未被解链" % final.st_nlink, 0

    if int(final.st_size) != int(before.st_size):
        return False, "实体化后大小异常（%d / 预期 %d）" % (final.st_size, before.st_size), 0

    return True, "", before.st_size


def cmd_unlink(args: argparse.Namespace) -> int:
    """``unlink`` 子命令：把跨根硬链接实体化（默认 dry-run）。"""
    root = normalize_root(args.root)
    if not os.path.isdir(root):
        print("错误：目录不存在 -> %s" % root)
        return 2

    print("正在扫描：%s" % root)
    scan = scan_tree(root)
    print("扫描完成：%s 个文件" % fmt_count(scan.total_files))
    print("正在解析硬链接另一端……")
    cross = find_cross_root_links(root, scan.files)

    if cross.fsutil_failed:
        print("")
        print("警告：有 %d 个多链接文件的 fsutil 查询失败，无法判断其另一端，已排除在本次操作之外："
              % len(cross.fsutil_failed))
        for rec in cross.fsutil_failed[:10]:
            print("    - %s" % rec.path)

    if not cross.records:
        print("")
        print("未发现跨根硬链接，无需实体化。")
        if args.go:
            print("（--go 已指定，但没有可执行的操作。）")
        return 0

    total = cross.total_bytes
    print("")
    print(SEC_LINE)
    print("实体化计划（把本目录里与外部共享的硬链接拆成独立文件）")
    print("根目录          : %s" % root)
    print("待处理文件数    : %s 个" % fmt_count(len(cross.records)))
    print("需要额外占用    : %s（实体化后本机新增这么多物理数据）" % human(total))
    print(SEC_LINE)
    print("")

    print("按另一端所在目录分布：")
    for key in sorted(cross.groups, key=lambda k: -int(cross.groups[k]["bytes"])):
        group = cross.groups[key]
        print("  %s  %s 个  %s" % (
            pad_right(key, 22),
            pad_left(fmt_count(int(group["files"])), 6),
            pad_left(human(int(group["bytes"])), 12),
        ))
    print("")

    print("明细（序号 / 大小 / 文件 / 另一端之一）：")
    for idx, rec in enumerate(cross.records, 1):
        print("  [%d/%d] %s" % (idx, len(cross.records), pad_left(human(rec.size), 11)))
        print("        %s" % rec.path)
        if rec.outside:
            print("        另一端: %s" % rec.outside[0])
    print("")

    if not args.go:
        print(SEC_LINE)
        print("当前是预演模式（dry-run），没有改动任何文件。")
        print("确认无误后再执行（会真实修改文件，且本机将额外占用约 %s）：" % human(total))
        print("    python tools\\export_stage.py unlink --go")
        print("也可以直接双击项目根目录下的「归档-实体化.cmd」。")
        print(SEC_LINE)
        return 0

    # ---- 空间预检 ----
    if RM_FILE is None:
        print("错误：无法导入 core.delutil.rm_file（%s）。" % RM_IMPORT_ERROR)
        print("       为避免删除动作落到 os.remove / shutil.rmtree"
              "（在 WorkBuddy 会话里会被沙箱 shim 接管成『挪进回收站』、空间不释放），已中止。")
        return 1

    try:
        usage = shutil.disk_usage(root)
    except OSError as exc:
        print("错误：无法读取目标卷剩余空间（%s），已中止。" % exc)
        return 1

    need = int(total * SPACE_MARGIN)
    print(SEC_LINE)
    print("空间预检")
    print("  实体化需要新增占用 : %s" % human(total))
    print("  含 %.0f%% 余量后要求 : %s" % ((SPACE_MARGIN - 1) * 100, human(need)))
    print("  目标卷当前可用     : %s" % human(usage.free))
    if usage.free < need:
        print("  结果               : 不通过")
        print("")
        print("错误：剩余空间不足，还差 %s。" % human(need - usage.free))
        print("      请先清理该卷空间，或先把部分内容搬走再执行。")
        print("      （未改动任何文件。）")
        print(SEC_LINE)
        return 1
    print("  结果               : 通过")
    print(SEC_LINE)
    print("")

    # ---- 执行 ----
    print("开始实体化……")
    print("")
    started = time.time()
    ok_count = 0
    ok_bytes = 0
    failures: List[Tuple[str, str]] = []
    skipped = 0

    try:
        for idx, rec in enumerate(cross.records, 1):
            print("[%d/%d] %s" % (idx, len(cross.records), rec.rel))
            success, reason, size = unlink_one(rec.path, deep=args.deep)
            if success:
                if size > 0:
                    ok_count += 1
                    ok_bytes += size
                    print("        完成，实体化 %s，当前 st_nlink=1" % human(size))
                else:
                    skipped += 1
                    print("        跳过（%s）" % reason)
            else:
                failures.append((rec.path, reason))
                print("        失败：%s" % reason)
    except KeyboardInterrupt:
        print("")
        print("已被用户中断。已完成 %d 个，失败 %d 个。" % (ok_count, len(failures)))
        print("重新运行本命令会重新扫描，已实体化的文件不会重复处理（nlink 已为 1）。")
        return 130

    elapsed = time.time() - started
    print("")
    print(SEC_LINE)
    print("实体化结束")
    print("  成功 : %d 个" % ok_count)
    print("  失败 : %d 个" % len(failures))
    if skipped:
        print("  跳过 : %d 个（已是独立文件）" % skipped)
    print("  实际新增占用 : %s" % human(ok_bytes))
    print("  耗时 : %s" % fmt_elapsed(elapsed))
    if failures:
        print("")
        print("  失败清单：")
        for path, reason in failures:
            print("    - %s" % path)
            print("      原因：%s" % reason)
        print("  提示：失败项的原文件都完整保留，可重跑本命令（已实体化的会自动跳过）。")
        print("  注意：失败项可能是文件被别的进程占用。实体化本身走「复制 + 原子替换」，")
        print("        没有调用删除接口，回收站不会新增条目。")
    else:
        print("")
        print("  全部处理完成，现在可以安全地把整个目录剪切到移动硬盘，空间会完整释放。")
        print("  说明：实体化走「复制 + 原子替换」，没有调用删除接口，回收站不会新增条目。")
    print(SEC_LINE)
    return 0 if not failures else 1


# --------------------------------------------------------------------------- #
# 子命令 3：manifest
# --------------------------------------------------------------------------- #

MANIFEST_HEADER = ["相对路径", "字节数", "修改时间", "sha256"]


def read_manifest_index(path: str) -> Dict[str, Tuple[int, str, str]]:
    """读取已存在的清单，建立 ``相对路径 -> (字节数, 修改时间, sha256)`` 索引。

    同一个相对路径出现多次时以最后一行为准（断点续跑会追加新行）。

    Args:
        path: 清单文件路径。

    Returns:
        索引字典；文件不存在或不可读时返回空字典。
    """
    index: Dict[str, Tuple[int, str, str]] = {}
    if not os.path.isfile(path):
        return index
    try:
        with open(path, "r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.reader(fh):
                if not row or len(row) < 4:
                    continue
                rel = row[0]
                if rel.strip() == MANIFEST_HEADER[0]:
                    continue
                try:
                    size = int(row[1])
                except (TypeError, ValueError):
                    continue
                index[rel] = (size, row[2], (row[3] or "").strip())
    except OSError:
        return index
    return index


def cmd_manifest(args: argparse.Namespace) -> int:
    """``manifest`` 子命令：生成 CSV 清单，支持断点续跑。"""
    root = normalize_root(args.root)
    if not os.path.isdir(root):
        print("错误：目录不存在 -> %s" % root)
        return 2

    print("正在扫描：%s" % root)
    scan = scan_tree(root)
    total = scan.total_files
    print("扫描完成：%s 个文件，合计 %s" % (fmt_count(total), human(scan.total_logical)))
    if scan.errors:
        print("提示：有 %d 个条目读取失败，已跳过。" % len(scan.errors))

    today = datetime.date.today().strftime("%Y%m%d")
    out_path = os.path.join(root, "_manifest_%s.csv" % today)
    existing = read_manifest_index(out_path)
    resumed = len(existing) > 0

    print("")
    print(SEC_LINE)
    print("清单文件 : %s" % out_path)
    print("模式     : %s" % ("--hash 全量计算 sha256" if args.hash else "只记录路径/大小/时间（不算哈希）"))
    if resumed:
        print("断点续跑 : 已存在 %s 条记录，路径+大小+修改时间都一致的将跳过" % fmt_count(len(existing)))
    else:
        print("断点续跑 : 尚无记录，本次全量写入")
    print(SEC_LINE)
    print("")

    need_header = (not os.path.exists(out_path)) or os.path.getsize(out_path) == 0
    mode = "w" if need_header else "a"
    encoding = "utf-8-sig" if need_header else "utf-8"

    log_fh = None
    if args.hash:
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            log_fh = open(  # noqa: SIM115 (需跨循环持有)
                os.path.join(LOG_DIR, "export_manifest.log"),
                "a",
                encoding="utf-8",
                newline="\n",
            )
        except OSError as exc:
            print("提示：日志文件不可写（%s），仅输出到控制台。" % exc)
            log_fh = None

    processed = 0
    cum_bytes = 0
    written = 0
    skipped = 0
    hashed = 0
    updated = 0
    failures: List[Tuple[str, str]] = []
    started = time.time()
    last_report = started
    finished = False

    try:
        with open(wp(out_path), mode, encoding=encoding, newline="") as fh:
            writer = csv.writer(fh)
            if need_header:
                writer.writerow(MANIFEST_HEADER)
                fh.flush()

            for rec in scan.files:
                processed += 1
                cum_bytes += rec.size
                mtime_str = fmt_mtime(rec.mtime)

                prev = existing.get(rec.rel)
                # 续跑判定：路径 + 字节数 + 修改时间三者一致才算"同一份内容"。
                # 但若本次要求计算哈希、而已有记录里没有哈希（例如先跑过一次不加 --hash 的清单），
                # 仍然必须补算，否则哈希永远补不上。
                need_hash = bool(args.hash) and (prev is not None and not prev[2])
                if (prev is not None and prev[0] == rec.size
                        and prev[1] == mtime_str and not need_hash):
                    skipped += 1
                else:
                    sha = ""
                    if args.hash:
                        if rec.size >= LARGE_FILE_NOTICE:
                            print("  正在读取大文件 %s（%s）……" % (rec.rel, human(rec.size)))
                        try:
                            sha = file_sha256(rec.path)
                        except OSError as exc:
                            failures.append((rec.path, str(exc)))
                            sha = ""
                        else:
                            hashed += 1
                            if log_fh is not None:
                                log_fh.write("[%s] %s/%s %s %s\n" % (
                                    datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                    fmt_count(hashed), fmt_count(total),
                                    pad_left(human(rec.size), 11), rec.rel,
                                ))
                                log_fh.flush()
                    writer.writerow([rec.rel, rec.size, mtime_str, sha])
                    fh.flush()
                    written += 1
                    if prev is not None:
                        updated += 1

                # 每 200 个文件或每 15 秒汇报一次，避免大文件哈希期间长时间没有输出
                now = time.time()
                if processed % 200 == 0 or (now - last_report) >= 15.0 or processed == total:
                    percent = processed * 100.0 / total if total else 100.0
                    print("已处理 %s/%s (%.1f%%) 累计 %s" % (
                        fmt_count(processed), fmt_count(total), percent, human(cum_bytes),
                    ))
                    last_report = now

        finished = True
    except KeyboardInterrupt:
        print("")
        print("已中断。已写入 %s 条记录，重跑本命令会从断点继续（不会重复计算哈希）。"
              % fmt_count(written))
        return 130
    finally:
        if log_fh is not None:
            log_fh.close()

    elapsed = time.time() - started
    if not finished:
        return 130

    merged = 0
    if updated > 0:
        try:
            merged = compact_manifest(out_path)
        except OSError as exc:
            print("")
            print("警告：清单整理失败（%s）。文件里可能存在同一路径的多行记录，"
                  "校验时以最后一行为准，不影响正确性。" % exc)

    print("")
    print(SEC_LINE)
    print("清单生成完毕")
    print("  文件总数   : %s 个" % fmt_count(total))
    print("  总体积     : %s" % human(scan.total_logical))
    print("  本次写入   : %s 条" % fmt_count(written))
    if updated:
        print("  补写/更新  : %s 条（内容有变或补算哈希）" % fmt_count(updated))
    print("  跳过（续跑）: %s 条" % fmt_count(skipped))
    if args.hash:
        print("  已算哈希   : %s 个" % fmt_count(hashed))
    if merged:
        print("  清单整理   : 合并重复记录后共 %s 条" % fmt_count(merged))
    print("  耗时       : %s" % fmt_elapsed(elapsed))
    print("  清单文件   : %s" % out_path)
    if log_fh is not None:
        print("  过程日志   : %s" % os.path.join(LOG_DIR, "export_manifest.log"))
    if failures:
        print("")
        print("  有 %d 个文件哈希失败（该行 sha256 留空，其余字段正常）：" % len(failures))
        for path, reason in failures[:MAX_SHOW]:
            print("    - %s" % path)
            print("      原因：%s" % reason)
    print("")
    print("  下一步：把目录剪切到移动硬盘后，在移动硬盘上执行")
    print("     python tools\\export_stage.py verify --manifest \"%s\" --target <移动硬盘盘符>" % out_path)
    print(SEC_LINE)
    return 0 if not failures else 1


# --------------------------------------------------------------------------- #
# 子命令 4：verify
# --------------------------------------------------------------------------- #

def read_manifest_rows(path: str) -> List[Tuple[str, int, str, str]]:
    """读取清单为列表，同一相对路径以最后一行为准。

    Args:
        path: 清单文件路径。

    Returns:
        ``[(相对路径, 字节数, 修改时间, sha256), ...]``，保持文件出现顺序。
    """
    order: List[str] = []
    store: Dict[str, Tuple[str, int, str, str]] = {}
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.reader(fh):
            if not row or len(row) < 4:
                continue
            rel = row[0]
            if rel.strip() == MANIFEST_HEADER[0]:
                continue
            try:
                size = int(row[1])
            except (TypeError, ValueError):
                continue
            if rel not in store:
                order.append(rel)
            store[rel] = (rel, size, row[2], (row[3] or "").strip())
    return [store[rel] for rel in order]


def compact_manifest(path: str) -> int:
    """把清单里同一相对路径的多行记录合并为一行（保留最后一次写入的那行）。

    断点续跑采用"追加"写入（这样 Ctrl+C 之后重跑不丢已算结果），代价是同一路径
    可能出现多行。全部处理完成后调用本函数整理成干净的单行清单。

    Args:
        path: 清单文件路径。

    Returns:
        整理后的记录条数。

    Raises:
        OSError: 读写失败时抛出（调用方负责提示，原文件保持可用）。
    """
    rows = read_manifest_rows(path)
    tmp = path + ".compact_tmp"
    with open(wp(tmp), "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(MANIFEST_HEADER)
        for rel, size, mtime_str, sha in rows:
            writer.writerow([rel, size, mtime_str, sha])
    os.replace(wp(tmp), wp(path))
    return len(rows)


def _normalize_target(target: str) -> str:
    """把 ``G:`` 这类裸盘符补成 ``G:\\``。"""
    value = target.strip().strip('"')
    if len(value) == 2 and value[1] == ":":
        value += "\\"
    return os.path.abspath(os.path.expanduser(value))


def cmd_verify(args: argparse.Namespace) -> int:
    """``verify`` 子命令：在移动硬盘上按清单核验。"""
    manifest_path = os.path.abspath(os.path.expanduser(args.manifest.strip().strip('"')))
    if not os.path.isfile(manifest_path):
        print("错误：清单文件不存在 -> %s" % manifest_path)
        return 2

    target = _normalize_target(args.target)
    if not os.path.isdir(target):
        print("错误：目标目录不存在 -> %s" % target)
        print("      请确认移动硬盘已插入，且盘符正确。")
        return 2

    try:
        rows = read_manifest_rows(manifest_path)
    except OSError as exc:
        print("错误：无法读取清单（%s）。" % exc)
        return 2

    if not rows:
        print("错误：清单里没有任何有效记录 -> %s" % manifest_path)
        return 2

    source_root = normalize_root(args.root)
    total = len(rows)
    expected_bytes = sum(r[1] for r in rows)
    hash_rows = sum(1 for r in rows if r[3])

    print(SEC_LINE)
    print("核验开始")
    print("  清单文件 : %s" % manifest_path)
    print("  目标位置 : %s" % target)
    print("  记录条数 : %s 个，期望体积 %s" % (fmt_count(total), human(expected_bytes)))
    print("  含哈希   : %s 条%s" % (
        fmt_count(hash_rows),
        "（其余仅比对大小）" if hash_rows < total else "",
    ))
    if args.deep and hash_rows < total:
        print("  --deep   : 对清单中无哈希的记录，现场比对源文件与目标文件的 sha256")
    print(SEC_LINE)
    print("")

    started = time.time()
    missing: List[Tuple[str, int]] = []
    size_bad: List[Tuple[str, int, int]] = []
    hash_bad: List[Tuple[str, str]] = []
    ok_count = 0
    ok_bytes = 0
    deep_checked = 0
    deep_skipped = 0

    for idx, (rel, size, _mtime, sha) in enumerate(rows, 1):
        rel_norm = rel.replace("/", "\\").strip("\\")
        dst = os.path.join(target, *rel_norm.split("\\"))
        try:
            exists = os.path.exists(wp(dst))
        except OSError:
            exists = False

        if not exists:
            missing.append((rel, size))
            continue

        try:
            st = os.stat(wp(dst))
        except OSError as exc:
            missing.append((rel + "（无法读取：%s）" % exc, size))
            continue

        if int(st.st_size) != int(size):
            size_bad.append((rel, size, int(st.st_size)))
            continue

        if sha:
            try:
                actual = file_sha256(dst)
            except OSError as exc:
                hash_bad.append((rel, "无法读取目标文件：%s" % exc))
                continue
            if actual != sha.lower():
                hash_bad.append((rel, "期望 %s… 实际 %s…" % (sha[:12], actual[:12])))
                continue
        elif args.deep:
            src = os.path.join(source_root, *rel_norm.split("\\"))
            if os.path.exists(wp(src)):
                try:
                    if file_sha256(src) != file_sha256(dst):
                        hash_bad.append((rel, "现算 sha256 不一致"))
                        continue
                    deep_checked += 1
                except OSError as exc:
                    hash_bad.append((rel, "现算哈希失败：%s" % exc))
                    continue
            else:
                deep_skipped += 1

        ok_count += 1
        ok_bytes += size

        if idx % 200 == 0:
            print("已核验 %s/%s (%.1f%%)" % (fmt_count(idx), fmt_count(total), idx * 100.0 / total))

    elapsed = time.time() - started

    def dump(title: str, items: List[str]) -> None:
        if not items:
            return
        print("")
        print("%s（共 %d 条，显示前 %d 条）" % (title, len(items), min(len(items), MAX_SHOW)))
        for line in items[:MAX_SHOW]:
            print("    - %s" % line)

    print("")
    dump("缺失文件", ["%s  (%s)" % (rel, human(size)) for rel, size in missing])
    dump("大小不符", ["%s  期望 %s，实际 %s" % (rel, human(exp), human(act))
                      for rel, exp, act in size_bad])
    dump("哈希不符", ["%s  %s" % (rel, note) for rel, note in hash_bad])

    print("")
    print(SEC_LINE)
    print("核验结果")
    print("  通过     : %s 个（%s）" % (fmt_count(ok_count), human(ok_bytes)))
    print("  缺失     : %s 个" % fmt_count(len(missing)))
    print("  大小不符 : %s 个" % fmt_count(len(size_bad)))
    print("  哈希不符 : %s 个" % fmt_count(len(hash_bad)))
    if args.deep:
        print("  现算深比对: %s 个%s" % (
            fmt_count(deep_checked),
            "，源文件不可用跳过 %s 个" % fmt_count(deep_skipped) if deep_skipped else "",
        ))
    print("  耗时     : %s" % fmt_elapsed(elapsed))
    print(SEC_LINE)

    problem = len(missing) + len(size_bad) + len(hash_bad)
    if problem == 0:
        print("")
        print("全部 %s 个文件校验通过" % fmt_count(ok_count))
        return 0

    print("")
    print("核验未通过：共 %d 个问题，请按上面的清单处理。" % problem)
    return 1


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    """构造命令行解析器。"""
    parser = argparse.ArgumentParser(
        prog="export_stage.py",
        description="出口暂存区工具：审计硬链接 / 实体化 / 生成清单 / 核验移动硬盘",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python tools\\export_stage.py audit\n"
            "  python tools\\export_stage.py audit --json\n"
            "  python tools\\export_stage.py unlink            (预演，不改动)\n"
            "  python tools\\export_stage.py unlink --go\n"
            "  python tools\\export_stage.py manifest --hash\n"
            "  python tools\\export_stage.py verify --manifest F:\\媒体提取\\_manifest_20260205.csv --target G:\n"
        ),
    )
    sub = parser.add_subparsers(dest="cmd")

    p_audit = sub.add_parser(
        "audit",
        help="只读盘点：文件数 / 体积 / 真实占用 / 跨根硬链接 / 结论"
             "（不改动媒体文件；会重写目标目录下的 %s 与 %s）"
             % (REPORT_TXT, REPORT_JSON))
    p_audit.add_argument("--root", default=DEFAULT_ROOT, help="暂存区根目录，默认 %s" % DEFAULT_ROOT)
    p_audit.add_argument(
        "--json", action="store_true",
        help="兼容旧命令行：JSON 报告现在始终与 %s 一起生成，不再由本参数控制" % REPORT_JSON)

    p_unlink = sub.add_parser("unlink", help="把跨根硬链接实体化成独立文件（默认只预演）")
    p_unlink.add_argument("--root", default=DEFAULT_ROOT, help="暂存区根目录，默认 %s" % DEFAULT_ROOT)
    p_unlink.add_argument("--go", action="store_true", help="真正执行（不加则只预演）")
    p_unlink.add_argument("--deep", action="store_true", help="复制后追加 md5 内容比对（更慢更稳）")

    p_manifest = sub.add_parser("manifest", help="生成 CSV 清单，支持断点续跑")
    p_manifest.add_argument("--root", default=DEFAULT_ROOT, help="暂存区根目录，默认 %s" % DEFAULT_ROOT)
    p_manifest.add_argument("--hash", action="store_true", help="计算 sha256（全量 71GB 较慢）")

    p_verify = sub.add_parser("verify", help="在移动硬盘上按清单核验")
    p_verify.add_argument("--manifest", required=True, help="清单 CSV 路径")
    p_verify.add_argument("--target", required=True, help="移动硬盘盘符或目录，例如 G: 或 G:\\媒体提取")
    p_verify.add_argument("--root", default=DEFAULT_ROOT, help="源目录（--deep 现算比对时用），默认 %s" % DEFAULT_ROOT)
    p_verify.add_argument("--deep", action="store_true", help="清单无哈希时，现场比对源文件与目标文件的 sha256")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    """程序入口。

    Args:
        argv: 命令行参数（不含程序名）；为 ``None`` 时取 ``sys.argv[1:]``。

    Returns:
        进程退出码。
    """
    # 控制台兜底：本机控制台可能不支持某些字符，避免 UnicodeEncodeError 直接崩掉。
    #
    # 只设 errors="replace" 是**不够的**：非 UTF-8 本地环境（例如 cp1252 的英文
    # Windows）下，中文会被**静默替换成问号**（实测 `?????? ?? ?????`，退出码 0、
    # 零报错），审计报告里的中文目录名全丢而用户看不出出错 —— 比崩了更糟。
    # 所以这里必须同时把 encoding 钉成 UTF-8（与 tools/ 下其余 CLI 一致）。
    #
    # 注意：只改 stdout/stderr。L415 的 fsutil 子进程 `encoding="gbk"` **必须保留** ——
    # fsutil 是 Windows 命令行工具，输出就是 OEM/ANSI 码页，改 utf-8 反而乱码。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    args_list = list(sys.argv[1:] if argv is None else argv)
    if not args_list:
        args_list = ["audit"]
    elif args_list[0].startswith("-") and args_list[0] not in ("-h", "--help"):
        # 允许省略子命令：`export_stage.py --root X` 等价于 `audit --root X`
        args_list = ["audit"] + args_list

    parser = build_parser()
    args = parser.parse_args(args_list)

    if args.cmd is None:
        parser.print_help()
        return 0

    try:
        if args.cmd == "audit":
            return cmd_audit(args)
        if args.cmd == "unlink":
            return cmd_unlink(args)
        if args.cmd == "manifest":
            return cmd_manifest(args)
        if args.cmd == "verify":
            return cmd_verify(args)
    except KeyboardInterrupt:
        print("")
        print("已被用户中断。")
        return 130

    parser.print_help()
    return 2


if __name__ == "__main__":
    # stdout/stderr 的 UTF-8 编码保护在 main() 开头统一做（对 stdout 和 stderr 都管），
    # 这里不再重复设置，免得两处口径不一致。
    sys.exit(main())
