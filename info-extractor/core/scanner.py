# -*- coding: utf-8 -*-
"""core/scanner.py —— 目录来源接入（M1）。

规则（DESIGN §1 / PRD FR-03、FR-18、§7 EDR 诱饵）：

* 用 ``os.scandir`` **栈式**遍历，**不跟随**符号链接/junction（防环）。
* 跳过盘根 ``!!!`` 开头的任何条目：**不 stat、不打开、不进目录**——
  这是 EDR 勒索诱饵，读一下就可能被判为加密行为并杀进程；跳过必须写 audit。
* 跳过系统目录、回收站、以及工具自身的 ``out/work/data/logs``（避免自己吃自己）。
* 支持多根目录，产出 :class:`RawItem`（只含 stat 信息，不做任何类型/业务判断）。
* 所有 fs 调用都经 :func:`core.common.lp`。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Set

from . import common

__all__ = ["RawItem", "Scanner", "SKIP_EDR_PREFIX", "is_self_path"]

#: EDR 勒索诱饵前缀（大小写不敏感）
SKIP_EDR_PREFIX = "!!!"

#: 纯缓存目录名（小写）：微信/QQ 的小程序模板、表情资源包，里面全是可再生的缓存，
#: 提出来只有一个用途 —— 占地方。
_CACHE_DIR_NAMES = frozenset((
    "mpfastload", "mpagefastload", "emoji-resource", "wmpf",
))

AuditCb = Callable[[str, str, str, str], None]


@dataclass
class RawItem:
    """扫描产出的一条源记录（**只**是客观信息）。"""

    path: str                 # 绝对路径（无 \\?\ 前缀，便于入库与展示）
    root: str                 # 所属根目录
    rel_path: str             # 相对根的路径（含文件名）
    size: int
    mtime: float
    src_kind: str = "dir"     # dir | adb
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return os.path.basename(self.path)

    @property
    def ext(self) -> str:
        return os.path.splitext(self.name)[1].lower()


def is_self_path(path: str, self_dirs: Sequence[str]) -> bool:
    """判断路径是否落在工具自身目录（out/work/data/logs）之内。"""
    p = os.path.normcase(os.path.abspath(common.unlp(path)))
    for d in self_dirs:
        nd = os.path.normcase(os.path.abspath(common.unlp(d)))
        if not nd:
            continue
        if p == nd or p.startswith(nd.rstrip("\\/") + os.sep):
            return True
    return False


def rel_of(path: str, root_abs: str) -> str:
    """相对路径，且**走纯字符串**——``os.path.relpath`` 内部会 abspath，
    把文件名结尾的点/空格规范化掉（``名字.`` 变 ``名字``），台账里就丢了原名。

    顺带更快：几十万文件时 relpath 的 abspath 是实打实的 CPU 开销。
    """
    if not path or not root_abs:
        return os.path.relpath(path, root_abs) if path else ""
    root = root_abs.rstrip("\\/")
    if path.lower().startswith(root.lower()) and len(path) > len(root):
        rest = path[len(root):]
        # 必须紧跟分隔符，否则 K:\h 会把 K:\h2\a.txt 误判成相对路径 2\a.txt
        if rest[:1] in ("\\", "/"):
            return rest.lstrip("\\/")
    return os.path.relpath(path, root_abs)


class Scanner:
    """目录扫描器。

    Args:
        cfg: 配置字典（默认 :func:`core.common.load_config`）。
        audit_cb: 审计回调 ``(action, target, result, detail)``；None 时不写库。
        task_id: 任务号（写 audit 用，回调自己取）。
    """

    def __init__(self, cfg: Optional[Dict[str, Any]] = None, *,
                 audit_cb: Optional[AuditCb] = None, task_id: Optional[int] = None) -> None:
        self.cfg = cfg or common.load_config()
        self.audit_cb = audit_cb
        self.task_id = task_id
        sc = self.cfg.get("scanner") or {}
        self.skip_dirs: Set[str] = {str(x).lower() for x in (sc.get("skip_dirs") or [])}
        self.skip_names: Set[str] = {str(x).lower() for x in (sc.get("skip_names") or [])}
        root = common.project_root()
        app = self.cfg.get("app") or {}
        self.self_dirs: List[str] = [
            os.path.join(root, str(app.get("out_dir", "out"))),
            os.path.join(root, str(app.get("work_dir", "work"))),
            os.path.join(root, str(app.get("data_dir", "data"))),
            os.path.join(root, str(app.get("logs_dir", "logs"))),
        ]
        self.stats: Dict[str, int] = {
            "files": 0, "dirs": 0, "skip_edr": 0, "skip_sysdir": 0,
            "skip_self": 0, "skip_link": 0, "skip_name": 0, "errors": 0,
        }

    # -------------------------------------------------- 内部
    def _audit(self, action: str, target: str, result: str = "ok", detail: str = "") -> None:
        if self.audit_cb is None:
            return
        try:
            self.audit_cb(action, target, result, detail)
        except Exception:  # noqa: BLE001 - 审计失败不能拖死扫描
            self.stats["errors"] += 1

    def _skip_dir_name(self, name: str) -> Optional[str]:
        low = name.lower()
        if low in self.skip_dirs:
            return common.E_SKIP_SYSDIR
        if low in _CACHE_DIR_NAMES:
            # 微信小程序模板缓存：几万个 template.data，删了微信自己会重下
            return common.E_SKIP_SYSDIR
        return None

    # -------------------------------------------------- 遍历
    def scan(self, root: str, *, want_rel: bool = True) -> Iterator[RawItem]:
        """深度优先（栈式）遍历一个根目录，产出 :class:`RawItem`。

        ``want_rel=False`` 时不算相对路径——纯计数（预清点）用不上它，
        而 ``os.path.relpath`` 在几十万文件上是纯 CPU 开销。
        """
        root_abs = os.path.abspath(common.unlp(root))
        if not os.path.isdir(common.lp(root_abs)):
            self.stats["errors"] += 1
            self._audit("scan_root", root_abs, "fail", "根目录不存在或不是目录")
            return
        stack: List[str] = [root_abs]
        while stack:
            cur = stack.pop()
            try:
                it = os.scandir(common.lp(cur))
            except PermissionError:
                self.stats["errors"] += 1
                self._audit("scan_dir", cur, "fail", common.E_PERM)
                continue
            except OSError as exc:
                self.stats["errors"] += 1
                self._audit("scan_dir", cur, "fail", f"{common.E_IO}:{exc.__class__.__name__}")
                continue
            with it:
                try:
                    entries = list(it)
                except OSError as exc:
                    self.stats["errors"] += 1
                    self._audit("scan_dir", cur, "fail", f"{common.E_IO}:{exc.__class__.__name__}")
                    continue
            for entry in entries:
                name = entry.name
                # ★ EDR 诱饵：只判名字，**不 stat 不打开**，且目录也不进
                if name.startswith(SKIP_EDR_PREFIX):
                    self.stats["skip_edr"] += 1
                    path = common.unlp(entry.path)
                    self._audit("skip_edr", path, "skipped", common.E_SKIP_EDR)
                    continue
                try:
                    is_link = entry.is_symlink()
                except OSError:
                    is_link = True
                if is_link:
                    self.stats["skip_link"] += 1
                    self._audit("skip_link", common.unlp(entry.path), "skipped", "符号链接/junction 不跟随")
                    continue
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    self.stats["errors"] += 1
                    continue
                if is_dir:
                    code = self._skip_dir_name(name)
                    if code:
                        self.stats["skip_sysdir"] += 1
                        self._audit("skip_sysdir", common.unlp(entry.path), "skipped", code)
                        continue
                    if is_self_path(entry.path, self.self_dirs):
                        self.stats["skip_self"] += 1
                        self._audit("skip_self", common.unlp(entry.path), "skipped", common.E_SELF_OUT)
                        continue
                    self.stats["dirs"] += 1
                    stack.append(common.unlp(entry.path))
                    continue
                try:
                    is_file = entry.is_file(follow_symlinks=False)
                except OSError:
                    self.stats["errors"] += 1
                    continue
                if not is_file:
                    continue
                if name.lower() in self.skip_names:
                    self.stats["skip_name"] += 1
                    continue
                if is_self_path(entry.path, self.self_dirs):
                    self.stats["skip_self"] += 1
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except PermissionError:
                    self.stats["errors"] += 1
                    self._audit("scan_file", common.unlp(entry.path), "fail", common.E_PERM)
                    continue
                except OSError as exc:
                    self.stats["errors"] += 1
                    self._audit("scan_file", common.unlp(entry.path), "fail",
                                f"{common.E_IO}:{exc.__class__.__name__}")
                    continue
                path = common.unlp(entry.path)
                self.stats["files"] += 1
                yield RawItem(
                    path=path, root=root_abs,
                    rel_path=(rel_of(path, root_abs) if want_rel else ""),
                    size=int(st.st_size), mtime=float(st.st_mtime),
                    src_kind="dir",
                )

    def scan_many(self, roots: Sequence[str], *, want_rel: bool = True) -> Iterator[RawItem]:
        """多根扫描（每个根独立遍历，互不影响）。"""
        for r in roots:
            yield from self.scan(r, want_rel=want_rel)

    # -------------------------------------------------- 预统计
    def count(self, roots: Sequence[str], limit: int = 0,
              progress_cb: Optional[Callable[[int], None]] = None) -> Dict[str, Any]:
        """预统计（文件数/总体积），``limit>0`` 时达到上限即提前收敛。

        只做枚举（scandir 自带的 stat 信息就够），**不打开任何文件**，所以拿它当
        「扫描进度的分母」很划算：38 万个文件约 2~3 分钟，换来界面上的真实百分比。
        """
        n = 0
        total = 0
        for item in self.scan_many(roots, want_rel=False):
            n += 1
            total += max(0, item.size)
            if progress_cb is not None and n % 500 == 0:
                progress_cb(n)
            if limit and n >= limit:
                break
        if progress_cb is not None:
            progress_cb(n)
        return {"files": n, "bytes": total, "stats": dict(self.stats)}
