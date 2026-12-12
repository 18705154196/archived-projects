# -*- coding: utf-8 -*-
"""v1.8 修复项的回归测试。

对应 2026-11-21 实测发现的问题：
  1. library.upsert 每行一次 commit —— 5.9 万条要 17 分钟（58 行/秒）
  2. scanner._persist 每 45 秒整表重写 —— 续存把扫描拖慢
  3. crossmatch 结尾又把全部记录重写一遍 —— 界面卡在"跨盘匹配中"
  4. 界面一次性渲染上万组 —— 浏览器渲染进程吃到 1.2GB 卡死

只在 C:\\存储测试区\\_t 下造数据，跑完可整目录删除。
    python tests/test_fixes_v18.py
"""
import os
import shutil
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "src"))

from dedupe.crossmatch import CrossMatcher   # noqa: E402
from dedupe.library import Library           # noqa: E402
from dedupe.scanner import FileRec, Scanner  # noqa: E402

ROOT = r"C:\存储测试区\_t"
ok = True


def check(name, cond, extra=""):
    global ok
    if not cond:
        ok = False
    print("  [%s] %s %s" % ("PASS" if cond else "FAIL", name, extra))


def fresh(name):
    p = os.path.join(ROOT, name)
    if os.path.isdir(p):
        shutil.rmtree(p, ignore_errors=True)
    os.makedirs(p, exist_ok=True)
    return p


def rec(i, serial="volA", size=1000):
    r = FileRec(r"V:\f%06d.mp4" % i, "f%06d.mp4" % i, "mp4", size, 1.0,
                1000 + i, 1, "V:", serial, "A")
    r.sample = "s%06d" % i
    r.full = "~f%06d" % i
    return r


def main():
    print("== 1. 批量写回吞吐（旧实现 58 行/秒，5.9 万条要 17 分钟）==")
    d = fresh("v18_db")
    lib = Library(os.path.join(d, "t.db"))
    n = 20000
    rows = [("volA", r"V:\a\f%05d.mp4" % i, "f%05d.mp4" % i, "mp4",
             1000 + i, 1.0, i + 1, 1, "s%05d" % i, "~f%05d" % i, "video")
            for i in range(n)]
    t0 = time.time()
    got = lib.upsert_many(rows)
    dt = time.time() - t0
    check("upsert_many 行数正确", got == n, "%d 行" % got)
    check("20000 行耗时 < 8 秒", dt < 8.0, "%.2f 秒（%.0f 行/秒）" % (dt, n / dt))
    cnt = lib.con.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    check("库里确实有 20000 条", cnt == n, str(cnt))
    # 再写一次（走 ON CONFLICT 更新分支）不能变成 4 万条
    lib.upsert_many(rows)
    cnt2 = lib.con.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    check("重复写不会产生重复行", cnt2 == n, str(cnt2))

    print("== 2. 中途续存只写脏记录（不再整表重写）==")
    sc = Scanner(lib, log=lambda *a: None)
    recs = [rec(i) for i in range(500)]
    for r in recs:                       # 全部当作已落库
        r.dirty = False
    for r in recs[:30]:                  # 只有 30 个新算出哈希
        r.dirty = True
    t0 = time.time()
    wrote = sc._persist(recs, mark_missing=False, only_dirty=True)
    dt = time.time() - t0
    check("只写了 30 条", wrote == 30, "写了 %d 条，%.3f 秒" % (wrote, dt))
    check("写完脏标记被清掉", not any(r.dirty for r in recs))
    wrote2 = sc._persist(recs, mark_missing=False, only_dirty=True)
    check("没有新的脏记录时写 0 条", wrote2 == 0, str(wrote2))

    print("== 3. 跨盘阶段不再整表重写 ==")

    class CountingLib(object):
        def __init__(self):
            self.calls = []
            self.volumes = []
            self.sizes = set()      # 历史库里出现过的尺寸
            self.by_hash = {}       # 历史库：full_hash -> 记录

        def all_volumes(self):
            return self.volumes        # 空：没有历史库

        def files_for_serial(self, s, include_missing=False):
            return []

        # v2.0.1 起跨盘匹配改走 SQL 点查，桩要提供这三个新接口
        def all_sizes(self):
            return set(self.sizes)

        def files_by_hashes(self, hashes, chunk=500):
            return {h: self.by_hash[h] for h in hashes if h in self.by_hash}

        def rows_without_hash(self, sizes, chunk=500, limit=20000):
            return []

        def upsert_many(self, rows, chunk=4000, on_progress=None):
            self.calls.append(len(rows))
            return len(rows)

        def upsert(self, *a, **k):
            self.calls.append(1)
            return 1

    cl = CountingLib()
    cm = CrossMatcher(cl, log=lambda *a: None)
    new = []
    for i in range(300):
        r = rec(i, serial="volF")
        new.append(r)
    groups = cm.match(new, hash_workers=2)
    check("没有历史库时不产出跨盘组", groups == [], str(len(groups)))
    check("没有新算哈希 -> 一次库都不用写", cl.calls == [], str(cl.calls))

    # 有历史库但尺寸对不上 -> 同样不该写
    cl2 = CountingLib()
    cl2.volumes = [{"serial": "volE"}]
    cl2.sizes = {999999}

    def files_for_serial(s, include_missing=False):
        return [{"serial": "volE", "path": r"E:\x\big.mkv", "size": 999999,
                 "mtime": 1.0, "full_hash": "", "missing": 0, "kind": "video"}]
    cl2.files_for_serial = files_for_serial
    cm2 = CrossMatcher(cl2, log=lambda *a: None)
    cm2.match([rec(i, serial="volF") for i in range(50)], hash_workers=2)
    check("尺寸对不上时也不写库", cl2.calls == [], str(cl2.calls))

    print("== 4. 界面分批渲染 ==")
    ui = open(os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "src", "dedupe", "ui.html"),
        encoding="utf-8").read()
    check("有分批渲染 PAGE_STEP", "PAGE_STEP" in ui)
    check("有「加载更多」", "function loadMore" in ui)
    check("有按大小筛选", "setMinSize" in ui)
    check("完整性同步做 Map 索引", "__gmap" in ui)
    check("完整性同步节流", "INTEG_T0" in ui)

    lib.close()
    print("\n%s" % ("全部通过" if ok else "存在失败项"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
