# -*- coding: utf-8 -*-
"""全局增量指纹库（SQLite）。

沿用 dedupe-tool 的设计：按「卷序列号」标识物理盘，全局单库，跨盘比对。
增量原理：(卷, 路径, 大小, mtime) 未变 → 复用历史哈希，一个字节都不用再读。

本版新增 exeinfo 表：缓存可执行文件的版本资源（产品名/公司/版本号），
程序目录识别靠它，而读 PE 资源要开文件句柄，缓存下来第二次扫描就免了。
"""
import functools
import json
import os
import sqlite3
import threading
import time

SCHEMA_VERSION = 3


def _locked(fn):
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapper


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS volumes (
    serial     TEXT PRIMARY KEY,
    label      TEXT,
    fstype     TEXT,
    drive      TEXT,
    first_seen REAL,
    last_scan  REAL,
    file_count INTEGER DEFAULT 0
);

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
CREATE INDEX IF NOT EXISTS idx_files_serial  ON files(serial);
CREATE INDEX IF NOT EXISTS idx_files_size    ON files(size);
CREATE INDEX IF NOT EXISTS idx_files_sample  ON files(sample_hash, size);
CREATE INDEX IF NOT EXISTS idx_files_full    ON files(full_hash);
CREATE INDEX IF NOT EXISTS idx_files_missing ON files(missing);

-- 可执行文件版本资源缓存
CREATE TABLE IF NOT EXISTS exeinfo (
    serial   TEXT NOT NULL,
    path     TEXT NOT NULL,
    size     INTEGER,
    mtime    REAL,
    product  TEXT,
    company  TEXT,
    version  TEXT,
    descr    TEXT,
    original TEXT,
    is_pkg   INTEGER DEFAULT 0,
    PRIMARY KEY(serial, path)
);

-- v2.4：目录名册。files 表只记得住"有文件的目录"，空目录（以及只含子目录
-- 的目录）会整个消失。少了它们，"用扫描记录重算"算出来的目录签名就跟真扫
-- 不一致 —— 实测同一份数据实扫 314 组、重算 467 组，那 153 组是假的。
CREATE TABLE IF NOT EXISTS dirs (
    serial TEXT NOT NULL,
    path   TEXT NOT NULL,
    PRIMARY KEY(serial, path)
);
CREATE INDEX IF NOT EXISTS idx_dirs_serial ON dirs(serial);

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

