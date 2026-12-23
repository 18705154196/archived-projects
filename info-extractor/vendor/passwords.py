# 出处: D:\unpack-tool\core\passwords.py @ 2026-12-06
# 归集：原样复制进 vendor/ 作为本项目依赖；不跨目录 import（便携包要能整体拷走）。
"""密码本：加载、排序、变体、命中缓存。

用户会把「整理密码本」晚些给过来，支持这些形态，放 passwords/ 目录即可自动加载：
  - 纯文本  .txt   一行一个密码（# 开头视为注释）
  - 表格    .csv/.tsv  取所有单元格（表头行会在含「密码/password」时跳过）
  - JSON    .json  数组、或 {"名字": "密码"} 的取值
  - 目录        递归收集上面所有文件

编码自动识别：utf-8-sig / utf-8 / gb18030 / gbk
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from pathlib import Path

CACHE_NAME = "pwcache.json"
_VARIANT_SUFFIX = ("", "123", "1234", "12345", "123456", "000", "0000",
                   "888", "666", "520", "111", "1", "2023", "2024", "2025", "2026")
_HEADER_HINT = re.compile(r"pass(word)?|密码|口令|pwd|secret", re.I)


def _read_text(p: Path) -> str:
    raw = p.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


class Vault:
    def __init__(self, cache_dir: Path, hits_file: Path | None = None):
        self.items: list[str] = []
        # 「密码本文件」加载的条目，单独留一份算指纹。运行时回灌的命中密码
        # 只追加到 items（让同批后续包立即可用），不进 base_items ——
        # 否则 digest 会在跑的过程中变化，挂机枚举每轮都以为「密码本更新了」，
        # 全队列无限重扫，永远不收敛。
        self.base_items: list[str] = []
        self._seen: set[str] = set()
        self.recent: list[str] = []          # 本次运行里命中过的，优先试
        self.sources: list[str] = []          # 已加载文件（展示用）
        self.cache_path = Path(cache_dir) / CACHE_NAME
        self.hits_file = Path(hits_file) if hits_file else None
        self._hit_lock = __import__("threading").Lock()
        self.cache: dict[str, str] = self._load_cache()

    def digest(self) -> str:
        """密码本「内容」指纹。

        ★ 不能只比条数：改掉一条旧密码 / 替换一个文件，条数不变但候选内容变了，
          已穷尽的包必须重新排队。断点(record.candLen)只保证长度，保证不了内容。
        """
        h = hashlib.sha1()
        # 绝不能回退到 items：base_items 为空时回退会让一次运行时回灌
        # 就改变 digest，挂机枚举每轮都以为密码本更新了、无限重扫。
        for pw in self.base_items:
            h.update(pw.encode("utf-8", "replace"))
            h.update(b"\n")
        return h.hexdigest()[:16]

    def remember_hit(self, pw: str) -> bool:
        """把新命中的密码回灌到密码本文件，并立刻加入本次运行的候选末尾。

        为什么要回灌：实战里「同一批包共用一个密码」很常见。旧版只写 pwcache.json
        （按包指纹），本包解出来了、密码却没进密码本，同批其它包若原本没这本密码，
        就永远试不到它。追加在**末尾**不会挪动已有下标，断点前缀仍成立。
        返回 True 表示这次确实是新密码（密码本内容发生了变化）。
        """
        if not pw:
            return False
        with self._hit_lock:
            if pw in self._seen:
                return False
            self._seen.add(pw)
            self.items.append(pw)     # 同批后续包立即可用
            self.recent.insert(0, pw)
            del self.recent[8:]
            if self.hits_file is not None:
                try:
                    self.hits_file.parent.mkdir(parents=True, exist_ok=True)
                    with open(self.hits_file, "a", encoding="utf-8") as f:
                        f.write(pw + "\n")
                except OSError:
                    pass
            return True

    # ---------------- 加载 ----------------

    def load_path(self, path: str | Path) -> int:
        p = Path(path)
        n = 0
        if p.is_dir():
            for f in sorted(p.rglob("*")):
                if f.is_file() and f.suffix.lower() in (".txt", ".csv", ".tsv", ".json", ".list"):
                    n += self._load_file(f)
        elif p.is_file():
            n = self._load_file(p)
        return n

    _DOC_HINT = ("说明", "readme", "read_me", "使用", "放这里", "示例", "模板", "sample")

    def _load_file(self, p: Path) -> int:
        # 说明类文件常被误放进密码本目录，别把它的正文当密码
        if any(k in p.stem.lower() for k in self._DOC_HINT):
            return 0
        before = len(self.items)
        suf = p.suffix.lower()
        try:
            if suf == ".json":
                self._load_json(p)
            elif suf in (".csv", ".tsv"):
                self._load_table(p, delimiter="\t" if suf == ".tsv" else ",")
            else:
                self._load_lines(p)
        except OSError:
            return 0
        added = len(self.items) - before
        if added:
            self.sources.append(f"{p.name}(+{added})")
        return added

    def _load_lines(self, p: Path) -> None:
        lines = [ln.strip().lstrip("\ufeff") for ln in _read_text(p).splitlines()]
        lines = [ln for ln in lines
                 if ln and not ln.startswith("#") and not ln.startswith("//")]
        if not lines:
            return
        # .txt 也常是「序号<TAB>密码」这类表格导出件：先探测分隔符。
        # ★ 旧版用「全文件累计 >=2 个逗号」就当表格，一条含逗号的密码
        #   （例如 a,b,c）会把整个文件按行截断取最后一格，密码被悄悄改掉。
        #   现在要求「至少 1/3 的行都带分隔符」才认作表格。
        tabbed = sum(1 for ln in lines if "\t" in ln)
        comma = sum(1 for ln in lines if "," in ln)
        # ★ 少于 3 行时绝不猜表格：命中回灌文件常常只有 1 行，而密码本身
        #   可能带逗号（例如 "a,b,c"），旧版会把它按逗号切开只留最后一格，
        #   密码被静默改写。
        if len(lines) >= 3 and tabbed >= max(1, len(lines) // 3):
            delim = "\t"
        elif len(lines) >= 3 and comma >= max(1, len(lines) // 3):
            delim = ","
        else:
            for ln in lines:            # 真正的一行一个密码
                self._add(ln)
            return
        # 表头探测：找到「密码」所在列
        pw_idx = None
        first = [c.strip() for c in lines[0].split(delim)]
        if any(_HEADER_HINT.search(c) for c in first if c):
            pw_idx = next((i for i, c in enumerate(first)
                           if _HEADER_HINT.search(c)), None)
            lines = lines[1:]
        for ln in lines:
            cells = [c.strip() for c in ln.split(delim)]
            if not any(cells):
                continue
            if pw_idx is not None:      # 有表头：只取密码列
                if pw_idx < len(cells) and cells[pw_idx]:
                    self._add(cells[pw_idx])
                continue
            if len(cells) == 1:         # 单列
                self._add(cells[0])
                continue
            # 无表头多列：跳过像序号的纯数字短列，取剩余最后一个
            cand = [c for c in cells
                    if c and not (c.isdigit() and len(c) <= 6)]
            if cand:
                self._add(cand[-1])

    def _load_table(self, p: Path, delimiter: str) -> None:
        text = _read_text(p)
        rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
        if not rows:
            return
        start = 0
        if rows and any(_HEADER_HINT.search(c) for c in rows[0] if c):
            start = 1
        for row in rows[start:]:
            for cell in row:
                s = cell.strip().lstrip("\ufeff")
                if s and not s.startswith("#"):
                    self._add(s)

    def _load_json(self, p: Path) -> None:
        data = json.loads(_read_text(p))
        if isinstance(data, dict):
            for v in data.values():
                self._walk(v)
        else:
            self._walk(data)

    def _walk(self, node) -> None:
        if isinstance(node, str):
            s = node.strip()
            if s:
                self._add(s)
        elif isinstance(node, (list, tuple)):
            for x in node:
                self._walk(x)
        elif isinstance(node, dict):
            for v in node.values():
                self._walk(v)

    def _add(self, pw: str) -> None:
        if pw not in self._seen:
            self._seen.add(pw)
            self.items.append(pw)
            self.base_items.append(pw)

    # ---------------- 候选顺序 ----------------

    def candidates(self, extra: list[str] | None = None, variants: bool = False):
        """产出试密码顺序：密码本全集 → 命令行额外给的（再是各自的变体）。

        ★ 顺序必须**只由密码本内容决定**，绝不能把「本次已命中的密码」提前。
          续跑断点记的是「试到第几条」，一旦列表顺序随命中记录漂移，
          同一个下标就指向另一条密码 —— 后面整段会被静默跳过。
          （实测：0721 / bdec / bgecy 都是这么漏掉的，它们就在前 40 条里。）
          命中复用靠快速校验兜底，单包重扫只要 1~2 秒，不值得拿正确性换。
        """
        emitted: set[str] = set()
        seq: list[str] = []
        for pw in self.items:
            if pw and pw not in emitted:
                emitted.add(pw)
                seq.append(pw)
        # 缓存命中的密码 / 命令行额外给的，追加在末尾：只影响尾部，不动前缀下标
        for pw in list(extra or []):
            if pw and pw not in emitted:
                emitted.add(pw)
                seq.append(pw)
        if not variants:
            yield from seq
            return
        # ★ 开变体时必须先把「原样密码」整轮试完，再试变体。
        #   旧版直接进展开循环，而 seq 的条目在构建时已记进 emitted，展开时被去重掉，
        #   结果「开变体」反而一条密码本原文都没试（实测 1615 条基础密码全部缺失）。
        yield from seq
        for pw in seq:
            for v in self._expand(pw):
                if v and v not in emitted:
                    emitted.add(v)
                    yield v

    @staticmethod
    def _expand(pw: str):
        base = pw.strip()
        yield pw
        if base != pw:
            yield base
        yield from (base + suf for suf in _VARIANT_SUFFIX[1:])
        if base.islower() or base.isupper():
            swap = base.swapcase()
            yield swap
            yield from (swap + suf for suf in _VARIANT_SUFFIX[1:])
        if base[:1].islower():
            cap = base[:1].upper() + base[1:]
            yield cap

    def mark_hit(self, pw: str) -> None:
        if pw in self.recent:
            self.recent.remove(pw)
        self.recent.insert(0, pw)
        del self.recent[8:]

    # ---------------- 命中缓存 ----------------

    @staticmethod
    def fingerprint(path: Path) -> str:
        """名字 + 大小 + 头部 1MB，稳定且换盘不变。"""
        h = hashlib.sha1()
        h.update(path.name.lower().encode("utf-8", "replace"))
        try:
            st = path.stat()
            h.update(str(st.st_size).encode())
            with open(path, "rb") as f:
                head = f.read(1024 * 1024)
            h.update(hashlib.sha1(head).digest())
        except OSError:
            pass
        return h.hexdigest()[:20]

    def _load_cache(self) -> dict[str, str]:
        try:
            return json.loads(self.cache_path.read_text("utf-8"))
        except (OSError, ValueError):
            return {}

    def remember(self, fingerprint: str, pw: str) -> None:
        # 多包并发命中时，旧版共用同一个 pwcache.json.tmp，会互相覆盖甚至
        # 「文件被占用 → 静默丢弃」。加锁 + 每线程独立临时名。
        import threading
        with self._hit_lock:
            self.cache[fingerprint] = pw
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                tmp = self.cache_path.with_name(
                    self.cache_path.name + f".{threading.get_ident()}.tmp")
                tmp.write_text(json.dumps(self.cache, ensure_ascii=False, indent=1), "utf-8")
                tmp.replace(self.cache_path)
            except OSError:
                pass
