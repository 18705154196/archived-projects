# -*- coding: utf-8 -*-
"""v2.0.2 回归：跨盘匹配不能把"本次要扫的盘"当历史。

背景（实测过的真实故障）
------------------------
v2.0.1 把跨盘匹配的"历史库全量载入"改成 SQL 点查时，尺寸集合变成了
`SELECT DISTINCT size FROM files`。但扫描是**边跑边落库**的，等跨盘匹配
开始时，本轮 59,097 条记录已经在库里了 —— 于是"这个尺寸历史上有吗"
对每个文件都成立，need 变成全部新文件，13.3 TB 要逐字节重读一遍，
19 分钟的扫描变成十几个小时。

修法：历史尺寸必须在扫描前取，并按扫描根排除本次要扫的目录。
本测试盯的就是这条链路的三个环节：
  1. `_like_prefix` 的边界（不误伤 E:\\视频45、目录名带下划线）
  2. `all_sizes(exclude_prefixes=)` 真的把子树排掉
  3. `do_scan` 传给匹配器的 hist_sizes 不含本轮记录的尺寸；
     `match()` 只对 hist_sizes 里的尺寸算全量哈希
"""
import os
import shutil
import sqlite3
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))

from dedupe.library import Library, _like_prefix          # noqa: E402
from dedupe.crossmatch import CrossMatcher                # noqa: E402
from dedupe import server                                 # noqa: E402

FAILD = []


def check(name, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + name +
          ("" if cond else "  -> %s" % (detail,)))
    if not cond:
        FAILD.append(name)


def tmpdir(tag):
    d = tempfile.mkdtemp(prefix="dedupe_v202_%s_" % tag)
    return d


# ---------------------------------------------------------------- 1. 前缀
def test_like_prefix():
    print("\n[1] _like_prefix 边界")
    cases = [
        ("E:\\", "E:\\\\%"),
        ("E:\\视频4", "E:\\\\视频4\\\\%"),
        ("E:\\视频4\\", "E:\\\\视频4\\\\%"),
        ("E:/视频4", "E:\\\\视频4\\\\%"),
        ("F:\\my_dir", "F:\\\\my\\_dir\\\\%"),
    ]
    for src, want in cases:
        got = _like_prefix(src)
        check("%-12s -> %s" % (src, want), got == want, got)


# ---------------------------------------------------------------- 2. 排除
def test_exclude_prefixes():
    print("\n[2] all_sizes(exclude_prefixes=) 真的排除子树")
    d = tmpdir("sizes")
    lib = Library(os.path.join(d, "t.db"))
    rows = [
        # 卷/路径/size 刻意造：视频4 与 视频45 是前缀重叠；my_dir 与 myXdir 是下划线陷阱
        ("S1", "E:\\视频4\\a.mp4", 100),
        ("S1", "E:\\视频4\\sub\\b.mp4", 200),
        ("S1", "E:\\视频45\\c.mp4", 300),
        ("S1", "E:\\my_dir\\d.mp4", 400),
        ("S1", "E:\\myXdir\\e.mp4", 500),
        ("S2", "F:\\其他\\f.mp4", 600),
        ("S2", "F:\\其他\\g.mp4", 700),
    ]
    lib.upsert_many([(s, p, os.path.basename(p), ".mp4", sz, 1.0, 0, 1,
                      "s", "f", "video") for s, p, sz in rows])

    def sizes(pres):
        return sorted(lib.all_sizes(exclude_prefixes=pres))

    allsz = sizes(None)
    check("不排除时 7 种尺寸", allsz == [100, 200, 300, 400, 500, 600, 700], allsz)
    got = sizes(["E:\\视频4"])
    check("排除 E:\\视频4 → 只掉 100/200", got == [300, 400, 500, 600, 700], got)
    check("E:\\视频45 没被误伤", 300 in got, got)
    got = sizes(["E:\\my_dir"])
    check("排除 E:\\my_dir → 只掉 400", got == [100, 200, 300, 500, 600, 700], got)
    check("E:\\myXdir 没被误伤", 500 in got, got)
    got = sizes(["E:\\", "F:\\"])
    check("排除两个盘根 → 空集（全量重扫不重算哈希）", got == [], got)
    lib.close()
    shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- 3. match
