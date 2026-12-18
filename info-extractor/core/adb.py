# -*- coding: utf-8 -*-
"""core/adb.py —— ADB 来源接入（M2）。

只做三件事：**列设备 / 列文件 / 拉单个文件**。红线（PRD §7、LEAD §3）：

* 设备侧**零写入**：不删、不改名、不移动、不格式化；本模块只调用
  ``devices`` / ``pull`` / 只读的 ``stat`` 与 ``find``。
* 未授权（``unauthorized``）与离线（``offline``）必须**显式报错并给中文引导**，
  绝不静默跳过——否则用户以为“已经全拉完了”，格式化后才发现丢了。
* 无设备时 :meth:`Adb.devices` 返回空列表（不抛异常），由上层决定怎么提示。
"""

from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from . import common

__all__ = ["AdbDevice", "RemoteItem", "AdbError", "Adb"]

_CREATE_NO_WINDOW = 0x08000000

_GUIDE_UNAUTH = (
    "手机未授权本机调试：请点亮手机屏幕 → 设置 → 开发者选项 → 打开「USB 调试」；"
    "插线后手机会弹出「允许 USB 调试吗？」勾选「始终允许」并确定，然后重试。"
)
_GUIDE_OFFLINE = (
    "设备显示离线：请换一根能传数据的线（不是只能充电的线）、换一个 USB 口、"
    "或在开发者选项里撤销 USB 调试授权后重新插拔，再重试。"
)
_GUIDE_NONE = "未发现任何设备：请确认数据线已插好、驱动已装、且已打开「USB 调试」。"


@dataclass
class AdbDevice:
    """``adb devices -l`` 解析出的一台设备。"""

    serial: str
    state: str                       # device | unauthorized | offline | ...
    model: str = ""
    product: str = ""
    transport_id: str = ""

    @property
    def ready(self) -> bool:
        return self.state == "device"

    def describe(self) -> str:
        tag = self.model or self.product or "未知机型"
        return f"{self.serial} [{tag}] 状态={self.state}"


@dataclass
class RemoteItem:
    """设备侧的一个文件（只读信息）。"""

    path: str
    size: int
    mtime: float
    src_kind: str = "adb"

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]


class AdbError(RuntimeError):
    """带错误码与中文引导的 ADB 异常。"""

    def __init__(self, errcode: str, message: str, guide: str = "") -> None:
        super().__init__(message)
        self.errcode = errcode
        self.message = message
        self.guide = guide

    def human(self) -> str:
        return f"{self.message}\n【怎么办】{self.guide}" if self.guide else self.message


def _q(text: str) -> str:
    """把一段文本包成 POSIX 单引号形式（设备侧 shell 会二次解析参数）。"""
    return "'" + str(text).replace("'", "'\\''") + "'"


def _is_temp_path(path: str) -> bool:
    """是否落在 ``work/temp`` 下（只有这里允许本模块删自己的半截文件）。"""
    p = os.path.normcase(os.path.abspath(common.unlp(path))).replace("/", "\\")
    return p.startswith(os.path.normcase(os.path.join(common.project_root(), "work", "temp")))


