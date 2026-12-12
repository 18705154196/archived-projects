# -*- coding: utf-8 -*-
"""core/store.py —— 任务库（``data/taskhub.db``，SQLite + WAL，5 张表）。

职责边界（DESIGN §1 / M11）：建表、幂等 upsert、状态机落库、审计、分卷窗口函数分配、
等式核对；**不做业务判定、不碰磁盘文件、不做报告排版**。

两条铁律：

1. ``files.state`` 的**唯一写入口**是 ``core/pipeline.py``；本模块只提供
   :meth:`Store.mark_state`，DDL 里的 ``CHECK`` 会把非法状态直接抛错（这是故意的）。
2. ``archive_sha256`` / ``inner_path`` 用 ``''`` 而不是 ``NULL`` 表示「不存在」——
   SQLite 的 ``UNIQUE`` 认为 ``NULL != NULL``，若留 NULL，同一文件每扫一次就插一条新行，
   「断点续跑不产生副本」直接失效。语义完全等价，只是把 NULL 换成空串。
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import common

__all__ = ["Store", "connect", "init_db", "FILE_STATES", "TERMINAL_STATES"]

#: ``files.state`` 的合法取值（与 DDL 的 CHECK 严格一致）
FILE_STATES: tuple = ("pending", "placed", "dup_merged", "pulled", "skipped", "failed", "enc_pending")
#: 终态（等式闭合时这些才算“已记账”）
TERMINAL_STATES: frozenset = frozenset(s for s in FILE_STATES if s != "pending")

TASK_STATES: tuple = ("pending", "scanning", "executing", "paused", "cancelled", "done", "failed")

#: 类别 → ``config.yaml: limits.*`` 的键（分卷上限只认数量，Q5）
_LIMIT_KEY: Dict[str, str] = {
    common.Category.IDCARD.value: "idcard", common.Category.IMAGE.value: "image",
    common.Category.VIDEO.value: "video", common.Category.AUDIO.value: "audio",
    common.Category.TORRENT.value: "torrent", common.Category.APK.value: "apk",
    common.Category.CRED.value: "cred", common.Category.ENC_PENDING.value: "enc_pending",
    common.Category.ARCHIVE.value: "archive", common.Category.ENC_ARCHIVE.value: "enc_archive",
    common.Category.DOCUMENT.value: "document", common.Category.DOC.value: "doc",
    common.Category.FAILED.value: "failed"}

_DDL = """
CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at REAL, started_at REAL, finished_at REAL,
  mode TEXT,
  roots TEXT,
  out_root TEXT, config_json TEXT,
  state TEXT CHECK(state IN ('pending','scanning','executing','paused','cancelled','done','failed')),
  counters TEXT, pid INTEGER
);

CREATE TABLE IF NOT EXISTS files(
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL,
  src_kind TEXT,
  src_root TEXT, src_path TEXT, rel_path TEXT,
  size INTEGER, mtime REAL,
  magic TEXT, typer_kind TEXT,
  category TEXT, volume TEXT, dst_path TEXT,
  sha256 TEXT, sig TEXT,
  from_archive INTEGER DEFAULT 0, archive_sha256 TEXT NOT NULL DEFAULT '',
  inner_path TEXT NOT NULL DEFAULT '', depth INTEGER DEFAULT 0,
  ext_mismatch INTEGER DEFAULT 0,
  state TEXT CHECK(state IN ('pending','placed','dup_merged','pulled','skipped','failed','enc_pending')),
  reason TEXT, errcode TEXT, attempts INTEGER DEFAULT 0, updated_at REAL,
  UNIQUE(task_id, src_path, archive_sha256, inner_path)
);
CREATE INDEX IF NOT EXISTS ix_files_sha ON files(sha256);
CREATE INDEX IF NOT EXISTS ix_files_state ON files(task_id, state);
CREATE INDEX IF NOT EXISTS ix_files_cat ON files(task_id, category);
CREATE INDEX IF NOT EXISTS ix_files_sig ON files(task_id, sig);

