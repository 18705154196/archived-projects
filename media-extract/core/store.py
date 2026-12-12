# -*- coding: utf-8 -*-
"""结果库：SQLite 记录每个文件的判定，支持断点续跑与事后改规则。

表 files —— 一个文件一行，按 path 唯一
表 hits  —— 提取记录（防止重复搬运）
"""
import json
import os
import sqlite3
import threading
import time

from . import paths

# 允许出现在清单里的三个档位（与 webui 的白名单一致，这里只做默认值用）
DEFAULT_TIERS = ("adult", "edge", "suspect")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    path        TEXT PRIMARY KEY,
    size        INTEGER,
    mtime       REAL,
    kind        TEXT,
    tier        TEXT,
    reason      TEXT,
    scores      TEXT,
    frames      INTEGER DEFAULT 0,
    extracted   INTEGER DEFAULT 0,
    err         TEXT,
    judged_at   REAL
);
CREATE INDEX IF NOT EXISTS idx_tier ON files(tier);
CREATE INDEX IF NOT EXISTS idx_judged ON files(judged_at);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started     REAL,
    finished    REAL,
    roots       TEXT,
    mode        TEXT,
    stats       TEXT
);

-- 人工改判记录：只要这里有一条，redecide 就不会覆盖该文件的档位
CREATE TABLE IF NOT EXISTS manual (
    path        TEXT PRIMARY KEY,
    tier        TEXT,
    note        TEXT,
    at          REAL
);
"""


class Store:
    def __init__(self, db_path=None):
        paths.ensure_dirs()
        self.path = db_path or paths.DB_PATH
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(self.path, timeout=15, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    # -- 查询
    def judged(self, path):
        with self._lock:
            r = self.conn.execute(
                "select tier, scores, frames, err, extracted from files where path=?",
                (path,)
            ).fetchone()
        return r

    def count(self, tier=None):
        with self._lock:
            if tier:
                return self.conn.execute(
                    "select count(*) from files where tier=?", (tier,)).fetchone()[0]
            return self.conn.execute("select count(*) from files").fetchone()[0]

    def stats(self):
        with self._lock:
            rows = self.conn.execute(
                "select tier, count(*), sum(size) from files group by tier").fetchall()
        return {t: {"n": n, "bytes": b or 0} for t, n, b in rows}

    def pending_tiers(self, tiers):
        """已判定但未提取的命中项。"""
        q = ",".join("?" * len(tiers))
        with self._lock:
            return self.conn.execute(
                f"select path,tier,scores from files where tier in ({q}) and extracted=0",
                tuple(tiers)).fetchall()

    def failed_items(self, only_reasons=None):
        """判定失败（err 非空）的记录，用于事后批量重判。

        注意：no_frames 这类「文件本身抽不出帧」的也算失败——它们可能是
        真损坏、也可能是临时被占用，重跑一次有救回来的机会。
        only_reasons: 可选，只取指定 reason（例如排除 format_unsupported）。
        返回 [(path, kind, size, mtime)]
        """
        sql = "select path,kind,size,mtime,reason from files where err != ''"
        with self._lock:
            rows = self.conn.execute(sql).fetchall()
        if only_reasons is not None:
            want = set(only_reasons)
            rows = [r for r in rows if r[4] in want]
        return [(r[0], r[1], r[2] or 0, r[3] or 0.0) for r in rows]

    def clear_failed(self, only_reasons=None):
        """清掉失败记录，让它们回到「未判定」状态。返回清掉的条数。

        只删 err 非空的行；判定成功的一律不动。
        """
        with self._lock:
            rows = self.conn.execute(
                "select path,reason from files where err != ''").fetchall()
            if only_reasons is not None:
                want = set(only_reasons)
                victims = [r[0] for r in rows if r[1] in want]
            else:
                victims = [r[0] for r in rows]
            if victims:
                self.conn.executemany(
                    "delete from files where path=? and err != ''",
                    [(p,) for p in victims])
                self.conn.commit()
        return len(victims)

    # -- 写入
    def save(self, path, size, mtime, kind, tier, reason, scores, frames=0, err=""):
        with self._lock:
            self.conn.execute(
                "insert into files(path,size,mtime,kind,tier,reason,scores,frames,err,judged_at)"
                " values(?,?,?,?,?,?,?,?,?,?)"
                " on conflict(path) do update set"
                " size=excluded.size, mtime=excluded.mtime, tier=excluded.tier,"
                " reason=excluded.reason, scores=excluded.scores, frames=excluded.frames,"
                " err=excluded.err, judged_at=excluded.judged_at",
                (path, size, mtime, kind, tier, reason,
                 json.dumps(scores, ensure_ascii=False), frames, err, time.time()))
            self.conn.commit()

    def mark_extracted(self, path, ok=True):
        with self._lock:
            self.conn.execute("update files set extracted=? where path=?",
                              (1 if ok else 0, path))
            self.conn.commit()

    def reset_extract_flags(self):
        with self._lock:
            self.conn.execute("update files set extracted=0")
            self.conn.commit()

    # -- 搬运标记（extracted）的分档重置
    def _extracted_counts(self, tiers):
        """内部用：给定档位里 extracted=1 的条数。调用方必须已持有 _lock。"""
        if not tiers:
            return {}
        q = ",".join("?" * len(tiers))
        rows = self.conn.execute(
            f"select tier, count(*) from files"
            f" where tier in ({q}) and extracted=1 group by tier",
            tuple(tiers)).fetchall()
        out = {t: 0 for t in tiers}
        for t, c in rows:
            out[t] = out.get(t, 0) + c
        return out

    def count_extracted(self, tiers=None):
        """只读：统计选定档位里「已搬过」的条数，按档位返回 {tier: n}。

        给命令行 --reset 的预览用：不加 --yes 时只调这个，绝不写库。
        tiers 传 None 表示三档全算；传空列表按「一个都不算」处理（返回 {}），
        免得调用方拿到意料之外的「全选」语义。
        """
        tiers = list(DEFAULT_TIERS) if tiers is None else list(tiers)
        with self._lock:
            return self._extracted_counts(tiers)

    def reset_extracted(self, tiers=None):
        """把选定档位里 extracted=1 的记录改回 0。返回各档位实际改了多少条。

        只改 files.extracted 这一列的标记值：
          · 不删任何行，tier / scores / reason 全部原样保留；
          · 不碰磁盘上任何文件（不搬、不删、不改名）；
          · 只影响本次传入的档位，其它档位的标记保持不动。
        tiers 传 None 表示三档全算；传空列表则什么都不做（返回 {}），
        避免「没选档位」被误解成「全选」而误清。
        """
        tiers = list(DEFAULT_TIERS) if tiers is None else list(tiers)
        if not tiers:
            return {}
        q = ",".join("?" * len(tiers))
        with self._lock:
            # 计数与更新放在同一把锁里，避免中间被别的线程插进来
            counts = self._extracted_counts(tiers)
            self.conn.execute(
                f"update files set extracted=0 where tier in ({q}) and extracted=1",
                tuple(tiers))
            self.conn.commit()
        return counts

    def start_run(self, roots, mode):
        with self._lock:
            cur = self.conn.execute(
                "insert into runs(started,roots,mode) values(?,?,?)",
                (time.time(), json.dumps(roots, ensure_ascii=False), mode))
            self.conn.commit()
            return cur.lastrowid

    def finish_run(self, run_id, stats):
        with self._lock:
            self.conn.execute("update runs set finished=?, stats=? where id=?",
                              (time.time(), json.dumps(stats, ensure_ascii=False), run_id))
            self.conn.commit()

    # -- 命中项浏览
    def hits(self, tiers=None, offset=0, limit=60, order="score"):
        """按档位分页列出命中项，附带原始分数。"""
        tiers = tiers or ["adult", "edge", "suspect"]
        q = ",".join("?" * len(tiers))
        ob = {
            "score": "coalesce(cast(json_extract(scores,'$.nsfw_adult') as real),0)"
                     " + coalesce(cast(json_extract(scores,'$.clip_adult') as real),0) desc",
            "size": "size desc",
            "path": "path asc",
        }.get(order, "path asc")
        sql = (f"select path,tier,reason,kind,size,scores,frames,extracted,err"
               f" from files where tier in ({q}) order by {ob} limit ? offset ?")
        with self._lock:
            return self.conn.execute(sql, tuple(tiers) + (limit, offset)).fetchall()

    def count_hits(self, tiers=None):
        tiers = tiers or ["adult", "edge", "suspect"]
        q = ",".join("?" * len(tiers))
        with self._lock:
            return self.conn.execute(
                f"select count(*) from files where tier in ({q})", tuple(tiers)
            ).fetchone()[0]

    # -- 人工改判
    def mark_manual(self, path, tier, note=""):
        with self._lock:
            self.conn.execute(
                "insert into manual(path,tier,note,at) values(?,?,?,?)"
                " on conflict(path) do update set tier=excluded.tier,"
                " note=excluded.note, at=excluded.at",
                (path, tier, note, time.time()))
            self.conn.execute(
                "update files set tier=?, reason='manual' where path=?", (tier, path))
            self.conn.commit()

    def manual_paths(self):
        with self._lock:
            return {r[0] for r in self.conn.execute("select path from manual")}

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass


def init_db(db_path=None):
    """给独立脚本用：确保库文件与表都存在。"""
    return Store(db_path)
