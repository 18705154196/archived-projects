"""跨机路径解析（换笔记本能用的关键）。

背景：产物要放D/F 盘（C 盘空间小），但换到新笔记本后 D 盘可能不存在、
路径也可能不一样。所以**不能**在任何模块里写死 "D:\\qq-video-collector"。

本模块给出统一的三类路径：
  - DATA_ROOT   数据根（inbox / output / napcat 的父目录）
  - QQ_DATA_ROOT QQ 官方数据根（含 "Tencent Files"，登录态与账号目录都在这）
  - 各自的默认子目录

优先级规则：
  1. 环境变量（用户显式指定，最高优先级，永不被自动改写）
  2. 常见候选路径中**第一个存在且可写**的
  3. 退回到程序所在目录（便携版自带数据，最差情况也能跑）
"""
from __future__ import annotations

import os
from pathlib import Path

# 程序根目录：src/qqvc/paths.py → src/qqvc → src → 程序根
BASE_DIR = Path(__file__).resolve().parent.parent.parent


def _writable(p: Path) -> bool:
    try:
        p.mkdir(parents=True, exist_ok=True)
        probe = p / ".qqvc_write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def _first_existing(cands) -> Path | None:
    for c in cands:
        try:
            if c.exists():
                return c
        except OSError:
            continue
    return None


def _drive_alive(drive_letter: str) -> bool:
    try:
        return Path(drive_letter + "\\").exists()
    except OSError:
        return False


def pick_data_root() -> Path:
    """数据根：优先 D → F → 程序目录/data。"""
    env = os.environ.get("QQVC_DATA_ROOT")
    cands = [Path(env)] if env else []
    cands += [Path(r"D:\qq-video-collector"), Path(r"F:\qq-video-collector"),
              Path(r"E:\qq-video-collector"), BASE_DIR / "data"]
    for c in cands:
        try:
            if c.drive and not _drive_alive(c.drive):
                continue
            if _writable(c):
                return c
        except OSError:
            continue
    return BASE_DIR / "data"


def pick_qq_data_root() -> Path:
    """QQ 官方数据根（含 "Tencent Files"）。

    候选顺序：D 盘 → C 盘用户目录（QQ 默认位置）→ F 盘 → 全部找不到时
    返回 D 盘约定路径（仅作为占位，探测登录态时目录不存在会得到空清单）。
    """
    env = os.environ.get("QQVC_QQ_DATA")
    cands = [Path(env)] if env else []
    user = os.environ.get("USERPROFILE", "")
    if user:
        cands.append(Path(user) / "Documents" / "Tencent Files")
    cands += [Path(r"D:\Documents\Tencent Files"),
              Path(r"F:\Documents\Tencent Files"),
              Path(r"E:\Documents\Tencent Files")]
    found = _first_existing(cands)
    return found if found else Path(r"D:\Documents\Tencent Files")


DATA_ROOT = pick_data_root()
INBOX = Path(os.environ.get("QQVC_INBOX", str(DATA_ROOT / "inbox")))
OUTPUT_DIR = Path(os.environ.get("QQVC_OUTPUT", str(DATA_ROOT / "output")))


def pick_napcat_dir() -> Path:
    """NapCat 内核目录。

    便携版会把内核直接放在**程序目录下**的 napcat/ 里（跟着程序走，拷到哪都能用）。
    如果那里已经有内核，就用它——否则 install.bat 会误判"内核缺失"，
    在新电脑上白白重新下载 100MB+。

    优先级：环境变量 → 程序目录/napcat（存在则用）→ 数据根/napcat。
    """
    env = os.environ.get("QQVC_NAPCAT_DIR")
    if env:
        return Path(env)
    bundled = BASE_DIR / "napcat"
    try:
        if bundled.is_dir() and any(bundled.glob("**/NapCatWinBootMain.exe")):
            return bundled
    except OSError:
        pass
    return DATA_ROOT / "napcat"


NAPCAT_DIR = pick_napcat_dir()
QQ_DATA_ROOT = pick_qq_data_root()
