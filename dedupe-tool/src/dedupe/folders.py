# -*- coding: utf-8 -*-
"""目录级去重：判断「这个文件夹里的东西，那个文件夹里是不是都有」。

文件级去重只能一个文件一个文件删；实际使用中重复往往是**整个文件夹复制
了一份**（下载两份、备份一份、解压两次）。这种时候正确操作是整体删掉其中
一份，而不是在几千个组里一个个点。

判定规则（保守，宁可不报也不误报）：
  * 把目录子树里所有媒体文件的 (大小, 指纹) 做成多重集；
  * 若 A 的多重集被 B 完全包含，说明 A 里的每个文件在 B 里都有一样的一份，
    删 A **不会丢任何媒体数据**；
  * 取「最小的包含者」作为保留方 —— 也就是文件更多、更完整的那份留下，
    残缺/半份的那边建议删掉（正好对应"一个下完了、一个没下完"）。

不做的事：
  * 不做"相似度 80% 就算重复" —— 那会删掉用户独有的文件；
  * 不猜文件名，按内容指纹比，所以改过名的副本同样能认出来。
"""
import os
from collections import Counter

# 目录里这些文件不参与内容比较（下载残留、系统垃圾）
JUNK_EXT = {".part", ".!ut", ".td", ".tmp", ".downloading", ".crdownload",
            ".aria2", ".bc!", ".!qb", ".qb tmp", ".ds_store", "thumbs.db",
            ".db", ".ini", ".url", "desktop.ini"}

# 整目录删除前必须确认"没有夹带别的数据"的扩展名
_SKIP_DIRS = {"$recycle.bin", "system volume information", "recycler"}


def _content_key(size, h):
    return "%d|%s" % (size, h)


def _hash_of(r):
    """取可比较的指纹。优先全量哈希，其次采样哈希。

    fast_verify 模式下的采样值带 `~` 前缀，和全量值天然不相等；
    同一批扫描里同一文件用同一种算法，所以能正确配对。
    """
    if isinstance(r, dict):
        return r.get("full") or r.get("full_hash") or \
            r.get("sample") or r.get("sample_hash") or ""
    return getattr(r, "full", None) or getattr(r, "sample", None) or ""


def _path_of(r):
    return r["path"] if isinstance(r, dict) else r.path


def _size_of(r):
    return r["size"] if isinstance(r, dict) else r.size


def _dir_of(p):
    return os.path.dirname(p)


def _ancestors(d):
    out = []
    cur = d
    while True:
        parent = os.path.dirname(cur)
        if not parent or parent == cur:
            break
        out.append(parent)
        cur = parent
    return out


def _norm_dir(p):
    """目录规范化（去掉结尾反斜杠，避免 `E:\\` 变成 `E:\\\\` 这类拼接错）。"""
    return os.path.normcase(os.path.normpath(str(p))).rstrip("\\")


def is_under(child, parent):
    """child 是否就是 parent 或在 parent 之下。

    不能用 `child.startswith(parent + os.sep)` 直接写：盘根 `E:\\` 拼完是
    `E:\\\\`，和真实路径 `E:\\视频4` 永远匹配不上，于是"删 E:\\视频4、保留 E:\\"
    这种荒唐建议就漏出来了。
    """
    c = _norm_dir(child)
    p = _norm_dir(parent)
    return c == p or c.startswith(p + os.sep)


def is_drive_root(p):
    """盘根本身（E:\\）不能当"删除方"或"保留方"：删盘没意义，说"保留 E:\\"
    也没法验证内容到底在哪儿。这类候选直接不报，交给文件级去重处理。"""
    n = _norm_dir(p)
    return len(n) == 2 and n[1] == ":"


