# -*- coding: utf-8 -*-
"""全局增量指纹库。

借鉴 DoubleKiller 的 "fresh / library" 双池思想，但做了关键升级：

DoubleKiller 的库存库按目录组织，插新盘要用"添加目录/归档"手动管理，
且库存是"已扫描过"的死记录，无法跨盘比对新内容。

本库的设计：
  * 全局单库，跨所有卷。用「卷序列号」标识物理盘，插新盘/换盘符都不丢历史。
  * files 表记录每个文件的 路径/大小/修改时间/采样哈希/全量哈希。
  * volumes 表记录每个卷的元信息与上次扫描时间。
  * 增量原理：同一个 (卷, 路径, 大小, mtime) 已经算过哈希 -> 直接复用，
    不再重���磁盘。新盘插上时，只扫新内容，历史哈希仍在库里，
    因此可以立刻回答"这个新文件是不是老盘上某文件的副本"。

安全阀：只有当「本次扫描确认存在」且「历史记录仍在」时才判定为重复，
避免把已经删掉的文件算进来。
"""
import functools
import os
import sqlite3
import threading
import time
from collections import Counter


def _locked(fn):
    """给 Library 的所有方法加锁（RLock，可重入）。"""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapper


def _like_prefix(p):
    """把目录转成"它下面的所有路径"的 LIKE 模式（精确到分隔符边界）。

    * 分隔符统一成反斜杠，末尾分隔符去掉再补一记，避免 E:\\视频4 把
      E:\\视频45 也匹配进来；
    * 模式里的 % 与 _ 全部转义，目录名带下划线（my_dir）不会误伤；
    * 结尾的分隔符要写成两个反斜杠：ESCAPE '\\' 下单个 \\% 会被当成
      "转义后的百分号"（字面量 %），一条都匹配不上。
    """
    base = str(p).replace("/", "\\").rstrip("\\")
    esc = base.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return esc + "\\\\%"

SCHEMA_VERSION = 3
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- 每个物理卷一行（按序列号标识，与盘符无关）
CREATE TABLE IF NOT EXISTS volumes (
    serial     TEXT PRIMARY KEY,
    label      TEXT,
    fstype     TEXT,
    drive      TEXT,
    first_seen REAL,
    last_scan  REAL,
    file_count INTEGER DEFAULT 0,
    note       TEXT
);

-- 文件指纹
CREATE TABLE IF NOT EXISTS files (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    serial      TEXT NOT NULL,
    path        TEXT NOT NULL,
    name        TEXT,
    ext         TEXT,
    size        INTEGER NOT NULL,
    mtime       REAL,
    inode       INTEGER,
    nlink       INTEGER,
    sample_hash TEXT,
    full_hash   TEXT,
    kind        TEXT,
    first_seen  REAL,
    last_seen   REAL,
    missing     INTEGER DEFAULT 0,
    UNIQUE(serial, path)
);

CREATE INDEX IF NOT EXISTS idx_files_serial   ON files(serial);
CREATE INDEX IF NOT EXISTS idx_files_size     ON files(size);
CREATE INDEX IF NOT EXISTS idx_files_sample   ON files(sample_hash, size);
CREATE INDEX IF NOT EXISTS idx_files_full     ON files(full_hash);
CREATE INDEX IF NOT EXISTS idx_files_missing  ON files(missing);
-- 目录前缀查询（整目录删除前复核"保留方是否真的有这些文件"）
CREATE INDEX IF NOT EXISTS idx_files_path     ON files(path);

-- 去重操作审计日志（谁、什么时候、动了哪个文件）
CREATE TABLE IF NOT EXISTS actions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL,
    action     TEXT,
    src_path   TEXT,
    dst_path   TEXT,
    size       INTEGER,
    group_key  TEXT,
    result     TEXT,
    detail     TEXT
);
CREATE INDEX IF NOT EXISTS idx_actions_ts ON actions(ts);
"""


# 单条 upsert 语句：单行写和批量写共用同一份 SQL，避免两处改动走偏
#
# ★ 指纹合并必须用 COALESCE(NULLIF(x,''), 旧值)：调用方在"这次没算出来"
#   时会传空串（FileRec.full 的默认值就是 ""），而 COALESCE 只认 NULL。
#   少了 NULLIF 的话，一次读取失败（盘抖、文件被占用）就会把库里已经算好
#   的 SHA256 覆盖成空串，下次扫描得把整个文件重读一遍 —— 机械盘上几小时。
UPSERT_FILE_SQL = """
INSERT INTO files(serial,path,name,ext,size,mtime,inode,nlink,
                  sample_hash,full_hash,kind,first_seen,last_seen,missing)
VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,0)
ON CONFLICT(serial,path) DO UPDATE SET
    name=excluded.name, ext=excluded.ext, size=excluded.size,
    mtime=excluded.mtime, inode=excluded.inode,
    nlink=excluded.nlink,
    sample_hash=COALESCE(NULLIF(excluded.sample_hash,''), files.sample_hash),
    full_hash=COALESCE(NULLIF(excluded.full_hash,''), files.full_hash),
    kind=excluded.kind, last_seen=excluded.last_seen, missing=0
"""


class Library:
    """全局增量指纹库。

    SQLite 连接不能跨线程直接使用（HTTP 处理线程 + 扫描线程 + 哈希线程），
    所以这里用一把可重入锁把每次访问包起来，避免
    "SQLite objects created in a thread can only be used in that same thread"。
    """

    def __init__(self, db_path):
        self.path = os.path.abspath(db_path)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        # ★ 一把可重入锁，所有对外方法都必须经过它。
        #   check_same_thread=False 只是"允许"跨线程用同一个连接，并不代表
        #   并发安全：两个线程同时 execute 时 pysqlite 会报
        #   "cannot start a transaction within a transaction"，
        #   更糟的是 A 的 commit 会把 B 尚未写完的事务一并提交。
        #   v2.0.1 之前只有 upsert*/close 上了锁，扫描线程写库与 HTTP 线程
        #   写审计日志并发时能稳定复现该异常，导致"执行去重"中途中断。
        self._lock = threading.RLock()
        self.con = sqlite3.connect(self.path, timeout=30,
                                   check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("PRAGMA synchronous=NORMAL")
        self.con.execute("PRAGMA temp_store=MEMORY")
        self.con.executescript(SCHEMA)
        self.con.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES('schema',?)",
            (str(SCHEMA_VERSION),))
        self.con.commit()

    # ------------------------------------------------------------ 卷

    @_locked
    def touch_volume(self, serial, label="", fstype="", drive="", note=""):
        now = time.time()
        self.con.execute(
            """INSERT INTO volumes(serial,label,fstype,drive,first_seen,last_scan,note)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(serial) DO UPDATE SET
                   label=excluded.label, fstype=excluded.fstype,
                   drive=excluded.drive, last_scan=excluded.last_scan,
                   note=CASE WHEN excluded.note<>'' THEN excluded.note
                             ELSE volumes.note END""",
            (serial, label, fstype, drive, now, now, note))
        self.con.commit()

    @_locked
    def volume_info(self, serial):
        r = self.con.execute("SELECT * FROM volumes WHERE serial=?",
                              (serial,)).fetchone()
        return dict(r) if r else None

    @_locked
    def rebind_drive(self, serial, new_drive):
        """盘符变了就把该卷历史记录的路径前缀整体迁到新盘符。返回 (迁移数, 合并数)。

        ★ 为什么必须做（v2.0.25 修的真实事故）
          移动硬盘的盘符由 Windows 枚举顺序决定，插拔、换 USB 口、别的盘上线，
          都可能让它从 J: 变成 K:。files 表唯一键是 (serial, path)，而 path 是
          **带盘符的绝对路径** —— 盘符一变，同一块盘上所有历史记录都成了"幽灵"：
            1) mark_missing 见不到这些路径 → 整卷几十万条被判 missing=1，
               几小时的扫描成果一夜作废（实测 5 个卷、827,700 条前缀错位）；
            2) 跨盘比对只认 missing=0 的记录 → 老文件全部"消失"，去重能力归零。
          以前只能人工写脚本改前缀。这里在扫描前按 serial 自动迁移一次。

        ★ 为什么不干脆把 path 改成"相对路径 + serial"
          那要改库结构、执行器、预览接口、UI 全链路，且历史库无法平滑迁移。
          前缀迁移是等价效果的最小改动：serial 已经是卷身份，路径只是它的投影。

        迁移前先把"新前缀下已存在同一路径"的旧记录删掉（同 serial 同路径只留一条，
        新扫出来的那条指纹更新，留它）。
        """
        info = self.volume_info(serial) or {}
        if str(serial).startswith("drive:"):
            # 卷序列号取不到时 walk 退化成 "drive:J:" 伪 serial。此时盘符就是身份，
            # 盘符一变会被当成一块全新的盘 —— 只能提示用户固定盘符，同时尽力迁移前缀。
            old = str(serial)[6:7].upper()
        else:
            old = (info.get("drive") or "").strip().upper().rstrip(":")
        new = (new_drive or "").strip().upper().rstrip(":")
        if len(old) != 1 or len(new) != 1 or old == new:
            return 0, 0

        moved = dropped = 0
        long = "\\\\?\\"
        for pref_old, pref_new in ((old + ":\\", new + ":\\"),
                                   (long + old + ":\\", long + new + ":\\")):
            n = len(pref_old)
            cur = self.con.execute(
                "DELETE FROM files WHERE serial=? AND substr(path,1,?)=? AND EXISTS ("
                "  SELECT 1 FROM files g WHERE g.serial=files.serial"
                "    AND g.path = ? || substr(files.path, ?))",
                (serial, n, pref_old, pref_new, n + 1))
            dropped += max(0, cur.rowcount or 0)
            cur = self.con.execute(
                "UPDATE files SET path = ? || substr(path, ?)"
                " WHERE serial=? AND substr(path,1,?)=?",
                (pref_new, n + 1, serial, n, pref_old))
            moved += max(0, cur.rowcount or 0)
        if moved or dropped:
            self.con.commit()
        return moved, dropped

    @_locked
    def all_volumes(self):
        rows = self.con.execute(
            "SELECT * FROM volumes ORDER BY last_scan DESC").fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ 文件

    @_locked
    def get_by_path(self, serial, path):
        r = self.con.execute(
            "SELECT * FROM files WHERE serial=? AND path=?",
            (serial, path)).fetchone()
        return dict(r) if r else None

    @_locked
    def find_reusable(self, serial, path, size, mtime):
        """查库：同一路径且大小/修改时间未变 -> 之前算过的哈希可直接复用。

        这是增量的关键：绝大多数文件没变，直接复用哈希，一个字节都不用再读。
        """
        r = self.con.execute(
            """SELECT sample_hash, full_hash FROM files
               WHERE serial=? AND path=? AND size=? AND mtime=?""",
            (serial, path, size, mtime)).fetchone()
        if not r:
            return None
        return {"sample": r["sample_hash"], "full": r["full_hash"]}

    @_locked
    def find_by_identity(self, serial, path, size, mtime, sample_hash):
        """同一个文件被改名/移动过（大小+修改时间+内容不变）。

        这时路径变了但内容没变，认出它来可以避免重复记账，
        也能把"搬走又搬回"的同一个文件认成同一份。
        """
        if not sample_hash:
            return None
        r = self.con.execute(
            """SELECT * FROM files
               WHERE serial=? AND size=? AND mtime=? AND sample_hash=?
                 AND missing=0 LIMIT 1""",
            (serial, size, mtime, sample_hash)).fetchone()
        return dict(r) if r else None

    def upsert(self, serial, path, name, ext, size, mtime, inode, nlink,
               sample_hash, full_hash, kind):
        now = time.time()
        with self._lock:
            cur = self.con.execute(
                UPSERT_FILE_SQL,
                (serial, path, name, ext, size, mtime, inode, nlink,
                 sample_hash, full_hash, kind, now, now))
            self.con.commit()
        return cur.rowcount

    def upsert_many(self, rows, chunk=4000, on_progress=None):
        """批量写回，一个事务只 commit 一次。

        ★ 这里是 v1.8 的核心性能修复。
          以前调用方逐条调 upsert()，而 upsert() 每行都 commit 一次：
          5.9 万条记录实测只有 58 行/秒，光落库就要 17 分钟 —— 磁盘不转、
          CPU 只有 2%，界面上一直显示"跨盘匹配中…"，用户以为卡死了。
          改成 executemany + 分块事务后，同样的量级 1~2 秒写完。

        rows 每项：(serial, path, name, ext, size, mtime, inode, nlink,
                   sample_hash, full_hash, kind)
        chunk: 每多少行提交一次（分块提交既保内存占用平稳，也让界面能报进度）
        """
        total = len(rows)
        if not total:
            return 0
        now = time.time()
        with self._lock:
            for i in range(0, total, chunk):
                part = rows[i:i + chunk]
                self.con.executemany(
                    UPSERT_FILE_SQL,
                    [(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7],
                      r[8], r[9], r[10], now, now) for r in part])
                self.con.commit()
                if on_progress:
                    on_progress(min(i + chunk, total), total)
        return total

    @_locked
    def mark_missing(self, serial, present_paths):
        """标记本卷中本次未出现的历史文件为 missing（不删记录，保留历史指纹）。

        保留记录很重要：盘拔了再插回来，历史哈希还在，能立刻认出是老朋友。

        ★ 比较走 normcase：用户把目录改名只改大小写（Windows 允许）时，
          "E:\\视频" 与 "e:\\视频" 是同一条路径，按原样比较会把整目录误判成
          "已消失"，跨盘比对从此认不出这些文件。
        """
        rows = self.con.execute(
            "SELECT id, path FROM files WHERE serial=? AND missing=0",
            (serial,)).fetchall()
        present = set(present_paths or ())
        present_norm = None
        gone = []
        for r in rows:
            p = r["path"]
            if p in present:
                continue
            if present_norm is None:
                present_norm = set(
                    os.path.normcase(os.path.normpath(x)) for x in present)
            if os.path.normcase(os.path.normpath(p)) in present_norm:
                continue
            gone.append((r["id"],))
        if gone:
            self.con.executemany(
                "UPDATE files SET missing=1 WHERE id=?", gone)
            self.con.commit()
        return len(gone)

    @_locked
    def mark_missing_paths(self, paths, chunk=400):
        """把「已经被本工具删掉/移走」的路径立刻标成 missing=1。

        ★ 为什么必须在删除的当场标，而不是等下次扫那块盘：
          跨盘匹配只把 missing=0 的记录当作"仍然存在的历史副本"。
          删了文件却不标，库里就留下一条**幽灵记录**——下次扫另一块盘时
          它会被当成真实的重复副本列出来：界面上份数虚高、可回收空间虚高，
          用户点「位置」得到"文件不存在"，还不敢确认自己到底删掉了没有。
          以前要等那块盘整个重扫一遍才会被 mark_missing 顺手标掉，
          这中间（几天、几周）一直是错的。

        记录本身保留（只是打标记），历史指纹还在：盘插回来重扫一次就会
        变回 missing=0，不影响增量复用。
        """
        ps = [p for p in (paths or ()) if p]
        if not ps:
            return 0
        n = 0
        for i in range(0, len(ps), chunk):
            part = ps[i:i + chunk]
            cur = self.con.execute(
                "UPDATE files SET missing=1 WHERE missing=0 AND path IN (%s)"
                % ",".join("?" * len(part)), part)
            n += cur.rowcount or 0
            self.con.commit()
        return n

    @_locked
    def mark_missing_under(self, folder):
        """整个目录被删掉后，把该目录下所有记录标成 missing。"""
        base = str(folder or "").replace("/", "\\").rstrip("\\")
        if not base:
            return 0
        cur = self.con.execute(
            "UPDATE files SET missing=1 WHERE missing=0"
            " AND (path = ? OR path LIKE ? ESCAPE '\\')",
            (base, _like_prefix(base)))
        self.con.commit()
        return cur.rowcount or 0

    @_locked
    def files_for_serial(self, serial, include_missing=False):
        q = "SELECT * FROM files WHERE serial=?"
        if not include_missing:
            q += " AND missing=0"
        rows = self.con.execute(q, (serial,)).fetchall()
        return [dict(r) for r in rows]

    @_locked
    def all_sizes(self, exclude_prefixes=None):
        """历史库里出现过的文件尺寸集合（只有整数，不载记录）。

        跨盘匹配第一步只需要回答"这个尺寸老盘上有没有"，一句 DISTINCT 足够。
        以前是 files_for_serial 全量取回再 dict() 化：5.9 万行实测 849 ms /
        78 MB，30 万行约 4 s / 400 MB —— 而这个代价每次扫描都要付一遍，
        与本次实际扫到多少文件无关。

        exclude_prefixes：本次要扫描的目录。这些路径下的记录马上会被重扫，
        不能算"历史"——否则全量重扫时每个文件都在历史里"遇见过自己"，
        跨盘匹配会把整块盘重读一遍算全量哈希（实测 13.3 TB / 5.9 万文件）。
        """
        q = "SELECT DISTINCT size FROM files WHERE missing=0"
        args = []
        pats = [_like_prefix(p) for p in (exclude_prefixes or []) if p]
        if pats:
            q += " AND NOT (" + " OR ".join(
                ["path LIKE ? ESCAPE '\\'"] * len(pats)) + ")"
            args = pats
        rows = self.con.execute(q, args).fetchall()
        return set(r[0] for r in rows)

    @_locked
    def files_by_hashes(self, hashes, chunk=500):
        """按 full_hash 批量取历史记录，返回 {hash: [row_dict, ...]}。

        只取"本次真的算出了哈希"的那批，走 idx_files_full 索引。
        """
        out = {}
        hashes = list(hashes)
        for i in range(0, len(hashes), chunk):
            part = hashes[i:i + chunk]
            q = ("SELECT * FROM files WHERE missing=0 AND full_hash IN (%s)"
                 % ",".join("?" * len(part)))
            for r in self.con.execute(q, part):
                out.setdefault(r["full_hash"], []).append(dict(r))
        return out

    @_locked
    def rows_without_hash(self, sizes, chunk=500, limit=20000):
        """取"尺寸在给定集合里、但还没算过全量哈希"的历史记录。"""
        out = []
        sizes = list(sizes)
        for i in range(0, len(sizes), chunk):
            left = limit - len(out)
            if left <= 0:
                break
            part = sizes[i:i + chunk]
            q = ("SELECT * FROM files WHERE missing=0 AND size IN (%s)"
                 " AND (full_hash IS NULL OR full_hash='') LIMIT ?"
                 % ",".join("?" * len(part)))
            for r in self.con.execute(q, part + [left]):
                out.append(dict(r))
        return out

    @_locked
    def files_under(self, folder, only_present=True):
        """某个目录子树下的文件记录（按路径前缀，走 idx_files_path）。

        整目录删除前用它复核"保留方里是不是真的有这些文件"：目录建议来自
        扫描结果，但用户可能在扫描之后又动过目录（把保留方里的文件删了/
        移走了）。只凭扫描时的结论就删掉另一份，等于把最后一份也删了。
        """
        pat = _like_prefix(folder)
        q = ("SELECT path,size,sample_hash,full_hash FROM files "
             "WHERE path LIKE ? ESCAPE '\\'")
        if only_present:
            q += " AND missing=0"
        return [dict(r) for r in self.con.execute(q, (pat,))]

    @_locked
    def verify_contained(self, drop, keep, limit=500000):
        """复核「drop 的每个文件在 keep 子树里都有一份同内容记录」。

        返回 (ok, missing_list, note)：
          ok=False 时 missing_list 是 drop 里有、keep 里找不到的文件（最多 20 条）
          note 说明为什么放弃复核（例如库里没有这些目录的记录）

        比对用 (大小, 采样哈希)，和扫描分组的判据一致；多重集计数，
        同一内容在 drop 里有两份，keep 里也必须有至少两份。
        """
        d_rows = self.files_under(drop)
        k_rows = self.files_under(keep)
        if not d_rows:
            return (True, [], "库里没有 %s 的文件记录，跳过复核" % drop)
        if not k_rows:
            return (False, [p for p in [r["path"] for r in d_rows[:20]]],
                    "保留方 %s 在库里没有任何可用记录（盘没插上？）" % keep)
        if len(d_rows) > limit:
            return (True, [], "目录记录过多，跳过复核")

        def _key(r):
            return (r["size"], r["sample_hash"] or r["full_hash"] or "")

        need = Counter(_key(r) for r in d_rows)
        for r in k_rows:
            k = _key(r)
            if need.get(k):
                need[k] -= 1
        missing = [r["path"] for r in d_rows if need.get(_key(r), 0) > 0]
        if missing:
            return (False, missing[:20],
                    "保留方里找不到这 %d 个文件（扫描之后可能被删/被移走）"
                    % len(missing))
        return (True, [], "")

    @_locked
    def stats(self):
        r = self.con.execute(
            """SELECT COUNT(*) n, COALESCE(SUM(size),0) s,
                      COALESCE(SUM(CASE WHEN missing=1 THEN 1 ELSE 0 END),0) m
               FROM files""").fetchone()
        v = self.con.execute("SELECT COUNT(*) n FROM volumes").fetchone()
        return {"files": r["n"], "bytes": r["s"], "missing": r["m"],
                "volumes": v["n"]}

    # ------------------------------------------------------------ 审计

    @_locked
    def log_action(self, action, src_path, dst_path, size, group_key,
                   result, detail=""):
        self.con.execute(
            """INSERT INTO actions(ts,action,src_path,dst_path,size,
                                  group_key,result,detail)
               VALUES(?,?,?,?,?,?,?,?)""",
            (time.time(), action, src_path, dst_path, size, group_key,
             result, detail))
        self.con.commit()

    @_locked
    def recent_actions(self, limit=200):
        rows = self.con.execute(
            "SELECT * FROM actions ORDER BY id DESC LIMIT ?",
            (limit,)).fetchall()
        return [dict(r) for r in rows]

    @_locked
    def clear_actions(self):
        self.con.execute("DELETE FROM actions")
        self.con.commit()

    @_locked
    def close(self):
        try:
            self.con.commit()
            self.con.close()
        except Exception:
            pass