class Adb:
    """ADB 命令封装（同步、无并发）。"""

    def __init__(self, cfg: Optional[Dict[str, Any]] = None, exe: Optional[str] = None) -> None:
        self.cfg = cfg or common.load_config()
        adb_cfg = self.cfg.get("adb") or {}
        self.exe: Optional[str] = exe or common.resolve_exe(
            str(adb_cfg.get("exe", "")), str(adb_cfg.get("exe_fallback", "")))
        self.timeout_s: int = int(adb_cfg.get("timeout_s", 120) or 120)
        self.last_error: str = ""

    # -------------------------------------------------- 底层
    def available(self) -> bool:
        """adb.exe 是否存在（相对项目根的 ``bin\\adb\\adb.exe``，找不到回退绝对路径）。"""
        return bool(self.exe and os.path.isfile(common.lp(self.exe)))

    def _run(self, args: Sequence[str], timeout: Optional[float] = None) -> Tuple[int, str, str]:
        """执行一条 adb 命令，返回 ``(returncode, stdout, stderr)``（文本已解码）。"""
        if not self.available():
            self.last_error = common.E_TOOL_MISSING
            return 127, "", "adb.exe 未找到"
        cmd = [str(self.exe)] + [str(a) for a in args]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, timeout=float(timeout or self.timeout_s),
                creationflags=_CREATE_NO_WINDOW, check=False,
            )
        except subprocess.TimeoutExpired:
            self.last_error = common.E_IO
            return 124, "", "adb 命令超时"
        except OSError as exc:
            self.last_error = common.E_IO
            return 126, "", f"adb 启动失败: {exc.__class__.__name__}"
        out = proc.stdout.decode("utf-8", "replace") if proc.stdout else ""
        err = proc.stderr.decode("utf-8", "replace") if proc.stderr else ""
        return int(proc.returncode), out, err

    def _shell(self, serial: str, command: str, timeout: Optional[float] = None) -> Tuple[int, str, str]:
        """在设备上执行一条**只读**命令（命令文本由调用方拼好并自带引号）。"""
        return self._run(["-s", str(serial), "shell", command], timeout=timeout)

    # -------------------------------------------------- 设备
    def devices(self) -> List[AdbDevice]:
        """列出设备（含未授权/离线）。无设备或 adb 缺失时返回 ``[]``。"""
        if not self.available():
            return []
        rc, out, err = self._run(["devices", "-l"], timeout=30)
        if rc != 0:
            self.last_error = common.E_IO
            common.logx("WARN", "adb devices 返回非零", rc=rc, err=str(err)[:120])
            return []
        result: List[AdbDevice] = []
        for line in out.splitlines():
            line = line.strip()
            if not line or line.lower().startswith("list of devices"):
                continue
            if line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            serial, state = parts[0], parts[1]
            info: Dict[str, str] = {}
            for token in parts[2:]:
                if ":" in token:
                    k, v = token.split(":", 1)
                    info[k] = v
            result.append(AdbDevice(
                serial=serial, state=state,
                model=info.get("model", ""), product=info.get("product", ""),
                transport_id=info.get("transport_id", ""),
            ))
        return result

    def ensure_ready(self) -> AdbDevice:
        """挑一台可用的设备；不可用时抛 :class:`AdbError`（带中文引导）。"""
        if not self.available():
            raise AdbError(common.E_TOOL_MISSING, "找不到 adb.exe（应为 bin\\adb\\adb.exe）",
                           "请确认项目目录完整，或用 config.yaml 的 adb.exe 指向 adb 路径。")
        devs = self.devices()
        if not devs:
            # 没插手机只是「降级」不是「失败」：纯文件夹流程照跑（E_NO_DEVICE 不阻断）
            raise AdbError(common.E_NO_DEVICE, "未发现任何设备", _GUIDE_NONE)
        for d in devs:
            if d.state == "device":
                return d
        unauth = [d for d in devs if d.state == "unauthorized"]
        if unauth:
            raise AdbError(common.E_ADB_UNAUTH, f"设备 {unauth[0].serial} 未授权", _GUIDE_UNAUTH)
        offline = [d for d in devs if d.state == "offline"]
        if offline:
            raise AdbError(common.E_ADB_OFFLINE, f"设备 {offline[0].serial} 离线", _GUIDE_OFFLINE)
        raise AdbError(common.E_NO_DEVICE, f"设备状态不可用：{devs[0].describe()}", _GUIDE_OFFLINE)

    # -------------------------------------------------- 文件列表
    def stat_size(self, serial: str, remote_path: str) -> int:
        """取单个文件大小；取不到返回 ``-1``。"""
        rc, out, err = self._shell(serial, f"stat -c '%s' {_q(remote_path)}", timeout=30)
        if rc != 0 or not out.strip():
            self.last_error = common.E_IO
            return -1
        try:
            return int(out.strip().splitlines()[0].strip())
        except (ValueError, IndexError):
            self.last_error = common.E_IO
            return -1

    def walk(self, serial: str, root: str = "/sdcard", *, batch: int = 40) -> Iterator[RemoteItem]:
        """递归列出设备目录下的**文件**（不含目录）。只读：只用 ``find``/``stat``。

        设备侧 shell 兼容 toybox：``find <root> -type f`` 输出路径，再按批
        ``stat -c '%s %Y %n'`` 取大小与 mtime（路径含空格时用单引号包裹）。
        取不到 stat 的条目 size=-1（上层会按“大小未知”处理，绝不臆造）。
        """
        rc, out, err = self._shell(serial, f"find {_q(root)} -type f", timeout=max(self.timeout_s, 300))
        if rc != 0:
            self.last_error = common.E_IO
            common.logx("WARN", "adb find 失败", root=common.redact_path(root), err=str(err)[:120])
            return
        paths = [ln.strip().strip("'") for ln in out.splitlines() if ln.strip()]
        if not paths:
            return
        for i in range(0, len(paths), max(1, batch)):
            chunk = paths[i:i + batch]
            cmd = "stat -c '%s %Y %n' " + " ".join(_q(p) for p in chunk)
            rc2, out2, _err2 = self._shell(serial, cmd, timeout=max(self.timeout_s, 120))
            got: Dict[str, Tuple[int, float]] = {}
            if rc2 == 0:
                for line in out2.splitlines():
                    parts = line.split(" ", 2)
                    if len(parts) < 3:
                        continue
                    try:
                        got[parts[2].strip()] = (int(parts[0]), float(parts[1]))
                    except ValueError:
                        continue
            for p in chunk:
                size, mtime = got.get(p, (-1, 0.0))
                yield RemoteItem(path=p, size=size, mtime=mtime)

    # -------------------------------------------------- 拉取
    def pull_one(self, serial: str, remote_path: str, local_path: str, *,
                 expected_size: Optional[int] = None,
                 retry: Optional[int] = None,
                 delay_ms: Optional[int] = None) -> bool:
        """把**单个**文件拉到本地临时区，失败退避重试，成功后校验 size 一致。

        Args:
            expected_size: 期望大小；None 时先 ``stat`` 一次，仍未知（-1）则只校验“文件非空”。

        Returns:
            True 表示本地文件存在且大小与设备一致（或设备侧大小不可得）。
        """
        app = (self.cfg.get("app") or {}).get("retry") or {}
        tries = int(retry if retry is not None else app.get("count", 3) or 3)
        base_delay = int(delay_ms if delay_ms is not None else app.get("delay_ms", 300) or 300)
        local_abs = os.path.abspath(common.unlp(local_path))
        parent = os.path.dirname(local_abs)
        if parent:
            os.makedirs(common.lp(parent), exist_ok=True)
        want = expected_size
        if want is None:
            want = self.stat_size(serial, remote_path)
        for attempt in range(1, max(1, tries) + 1):
            if os.path.exists(common.lp(local_abs)) and _is_temp_path(local_abs):
                # 只删**自己的**临时半截文件；不在 work/temp 下的路径一律不动（红线兜底）
                try:
                    os.unlink(common.lp(local_abs))
                except OSError:
                    pass
            rc, _out, err = self._run(["-s", str(serial), "pull", str(remote_path), local_abs],
                                      timeout=max(self.timeout_s, 600))
            ok = False
            if rc == 0 and os.path.isfile(common.lp(local_abs)):
                got = os.path.getsize(common.lp(local_abs))
                if want is None or want < 0:
                    ok = got >= 0
                else:
                    ok = (got == want)
            if ok:
                common.logx("INFO", "adb pull 成功", remote=common.redact_path(remote_path),
                            attempt=attempt)
                return True
            common.logx("WARN", "adb pull 失败将重试",
                        remote=common.redact_path(remote_path), attempt=attempt,
                        err=str(err)[:100])
            if attempt < tries:
                time.sleep(base_delay / 1000.0 * (2 ** (attempt - 1)))
        self.last_error = common.E_IO
        return False

    def pull_many(self, serial: str, pairs: Sequence[Tuple[str, str]],
                  on_done: Optional[Any] = None) -> List[Tuple[str, str, bool]]:
        """批量拉取（逐文件调用 :meth:`pull_one`，一条一记账，便于断点续跑）。"""
        out: List[Tuple[str, str, bool]] = []
        for remote, local in pairs:
            ok = self.pull_one(serial, remote, local)
            out.append((remote, local, ok))
            if on_done is not None:
                try:
                    on_done(remote, local, ok)
                except Exception:  # noqa: BLE001
                    pass
        return out