class FolderIndex(object):
    """把文件清单整理成"目录 -> 内容多重集"，并支持子集查询。"""

    def __init__(self, max_dir_files=50000):
        # 单目录参与比对的文件数上限。原为 4000，导致 5020 张图的整个
        # 文件夹被直接跳过、永不出现在"按文件夹看"里。实测 5.9 万文件
        # 全库把上限提到 5 万只多花 0.04 秒，故大幅放宽；仍保留上限是
        # 为了防止病态的超大目录（几十万文件）拖垮倒排索引和子集比对。
        self.max_dir_files = max_dir_files
        self.direct = {}        # dir -> Counter(key)
        self.bytes = {}         # dir -> 子树字节数
        self.subtree = {}       # dir -> Counter(key)  （仅 <= max_dir_files 的目录）
        self.nfiles = {}        # dir -> 子树文件数
        self._children = {}     # dir -> set(直接子目录)

    # ---------------------------------------------------------- 构建
    def build(self, records, on_progress=None):
        n = 0
        for r in records:
            p = _path_of(r)
            d = _dir_of(p)
            if not d:
                continue
            size = _size_of(r)
            # 字节数统计与指纹无关，先算，别因为没哈希就把大小漏掉
            self.bytes[d] = self.bytes.get(d, 0) + size
            for a in _ancestors(d):
                self.bytes[a] = self.bytes.get(a, 0) + size

            h = _hash_of(r)
            if not h:
                # 扫描器只给"有重复可能"的文件算指纹，大小唯一的文件没有哈希。
                # 这类文件照样要计入目录内容，否则"保留方有多少文件"会算少。
                # 用路径当独一无二的标记：它不可能出现在别的目录里，所以含
                # 这种文件的目录永远不会被判成"被谁完整包含" —— 保守，正确。
                h = "\x00unique\x00" + os.path.normcase(os.path.normpath(p))
            k = _content_key(size, h)
            c = self.direct.get(d)
            if c is None:
                c = self.direct[d] = Counter()
            c[k] += 1
            n += 1
            if on_progress and n % 5000 == 0:
                on_progress(n)

        # 直接父子关系（只记一层，避免合并时重复累加）。
        # ★ 必须把所有"路径祖先"都纳入，而不只是 self.direct 的 key：
        #   direct 只含有直接文件的目录。一个纯中转目录（本身没文件、文件都在
        #   它的子目录里）不会出现在 direct 里，如果只遍历 direct，这个中转
        #   目录就永远不会被挂到它父亲的 children 上，于是它整棵子树的指纹
        #   在计算父目录时全部丢失 —— 父目录只剩几个有直接文件的子目录，
        #   nfiles 被严重算少，而 bytes（在下面按祖先累加）却是全量，最终
        #   出现"4 个文件却 869MB、被 45 个文件 348MB 完整包含"这种删错方向的
        #   建议。此处把每个目录沿祖先链逐级挂接，杜绝链条断裂。
        all_dirs = set(self.direct.keys())
        for d in list(self.direct.keys()):
            for a in _ancestors(d):
                all_dirs.add(a)
        for d in all_dirs:
            p = _dir_of(d)
            if p:
                self._children.setdefault(p, set()).add(d)

        # 自底向上合并子树计数；深度大的先算，父目录才能拿到子目录结果
        alldirs = all_dirs | set(self._children.keys())
        # 第二排序键用规范化路径：alldirs 来自 set，若只按深度排，同一深度
        # 的目录顺序受 Python 哈希随机化影响，每次进程结果都不同（实测同一
        # 份库跑三次报 55/96/110 组），表现为"这次没列全，重扫又冒出来"。
        for d in sorted(alldirs,
                        key=lambda x: (-x.count(os.sep), os.path.normcase(x))):
            self._merge(d)
        return n

    def _merge(self, d):
        c = Counter(self.direct.get(d, {}))
        incomplete = False
        # 子目录集合来自 set，顺序确定后 Counter 的插入顺序才稳定
        for ch in sorted(self._children.get(d, ()), key=os.path.normcase):
            sc = self.subtree.get(ch)
            if sc is None:
                # 子目录太大或算不出来，父目录的集合就不完整，不参与比较
                incomplete = True
                break
            c.update(sc)
        total = sum(c.values())
        self.nfiles[d] = total
        if incomplete or total == 0 or total > self.max_dir_files:
            self.subtree[d] = None
            return
        self.subtree[d] = c

    # ---------------------------------------------------------- 查询
    def files_in(self, d):
        c = self.subtree.get(d)
        return sum(c.values()) if c else 0

    def find_containers(self, d, max_candidates=400):
        """返回所有"完整包含 d"的目录，按体量升序（最贴近的在前）。"""
        c = self.subtree.get(d)
        if not c:
            return []
        # Counter 的 keys 顺序决定下面"挑哪个 key 做倒排筛选"，必须固定，
        # 否则不同进程会选到不同的候选池，漏报数量随之波动。
        keys = sorted(c.keys())
        if not keys:
            return []
        # 用倒排里出现次数最少的键做筛选：它最能把候选范围压小
        best = None
        for k in keys:
            cands = self._index.get(k, ())
            if best is None or len(cands) < len(best):
                best = cands
                if len(best) <= 2:
                    break
        # 文件数相同时用路径兜底，避免同分候选顺序随哈希种子漂移
        pool = sorted(best or (),
                      key=lambda e: (self.nfiles.get(e, 0), os.path.normcase(e)))
        out = []
        need_total = sum(c.values())
        for e in pool:
            if e == d:
                continue
            ec = self.subtree.get(e)
            if not ec or self.nfiles.get(e, 0) < need_total:
                continue
            ok = True
            for k, need in c.items():
                if ec.get(k, 0) < need:
                    ok = False
                    break
            if ok:
                out.append(e)
            if len(out) >= max_candidates:
                break
        return out

    def build_inverted(self):
        self._index = {}
        for d, c in self.subtree.items():
            if not c:
                continue
            for k in c.keys():
                self._index.setdefault(k, []).append(d)


