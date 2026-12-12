# -*- coding: utf-8 -*-
"""目录级重复识别（本工具的核心差异化能力）。

行业内主流工具（Czkawka / dupeGuru / DoubleKiller）都只做**单个文件**重复。
"整个文件夹重复"要自己算：把目录递归折叠成一个签名（Merkle 树），
签名相同即可断定整棵子树逐项一致。

三级漏斗，与文件层严格对齐：

    第0级  骨架签名   —— 只用 (文件名, 大小)，零 I/O
    第1级  采样签名   —— 加采样哈希，只读 320KB/文件
    第2级  全量签名   —— 加全量哈希，逐字节确认

为什么必须有第0级：若直接给全盘每个文件算哈希再做目录签名，等于把
"只哈希候选文件"的优化彻底废掉。骨架签名在遍历时顺手攒，免费，
能把候选目录压到几十个，后两级才花得起代价。

★ 父目录抑制：D:\\a 与 D:\\b 整体相同时，a\\x 与 b\\x 必然也相同。
  全列出来会刷屏（几百层嵌套）。所以只报"最顶层"：某目录的父目录
  已在重复集合里，就跳过它。反向不抑制 —— a\\x 与 b\\x 相同、但 a 与 b
  各有别的文件时，a/b 不在重复集合，a\\x 照常报告（这正是有价值的"部分重复"）。
"""
from .hashing import tree_hash

F = "F"
D = "D"


def _norm(p):
    """统一比较键：小写 + 去掉尾部斜杠（盘根 "D:\\" 归一成 "d:"）。"""
    s = (p or "").lower().replace("/", "\\")
    if len(s) > 3 and s.endswith("\\"):
        s = s.rstrip("\\")
    return s


def _is_drive_root(p):
    s = p or ""
    return len(s) <= 3 and s[1:3] in (":\\", ":/")


class DirBag(object):
    """一个目录的直接内容（不递归）。"""

    __slots__ = ("path", "parent", "files", "subdirs", "sig0", "sig1",
                 "sig2", "nfiles", "total", "depth", "err", "dev", "agg")

    def __init__(self, path, parent, depth=0):
        self.path = path
        self.parent = parent
        self.files = []       # list[FileRec]
        self.subdirs = []     # list[str] 子目录原名
        self.sig0 = None
        self.sig1 = None
        self.sig2 = None
        self.nfiles = 0
        self.total = 0
        self.depth = depth
        self.err = False
        self.dev = None
        self.agg = False

    @property
    def name(self):
        return self.path.rstrip("\\").rsplit("\\", 1)[-1]


