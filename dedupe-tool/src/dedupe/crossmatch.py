# -*- coding: utf-8 -*-
"""跨盘增量匹配。

场景：库里已经记录了 D 盘、E 盘的 thousands 个文件指纹。今天插上一块新盘 F，
只扫 F 盘的新文件，然后立刻回答两个问题：

  1. F 盘内部有没有重复文件？            -> 同卷内分组
  2. F 盘的文件是不是 D/E 盘已有文件的副本？ -> 跨卷交叉匹配

关键点：历史文件的哈希必须还在库里（哪怕那个盘现在没插着），
所以匹配时用「全量哈希」而非路径。同一个文件换了盘符、改了名，
只要内容一样，full_hash 相同，就能认出是同一个文件。

这一层是 DoubleKiller 做不到的——它的库存库按目录组织，且只在
"添加归档/目录"时才会跨库比较。
"""
import os
import threading
import time

from .hashing import full_hash, hash_key, sample_hash
from .util import volume_id


class CrossMatcher(object):
    """跨卷重复检测。"""

    def __init__(self, library, log=None):
        self.lib = library
        self.log = log or (lambda *a, **k: None)
        self._stop = threading.Event()
        self._mounted = {}
        self.progress = {"phase": "idle", "done": 0, "total": 0, "message": ""}

    def stop(self):
        self._stop.set()

    def reset(self):
        self._stop.clear()
        self.progress = {"phase": "idle", "done": 0, "total": 0, "message": ""}

    def _set(self, **kw):
        self.progress.update(kw)

    def match(self, new_recs, hash_workers=2, cross_volume=True,
              hist_sizes=None):
        """new_recs: 本次扫描得到的 FileRec 列表（新盘/新内容）。

        返回跨卷重复组列表，每组含 files（新盘侧 + 历史侧）。

        hist_sizes: **本次扫描开始之前**库里已有的尺寸集合。
            必须由调用方在扫描前取好，不能在这里现查 —— 扫描结束时会先把
            本轮记录写进库，此时再查 all_sizes() 得到的集合包含本轮每个文件
            的尺寸，于是"尺寸在历史里出现过"永远成立，need 变成全部新文件，
            等于把整块盘重读一遍做全量哈希（实测 13.3 TB / 5.9 万文件，
            从 19 分钟变成十几个小时）。传 None 时才退回现查（仅用于单独
            调用本方法的场景）。
        """
        self.reset()
        self._mounted = {}
        self._set(phase="cross", message="跨盘匹配中...")

        if not new_recs:
            return []

        # 1) 本次扫描自己刚写进库的记录必须排除，否则同一个文件会同时扮演
        #    "新文件"和"历史副本"，自己跟自己配成跨盘重复。
        scan_paths = set((r.serial, r.path.lower()) for r in new_recs)

        # 2) 历史库只问"有哪些尺寸"。
        #    ★ v2.0.1：以前这里把每个卷的记录全量 dict() 进内存（hist /
        #      with_hash / by_size_hist 三个列表），实测 5.9 万行 849 ms / 78 MB，
        #      且每次扫描都要付一遍。而第一步要的只是一个尺寸集合，SQL 里
        #      一句 DISTINCT 就够。
        if hist_sizes is None:
            hist_sizes = self.lib.all_sizes()
        self.log("历史库尺寸种类：%d" % len(hist_sizes))

        # 3) 新文件算全量哈希：尺寸在历史里出现过才值得读盘
        need = [r for r in new_recs if not r.full and r.size in hist_sizes]
        self.log("本次需算全量哈希：%d 个" % len(need))
        if need:
            self._hash_pool(need, hash_workers)

        by_hash = {}
        for r in new_recs:
            if r.full:
                by_hash.setdefault(r.full, []).append(r)

        # 3b) 历史侧：只查本次用得上的哈希（索引点查），再补算缺失的指纹。
        #     老版本只给"同尺寸候选组"里的文件算哈希，孤本文件从来没算过，
        #     于是"插上新盘却认不出老盘的副本"——这里把缺的补上，
        #     每组限量、总量限量，算过的写回库，下次不再读盘。
        hist_by_hash = self.lib.files_by_hashes(list(by_hash))
        self._fill_hist_hash(by_hash, hist_by_hash, hash_workers)

        # 4) 交叉匹配（= 和"历史库"比对）
        #
        #  ★ 两处曾经踩过的坑，改法都写在注释里：
        #  a) 历史库里包含"本次扫描刚刚写进去的记录"。如果按路径逐条配对，
        #     同一对同盘重复会被 A->B、B->A 各配一次，界面就出现两条一模一样的
        #     "跨盘"组。所以先把本次记录从历史里剔除，再按 full_hash 归并，
        #     一个哈希只出一组。
        #  b) 只有真的横跨 2 个卷才算"跨盘"。同一块盘上的历史副本（例如这次扫
        #     E:\新目录、库里还有 E:\老目录）仍然是有效发现，但不能打「跨盘」
        #     标签，否则统计和标签全是错的。
        groups = []
        dead = []
        for h in sorted(by_hash):
            if self._stop.is_set():
                break
            cur = by_hash[h]
            cur_serials = set(r.serial for r in cur)
            hits = []
            for m in hist_by_hash.get(h, []):
                if (m["serial"], m["path"].lower()) in scan_paths:
                    continue        # 本次扫描自己的记录，跳过
                hits.append(m)
            hits = self._alive_hits(hits, dead)
            if not hits:
                continue
            vols = set(cur_serials) | set(m["serial"] for m in hits)
            files = []
            for r in cur:
                files.append({
                    "path": r.path, "name": r.name, "size": r.size,
                    "mtime": r.mtime, "drive": r.drive, "vol": r.serial,
                    "kind": r.kind, "from_history": False, "missing": False,
                })
            for m in hits:
                files.append({
                    "path": m["path"], "name": m["path"].rsplit("\\", 1)[-1],
                    "size": m["size"], "mtime": m["mtime"],
                    "drive": m["path"][:2] if len(m["path"]) >= 2 else "",
                    "vol": m["serial"], "kind": m.get("kind") or "file",
                    "from_history": True, "missing": bool(m.get("missing")),
                })
            files.sort(key=lambda f: (-(f["mtime"] or 0), f["path"]))
            groups.append({
                # 用完整哈希，别截断——截断后同一批文件会和同盘组的 key
                # 撞不上，用户可能把同一批文件选中两次、执行两次。
                "key": "x:" + h,
                "size": cur[0].size,
                "files": files,
                "hardlink_skipped": 0,
                "kind": cur[0].kind,
                "cross_volume": len(vols) > 1,
            })

        # 5) 只落这次新算出来的哈希。
        #    扫描阶段结束时已经把全部记录写进库了，这里再整表重写一遍纯属
        #    白干——实测 5.9 万条要 10 分钟，界面卡在"跨盘匹配中"像死机。
        if need:
            self._persist(need)

        # 5b) 上面查出来的"幽灵记录"（盘插着、文件已经没了）顺手标掉，
        #     省得下一次扫描又要把它们抓出来核对一遍。
        if dead:
            try:
                n = self.lib.mark_missing_paths(dead)
                if n:
                    self.log("库里 %d 条记录指向的文件已不存在，已标记为「已移走」" % n)
            except Exception as e:
                self.log("标记已消失文件失败：%s" % e)

        groups.sort(key=lambda g: -g["size"])
        self._set(phase="done", done=len(groups), total=len(groups),
                  message="跨盘匹配完成")
        return groups

    # 历史文件补算全量哈希的上限：避免第一次扫新盘时把老盘读爆
    LAZY_TOTAL = 120
    LAZY_PER_SIZE = 4

    def _drive_ready(self, path):
        """这个路径所在的盘此刻在不在？（插着的空盘也算在）"""
        d = str(path)[:2].upper()
        v = self._mounted.get(d)
        if v is None:
            v = len(d) == 2 and d[1] == ":" and os.path.exists(d + "\\")
            self._mounted[d] = v
        return v

    def _alive_hits(self, hits, dead):
        """剔掉"盘插着但文件已经不在了"的历史记录。

        ★ v2.0.11：库里的记录默认是"上次扫描时还在"，删掉文件后如果不标
          missing，它就会以"历史副本"的身份反复回到重复组里：界面上多出
          几份根本不存在的文件，点「位置」提示文件不存在，份数/可回收空间
          也跟着虚高。这里做一层实证核对——只对**盘当前插着**的路径 stat，
          盘没插上的照旧保留（那是正常的"未插盘"，不是幽灵）。
        """
        out = []
        for m in hits:
            p = m.get("path") or ""
            if m.get("missing") or not self._drive_ready(p):
                out.append(m)
                continue
            try:
                if os.path.isfile(p):
                    out.append(m)
                else:
                    dead.append(p)
            except OSError:
                out.append(m)
        return out

    def _fill_hist_hash(self, by_hash, hist_by_hash, workers):
        """给"尺寸对得上、当年却没算过全量哈希"的历史文件补算哈希。

        老版本只对同尺寸候选组算全量哈希，孤本文件从来没算过，于是
        "插上新盘却认不出老盘上的同一份文件"。这里补一刀：只针对本次
        新文件涉及的尺寸，每组限量、总量限量，算过的结果写回库，下次不再读盘。

        v2.0.1：候选记录改用 SQL 取（size IN (...) AND full_hash 为空），
        不再依赖"全库记录已在内存里"这个前提。
        """
        sizes_new = set()
        for rs in by_hash.values():
            for r in rs:
                sizes_new.add(r.size)
        if not sizes_new:
            return
        cand = self.lib.rows_without_hash(sorted(sizes_new),
                                          limit=self.LAZY_TOTAL * 40)
        by_size = {}
        for f in cand:
            by_size.setdefault(f["size"], []).append(f)

        todo = []
        skipped = 0
        for size, lst in by_size.items():
            take = lst[:self.LAZY_PER_SIZE]
            skipped += len(lst) - len(take)
            todo.extend(take)
        if len(todo) > self.LAZY_TOTAL:
            skipped += len(todo) - self.LAZY_TOTAL
            todo = todo[:self.LAZY_TOTAL]
        if not todo:
            return
        self.log("补算历史指纹：%d 个（每组最多 %d 个；本次跳过 %d 个，"
                 "结果入库后可再扫一次继续补）"
                 % (len(todo), self.LAZY_PER_SIZE, skipped))

        got = []
        lock = threading.Lock()

        def run(f):
            if self._stop.is_set():
                return
            try:
                h = full_hash(f["path"], f["size"]) or ""
            except Exception:
                h = ""
            if h:
                with lock:
                    got.append((f, h))

        n = max(1, min(4, workers or 2))
        chunk = max(1, (len(todo) + n - 1) // n)
        threads = []
        for i in range(0, len(todo), chunk):
            part = todo[i:i + chunk]
            t = threading.Thread(target=lambda p=part: [run(x) for x in p])
            t.daemon = True
            t.start()
            threads.append(t)
        for t in threads:
            t.join()

        rows = []
        for f, h in got:
            item = dict(f)
            item["full_hash"] = h
            hist_by_hash.setdefault(h, []).append(item)
            rows.append((item["serial"], item["path"], item.get("name"),
                         item.get("ext"), item["size"], item.get("mtime"),
                         item.get("inode"), item.get("nlink"),
                         item.get("sample_hash"), h, item.get("kind")))
        if rows:
            try:
                self.lib.upsert_many(rows)
            except Exception:
                pass

    def _hash_pool(self, items, n):
        total = len(items)
        done = [0]
        dl = threading.Lock()

        def run(it):
            if self._stop.is_set():
                return
            it.full = full_hash(it.path, it.size) or ""
            with dl:
                done[0] += 1
                d = done[0]
            if d % 5 == 0 or d == total:
                self._set(done=d, total=total)

        chunk = max(1, (total + n - 1) // n) if n else total
        threads = []
        for i in range(0, total, chunk):
            part = items[i:i + chunk]
            t = threading.Thread(target=lambda p=part: [run(x) for x in p])
            t.daemon = True
            t.start()
            threads.append(t)
        for t in threads:
            t.join()

    def _persist(self, recs):
        """把这一轮新算出的哈希写回库（批量事务，不再逐行 commit）。"""
        rows = []
        for r in recs:
            if r.sample is None:
                r.sample = sample_hash(r.path, r.size)
            rows.append((r.serial, r.path, r.name, r.ext, r.size, r.mtime,
                         r.inode, r.nlink, r.sample, r.full, r.kind))
        if rows:
            self._set(phase="cross", message="写入指纹库...",
                      done=0, total=len(rows))
            self.lib.upsert_many(
                rows,
                on_progress=lambda d, t: self._set(
                    phase="cross", message="写入指纹库...", done=d, total=t))