CREATE TABLE IF NOT EXISTS archives(
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER,
  src_path TEXT, sha256 TEXT, size INTEGER, fmt TEXT, dst_path TEXT,
  entries INTEGER, unpacked_bytes INTEGER,
  pw_tried INTEGER DEFAULT 0, pw_hit_sha8 TEXT,
  status TEXT,
  depth INTEGER DEFAULT 0, parent_sha256 TEXT, reason TEXT,
  UNIQUE(task_id, sha256, depth)
);

CREATE TABLE IF NOT EXISTS creds(
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER,
  source TEXT, kind TEXT,
  url TEXT, user TEXT, secret TEXT, secret_state TEXT,
  file_path TEXT, line INTEGER, note TEXT, created_at REAL
);

CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, task_id INTEGER,
  action TEXT, target TEXT, result TEXT, detail TEXT
);
CREATE INDEX IF NOT EXISTS ix_audit_task ON audit(task_id, action);
"""


def connect(db_path: str, *, timeout: float = 30.0) -> sqlite3.Connection:
    """打开（并初始化）任务库连接：WAL + 行工厂 + busy_timeout。"""
    path = common.lp(db_path)
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(common.lp(parent), exist_ok=True)
    # 进程被强杀后立刻重启时，Windows 上 WAL/SHM 文件可能短暂不可写，
    # PRAGMA journal_mode=WAL 会抛 "disk I/O error"。有界重试，不让续跑在起跑线失败。
    last: Optional[BaseException] = None
    for attempt in range(4):
        try:
            conn = sqlite3.connect(path, timeout=timeout, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=%d" % int(timeout * 1000))
            conn.execute("PRAGMA foreign_keys=OFF")
            return conn
        except sqlite3.Error as exc:
            last = exc
            try:
                conn.close()
            except Exception:
                pass
            if attempt < 3:
                time.sleep(0.15 * (attempt + 1))
    raise last  # type: ignore[misc]


def init_db(db_path: str) -> sqlite3.Connection:
    """建库建表（幂等）。返回已初始化的连接。"""
    conn = connect(db_path)
    conn.executescript(_DDL)
    conn.commit()
    return conn


class Store:
    """任务库句柄。所有方法都不抛业务异常（除非法 state 会由 CHECK 抛错，这是故意的）。"""

    def __init__(self, db_path: Optional[str] = None, cfg: Optional[Dict[str, Any]] = None):
        cfg = cfg or common.load_config()
        if db_path is None:
            data_dir = os.path.join(common.project_root(), str(cfg.get("app", {}).get("data_dir", "data")))
            db_path = os.path.join(data_dir, "taskhub.db")
        self.db_path: str = os.path.abspath(db_path)
        self.cfg = cfg
        self.conn: sqlite3.Connection = init_db(self.db_path)
        self._vol: Dict[str, List[int]] = {}      # 取号状态：类别 → [当前卷号, 本卷已用]
        self._vlimits: Dict[str, Any] = {}        # 每卷上限（init_volumes / allocate 可覆盖）
        self._vol_ready = False                   # init_volumes 是否跑过（WARN 判定，别用 _vol 空判断）

    # -------------------------------------------------- 生命周期
    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -------------------------------------------------- tasks
    def create_task(self, mode: str, roots: Sequence[Dict[str, Any]],
                    out_root: str, config_json: Optional[str] = None) -> int:
        """新建任务，返回 ``task_id``。"""
        now = common.now_ts()
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO tasks(created_at, mode, roots, out_root, config_json, state, counters, pid)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (now, str(mode), json.dumps(list(roots), ensure_ascii=False),
                 str(out_root), config_json or "{}", "pending", "{}", os.getpid()),
            )
        return int(cur.lastrowid)

    def update_task(self, task_id: int, **fields: Any) -> None:
        """更新任务字段（``state`` 会校验白名单）。"""
        if not fields:
            return
        if "state" in fields and fields["state"] not in TASK_STATES:
            raise ValueError(f"非法任务状态: {fields['state']}")
        keys = [k for k in fields if k in {
            "started_at", "finished_at", "state", "counters", "pid", "roots", "out_root", "config_json"}]
        if not keys:
            return
        sets = ", ".join(f"{k}=?" for k in keys)
        vals = [fields[k] for k in keys]
        vals.append(int(task_id))
        with self.conn:
            self.conn.execute(f"UPDATE tasks SET {sets} WHERE id=?", vals)

    def get_task(self, task_id: int) -> Optional[Dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM tasks WHERE id=?", (int(task_id),)).fetchone()
        return dict(row) if row else None

    def list_tasks(self, limit: int = 50) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM tasks ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        return [dict(r) for r in rows]

    def set_counters(self, task_id: int, counters: Dict[str, Any]) -> None:
        with self.conn:
            self.conn.execute("UPDATE tasks SET counters=? WHERE id=?",
                              (json.dumps(counters, ensure_ascii=False), int(task_id)))

    # -------------------------------------------------- files
    def get_file(self, file_id: int) -> Optional[Dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM files WHERE id=?", (int(file_id),)).fetchone()
        return dict(row) if row else None

    def upsert_file(self, *, task_id: int, src_kind: str, src_root: str, src_path: str,
                    rel_path: str, size: int, mtime: float, magic: str = "",
                    typer_kind: str = "", category: str = "", volume: str = "",
                    dst_path: str = "", sha256: str = "", sig: str = "",
                    from_archive: int = 0, archive_sha256: str = "", inner_path: str = "",
                    depth: int = 0, ext_mismatch: int = 0, state: str = "pending",
                    reason: str = "", errcode: str = "", attempts: int = 0) -> int:
        """幂等写入一行文件记录，返回 ``files.id``。

        续跑语义：命中 ``UNIQUE(task_id,src_path,archive_sha256,inner_path)`` 时**只更新元数据**，
        绝不复位已经走到终态的 ``state`` / ``dst_path``，因此重扫不会产生副本、也不会重解。
        """
        if state not in FILE_STATES:
            raise ValueError(f"非法文件状态: {state}")
        a_sha = archive_sha256 or ""
        i_path = inner_path or ""
        now = common.now_ts()
        row = self.conn.execute(
            "SELECT id, state FROM files WHERE task_id=? AND src_path=? AND archive_sha256=? AND inner_path=?",
            (int(task_id), str(src_path), a_sha, i_path),
        ).fetchone()
        if row is not None:
            fid = int(row["id"])
            with self.conn:
                if row["state"] == "pending":
                    self.conn.execute(
                        "UPDATE files SET src_kind=?, src_root=?, rel_path=?, size=?, mtime=?, magic=?,"
                        " typer_kind=?, category=?, volume=?, state=?, reason=?, errcode=?,"
                        " ext_mismatch=?, from_archive=?, depth=?, updated_at=?"
                        " WHERE id=?",
                        (str(src_kind), str(src_root), str(rel_path), int(size or 0), float(mtime or 0.0),
                         magic, typer_kind, category, volume, state, reason, errcode,
                         int(ext_mismatch), int(from_archive), int(depth), now, fid),
                    )
                else:
                    # 已到终态：只同步“源文件自身”的客观信息，不动 state/dst/sha
                    self.conn.execute(
                        "UPDATE files SET size=?, mtime=?, magic=?, typer_kind=?, ext_mismatch=?, updated_at=?"
                        " WHERE id=?",
                        (int(size or 0), float(mtime or 0.0), magic, typer_kind,
                         int(ext_mismatch), now, fid),
                    )
            return fid
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO files(task_id, src_kind, src_root, src_path, rel_path, size, mtime,"
                " magic, typer_kind, category, volume, dst_path, sha256, sig, from_archive,"
                " archive_sha256, inner_path, depth, ext_mismatch, state, reason, errcode,"
                " attempts, updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (int(task_id), str(src_kind), str(src_root), str(src_path), str(rel_path),
                 int(size or 0), float(mtime or 0.0), magic, typer_kind, category, volume,
                 dst_path, sha256, sig, int(from_archive), a_sha, i_path, int(depth),
                 int(ext_mismatch), state, reason, errcode, int(attempts), now),
            )
        return int(cur.lastrowid)

    def mark_state(self, file_id: int, state: str, *, dst_path: Optional[str] = None,
                   sha256: Optional[str] = None, sig: Optional[str] = None,
                   volume: Optional[str] = None, category: Optional[str] = None,
                   errcode: Optional[str] = None, reason: Optional[str] = None,
                   attempts: Optional[int] = None) -> None:
        """写 ``files.state`` 及其随行字段——**这是全工程唯一的状态写入口**。

        契约（DESIGN §8.1）：**只有 ``core/pipeline.py`` 可以调用**；``state`` 不在白名单时
        由 SQLite 的 ``CHECK`` 直接抛 :class:`sqlite3.IntegrityError`，这是故意的防呆。
        """
        sets = ["state=?", "updated_at=?"]
        vals: List[Any] = [state, common.now_ts()]
        for name, val in (("dst_path", dst_path), ("sha256", sha256), ("sig", sig),
                          ("volume", volume), ("category", category), ("errcode", errcode),
                          ("reason", reason), ("attempts", attempts)):
            if val is not None:
                sets.append(f"{name}=?")
                vals.append(val)
        vals.append(int(file_id))
        with self.conn:
            self.conn.execute(f"UPDATE files SET {', '.join(sets)} WHERE id=?", vals)

    def bump_attempts(self, file_id: int) -> int:
        """失败重试计数 +1，返回新值。"""
        with self.conn:
            self.conn.execute("UPDATE files SET attempts=COALESCE(attempts,0)+1, updated_at=? WHERE id=?",
                              (common.now_ts(), int(file_id)))
        row = self.conn.execute("SELECT attempts FROM files WHERE id=?", (int(file_id),)).fetchone()
        return int(row["attempts"]) if row else 0

    def iter_files(self, task_id: int, states: Optional[Iterable[str]] = None,
                   category: Optional[str] = None, order_by: str = "id") -> List[Dict[str, Any]]:
        """按状态/类别取文件行（``pending`` 默认按 id 升序，续跑顺序稳定）。"""
        sql = "SELECT * FROM files WHERE task_id=?"
        params: List[Any] = [int(task_id)]
        if states:
            st = list(states)
            sql += " AND state IN (%s)" % ",".join("?" * len(st))
            params.extend(st)
        if category:
            sql += " AND category=?"
            params.append(category)
        if order_by not in {"id", "src_path", "size"}:
            order_by = "id"
        sql += f" ORDER BY {order_by}, id"
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def count_files(self, task_id: int, state: Optional[str] = None) -> int:
        if state:
            row = self.conn.execute("SELECT COUNT(*) AS n FROM files WHERE task_id=? AND state=?",
                                    (int(task_id), state)).fetchone()
        else:
            row = self.conn.execute("SELECT COUNT(*) AS n FROM files WHERE task_id=?",
                                    (int(task_id),)).fetchone()
        return int(row["n"]) if row else 0

    # -------------------------------------------------- 分卷分配
    def _limit_of(self, category: str) -> int:
        """类别 → 每卷上限（``_LIMIT_KEY`` 映射；缺省/非法值兜到 1000）。"""
        lim = dict(self._vlimits or (self.cfg.get("limits") or {}))
        n = int(lim.get(_LIMIT_KEY.get(category, "doc"), 1000) or 1000)
        return n if n > 0 else 1000

    def init_volumes(self, base: Dict[str, Any],
                     limits: Optional[Dict[str, Any]] = None) -> None:
        """用磁盘物理基线初始化取号状态：**唯一重置点**，也是 :meth:`allocate_volumes` 的前置。

        ``base`` = ``{类别: (最大卷号, 该卷已用数)}``，由
        :func:`core.common.count_materialized` 扫输出目录产出。**只接受二元组**——单一整数
        丢了「最后一卷装了多少」这一维，任何复用公式都会把装满的卷当空卷灌回去（超填）。
        """
        self._vlimits = dict(limits or self._vlimits)
        self._vol, self._vol_ready = {}, True
        for k, v in (base or {}).items():
            if not (isinstance(v, (tuple, list)) and len(v) >= 2):
                raise ValueError(f"init_volumes 需要 (最大卷号, 已用数) 二元组，收到 {v!r}")
            cat, limit = str(k), self._limit_of(str(k))
            self._vol[cat] = [max(1, int(v[0])), max(0, min(int(v[1]), limit))]

    def next_volume(self, task_id: int, category: str) -> str:
        """**全工程唯一取号入口**：返回 ``<类别>/<NNN>`` 并立即推进内存状态。

        卷号在落盘前分配，未物化的取号会空置（执行期改判、``dup_merged``、``place()``
        失败），单次运行内可能「未满卷就换卷」；基线取自磁盘物理计数，**跨运行会自愈**。
        故 ``limits`` 是上限，不是每卷装量保证。

        前提：**同一 out_root 不得并行写**（任务间并行、多进程都不行），否则两个写者会
        发出同一卷号，只能靠 ``unique_name`` 兜成 ``(2)``，表现为轻微超限。
        ``task_id`` 仅为签名兼容（计数器按类别记）。
        """
        cat = str(category)
        limit = self._limit_of(cat)
        st = self._vol.setdefault(cat, [1, 0])
        if st[1] >= limit:
            st[0] += 1
            st[1] = 0
        st[1] += 1
        return common.volume_name(cat, (st[0] - 1) * limit + st[1], limit)

    def release_volume(self, category: str) -> None:
        """落盘失败时回退一个名额（floor 0，不回退到上一卷之下）。

        只在 ``place()`` **失败**分支调用。``dup_merged``、类别改判造成的空置**不释放**，
        交给下次 :meth:`init_volumes` 按磁盘重算补回（「空置自愈」口径）。
        """
        st = self._vol.get(str(category))
        if st:
            st[1] = max(0, st[1] - 1)

    def allocate_volumes(self, task_id: int,
                         limits: Optional[Dict[str, Any]] = None) -> int:
        """预分配 ``files.volume``：**真消耗号**，与 :meth:`next_volume` 共用同一计数器。

        按 ``(category, src_path)`` 逐行取号（``ORDER BY`` 由 SQL 保证，游标流式遍历）。

        前置：先调 :meth:`init_volumes`。未初始化时打 WARN 并从 001 起算（当前
        ``pipeline`` 尚未接线，接线后该 WARN 自然消失）。
        **幂等性由 ``init + allocate`` 共同保证**：每次 scan 开头 init 会按磁盘重算基线，
        磁盘没变 → 基线相同 → 分配结果逐字一致。单独重复调用本方法不幂等（会接着往下
        发号），这是**有意为之**：预分配的号必须真实消耗，否则动态取号（压缩包内层条目、
        ``加密待解``）会与预分配撞号，反而造成单卷超填。
        """
        if limits is not None:
            self._vlimits = dict(limits)
        if not self._vol_ready:
            common.logx("WARN", "allocate_volumes 前未调 init_volumes，卷号将从 001 起算"
                        "（T14 前临时，接线完成后改 raise）", task_id=int(task_id))
        now, updates = common.now_ts(), []
        for r in self.conn.execute(
                "SELECT id, category FROM files WHERE task_id=? AND state='pending'"
                " ORDER BY category, src_path", (int(task_id),)):
            cat = str(r["category"] or common.Category.DOC.value)
            updates.append((self.next_volume(task_id, cat), now, int(r["id"])))
        if updates:
            with self.conn:
                self.conn.executemany("UPDATE files SET volume=?, updated_at=? WHERE id=?", updates)
        return len(updates)

    def volume_of(self, category: str, seq_in_category: int,
                  limits: Optional[Dict[str, Any]] = None) -> str:
        """序号 → 卷名：**纯函数，不持有任何计数状态**（预览/测试/pipeline 兼容用）。"""
        lim = dict(limits or (self.cfg.get("limits") or {}))
        limit = int(lim.get(_LIMIT_KEY.get(category, "doc"), 1000) or 1000)
        return common.volume_name(category, seq_in_category, limit if limit > 0 else 1000)

    # -------------------------------------------------- 审计
    def audit(self, task_id: Optional[int], action: str, target: str,
              result: str = "ok", detail: str = "") -> int:
        """写审计行（``delete_src`` / ``decrypt`` / ``cred_parse`` / ``extract`` /
        ``move`` / ``purge_temp`` / ``skip_edr`` ...）。``detail`` 不得含明文敏感值。"""
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO audit(at, task_id, action, target, result, detail) VALUES(?,?,?,?,?,?)",
                (common.now_ts(), int(task_id) if task_id is not None else 0,
                 str(action), str(target), str(result), str(detail)),
            )
        return int(cur.lastrowid)

    def list_audit(self, task_id: Optional[int] = None, action: Optional[str] = None,
                   limit: int = 500) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM audit WHERE 1=1"
        params: List[Any] = []
        if task_id is not None:
            sql += " AND task_id=?"
            params.append(int(task_id))
        if action:
            sql += " AND action=?"
            params.append(action)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    # -------------------------------------------------- archives
    def upsert_archive(self, *, task_id: int, src_path: str, sha256: str, size: int, fmt: str,
                       dst_path: str = "", entries: int = 0, unpacked_bytes: int = 0,
                       pw_tried: int = 0, pw_hit_sha8: str = "", status: str = "listed",
                       depth: int = 0, parent_sha256: str = "", reason: str = "") -> int:
        """写压缩包处理结果。``pw_hit_sha8`` **只允许**存命中密码的 sha1 前 8 位。"""
        now_sha = sha256 or ""
        with self.conn:
            row = self.conn.execute(
                "SELECT id FROM archives WHERE task_id=? AND sha256=? AND depth=?",
                (int(task_id), now_sha, int(depth)),
            ).fetchone()
            if row:
                self.conn.execute(
                    "UPDATE archives SET src_path=?, size=?, fmt=?, dst_path=?, entries=?,"
                    " unpacked_bytes=?, pw_tried=?, pw_hit_sha8=?, status=?, parent_sha256=?, reason=?"
                    " WHERE id=?",
                    (str(src_path), int(size), str(fmt), str(dst_path), int(entries),
                     int(unpacked_bytes), int(pw_tried), str(pw_hit_sha8), str(status),
                     str(parent_sha256), str(reason), int(row["id"])),
                )
                return int(row["id"])
            cur = self.conn.execute(
                "INSERT INTO archives(task_id, src_path, sha256, size, fmt, dst_path, entries,"
                " unpacked_bytes, pw_tried, pw_hit_sha8, status, depth, parent_sha256, reason)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (int(task_id), str(src_path), now_sha, int(size), str(fmt), str(dst_path),
                 int(entries), int(unpacked_bytes), int(pw_tried), str(pw_hit_sha8),
                 str(status), int(depth), str(parent_sha256), str(reason)),
            )
        return int(cur.lastrowid)

    def find_archive(self, task_id: int, sha256: str, depth: int = 0) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM archives WHERE task_id=? AND sha256=? AND depth=?",
            (int(task_id), sha256 or "", int(depth)),
        ).fetchone()
        return dict(row) if row else None

    # -------------------------------------------------- creds
    def add_cred(self, *, task_id: int, source: str, kind: str, url: str = "", user: str = "",
                 secret: str = "", secret_state: str = "", file_path: str = "",
                 line: int = 0, note: str = "") -> int:
        """写一条凭证记录。``secret`` 只存本地库；日志/HTML 一律脱敏。"""
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO creds(task_id, source, kind, url, user, secret, secret_state,"
                " file_path, line, note, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (int(task_id), str(source), str(kind), str(url), str(user), str(secret),
                 str(secret_state), str(file_path), int(line), str(note), common.now_ts()),
            )
        return int(cur.lastrowid)

    def list_creds(self, task_id: int) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM creds WHERE task_id=? ORDER BY id", (int(task_id),)).fetchall()]

    def count_creds(self, task_id: int) -> int:
        row = self.conn.execute("SELECT COUNT(*) AS n FROM creds WHERE task_id=?",
                                (int(task_id),)).fetchone()
        return int(row["n"]) if row else 0

    # -------------------------------------------------- 等式闭合
    def verify_equations(self, task_id: int) -> Dict[str, Any]:
        """核对「扫描数 == 各终态之和」，并汇总未处理错误（Q4 最严格口径）。

        Returns:
            ``{"total": n, "by_state": {...}, "by_category": {...},
               "pending": pending 行列表, "closed": bool, "unhandled": int,
               "unhandled_by_code": {...}}``
        """
        total = self.count_files(task_id)
        by_state = {r["state"]: int(r["n"]) for r in self.conn.execute(
            "SELECT state, COUNT(*) AS n FROM files WHERE task_id=? GROUP BY state",
            (int(task_id),)).fetchall()}
        by_cat = {r["category"]: int(r["n"]) for r in self.conn.execute(
            "SELECT category, COUNT(*) AS n FROM files WHERE task_id=? GROUP BY category",
            (int(task_id),)).fetchall()}
        settled = sum(n for s, n in by_state.items() if s in TERMINAL_STATES)
        pending_rows = [dict(r) for r in self.conn.execute(
            "SELECT * FROM files WHERE task_id=? AND state='pending' ORDER BY id LIMIT 200",
            (int(task_id),)).fetchall()]
        unhandled_by_code: Dict[str, int] = {}
        if common.UNHANDLED_ERRCODES:
            codes = tuple(common.UNHANDLED_ERRCODES)
            sql = ("SELECT errcode, COUNT(*) AS n FROM files WHERE task_id=?"
                   " AND errcode IN (%s) GROUP BY errcode" % ",".join("?" * len(codes)))
            for r in self.conn.execute(sql, (int(task_id), *codes)).fetchall():
                unhandled_by_code[str(r["errcode"])] = int(r["n"])
        return {
            "total": total,
            "by_state": by_state,
            "by_category": by_cat,
            "pending": pending_rows,
            "settled": settled,
            "closed": bool(total == settled),
            "unhandled": sum(unhandled_by_code.values()),
            "unhandled_by_code": unhandled_by_code,
        }

    def dedupe_lookup(self, size: int, sig: str) -> List[Dict[str, Any]]:
        """三级去重的第一/二级：按 ``(size, sig)`` 找候选（placer 用）。

        **跨任务全局查**（同一个 DB 内），不按 ``task_id`` 过滤：CLI/Web 每次 ``run`` 都新建任务，
        若只在任务内查，用户「补扫一次」就会把整个归档再复制一份。安全性由 placer 第三级保证——
        逐候选现场算 dst 的 sha256 与源比对，字节相等才合并；候选按 ``dst_path`` 排序保证确定性。
        """
        sql = ("SELECT id, dst_path, sha256, size, state FROM files"
               " WHERE size=? AND sig=? AND sha256<>'' AND dst_path<>'' ORDER BY dst_path")
        return [dict(r) for r in self.conn.execute(sql, (int(size), str(sig))).fetchall()]

    def prune_pending(self, task_id: int, keep_ids: Iterable[int]) -> int:
        """把本轮未再出现的 ``pending`` 行标 skipped（源文件在扫描窗口内消失了）。

        返回被标记的行数。注意：这只处理 ``pending``，终态一律不动。
        """
        keep = set(int(x) for x in keep_ids)
        rows = self.conn.execute(
            "SELECT id, src_path FROM files WHERE task_id=? AND state='pending'", (int(task_id),)
        ).fetchall()
        n = 0
        now = common.now_ts()
        with self.conn:
            for r in rows:
                if int(r["id"]) in keep:
                    continue
                self.conn.execute(
                    "UPDATE files SET state='skipped', errcode=?, reason=?, updated_at=? WHERE id=?",
                    (common.E_IO, "源文件在本轮扫描中未出现", now, int(r["id"])),
                )
                n += 1
        return n
