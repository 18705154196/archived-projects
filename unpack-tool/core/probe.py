"""扫描与识别：找出待解的压缩包，并把分卷归并成「一个任务」。

分卷规则（决定只解首卷，避免把 z01/part2 当成独立包重复解）：
  aaa.7z.001 + 002 ...          -> 只取 aaa.7z.001
  aaa.zip + aaa.z01/z02 ...     -> 只取 aaa.zip
  aaa.part1.rar / part01.rar    -> 只取首卷
  aaa.rar + aaa.r00/r01 ...     -> 只取 aaa.rar
  aaa.001 (无主名)              -> 只取 aaa.001
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

# 单卷压缩格式（直接作为任务）
_SINGLE = {
    ".zip", ".zipx", ".jar", ".war", ".ear", ".apk", ".epub", ".ipa",
    ".7z", ".rar", ".tar", ".gz", ".tgz", ".bz2", ".tbz", ".tbz2",
    ".xz", ".txz", ".zst", ".tzst", ".lzma", ".lz", ".z", ".taz",
    ".cab", ".iso", ".arj", ".lzh", ".lha", ".zoo", ".cpio",
    ".rpm", ".deb", ".cramfs", ".squashfs", ".wim", ".swm", ".esd",
    ".msi", ".chm", ".dmg", ".udf", ".xar", ".pkg",
}

# 复合扩展名（tar 家族）：整体识别，不能被最后一段吞掉
_COMBINED = (
    ".tar.gz", ".tar.bz2", ".tar.xz", ".tar.zst", ".tar.Z", ".tar.lz",
    ".tar.lzma", ".tar.z", ".tgz", ".tbz2",
)

# 分卷成员（不该被当成独立任务）
_VOLUME_PART = re.compile(
    r"\.(?:z\d{2}|r\d{2}|\d{3})$|\.part\d+\.rar$", re.I
)
# 分卷首卷
_FIRST_VOL = re.compile(
    r"^(?P<base>.+?)\.(?:part0*1\.rar|7z\.001|001)$", re.I
)


@dataclass
class Task:
    path: Path            # 要解压的文件（分卷时为首卷）
    kind: str             # 格式标签（用于显示）
    size: int             # 首卷字节数
    volumes: int = 1      # 分卷数量
    group_bytes: int = 0  # 全组字节（含分卷）
    members: list[Path] = field(default_factory=list)  # 整组成员（删除原包时要用）

    @property
    def stem(self) -> str:
        """去掉压缩扩展名后的名字，用于做输出子目录名。"""
        n = self.path.name
        low = n.lower()
        # 先削分卷后缀（.7z.001 / .part1.rar / .001 / .z01）
        m = re.search(r"\.(?:7z|part0*\d+\.rar|z\d{2}|r\d{2}|\d{3})$", low)
        if m:
            inner = n[: m.start()]
            for c in _COMBINED:
                if inner.lower().endswith(c):
                    return inner[: -len(c)]
            s = os.path.splitext(inner)[1]
            return inner[: -len(s)] if s else inner
        for c in _COMBINED:
            if low.endswith(c):
                return n[: -len(c)]
        s = self.path.suffix
        return n[: -len(s)] if s else n


def _ext_of(name: str) -> str:
    """真实格式扩展名。分卷会先剥掉卷号再判断，例如 a.7z.001 -> .7z。"""
    low = name.lower()
    for c in _COMBINED:
        if low.endswith(c):
            return c
    m = re.search(r"\.(7z\.\d{3}|zip\.\d{3}|part0*\d+\.rar|z\d{2}|r\d{2}|\d{3})$", low)
    if m:
        token = m.group(1)
        if token.startswith("7z."):
            return ".7z"
        if token.startswith("zip."):
            return ".zip"
        if token.startswith("part"):
            return ".rar"
        if token.startswith("z") and token[1:].isdigit():
            return ".zip"
        if token.startswith("r") and token[1:].isdigit():
            return ".rar"
        if token == "7z":
            return ".7z"
        return ".split"      # 裸 .001/.002：7-Zip 的 Split 容器
    return os.path.splitext(low)[1]


def is_archive_name(name: str) -> bool:
    """宽松收集：真压缩包 + 任何分卷成员（成员稍后会被归并掉）。"""
    if name.startswith("!!!"):
        return False          # 安全类软件的诱饵文件，绝不碰
    if _ext_of(name) in _SINGLE or _ext_of(name) in _COMBINED:
        return True
    return bool(_VOLUME_PART.search(name))


def scan(paths: list[str | Path], recursive: bool = True) -> list[Task]:
    """扫描目录/文件，返回去重后的任务列表（分卷已归并为单任务）。"""
    found: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_file():
            if is_archive_name(p.name):
                found.append(p)
            continue
        if not p.is_dir():
            continue
        if recursive:
            for root, dirs, files in os.walk(p):
                dirs[:] = [d for d in dirs if not _skip_dir(d)]
                for f in files:
                    if is_archive_name(f):
                        found.append(Path(root) / f)
        else:
            with os.scandir(p) as it:
                for e in it:
                    if e.is_file() and is_archive_name(e.name):
                        found.append(Path(e.path))

    return _merge_volumes(found)


def _skip_dir(name: str) -> bool:
    return name in ("$RECYCLE.BIN", "System Volume Information", ".git") or name.startswith("!")


def _merge_volumes(files: list[Path]) -> list[Task]:
    """把分卷成员折叠掉，只保留首卷，并统计分卷数与总字节。"""
    by_dir: dict[Path, list[Path]] = {}
    for f in files:
        by_dir.setdefault(f.parent, []).append(f)

    tasks: list[Task] = []
    seen: set[Path] = set()

    for parent, group in by_dir.items():
        names = {p.name.lower(): p for p in group}
        # 已作为成员被吸收的文件
        absorbed: set[str] = set()

        # 1) .z01 系列 -> 归属同名 .zip
        for low, p in names.items():
            if re.search(r"\.z\d{2}$", low):
                base = re.sub(r"\.z\d{2}$", ".zip", low)
                if base in names:
                    absorbed.add(low)
        # 2) .r00 系列 -> 归属同名 .rar
        for low, p in names.items():
            if re.search(r"\.r\d{2}$", low):
                base = re.sub(r"\.r\d{2}$", ".rar", low)
                if base in names:
                    absorbed.add(low)
        # 3) .7z.002+ / .002+ -> 归属 .001
        for low, p in names.items():
            m = re.search(r"^(.+)\.(7z\.)?(\d{3})$", low)
            if m and not low.endswith(".001"):
                first = f"{m.group(1)}.{m.group(2) or ''}001"
                if first in names:
                    absorbed.add(low)
        # 4) part2.rar+ -> 归属 part1
        for low, p in names.items():
            m = re.match(r"^(.+?)\.part(\d+)\.rar$", low)
            if m and int(m.group(2)) > 1:
                stem = m.group(1)
                for cand in (f"{stem}.part1.rar", f"{stem}.part01.rar",
                             f"{stem}.part001.rar"):
                    if cand in names:
                        absorbed.add(low)
                        break

        for low, p in names.items():
            if low in absorbed or p in seen:
                continue
            seen.add(p)
            tasks.append(_make_task(p, names, low))

    tasks.sort(key=lambda t: (str(t.path.parent).lower(), t.path.name.lower()))
    return tasks


def order(tasks: list[Task], small_first: bool = True) -> list[Task]:
    """按体积从小到大排（默认）。

    为什么小包优先：试密码这一步跟包大小几乎无关（错误密码在第一个加密头就失败，
    不读正文），但**命中之后**的差别很大——小包解压快、占盘少、不会把磁盘 IO 占满；
    而且同一批包常常共用一个密码，先破大包要等几十分钟，先破小包能立刻带走一批。

    分卷包按整组体积（group_bytes）算，避免把「首卷很小但总共几十 GB」的包排到前面。
    """
    if not small_first:
        return sorted(tasks, key=lambda t: (-max(t.group_bytes, t.size), t.path.name.lower()))
    return sorted(tasks, key=lambda t: (max(t.group_bytes, t.size), t.path.name.lower()))


def _make_task(p: Path, names: dict[str, Path], low: str) -> Task:
    """组装任务，并把同一组的分卷成员都收进 members（删除原包时要整组删）。"""
    kind = _ext_of(p.name).lstrip(".")
    members = [p]
    total = _size(p)

    base = ""
    if low.endswith(".001"):
        base = re.sub(r"\.001$", "", low, flags=re.I)
    elif re.search(r"\.part0*1\.rar$", low, flags=re.I):
        base = re.sub(r"\.part0*1\.rar$", "", low, flags=re.I)
    elif low.endswith(".zip") or low.endswith(".rar"):
        base = low[:-4]

    if base:
        pat = re.compile(r"^" + re.escape(base) + r"\.(?:\d{3}|z\d{2}|r\d{2}|part\d+\.rar)$",
                         re.I)
        for other_low, other in names.items():
            if other_low == low or other in members:
                continue
            if pat.match(other_low):
                members.append(other)
                total += _size(other)

    return Task(path=p, kind=kind, size=_size(p), volumes=len(members),
                group_bytes=total, members=members)


def _size(p: Path) -> int:
    try:
        return p.stat().st_size
    except OSError:
        return 0
