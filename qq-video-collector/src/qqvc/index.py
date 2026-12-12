"""文件指纹与去重索引（SQLite）。"""
from __future__ import annotations

import hashlib
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path


_SCHEMA = """
CREATE TABLE IF NOT EXISTS collected (
    name        TEXT PRIMARY KEY,   -- 源缓存文件名（不含扩展名）
    src_path    TEXT NOT NULL,
    dst_path    TEXT,
    size        INTEGER NOT NULL,
    mtime       REAL NOT NULL,
    sha256      TEXT,
    group_name  TEXT,
    collected_at REAL NOT NULL,
    status      TEXT NOT NULL DEFAULT 'done'  -- done | skipped | failed
);
CREATE INDEX IF NOT EXISTS idx_collected_status ON collected(status);
CREATE INDEX IF NOT EXISTS idx_collected_group  ON collected(group_name);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    kind        TEXT NOT NULL,
    payload     TEXT
);
"""


@dataclass
class IndexRecord:
    name: str
    src_path: str
    dst_path: str | None
    size: int
    mtime: float
    sha256: str | None
    group_name: str | None
    collected_at: float
    status: str


class Index:
    """已处理文件的持久化索引，保证重复运行不会重复搬运。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path))
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # ------------------------------------------------------------------
    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass

    def __enter__(self) -> "Index":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------------
    def seen(self, name: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM collected WHERE name = ? AND status = 'done'", (name,)
        ).fetchone()
        return row is not None

    def sha256_taken(self, sha: str) -> IndexRecord | None:
        if not sha:
            return None
        row = self._conn.execute(
            "SELECT * FROM collected WHERE sha256 = ? AND status = 'done' LIMIT 1", (sha,)
        ).fetchone()
        return _row_to_record(row) if row else None

    def record(self, rec: IndexRecord) -> None:
        self._conn.execute(
            """INSERT INTO collected
               (name, src_path, dst_path, size, mtime, sha256, group_name, collected_at, status)
               VALUES (?,?,?,?,?,?,?,?,?)
               ON CONFLICT(name) DO UPDATE SET
                 src_path=excluded.src_path, dst_path=excluded.dst_path,
                 size=excluded.size, mtime=excluded.mtime, sha256=excluded.sha256,
                 group_name=excluded.group_name, collected_at=excluded.collected_at,
                 status=excluded.status""",
            (
                rec.name,
                rec.src_path,
                rec.dst_path,
                rec.size,
                rec.mtime,
                rec.sha256,
                rec.group_name,
                rec.collected_at,
                rec.status,
            ),
        )
        self._conn.commit()

    def forget(self, name: str) -> None:
        self._conn.execute("DELETE FROM collected WHERE name = ?", (name,))
        self._conn.commit()

    def stats(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for row in self._conn.execute(
            "SELECT status, COUNT(*) c FROM collected GROUP BY status"
        ):
            out[row["status"]] = row["c"]
        return out

    def all_records(self) -> list[IndexRecord]:
        rows = self._conn.execute(
            "SELECT * FROM collected ORDER BY collected_at DESC"
        ).fetchall()
        return [_row_to_record(r) for r in rows]

    # ------------------------------------------------------------------
    def log_event(self, kind: str, payload: str = "") -> None:
        self._conn.execute(
            "INSERT INTO events (ts, kind, payload) VALUES (?,?,?)",
            (time.time(), kind, payload),
        )
        self._conn.commit()


def _row_to_record(row: sqlite3.Row) -> IndexRecord:
    return IndexRecord(
        name=row["name"],
        src_path=row["src_path"],
        dst_path=row["dst_path"],
        size=row["size"],
        mtime=row["mtime"],
        sha256=row["sha256"],
        group_name=row["group_name"],
        collected_at=row["collected_at"],
        status=row["status"],
    )


# --------------------------------------------------------------------------
def file_sha256(path: Path, chunk: int = 1 << 20, limit: int | None = None) -> str:
    """计算文件摘要。limit 用于只采样前 N 字节（快速比对）。"""
    h = hashlib.sha256()
    remaining = limit
    with path.open("rb") as f:
        while True:
            n = chunk if remaining is None else min(chunk, remaining)
            if n <= 0:
                break
            buf = f.read(n)
            if not buf:
                break
            h.update(buf)
            if remaining is not None:
                remaining -= len(buf)
    return h.hexdigest()


def signature(name: str, size: int, head_sha: str) -> str:
    """组合指纹：源文件名 + 大小 + 头部摘要，用于跨账号/跨目录判重。"""
    return f"{name}|{size}|{head_sha}"