class DirIndex(object):
    """目录索引：自底向上算签名，找出重复目录树。"""

    def __init__(self, log=None):
        self.log = log or (lambda *a, **k: None)
        self.bags = {}          # norm_path -> DirBag

    def add(self, bag):
        self.bags[_norm(bag.path)] = bag

    def __len__(self):
        return len(self.bags)

    # ------------------------------------------------------------ 签名

    def _child_map(self):
        """(父目录norm, 子目录名low) -> DirBag"""
        m = {}
        for key, b in self.bags.items():
            if b.parent:
                m[(_norm(b.parent), b.name.lower())] = b
        return m

    def _sig(self, bag, level, cm):
        items = []
        for f in bag.files:
            low = f.name.lower()
            if level == 0:
                v = "%d" % f.size
            elif level == 1:
                v = "%d:%s" % (f.size, f.sample or "!")
            else:
                v = "%d:%s:%s" % (f.size, f.sample or "!", f.full or "!")
            items.append((F, low, v))
        for sub in bag.subdirs:
            child = cm.get((_norm(bag.path), sub.lower()))
            if child is None:
                continue
            v = (child.sig0, child.sig1, child.sig2)[level]
            items.append((D, sub.lower(), v or "!"))
        return tree_hash(items)

    def compute_all(self):
        """自底向上一次算完三级签名，并把 nfiles/total 汇总成递归值。"""
        cm = self._child_map()
        order = sorted(self.bags.values(), key=lambda b: -b.depth)
        for b in order:
            b.sig0 = self._sig(b, 0, cm)
            b.sig1 = self._sig(b, 1, cm)
            b.sig2 = self._sig(b, 2, cm)
        # 递归汇总：深度倒序保证子目录的 nfiles/total 已是递归值
        for b in order:
            if b.agg:
                continue
            for sub in b.subdirs:
                child = cm.get((_norm(b.path), sub.lower()))
                if child is not None:
                    b.nfiles += child.nfiles
                    b.total += child.total
            b.agg = True

    # ------------------------------------------------------------ 主流程

    def find_duplicate_dirs(self, min_files=1, min_bytes=1,
                            allow_roots=False):
        """返回重复目录组列表，按可回收空间降序。"""
        self.compute_all()

        eligible = [b for b in self.bags.values()
                    if not b.err and b.nfiles >= min_files
                    and b.total >= min_bytes
                    and (allow_roots or not _is_drive_root(b.path))]

        # 第0级：骨架签名分桶
        b0 = {}
        for b in eligible:
            b0.setdefault(b.sig0, []).append(b)
        cand0 = [g for g in b0.values() if len(g) > 1]
        self.log("目录结构候选 %d 组 / %d 个目录"
                 % (len(cand0), sum(len(g) for g in cand0)))

        # 第1级：采样签名
        cand1 = []
        for g in cand0:
            m = {}
            for b in g:
                m.setdefault(b.sig1, []).append(b)
            cand1.extend([x for x in m.values() if len(x) > 1])
        self.log("目录内容核对候选 %d 组" % len(cand1))

        # 第2级：全量签名
        cand2 = []
        for g in cand1:
            m = {}
            for b in g:
                m.setdefault(b.sig2, []).append(b)
            cand2.extend([x for x in m.values() if len(x) > 1])
        self.log("目录内容核对确认 %d 组" % len(cand2))

        # ---- 父目录抑制（逐个成员判断，不能整组连坐）
        # 例：[A\sub, B\sub, E\sub] 三者相同。A 与 B 整体已报告，
        # 但 E 与 A 有差异、E 本身没被报告，E\sub 这条线索必须留下。
        dup = set()
        for g in cand2:
            for b in g:
                dup.add(_norm(b.path))
        groups = []
        suppressed = 0
        for g in cand2:
            keep = [b for b in g
                    if not (b.parent and _norm(b.parent) in dup)]
            if not keep:
                suppressed += 1
                continue
            covered = len(g) - len(keep)
            keep = sorted(keep, key=lambda b: -b.total)
            groups.append({
                "sig": keep[0].sig2,
                "dirs": keep,
                "size": keep[0].total,
                "files": keep[0].nfiles,
                "copies": len(g),
                "covered": covered,
                "reclaim": keep[0].total * max(0, len(keep) - 1),
            })
        if suppressed:
            self.log("父目录已覆盖，跳过 %d 个嵌套重复目录" % suppressed)
        groups.sort(key=lambda x: -x["size"])
        return groups

    # ------------------------------------------------------------ 辅助

    def subtree_files(self, bag, limit=200000):
        """递归取出目录下所有文件（用于统计文件数 / 展开明细）。"""
        out = list(bag.files)
        if len(out) >= limit:
            return out
        cm = self._child_map()
        stack = [bag]
        while stack and len(out) < limit:
            cur = stack.pop()
            for sub in cur.subdirs:
                child = cm.get((_norm(cur.path), sub.lower()))
                if child is None:
                    continue
                out.extend(child.files)
                if child.subdirs:
                    stack.append(child)
                if len(out) >= limit:
                    break
        return out

    def subtree_rows(self, bag, base=None, limit=20000):
        """递归列出相对路径 → 供界面展开明细。"""
        base = base or bag.path
        rows = []
        cm = self._child_map()
        stack = [(bag, "")]
        while stack and len(rows) < limit:
            cur, prefix = stack.pop()
            for f in cur.files:
                if len(rows) >= limit:
                    break
                rows.append({
                    "rel": (prefix + f.name) if prefix else f.name,
                    "size": f.size,
                    "is_dir": False,
                })
            for sub in cur.subdirs:
                child = cm.get((_norm(cur.path), sub.lower()))
                if child is None:
                    continue
                p = (prefix + sub + "\\") if prefix else (sub + "\\")
                rows.append({"rel": p, "size": 0, "is_dir": True})
                stack.append((child, p))
        rows.sort(key=lambda r: r["rel"].lower())
        return rows
