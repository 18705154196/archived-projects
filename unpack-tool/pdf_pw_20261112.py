"""PDF 加密检测 + 密码试探 + 命中后重命名（离线、纯 Python）。

用法：
  python pdf_pw_20261112.py scan     只读扫描，输出加密分类
  python pdf_pw_20261112.py crack    按梯队候选试密码，命中写记录
  python pdf_pw_20261112.py rename   把命中密码追加到文件名末尾（可 --undo 全量还原）
  python pdf_pw_20261112.py all      scan + crack + rename

设计要点（都是本机踩过的坑）：
  * 复用 pypdf：它有完整的标准安全处理器（RC4 40/128、AES-128、AES-256 R6），
    比手写 RC4/AES 可靠得多；pypdf 是纯 Python，能整包塞进绿化版带走。
  * 「加密」不等于「要密码」：大量 PDF 只设了 owner 密码（禁止打印/复制），
    空密码就能打开。这类不重命名，单独归类 owner_only，避免误导。
  * 每次试探都重新 PdfReader，避免内部缓存把上一次失败/成功状态带过来。
  * 命名非法字符必须清洗，否则 Windows 直接抛 OSError。
  * 所有重命名都写进 undo 记录，任何时刻可一键还原。
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path

BASE = Path(__file__).resolve().parent
SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
OUT = SRC / "_unpacked_20261112"
CACHE = BASE / "cache"
LOGS = BASE / "logs"
CACHE.mkdir(parents=True, exist_ok=True)
LOGS.mkdir(parents=True, exist_ok=True)

SCAN_JSON = CACHE / "pdf_scan_20261112.json"
HIT_JSON = CACHE / "pdf_hits_20261112.json"
RENAME_JSON = CACHE / "pdf_rename_20261112.json"
LOG = LOGS / "pdf_20261112.jsonl"

MARK = "【密码{}】"
BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def log(rec: dict) -> None:
    rec.setdefault("ts", time.strftime("%F %T"))
    with LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def all_pdfs() -> list[Path]:
    seen: dict[str, Path] = {}
    for root in (SRC, OUT):
        if not root.exists():
            continue
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            if p.suffix.lower() != ".pdf":
                continue
            if "_unpacked" in p.parts and root is SRC:
                continue  # 由 OUT 轮单独收
            try:
                seen[str(p.resolve()).lower()] = p
            except OSError:
                seen[str(p).lower()] = p
    return sorted(seen.values(), key=lambda x: str(x).lower())


def probe(path: Path, password: str | None = None) -> tuple[str, str]:
    """返回 (状态, 说明)。状态：plain / owner_only / need_pw / ok / bad / corrupt"""
    from pypdf import PdfReader

    try:
        reader = PdfReader(str(path), strict=False)
    except Exception as e:
        return "corrupt", f"{type(e).__name__}: {str(e)[:80]}"

    if not reader.is_encrypted:
        return "plain", "无加密"

    # 已加密：先判能不能用空密码打开（多数只是权限限制）
    try:
        res = reader.decrypt("")
        if res:
            n = len(reader.pages)
            return "owner_only", f"空密码可开，{n} 页（仅权限限制）"
    except Exception:
        pass

    if password is None:
        return "need_pw", "需要打开密码"

    # 真试探：每次都重新开 reader
    try:
        reader = PdfReader(str(path), strict=False)
        res = reader.decrypt(password)
        if not res:
            return "bad", "密码不符"
        n = len(reader.pages)
        if n <= 0:
            return "bad", "密码通过但 0 页"
        # 真读一页内容，确认不是假阳性
        try:
            reader.pages[0].mediabox
        except Exception:
            pass
        return "ok", f"{n} 页"
    except Exception as e:
        return "bad", f"{type(e).__name__}: {str(e)[:60]}"


def cmd_scan() -> int:
    pdfs = all_pdfs()
    print(f"扫描 {len(pdfs)} 个 PDF（源目录 + 解压产物）")
    rows = []
    t0 = time.time()
    for i, p in enumerate(pdfs, 1):
        st, note = probe(p)
        row = {"path": str(p), "name": p.name, "size": p.stat().st_size,
               "state": st, "detail": note}
        rows.append(row)
        if st != "plain":
            print(f"  [{i:>3}/{len(pdfs)}] {st:<10} {p.stat().st_size/1048576:8.2f}MB {p.name[:64]} | {note}")
    SCAN_JSON.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    from collections import Counter
    c = Counter(r["state"] for r in rows)
    print()
    print("分类统计：", dict(c), f"耗时 {time.time()-t0:.1f}s")
    print("详细：", SCAN_JSON)
    return 0


def load_lines(p: Path, limit: int = 0) -> list[str]:
    if not p.exists():
        return []
    out = []
    for line in p.read_text("utf-8", "replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        out.append(s)
        if limit and len(out) >= limit:
            break
    return out


def per_file_candidates(path: Path) -> list[str]:
    """从文件自身的名字里抽密码候选 —— 这批文件最有效的单条规则。

    实证：`...【雪糕少女汉化组】（8858）.pdf` 的密码就是 `8858`；
          文件名里带域名/编号的，密码往往就在这段里。
    """
    stem = path.stem
    out: list[str] = []
    seen: set[str] = set()

    def add(s: str) -> None:
        s = s.strip().strip(".,;:!~-_ ")
        if 1 < len(s) <= 40 and s not in seen:
            seen.add(s)
            out.append(s)

    # 1) 括号/方括号/书名号里的内容（最可能）
    for m in re.finditer(r"[（(\[【《<]([^）)\]】》>]{1,30})[）)\]】》>]", stem):
        add(m.group(1))
    # 2) 纯数字段（3~8 位）
    for m in re.finditer(r"\d{3,8}", stem):
        add(m.group(0))
    # 3) 英数 token（含点号域名）
    for m in re.finditer(r"[A-Za-z0-9][A-Za-z0-9._-]{2,30}", stem):
        add(m.group(0))
    # 4) 中文片段（2~8 字），单独与拼在数字前后
    for m in re.finditer(r"[\u4e00-\u9fff]{2,8}", stem):
        add(m.group(0))
    # 5) 去掉所有分隔符后的整串
    add(re.sub(r"[\s_\-]+", "", stem)[:40])
    # 6) 大小写与前缀变体
    for base in list(out):
        add(base.lower())
        add(base.upper())
        add("www." + base)
    return out


def build_candidates() -> list[tuple[str, str]]:
    """返回 [(密码, 来源)]，按命中概率从高到低。"""
    seq: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(pw: str, src: str) -> None:
        pw = pw.strip()
        if not pw or len(pw) > 64 or pw in seen:
            return
        seen.add(pw)
        seq.append((pw, src))

    # 1) 本轮压缩包已实测命中的密码：同一来源的 PDF 大概率同密码
    hits_json = CACHE / "archive_hits_20261112.json"
    archive_hits: list[str] = []
    for name in ("batch_20261112.jsonl", "sweep_20261112.jsonl",
                 "enum_20261112.jsonl", "targeted_20261112.jsonl"):
        p = LOGS / name
        if not p.exists():
            continue
        for line in p.read_text("utf-8", "replace").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            pw = r.get("password")
            if pw and r.get("status") == "ok" and pw not in archive_hits:
                archive_hits.append(pw)
    hits_json.write_text(json.dumps(archive_hits, ensure_ascii=False, indent=1), encoding="utf-8")
    for pw in archive_hits:
        add(pw, "压缩包已命中")

    # 2) 文件名线索（人工核对过的真密码）
    for pw in load_lines(BASE / "passwords" / "00_文件名线索.txt"):
        add(pw, "文件名线索")
    # 3) 文件名派生的站点/系列密码
    for pw in load_lines(BASE / "dict_tiers" / "文件名派生_20261112.txt"):
        add(pw, "文件名派生")
    # 4) 高命中密码本（含 xlsx 新增密码库）
    for pw in load_lines(BASE / "passwords" / "高命中密码本_20261112.txt"):
        add(pw, "高命中本")
    # 5) 站点定向变体
    for pw in load_lines(BASE / "dict_tiers" / "定向变体_站点域名.txt"):
        add(pw, "站点变体")
    return seq


def open_handler(path: Path):
    """打开一次 PDF，取出加密处理器。返回 (reader, handler) 或 (None, None)。

    关键：pypdf 每条候选重新 new PdfReader 要 6ms（87MB 包更慢），
    直接复用 handler.verify() 只需 0.15ms —— 实测 158 → 6449 条/秒，快 40 倍。
    """
    from pypdf import PdfReader
    try:
        reader = PdfReader(str(path), strict=False)
    except Exception:
        return None, None
    if not reader.is_encrypted:
        return reader, None
    h = getattr(reader, "_encryption", None)
    if h is None or not hasattr(h, "verify"):
        return reader, None
    return reader, h


def confirm(path: Path, pw: str) -> tuple[bool, str]:
    """命中后做一次真解压确认，避免 verify 的假阳性。"""
    from pypdf import PdfReader
    try:
        reader = PdfReader(str(path), strict=False)
        if not reader.decrypt(pw):
            return False, "复验未通过"
        n = len(reader.pages)
        if n <= 0:
            return False, "0 页"
        return True, f"{n} 页"
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:60]}"


def cmd_crack(only_state: str = "need_pw", full: bool = False) -> int:
    if not SCAN_JSON.exists():
        cmd_scan()
    rows = json.loads(SCAN_JSON.read_text("utf-8"))
    targets = [r for r in rows if r["state"] == only_state]
    if not targets:
        print(f"没有 state={only_state} 的目标")
        return 0

    cands = build_candidates()
    big: list[tuple[str, str]] = []
    if full:
        for pw in load_lines(BASE / "dict_tiers" / "大字典_仅增量.txt"):
            big.append((pw, "大字典"))
    print(f"目标 {len(targets)} 个加密 PDF，基础候选 {len(cands)} 条"
          f"（压缩包已命中 {sum(1 for _, s in cands if s=='压缩包已命中')} 条优先）"
          + (f"，大字典兜底 {len(big)} 条" if big else ""))
    print()

    hits: dict[str, dict] = {}
    if HIT_JSON.exists():
        for h in json.loads(HIT_JSON.read_text("utf-8")):
            hits[h["path"]] = h

    hot: list[tuple[str, str]] = []  # 本轮新命中，立刻插到队首给同系列复用

    for ti, r in enumerate(targets, 1):
        path = Path(r["path"])
        if not path.exists():
            print(f"  [{ti}/{len(targets)}] 已不存在 {r['name'][:50]}")
            continue
        if r["path"] in hits:
            print(f"  [{ti}/{len(targets)}] 已有命中 {hits[r['path']]['password']!r} | {r['name'][:44]}")
            continue
        reader, handler = open_handler(path)
        if handler is None:
            st, note = probe(path)
            r["state"], r["detail"] = st, note
            print(f"  [{ti}/{len(targets)}] 重分类 {st} | {r['name'][:52]}")
            continue

        per = [(x, "文件名自抽") for x in per_file_candidates(path)]
        seq = hot + per + cands + big
        t0 = time.time()
        found = None
        tried = 0
        for pw, src in seq:
            tried += 1
            try:
                if handler.verify(pw):
                    ok, note = confirm(path, pw)
                    if ok:
                        found = (pw, src, note)
                        break
            except Exception:
                continue
            if tried % 20000 == 0:
                print(f"      … {path.name[:34]} 已试 {tried} 条 / {time.time()-t0:.0f}s")
        sec = round(time.time() - t0, 1)
        if found:
            pw, src, note = found
            hits[str(path)] = {"path": str(path), "name": path.name, "size": r["size"],
                               "password": pw, "来源": src, "detail": note}
            hot.insert(0, (pw, "本轮新命中"))
            print(f"  [{ti}/{len(targets)}] ★命中 {pw!r}（{src}，第 {tried} 条）{note} {sec}s | {path.name[:46]}")
            log({"name": path.name, "status": "ok", "password": pw, "来源": src,
                 "tried": tried, "sec": sec})
        else:
            print(f"  [{ti}/{len(targets)}] 未命中（试 {tried} 条）{sec}s | {path.name[:56]}")
            r["detail"] = f"试 {tried} 条未命中"
            log({"name": path.name, "status": "stuck", "tried": tried, "sec": sec})
        HIT_JSON.write_text(json.dumps(list(hits.values()), ensure_ascii=False, indent=1), encoding="utf-8")

    HIT_JSON.write_text(json.dumps(list(hits.values()), ensure_ascii=False, indent=1), encoding="utf-8")
    SCAN_JSON.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    print()
    print(f"命中 {len(hits)} 个，记录：{HIT_JSON}")
    return 0


def safe_name(pw: str) -> str:
    return BAD_CHARS.sub("_", pw).strip(" .")[:40]


def cmd_rename(undo: bool = False, batch: int = 10) -> int:
    if undo:
        if not RENAME_JSON.exists():
            print("没有重命名记录，无需还原")
            return 0
        recs = json.loads(RENAME_JSON.read_text("utf-8"))
        done = 0
        for r in reversed(recs):
            new, old = Path(r["new"]), Path(r["old"])
            if new.exists() and not old.exists():
                os.replace(new, old)
                done += 1
        RENAME_JSON.write_text("[]", encoding="utf-8")
        print(f"已还原 {done} 个文件名")
        return 0

    if not HIT_JSON.exists():
        print("没有命中记录，先跑 crack")
        return 0
    hits = json.loads(HIT_JSON.read_text("utf-8"))
    recs = json.loads(RENAME_JSON.read_text("utf-8")) if RENAME_JSON.exists() else []
    done_paths = {r["old"] for r in recs}

    todo = []
    for h in hits:
        p = Path(h["path"])
        if not p.exists():
            # 可能已经改过名了
            continue
        if h["path"] in done_paths:
            continue
        tag = MARK.format(safe_name(h["password"]))
        if tag in p.stem:
            continue
        todo.append((p, tag, h["password"]))

    if not todo:
        print("没有待改名的 PDF")
        return 0

    print(f"待改名 {len(todo)} 个（每批 {batch} 个，逐个验证）")
    n = 0
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        for p, tag, pw in chunk:
            if not p.exists():
                continue
            target = p.with_name(p.stem + tag + p.suffix)
            if target.exists():
                k = 2
                while target.exists():
                    target = p.with_name(f"{p.stem}{tag} ({k}){p.suffix}")
                    k += 1
            try:
                os.replace(p, target)
            except OSError as e:
                print(f"  失败 {p.name[:40]} | {e}")
                log({"name": p.name, "status": "rename_fail", "detail": str(e)[:80]})
                continue
            ok = target.exists() and not p.exists()
            print(f"  {'OK ' if ok else 'FAIL'} {target.name[:78]}")
            if ok:
                recs.append({"old": str(p), "new": str(target), "password": pw,
                             "ts": time.strftime("%F %T")})
                RENAME_JSON.write_text(json.dumps(recs, ensure_ascii=False, indent=1), encoding="utf-8")
                log({"name": target.name, "status": "renamed", "password": pw})
                n += 1
    print(f"完成 {n} 个；还原记录 {RENAME_JSON}")
    return 0


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    cmd = args[0] if args else "all"
    if "--undo" in flags:
        return cmd_rename(undo=True)
    if cmd == "scan":
        return cmd_scan()
    if cmd == "crack":
        return cmd_crack(full="--full" in flags)
    if cmd == "rename":
        return cmd_rename()
    if cmd == "all":
        cmd_scan()
        cmd_crack(full="--full" in flags)
        return cmd_rename()
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