def test_match_respects_hist_sizes():
    print("\n[3] match() 只对 hist_sizes 里的尺寸算全量哈希")
    d = tmpdir("match")
    lib = Library(os.path.join(d, "t.db"))

    class Rec(object):
        def __init__(self, path, size):
            self.serial, self.path = "S9", path
            self.name = os.path.basename(path)
            self.ext, self.size = ".mp4", size
            self.mtime, self.inode, self.nlink = 1.0, 0, 1
            self.drive, self.kind = path[:2], "video"
            self.sample, self.full, self.dirty = "s", None, False

    recs = [Rec("C:\\new\\a.mp4", 100), Rec("C:\\new\\b.mp4", 200)]
    m = CrossMatcher(lib, log=lambda *a: None)
    hashed = []
    m._hash_pool = lambda items, n: (hashed.extend(items), [setattr(r, "full", "H%d" % r.size) for r in items])
    m._fill_hist_hash = lambda *a, **k: None

    m.match(recs, hash_workers=1, hist_sizes={100})
    check("只哈希 size=100 的那个", [r.size for r in hashed] == [100],
          [r.size for r in hashed])

    hashed2 = []
    m2 = CrossMatcher(lib, log=lambda *a: None)
    m2._hash_pool = lambda items, n: hashed2.extend(items)
    m2._fill_hist_hash = lambda *a, **k: None
    recs2 = [Rec("C:\\new\\c.mp4", 300), Rec("C:\\new\\d.mp4", 400)]
    m2.match(recs2, hash_workers=1, hist_sizes=set())
    check("hist_sizes 为空 → 一个都不哈希", hashed2 == [], [r.size for r in hashed2])
    lib.close()
    shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- 4. do_scan
class FakeScanner(object):
    """模拟扫描器：扫的过程中就把记录写进库（和真实实现一致）。"""

    def __init__(self, lib, recs):
        self.lib, self.recs = lib, recs
        self.last_records = []
        self.stopped = False

    def reset(self):
        self.stopped = False

    def scan(self, roots, **kw):
        self.lib.upsert_many(
            [(r[0], r[1], os.path.basename(r[1]), ".mp4", r[2], 1.0, 0, 1,
              "s", "", "video") for r in self.recs])
        self.last_records = [Rec(r[0], r[1], r[2]) for r in self.recs]

        class Res(object):
            groups = []
        return Res()


class Rec(object):
    def __init__(self, serial, path, size):
        self.serial, self.path, self.size = serial, path, size
        self.name = os.path.basename(path)
        self.ext, self.mtime = ".mp4", 1.0
        self.inode, self.nlink = 0, 1
        self.drive, self.kind = path[:2], "video"
        self.sample, self.full, self.dirty = "s", None, False


class FakeMatcher(object):
    def __init__(self):
        self.hist_sizes = "never-called"

    def reset(self):
        pass

    def match(self, recs, hash_workers=2, hist_sizes=None):
        self.hist_sizes = hist_sizes
        return []


class FakeSt(object):
    def __init__(self, lib, recs):
        self.lib = lib
        self.integ_lock = threading.Lock()
        self.integ_cache, self.integ_busy = {}, False
        self.integ_done, self.integ_total = 0, 0
        self.groups, self.cross_groups, self.folder_groups = [], [], []
        self.results_ver, self.scan_mode, self.busy = 0, "", False
        self.logs = []
        self.scanner = FakeScanner(lib, recs)
        self.matcher = FakeMatcher()

    def log(self, msg):
        self.logs.append(msg)


def test_do_scan_passes_prescan_sizes():
    print("\n[4] do_scan 传给匹配器的 hist_sizes 不含本轮记录的尺寸")
    d = tmpdir("scan")
    lib = Library(os.path.join(d, "t.db"))
    # 库里已有：E 盘的旧记录（历史）
    lib.upsert_many([("SE", "E:\\老盘\\x.mp4", "x.mp4", ".mp4", 999, 1.0, 0, 1,
                      "s", "", "video")])
    # 本轮扫 F 盘：两个文件，尺寸 100/200
    st = FakeSt(lib, [("SF", "F:\\新盘\\a.mp4", 100),
                      ("SF", "F:\\新盘\\b.mp4", 200)])
    server.do_scan(st, ["F:\\"], None, 0, False, 1, True, "dup", False)

    hs = st.matcher.hist_sizes
    check("匹配器收到了 hist_sizes（不是 None）", hs is not None, hs)
    check("没把本轮写入的尺寸 100/200 当历史", not ({100, 200} & (hs or set())),
          sorted(hs or []))
    check("E 盘的尺寸 999 仍在历史里", 999 in (hs or set()), sorted(hs or []))

    # 反证：如果实现退回"扫完再查 all_sizes()"，这里会看到 100/200
    post = lib.all_sizes()
    check("反证：扫完之后 all_sizes() 确实含有 100/200（说明必须提前取）",
          100 in post and 200 in post, sorted(post))
    lib.close()
    shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    test_like_prefix()
    test_exclude_prefixes()
    test_match_respects_hist_sizes()
    test_do_scan_passes_prescan_sizes()
    print("\n" + ("全部通过" if not FAILD else "存在失败 %d 项: %s" % (len(FAILD), FAILD)))
    sys.exit(1 if FAILD else 0)
