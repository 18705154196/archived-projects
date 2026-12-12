"""配置加载与数据目录自动探测。"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

APP_NAME = "qqvc"

# 常见 QQ 数据根目录候选（按优先级）
_DEFAULT_ROOTS = [
    r"D:\Documents\Tencent Files",
    r"C:\Users\{user}\Documents\Tencent Files",
    r"E:\Documents\Tencent Files",
    r"F:\Documents\Tencent Files",
    r"D:\Tencent Files",
    r"C:\Tencent Files",
]

# 账号目录名形如纯数字
_QQ_DIR_RE = re.compile(r"^\d{5,12}$")

# 视频扩展名（QQ 缓存里主要是 mp4，兼容其他容器）
VIDEO_EXTS = {".mp4", ".flv", ".mkv", ".avi", ".mov", ".wmv", ".ts", ".m4v", ".3gp"}


@dataclass
class AccountInfo:
    """一个 QQ 账号的缓存情况。"""

    qq: str
    base: Path           # ...\Tencent Files\<QQ>
    video_dirs: list[Path] = field(default_factory=list)
    file_dirs: list[Path] = field(default_factory=list)
    is_active: bool = False
    last_mtime: float = 0.0

    @property
    def display_sources(self) -> list[Path]:
        return [*self.video_dirs, *self.file_dirs]


@dataclass
class Config:
    raw: dict[str, Any] = field(default_factory=dict)
    base_dir: Path = field(default_factory=Path.cwd)

    # ---- 路径类配置 ----
    @property
    def roots(self) -> list[Path]:
        paths = self.raw.get("qq_data_roots") or []
        return [Path(os.path.expandvars(os.path.expanduser(str(p)))) for p in paths]

    @property
    def accounts(self) -> list[str]:
        return [str(a) for a in (self.raw.get("accounts") or [])]

    @property
    def output_dir(self) -> Path:
        p = str(self.raw.get("output_dir") or "").strip()
        if not p:
            # 便携版出厂状态：空值 → 按可用磁盘规则自动选（D → F → 程序目录/data），
            # 绝不退回到程序目录（那是 C 盘，空间小）。
            try:
                from qqvc.paths import OUTPUT_DIR
                return OUTPUT_DIR
            except Exception:
                return self.base_dir / "output"
        out = Path(os.path.expandvars(os.path.expanduser(p)))
        return out if out.is_absolute() else (self.base_dir / out)

    @property
    def extra_source_dirs(self) -> list[Path]:
        paths = self.raw.get("extra_source_dirs") or []
        return [Path(os.path.expandvars(os.path.expanduser(str(p)))) for p in paths]

    # ---- 行为配置 ----
    @property
    def min_size_kb(self) -> int:
        return int(self.raw.get("min_size_kb", 64))

    @property
    def stable_seconds(self) -> int:
        return int(self.raw.get("stable_seconds", 8))

    @property
    def poll_interval_seconds(self) -> int:
        return int(self.raw.get("poll_interval_seconds", 30))

    @property
    def copy_cover(self) -> bool:
        return bool(self.raw.get("copy_cover", True))

    @property
    def move_instead_of_copy(self) -> bool:
        return bool(self.raw.get("move_instead_of_copy", False))

    @property
    def cleanup_inbox_after_archive(self) -> bool:
        """协议端归档成功后，是否删除 inbox 里的中间文件。

        inbox 只是下载中转站，不清理的话视频会存两份（inbox + output），
        白白多占一倍磁盘。默认开启。
        """
        return bool(self.raw.get("cleanup_inbox_after_archive", True))

    @property
    def organize(self) -> str:
        """flat | by_date | by_group"""
        return str(self.raw.get("organize", "by_group")).lower()

    @property
    def date_folders(self) -> bool:
        return bool(self.raw.get("date_folders", True))

    @property
    def group_mappings(self) -> dict[str, str]:
        return dict(self.raw.get("group_mappings") or {})

    @property
    def baseline_epoch(self) -> float:
        return float(self.raw.get("baseline_epoch", 0))

    @property
    def video_exts(self) -> set[str]:
        exts = self.raw.get("video_extensions")
        if exts:
            return {("." + e.lstrip(".")).lower() for e in exts}
        return set(VIDEO_EXTS)

    def save(self) -> None:
        path = self.base_dir / "config" / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self.raw, ensure_ascii=False, indent=2), encoding="utf-8"
        )


def default_config(base_dir: Path) -> Config:
    return Config(
        raw={
            "qq_data_roots": [],
            "accounts": [],
            "output_dir": str(base_dir / "output"),
            "extra_source_dirs": [],
            "organize": "by_group",
            "date_folders": True,
            "min_size_kb": 64,
            "stable_seconds": 8,
            "poll_interval_seconds": 30,
            "copy_cover": True,
            "move_instead_of_copy": False,
            "cleanup_inbox_after_archive": True,
            "video_extensions": sorted(e.lstrip(".") for e in VIDEO_EXTS),
            "group_mappings": {},
            "baseline_epoch": 0,
        },
        base_dir=base_dir,
    )


def load_config(base_dir: Path | None = None) -> Config:
    base = Path(base_dir) if base_dir else Path(__file__).resolve().parents[2]
    path = base / "config" / "config.json"
    if not path.exists():
        cfg = default_config(base)
        cfg.save()
        return cfg
    data = json.loads(path.read_text(encoding="utf-8"))
    return Config(raw=data, base_dir=base)


# --------------------------------------------------------------------------
# 目录探测
# --------------------------------------------------------------------------
def _expand_root(root: Path) -> Path:
    s = str(root).replace("{user}", os.environ.get("USERNAME", ""))
    return Path(s)


def discover_roots() -> list[Path]:
    """在常见位置找 Tencent Files 根目录。"""
    found: list[Path] = []
    seen: set[str] = set()
    for cand in _DEFAULT_ROOTS:
        p = _expand_root(Path(cand))
        if p.exists():
            key = str(p).lower()
            if key not in seen:
                seen.add(key)
                found.append(p)
    return found


def scan_account(base: Path) -> AccountInfo | None:
    """检查一个账号目录，返回其中可用的视频/文件来源路径。"""
    qq = base.name
    if not _QQ_DIR_RE.match(qq):
        return None
    if not base.is_dir():
        return None

    info = AccountInfo(qq=qq, base=base)

    # 1) 聊天内视频缓存：<QQ>\Video
    v1 = base / "Video"
    if v1.is_dir():
        info.video_dirs.append(v1)

    # 2) 群文件/离线文件接收目录：<QQ>\FileRecv
    frecv = base / "FileRecv"
    if frecv.is_dir():
        info.file_dirs.append(frecv)

    # 3) 部分版本把视频放在 QQ 子目录
    v2 = base / "QQ" / "Video"
    if v2.is_dir():
        info.video_dirs.append(v2)

    # 活跃度判断：取所有来源目录的最新修改时间
    mtimes: list[float] = []
    for d in info.display_sources:
        try:
            mtimes.append(d.stat().st_mtime)
        except OSError:
            continue
    info.last_mtime = max(mtimes) if mtimes else 0.0
    return info


def discover_accounts(cfg: Config) -> list[AccountInfo]:
    """探测所有账号；配置里指定了 roots/accounts 时优先用它们。"""
    roots = cfg.roots or discover_roots()
    accounts: list[AccountInfo] = []
    seen: set[str] = set()

    for root in roots:
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if not child.is_dir():
                continue
            if not _QQ_DIR_RE.match(child.name):
                continue
            if cfg.accounts and child.name not in cfg.accounts:
                continue
            if child.name in seen:
                continue
            info = scan_account(child)
            if info and info.display_sources:
                seen.add(child.name)
                accounts.append(info)

    # 按最近修改时间排序，最新的排最前
    accounts.sort(key=lambda a: a.last_mtime, reverse=True)
    return accounts


def mark_active(accounts: list[AccountInfo]) -> AccountInfo | None:
    """把最近有写入的账号标为 active（通常就是当前登录的账号）。"""
    if not accounts:
        return None
    latest = max(accounts, key=lambda a: a.last_mtime)
    for a in accounts:
        a.is_active = a is latest
    return latest