-- v2.1 视频归集层指纹缓存（与 files 表完全独立，互不影响）
-- 键 (serial, path) + size + mtime 做失效判断：任一变化即视为新文件。
-- head_fp 是「与 size 无关」的头部指纹，未完整件与完整件可直接比较；
-- 这张表让二次扫描的探针成本 ≈ 0（ARCH §7.3 增量要求）。
CREATE TABLE IF NOT EXISTS video_fp (
    serial    TEXT NOT NULL,
    path      TEXT NOT NULL,
    size      INTEGER NOT NULL,
    mtime     REAL,
    head_fp   TEXT,          -- 与 size 无关的头部指纹
    tail_fp   TEXT,          -- 末 128KB 指纹
    zero_run  INTEGER DEFAULT 0,
    evidence  TEXT,          -- JSON: {"zero_span":[start,end],"tail_off":int}
    last_seen REAL,
    PRIMARY KEY(serial, path)
);
CREATE INDEX IF NOT EXISTS idx_video_fp_head ON video_fp(head_fp);
"""


class Library(object):
    """线程安全（一把 RLock 包住全部访问）。"""

    def __init__(self, db_path):
        self.path = os.path.abspath(db_path)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._lock = threading.RLock()
        self.con = sqlite3.connect(self.path, timeout=30,
                                   check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("PRAGMA synchronous=NORMAL")
        self.con.execute("PRAGMA temp_store=MEMORY")
        self.con.execute("PRAGMA cache_size=-64000")
        self.con.executescript(SCHEMA)
        self.con.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES('schema',?)",
            (str(SCHEMA_VERSION),))
        self.con.commit()

    # ------------------------------------------------------------ 卷

    @_locked
    def touch_volume(self, serial, label="", fstype="", drive=""):
        now = time.time()
        self.con.execute(
            """INSERT INTO volumes(serial,label,fstype,drive,first_seen,last_scan)
               VALUES(?,?,?,?,?,?)
               ON CONFLICT(serial) DO UPDATE SET
                   label=excluded.label, fstype=excluded.fstype,
                   drive=excluded.drive, last_scan=excluded.last_scan""",
            (serial, label, fstype, drive, now, now))
        self.con.commit()

    @_locked
    def all_volumes(self):
        rows = self.con.execute(
            "SELECT * FROM volumes ORDER BY last_scan DESC").fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ 文件

    @_locked
    def find_reusable(self, serial, path, size, mtime):
        r = self.con.execute(
            """SELECT sample_hash, full_hash FROM files
               WHERE serial=? AND path=? AND size=? AND mtime=?""",
            (serial, path, size, mtime)).fetchone()
        if not r:
            return None
        return {"sample": r["sample_hash"], "full": r["full_hash"]}

    @_locked
    def upsert(self, serial, path, name, ext, size, mtime, inode, nlink,
               sample_hash, full_hash, kind):
        now = time.time()
        self.con.execute(
            """INSERT INTO files(serial,path,name,ext,size,mtime,inode,nlink,
                                 sample_hash,full_hash,kind,first_seen,last_seen,missing)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,0)
               ON CONFLICT(serial,path) DO UPDATE SET
                   name=excluded.name, ext=excluded.ext, size=excluded.size,
                   mtime=excluded.mtime, inode=excluded.inode,
                   nlink=excluded.nlink,
                   sample_hash=COALESCE(NULLIF(excluded.sample_hash,''), files.sample_hash),
                   full_hash=COALESCE(NULLIF(excluded.full_hash,''), files.full_hash),
                   kind=excluded.kind, last_seen=excluded.last_seen,
                   missing=0""",
            (serial, path, name, ext, size, mtime, inode, nlink,
             sample_hash, full_hash, kind, now, now))

    @_locked
    def mark_missing(self, serial, present_paths):
        """标记本卷中本次未出现的历史文件为 missing（保留历史指纹）。

        用临时表做差集，避免把上百万行拉进 Python 循环比对。
        """
        self.con.execute("CREATE TEMP TABLE IF NOT EXISTS _present("
                         "path TEXT PRIMARY KEY)")
        self.con.execute("DELETE FROM _present")
        # v2.3：路径大小写/分隔符差异不能让文件被误判"已移走"。
        # 两边都用规范化键比较（沿用「视频图片去重工具」v2.0.11 的教训）。
        self.con.executemany(
            "INSERT OR IGNORE INTO _present(path) VALUES(?)",
            ((os.path.normcase(p).replace("/", "\\"),) for p in present_paths))
        cur = self.con.execute(
            """UPDATE files SET missing=1
               WHERE serial=? AND missing=0
                 AND REPLACE(LOWER(path),'/', '\\')
                     NOT IN (SELECT path FROM _present)""",
            (serial,))
        return cur.rowcount

    @_locked
    def mark_missing_paths(self, paths):
        """v2.5 执行后同步：把已删除文件的记录标 missing（保留历史核对结果）。

        **v2.10 改成单趟**：旧实现逐条
        `UPDATE ... WHERE REPLACE(LOWER(path),'/','\\')=?` —— 列上套了函数，
        唯一索引（serial,path）根本用不上，**每条 UPDATE 都全表扫 80 万行**。
        全选删除 5.9 万个文件时就是 5.9万 × 80万 次函数求值：
        2026-12-12 用户实测，删完后「执行后同步」卡了 40 分钟还没完，
        页面轮询全被 st.lock 挡住，看起来就是"卡死"。

        现在把规范化后的键塞进临时表，用**一条** UPDATE 扫一遍整表，
        每行只做一次函数求值 + 一次主键探测。5.9 万路径实测 1~2 秒。
        """
        keys = set()
        for p in paths or []:
            key = os.path.normcase(p or "").replace("/", "\\")
            if key:
                keys.add(key)
        if not keys:
            return 0
        self.con.execute("CREATE TEMP TABLE IF NOT EXISTS _gone("
                         "path TEXT PRIMARY KEY)")
        self.con.execute("DELETE FROM _gone")
        self.con.executemany("INSERT OR IGNORE INTO _gone(path) VALUES(?)",
                             ((k,) for k in keys))
        cur = self.con.execute(
            "UPDATE files SET missing=1 WHERE missing=0 "
            "AND REPLACE(LOWER(path),'/', '\\') IN (SELECT path FROM _gone)")
        return cur.rowcount

    @_locked
    def mark_missing_under(self, dirs):
        """v2.5 执行后同步：整夹删除时，夹下所有文件记录标 missing。

        前缀匹配用范围比较（>= key\\ AND < key\\+上界），不用 LIKE ——
        SQLite 的 ESCAPE 在"路径分隔符+通配符转义"这种序列上行为不可靠，
        实测会把 `\\_` 解码错位；范围比较是纯字节序，天然精确。

        v2.10：同样从"每个目录一条 UPDATE（各自全表扫）"改成单趟 ——
        一条 UPDATE 里对临时表做 EXISTS 探测，整表只扫一遍。
        """
        rng = []
        for d in dirs or []:
            key = os.path.normcase(d or "").replace("/", "\\").rstrip("\\")
            if not key:
                continue
            rng.append((key, key + "\\", key + "\\" + chr(0x10FFFF)))
        if not rng:
            return 0
        self.con.execute("CREATE TEMP TABLE IF NOT EXISTS _gone_dir("
                         "key TEXT PRIMARY KEY, lo TEXT, hi TEXT)")
        self.con.execute("DELETE FROM _gone_dir")
        self.con.executemany(
            "INSERT OR IGNORE INTO _gone_dir(key,lo,hi) VALUES(?,?,?)", rng)
        cur = self.con.execute(
            "UPDATE files SET missing=1 WHERE missing=0 AND EXISTS ("
            "  SELECT 1 FROM _gone_dir"
            "   WHERE REPLACE(LOWER(files.path),'/', '\\') >= lo"
            "     AND REPLACE(LOWER(files.path),'/', '\\') < hi)")
        return cur.rowcount

    @_locked
    def remove_dirs(self, dirs):
        """v2.5 执行后同步：目录清单里摘掉已删除的目录（精确 + 前缀范围）。

        dirs 表是重算目录签名的依据；不清的话，下次"用扫描记录重算"会把
        已经删掉的文件夹再报一遍。
        """
        n = 0
        for d in dirs or []:
            key = os.path.normcase(d or "").replace("/", "\\").rstrip("\\")
            if not key:
                continue
            lo = key + "\\"
            hi = key + "\\" + chr(0x10FFFF)
            cur = self.con.execute(
                "DELETE FROM dirs WHERE "
                "REPLACE(LOWER(path),'/', '\\')=? "
                "OR (REPLACE(LOWER(path),'/', '\\') >= ? "
                "AND REPLACE(LOWER(path),'/', '\\') < ?)", (key, lo, hi))
            n += cur.rowcount
        return n

    @_locked
    def commit(self):
        self.con.commit()

    @_locked
    def stats(self):
        r = self.con.execute(
            """SELECT COUNT(*) n, COALESCE(SUM(size),0) s,
                      COALESCE(SUM(CASE WHEN missing=1 THEN 1 ELSE 0 END),0) m
               FROM files""").fetchone()
        v = self.con.execute("SELECT COUNT(*) n FROM volumes").fetchone()
        return {"files": r["n"], "bytes": r["s"], "missing": r["m"],
                "volumes": v["n"]}

    @_locked
    def iter_scan_rows(self):
        """v2.4：按行导出重建所需字段（不含 missing）。

        不返回 list：80 万行 × dict 起步就是几百 MB，本机实测单条 tuple 迭代
        整个表只要 0.4 秒，没必要为了"整齐"把内存吃满。
        """
        return self.con.execute(
            """SELECT serial, path, name, ext, size, mtime, inode, nlink,
                      COALESCE(sample_hash,''), COALESCE(full_hash,'')
               FROM files WHERE missing=0""")

    @_locked
    def put_dirs(self, serial, paths):
        """登记目录名册（v2.4）。先清空本卷旧名册再整批写入。"""
        self.con.execute("DELETE FROM dirs WHERE serial=?", (serial,))
        if paths:
            self.con.executemany(
                "INSERT OR IGNORE INTO dirs(serial,path) VALUES(?,?)",
                ((serial, p) for p in paths))

    @_locked
    def iter_dirs(self):
        return self.con.execute("SELECT serial, path FROM dirs")

    @_locked
    def dir_count(self, serial=None):
        if serial:
            return self.con.execute(
                "SELECT COUNT(*) FROM dirs WHERE serial=?",
                (serial,)).fetchone()[0]
        return self.con.execute("SELECT COUNT(*) FROM dirs").fetchone()[0]

    @_locked
    def vol_labels(self):
        rows = self.con.execute("SELECT serial, label, drive FROM volumes")
        return {r["serial"]: (r["label"] or "", r["drive"] or "")
                for r in rows}

    # ------------------------------------------------------------ exe 版本资源

    @_locked
    def get_exeinfo(self, serial, path, size, mtime):
        r = self.con.execute(
            """SELECT * FROM exeinfo WHERE serial=? AND path=?
               AND size=? AND mtime=?""",
            (serial, path, size, mtime)).fetchone()
        return dict(r) if r else None

    @_locked
    def put_exeinfo(self, serial, path, size, mtime, info):
        self.con.execute(
            """INSERT INTO exeinfo(serial,path,size,mtime,product,company,
                                   version,descr,original,is_pkg)
               VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(serial,path) DO UPDATE SET
                   size=excluded.size, mtime=excluded.mtime,
                   product=excluded.product, company=excluded.company,
                   version=excluded.version, descr=excluded.descr,
                   original=excluded.original, is_pkg=excluded.is_pkg""",
            (serial, path, size, mtime, info.get("product", ""),
             info.get("company", ""), info.get("version", ""),
             info.get("descr", ""), info.get("original", ""),
             1 if info.get("is_pkg") else 0))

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

    @_locked
    def recent_actions(self, limit=200):
        rows = self.con.execute(
            "SELECT * FROM actions ORDER BY id DESC LIMIT ?",
            (limit,)).fetchall()
        return [dict(r) for r in rows]

    @_locked
    def clear_actions(self):
        self.con.execute("DELETE FROM actions")

    # ------------------------------------------------------------ 视频指纹缓存

    @_locked
    def get_video_fp(self, serial, path, size, mtime):
        """四元组 (serial, path, size, mtime) 全命中才复用；否则返回 None。

        语义与 find_reusable 一致：文件被改写/改大小就重新探针。
        """
        r = self.con.execute(
            """SELECT head_fp, tail_fp, zero_run, evidence FROM video_fp
               WHERE serial=? AND path=? AND size=? AND mtime=?""",
            (serial, path, size, mtime)).fetchone()
        if not r:
            return None
        return {"head_fp": r["head_fp"], "tail_fp": r["tail_fp"],
                "zero_run": r["zero_run"], "evidence": r["evidence"]}

    @_locked
    def put_video_fp(self, serial, path, size, mtime, head_fp, tail_fp,
                     zero_run=0, evidence=None):
        """写入/更新一行。

        冲突键是 (serial, path)，**不含 size/mtime**，所以"空值不覆盖已有值"
        这条规则必须额外闸住"文件被动过"的情况，否则会出 P1 级误删：

            改 mtime（续传/备份/复制粘贴/touch 都会改）→ 新 mtime 查不到旧行
            → 重新探针 → put(..., evidence=None) → 旧 evidence 被 COALESCE 继承
            → 紧接着 get_prefix_proof 用**新 mtime** 查，命中的正是刚写进去的这行
            → 一个字节没读，却对外声称"逐字节已证前缀"。

        所以：只有 size 与 mtime 都没变时，才承认"这是同一份文件的另一趟探针"，
        允许空值不覆盖；一旦被改写，旧结论（head_fp / tail_fp / evidence）全部作废。
        """
        now = time.time()
        self.con.execute(
            """INSERT INTO video_fp(serial,path,size,mtime,head_fp,tail_fp,
                                   zero_run,evidence,last_seen)
               VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(serial,path) DO UPDATE SET
                   size=excluded.size, mtime=excluded.mtime,
                   head_fp=CASE WHEN video_fp.size=excluded.size
                                 AND video_fp.mtime=excluded.mtime
                                THEN COALESCE(excluded.head_fp, video_fp.head_fp)
                                ELSE excluded.head_fp END,
                   tail_fp=CASE WHEN video_fp.size=excluded.size
                                 AND video_fp.mtime=excluded.mtime
                                THEN COALESCE(excluded.tail_fp, video_fp.tail_fp)
                                ELSE excluded.tail_fp END,
                   zero_run=excluded.zero_run,
                   evidence=CASE WHEN video_fp.size=excluded.size
                                  AND video_fp.mtime=excluded.mtime
                                 THEN COALESCE(excluded.evidence, video_fp.evidence)
                                 ELSE excluded.evidence END,
                   last_seen=excluded.last_seen""",
            (serial, path, size, mtime, head_fp, tail_fp, int(zero_run or 0),
             evidence, now))

    @_locked
    def video_fp_stats(self):
        r = self.con.execute("SELECT COUNT(*) n FROM video_fp").fetchone()
        return {"rows": r["n"] if r else 0}

    # ---------------------------------------------------- 已证前缀结论（R1）

    @_locked
    def get_prefix_proof(self, serial, path, size, mtime):
        """查「小份 → 大份」已证前缀结论。

        返回 [[big_path, big_size, big_mtime], ...]；无结论返回 []。
        只有 (本行四元组) + (大份 path/size/mtime) 六元组全一致时调用方才可复用，
        任何一方被改写都必须重算（安全性由调用方比对三元组保证）。
        """
        r = self.con.execute(
            """SELECT evidence FROM video_fp
               WHERE serial=? AND path=? AND size=? AND mtime=?""",
            (serial, path, size, mtime)).fetchone()
        if not r or not r["evidence"]:
            return []
        try:
            data = json.loads(r["evidence"])
        except (ValueError, TypeError):
            return []
        lst = data.get("prefix_of") or []
        out = []
        for it in lst:
            if isinstance(it, (list, tuple)) and len(it) >= 3:
                out.append([it[0], int(it[1]), it[2]])
        return out

    @_locked
    def add_prefix_proof(self, serial, path, size, mtime, big_path,
                         big_size, big_mtime, limit=8):
        """登记一条「本份是 big 的严格前缀」结论（落在小份那一行）。

        同一行的结论列表按「最近使用」保留 limit 条：一个未完整件通常只对应
        一个完整件，多出来的多半是历史同名文件，留着只会让 evidence 膨胀。
        """
        r = self.con.execute(
            """SELECT evidence FROM video_fp
               WHERE serial=? AND path=? AND size=? AND mtime=?""",
            (serial, path, size, mtime)).fetchone()
        data = {}
        if r is not None:
            try:
                data = json.loads(r["evidence"] or "{}") or {}
            except (ValueError, TypeError):
                data = {}
        lst = [it for it in (data.get("prefix_of") or [])
               if isinstance(it, (list, tuple)) and len(it) >= 3]
        key = (str(big_path), int(big_size or 0), big_mtime)
        lst = [it for it in lst
               if (str(it[0]), int(it[1]), it[2]) != key]
        lst.append([key[0], key[1], key[2]])
        data["prefix_of"] = lst[-max(1, int(limit)):]
        self.con.execute(
            """UPDATE video_fp SET evidence=? WHERE serial=? AND path=?
               AND size=? AND mtime=?""",
            (json.dumps(data, ensure_ascii=False), serial, path, size, mtime))

    @_locked
    def clear_prefix_proofs(self, serial, path):
        """删除某路径的全部已证前缀结论（文件消失/被判定不同源时用）。"""
        r = self.con.execute(
            """SELECT evidence FROM video_fp WHERE serial=? AND path=?""",
            (serial, path)).fetchone()
        if not r or not r["evidence"]:
            return 0
        try:
            data = json.loads(r["evidence"] or "{}") or {}
        except (ValueError, TypeError):
            return 0
        n = len(data.get("prefix_of") or [])
        if not n:
            return 0
        data["prefix_of"] = []
        self.con.execute(
            "UPDATE video_fp SET evidence=? WHERE serial=? AND path=?",
            (json.dumps(data, ensure_ascii=False), serial, path))
        return n

    # ------------------------------------------------------------ 键值（P1）

    @_locked
    def set_meta(self, key, value):
        self.con.execute(
            "INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)",
            (key, value))

    @_locked
    def get_meta(self, key, default=None):
        r = self.con.execute("SELECT value FROM meta WHERE key=?",
                             (key,)).fetchone()
        return r["value"] if r else default

    @_locked
    def close(self):
        try:
            self.con.commit()
            self.con.close()
        except Exception:
            pass