def build_folder_groups(records, min_files=2, max_dir_files=50000,
                        on_progress=None, log=None):
    """从文件记录里算出「整目录重复」清单。

    返回列表，每项：
      drop / keep      建议删除 / 保留的目录
      matched_files    drop 里有几个文件在 keep 中都存在（= drop 的全部）
      drop_files       drop 的文件数
      keep_files       keep 的文件数
      drop_bytes       drop 的字节数（删掉能回收的量）
      keep_bytes       keep 的字节数
      extra_files      keep 比 drop 多出的文件数
      orphan_hint      drop 里未被匹配的文件数（正常为 0，非 0 不报）
    """
    idx = FolderIndex(max_dir_files=max_dir_files)
    idx.build(records, on_progress=on_progress)
    idx.build_inverted()

    dirs = [d for d, c in idx.subtree.items() if c and sum(c.values()) >= min_files]
    dirs.sort(key=lambda d: (-idx.nfiles.get(d, 0), os.path.normcase(d)))

    # ---- 第一步：把所有"A 被 B 完整包含"的候选列出来。
    # 不能边算边排除：贪心地按目录树顺序处理会产出自相矛盾的建议
    # （例如建议删 E 盘的大目录，同时又建议删 F 盘某个子目录、保留的却是
    # E 盘那个即将被删掉的目录里的同名子目录）。先全量列，再统一裁决。
    cands = []
    for d in dirs:
        # 容器里必然混着自己的父目录（父目录当然"包含"自己），必须先把
        # 自己和自己的祖先剔掉再挑，否则第一条永远是"删 A 留 A 的爸爸"，
        # 整条建议会被下面的 is_under 判定丢掉，看起来就像"没算出来"。
        containers = [e for e in idx.find_containers(d)
                      if e != d and not is_under(d, e)]
        if not containers:
            continue
        keep = containers[0]           # 最贴近（文件数最少）的包含者
        if is_drive_root(d) or is_drive_root(keep):
            continue
        drop_n = idx.nfiles.get(d, 0)
        keep_n = idx.nfiles.get(keep, 0)
        if keep_n < drop_n:
            continue
        # ★ 守恒安全网：keep 既然"完整包含"drop，它的字节数必须 >= drop。
        #   若出现 drop_bytes > keep_bytes，说明某个目录的子树统计不一致
        #   （例如中转目录断链、超大目录被跳过），此时"包含"结论不可信，
        #   直接丢弃该组 —— 宁可不报，也绝不给出"删大的、留小的"这种会
        #   丢数据的建议。字节数在 build 阶段按全量累加，比 nfiles 更可靠，
        #   用它做交叉校验正好能兜住 nfiles 被算少的情况。
        drop_bytes = idx.bytes.get(d, 0)
        keep_bytes = idx.bytes.get(keep, 0)
        if drop_bytes > keep_bytes:
            continue
        # 内容完全等价（互相包含、文件数相同）：只报一个方向，保留字典序小的
        if keep_n == drop_n and os.path.normcase(d) < os.path.normcase(keep):
            continue
        cands.append({
            "key": "d:" + d,
            "drop": d,
            "keep": keep,
            "matched_files": drop_n,
            "drop_files": drop_n,
            "keep_files": keep_n,
            "drop_bytes": idx.bytes.get(d, 0),
            "keep_bytes": idx.bytes.get(keep, 0),
            "extra_files": keep_n - drop_n,
            "orphan_hint": 0,
        })

    # ---- 第二步：按"删掉能回收多少"从大到小裁决，与已采纳项冲突的丢弃。
    # 冲突 = 动到同一批文件，或会删掉别人指定的"保留方"。
    # ★ 只判断 drop 与另一条的 drop/keep、以及 keep 与另一条的 drop：
    #   「两条建议的 keep 相同或互相嵌套」**不是冲突** —— 保留方只会留着，
    #   两个互不相交的 drop 同时指向同一个 keep 完全可以一次性全报。
    #   旧代码把 keep/keep 也算 clash，结果每次只报一条；用户删掉那一条后
    #   重扫，剩下的一条才冒出来，看起来像"第一次没列全"。
    def _overlap(a, b):
        return is_under(a, b) or is_under(b, a)

    # 同回收字节数时按路径排序：裁决是"先到先得"，顺序漂移会让同一份库
    # 每次保留不同的组，看起来就是"重复项忽多忽少"。
    cands.sort(key=lambda g: (-g["drop_bytes"], os.path.normcase(g["drop"])))
    taken = []
    out = []
    for g in cands:
        clash = False
        for t in taken:
            # g 要删的目录和 t 要删/要留的有交集 → 同一批文件，只留一条
            if _overlap(g["drop"], t["drop"]) or _overlap(g["drop"], t["keep"]):
                clash = True
                break
            # g 要留的目录落在 t 要删的目录里 → 执行 t 会把 g 的保留方删掉
            if _overlap(g["keep"], t["drop"]):
                clash = True
                break
            # 注意：这里刻意**不判断** _overlap(g["keep"], t["keep"])
        if clash:
            continue
        taken.append(g)
        out.append(g)
        if log:
            log("整目录重复：%s（%d 个文件）全部包含于 %s（%d 个文件）"
                % (g["drop"], g["drop_files"], g["keep"], g["keep_files"]))

    return out


# ------------------------------------------------------------------ 安全检查

def scan_dir_files(path, limit=200000):
    """实时列出目录下的全部文件（含非媒体文件），用于删除前核对。

    库只记了视频和图片；一个目录里可能还夹着 .srt/.pdf/.nfo，整目录删会
    把它们一起送进回收站，所以执行前必须看真实的目录内容。
    """
    out = []
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = [d for d in dirnames if d.lower() not in _SKIP_DIRS]
        for fn in filenames:
            out.append(os.path.join(dirpath, fn))
            if len(out) >= limit:
                return out, True
    return out, False


def classify_extra(files, known_paths):
    """找出目录里"不在匹配清单里"的文件，判断是不是夹带的数据。

    返回 (媒体数, 其它文件列表)。其它文件非空时不该整目录删。
    """
    known = set(os.path.normcase(os.path.normpath(p)) for p in known_paths)
    others = []
    for p in files:
        ext = os.path.splitext(p)[1].lower()
        if ext in JUNK_EXT:
            continue
        if os.path.normcase(os.path.normpath(p)) in known:
            continue
        others.append(p)
    return others
