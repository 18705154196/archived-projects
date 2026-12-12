# -*- coding: utf-8 -*-
"""总密码本自动汇总中心。

目标：把本机各处「人工整理过的密码收集」统一归集到 unpack-tool 的
passwords/ 目录，同时不搬走、不改名、不删除任何原项目里的文件。

输出三份文件（★ 2026-12-08 起分层）：
  passwords/00_总密码本文件（示例）   —— 候选密码全集（高命中也在里面，是全集）
  passwords/高命中密码本*.txt —— 第一梯队：真正命中过的，跑批先试这一批
  passwords/99_命中回灌.txt   —— 本次/历史命中（最新在最上面），runner 先试

分层怎么来的（用户 2026-12-08 定）：
  ① 开跑：先试高命中本 → ② 再试总本其余 → ③ 都不中就「不限时」强解
  ④ 一轮跑完：命中本里「高命中/总本都没有」的密码 → 提到高命中本最上面，
     同时并入总本，下次跑批就是新的轮回，两个本子都只增不减。

为什么运行时命中不直接写总本/高命中本：
  PendingQueue 的断点下标基于「候选序列」。运行中往序列头部插密码会让下标
  漂移、静默跳过别的密码（0721/bdec/bgecy 事故）。所以运行中只写命中本，
  由 runner 的独立优先段先试；跑完之后才由 finalize_round 提升。

GitHub 上 rustmerger / wordlist-manager 只做「txt 合并去重」，不认本机的
xlsx 密码列、_store.json、pwcache、PDF 对照表，也不区分候选/命中，
所以用它们只借「清单驱动 + 稳定去重」思路，这里做自包含实现（离线可用）。
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

try:
    from .passwords import Vault, _file_lock, _read_text
except ImportError:                      # 直接 `python core/password_hub.py` 时
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from core.passwords import Vault, _file_lock, _read_text

MASTER_NAME = "00_总密码本文件（示例）"
HITS_NAME = "99_命中回灌.txt"
HOT_NAME = "高命中密码本文件（示例）"
HOT_GLOB = "高命中密码本*.txt"
MANIFEST_REL = "cache/master_sources.json"
STATE_REL = "cache/master_vault_state.json"

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_RNS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKGRNS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_HEADER_HINT = re.compile(r"pass(word)?|密码|口令|pwd|访问码|提取码|解压码|secret", re.I)
_EMBEDDED_HINT = re.compile(
    r"(?:解压密码|解压码|访问码|提取码|password|passwd|pwd|密码|口令)\s*[:：=是为]?\s*"
    r"([A-Za-z0-9_#.\-]{2,32})", re.I)
_SKIP_SHEET = re.compile(r"说明|统计|分类|已删除|Tracker|下载状态", re.I)

# 默认清单。用户可编辑 cache/master_sources.json 覆盖；已存在的清单绝不覆盖。
# priority 小的先写进总本（也就是先试），同一 priority 按 path 字典序。
DEFAULT_MANIFEST = {
    "candidate_sources": [
        {"key": "<已脱敏>", "kind": "text", "path": "passwords/高命中密码本_20261112.txt", "priority": 10},
        {"key": "<已脱敏>", "kind": "text", "path": "passwords/20_QQ聊天链接解压码.txt", "priority": 20},
        {"key": "<已脱敏>", "kind": "text", "path": "passwords/00_链接文档补充_20261114.txt", "priority": 30},
        {"key": "<已脱敏>", "kind": "text", "path": "passwords/00_文件名线索.txt", "priority": 40},
        {"key": "<已脱敏>", "kind": "text", "path": "passwords/密码本文件（示例）.bak", "priority": 50},
        {"key": "<已脱敏>", "kind": "json_pw", "path": r"F:\媒体提取\链接整理\_store.json", "priority": 60},
        {"key": "<已脱敏>", "kind": "json_pw", "path": r"D:\organizer\store\data.json", "priority": 70},
        {"key": "<已脱敏>", "kind": "xlsx", "path": r"F:\媒体提取\链接整理\链接去重与密码库.xlsx", "priority": 80},
        {"key": "<已脱敏>", "kind": "xlsx", "path": r"D:\整合文档去重链接并提取解压码成密码库\链接去重与密码库.xlsx", "priority": 90},
        {"key": "<已脱敏>", "kind": "json_key", "key": "<已脱敏>", "path": "cache/xlsx_全表密码线索.json", "priority": 100},
        {"key": "<已脱敏>", "kind": "json_pairs_first", "path": "cache/密码来源统计_20261112.json", "priority": 110},
    ],
    "hit_sources": [
        {"key": "<已脱敏>", "kind": "text", "path": "passwords/" + HITS_NAME},
        {"key": "<已脱敏>", "kind": "json_values", "path": "cache/pwcache.json"},
        {"key": "<已脱敏>", "kind": "json_field", "field": "password", "path": "cache/pdf_hits_20261112.json"},
        {"key": "<已脱敏>", "kind": "json_field", "field": "password", "path": "cache/quick_cand_hits_20261113.json"},
        {"key": "<已脱敏>", "kind": "json_strings", "path": "cache/archive_hits_20261112.json"},
        {"key": "<已脱敏>", "kind": "json_nested_hits", "path": "cache/抽样命中_20261112.json"},
        {"key": "<已脱敏>", "kind": "pdf_table", "path": "logs/PDF密码对照表_20261113.txt"},
    ],
    # 通用第三方字典：默认不并入总本。它们体积大、命中率低，用户早前已把
    # 28GB 无效字典删掉；需要时把 enabled 改 true，或单独用 --passwords 指。
    "generic_dicts": [
        {"key": "<已脱敏>", "enabled": False, "path": "_newpw_(最新的字典)P.txt"},
        {"key": "<已脱敏>", "enabled": False, "path": "dict_tiers/大字典_合并去重.txt"},
        {"key": "<已脱敏>", "enabled": False, "path": "pdf-tool/_内置字典.txt"},
        {"key": "<已脱敏>", "enabled": False, "path": r"F:\迅雷下载\压缩包密码破解\(最新的字典)PwdDic.txt"},
        {"key": "<已脱敏>", "enabled": False, "path": r"F:\迅雷下载\压缩包密码破解\网络流行资源字典.txt"},
        {"key": "<已脱敏>", "enabled": False, "path": r"F:\迅雷下载\压缩包密码破解\mp.d 自提35752密码本文件（示例）"},
    ],
}


def _resolve(base: Path, raw: str) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else base / p


def _clean_pw(v) -> str:
    if not isinstance(v, str):
        return ""
    s = v.strip().lstrip("\ufeff")
    if not s or s.startswith("#") or s.startswith("//"):
        return ""
    return s


def _read_text_source(path: Path) -> list[str]:
    """用 Vault 的同一套解析规则读文本，避免把 `序号<TAB>密码` 整行当密码。"""
    if not path.exists():
        return []
    try:
        v = Vault(path.parent)
        v.load_path(path)
        # 高命中本会被 load_path 认成「第一梯队」放进 hot，不是 items
        return list(v.hot) + list(v.items)
    except (OSError, ValueError):
        return []


def _load_json(path: Path):
    try:
        return json.loads(_read_text(path))
    except (OSError, ValueError):
        return None


def _walk_strings(node):
    if isinstance(node, str):
        s = _clean_pw(node)
        if s:
            yield s
    elif isinstance(node, (list, tuple)):
        for x in node:
            yield from _walk_strings(x)
    elif isinstance(node, dict):
        for v in node.values():
            yield from _walk_strings(v)


def _read_json_pw(path: Path) -> list[str]:
    data = _load_json(path)
    if not isinstance(data, dict):
        return []
    arr = data.get("passwords")
    if not isinstance(arr, list):
        return []
    out = []
    for rec in arr:
        if isinstance(rec, dict):
            pw = _clean_pw(rec.get("pw"))
            if pw:
                out.append(pw)
    return out


def _read_json_key(path: Path, key: str) -> list[str]:
    data = _load_json(path)
    if not isinstance(data, dict) or not isinstance(data.get(key), list):
        return []
    return [x for x in (_clean_pw(v) for v in data[key]) if x]


def _read_json_strings(path: Path) -> list[str]:
    data = _load_json(path)
    return list(_walk_strings(data)) if data is not None else []


def _read_json_values(path: Path) -> list[str]:
    data = _load_json(path)
    if data is None:
        return []
    return [x for x in (_clean_pw(v) for v in data.values()) if x]


def _read_json_field(path: Path, field: str) -> list[str]:
    data = _load_json(path)
    if not isinstance(data, list):
        return []
    out = []
    for rec in data:
        if isinstance(rec, dict):
            pw = _clean_pw(rec.get(field))
            if pw:
                out.append(pw)
    return out


def _read_nested_hits(path: Path) -> list[str]:
    data = _load_json(path)
    if not isinstance(data, dict):
        return []
    out = []
    hits = data.get("hits")
    if isinstance(hits, list):
        for pair in hits:
            if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                pw = _clean_pw(pair[1])
                if pw:
                    out.append(pw)
    return out


def _read_pairs_first(path: Path) -> list[str]:
    data = _load_json(path)
    if not isinstance(data, dict):
        return []
    out = []
    top = data.get("top20")
    if isinstance(top, list):
        for pair in top:
            if isinstance(pair, (list, tuple)) and pair:
                pw = _clean_pw(pair[0])
                if pw:
                    out.append(pw)
    return out


def _read_pdf_table(path: Path) -> list[str]:
    """PDF密码对照表：每行形如 `128000   秋名山83社畜自拍.pdf`。"""
    if not path.exists():
        return []
    out = []
    for ln in _read_text(path).splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or ".pdf" not in s.lower():
            continue
        pw = s.split()[0]
        pw = _clean_pw(pw)
        if pw:
            out.append(pw)
    return out


def _xlsx_parts(path: Path):
    """纯标准库读 xlsx：返回 [(sheet名, sharedStrings, sheet根节点)]。"""
    with zipfile.ZipFile(str(path)) as z:
        names = set(z.namelist())
        if "xl/workbook.xml" not in names:
            return []
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        shared = []
        if "xl/sharedStrings.xml" in names:
            sst = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in sst.findall(_NS + "si"):
                shared.append("".join(t.text or "" for t in si.iter(_NS + "t")))
        rels = {}
        if "xl/_rels/workbook.xml.rels" in names:
            root = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
            for rel in root.findall(_PKGRNS + "Relationship"):
                rels[rel.get("Id")] = rel.get("Target")
        parts = []
        sheets = wb.find(_NS + "sheets")
        if sheets is None:
            return []
        for sh in sheets.findall(_NS + "sheet"):
            name = sh.get("name") or ""
            target = rels.get(sh.get(_RNS + "id"), "")
            if not target:
                continue
            target = target.lstrip("/")
            if not target.startswith("xl/"):
                target = "xl/" + target
            if target not in names:
                continue
            try:
                root = ET.fromstring(z.read(target))
            except ET.ParseError:
                continue
            parts.append((name, shared, root))
        return parts


def _cell_value(c, shared: list[str]) -> str:
    t = c.get("t")
    if t == "s":
        v = c.find(_NS + "v")
        if v is not None and v.text is not None:
            try:
                return shared[int(v.text)]
            except (ValueError, IndexError):
                return ""
    inline = c.find(_NS + "is")
    if inline is not None:
        return "".join(x.text or "" for x in inline.iter(_NS + "t")).strip()
    v = c.find(_NS + "v")
    if v is None or v.text is None:
        return ""
    s = v.text.strip()
    if t == "n" and s.endswith(".0"):
        s = s[:-2]
    return s


def _col_letters(ref: str) -> str:
    return "".join(ch for ch in (ref or "") if ch.isalpha())


def _read_xlsx(path: Path) -> list[str]:
    """按 sheet 顺序读密码列，再抓自由文本列里的 `密码：xxxx`。"""
    try:
        parts = _xlsx_parts(path)
    except (OSError, zipfile.BadZipFile, ET.ParseError):
        return []
    out = []
    for sheet_name, shared, root in parts:
        if _SKIP_SHEET.search(sheet_name):
            continue
        rows = []
        for row in root.iter(_NS + "row"):
            cells = {}
            for c in row.findall(_NS + "c"):
                val = _cell_value(c, shared)
                if val:
                    cells[_col_letters(c.get("r"))] = val
            if cells:
                rows.append(cells)
        if not rows:
            continue
        header = rows[0]
        pw_cols = [col for col, val in header.items() if _HEADER_HINT.search(val)]
        # 专用密码列：整列收
        for col in sorted(pw_cols):
            for cells in rows[1:]:
                pw = _clean_pw(cells.get(col, ""))
                if pw:
                    out.append(pw)
        # 自由文本列：抓内嵌口令（注释/标题/内容文本等）
        for cells in rows[1:]:
            for col, text in cells.items():
                if col in pw_cols:
                    continue
                if "密码" not in text and not _HEADER_HINT.search(text):
                    continue
                for m in _EMBEDDED_HINT.finditer(text):
                    pw = _clean_pw(m.group(1))
                    if pw and len(pw) <= 60:
                        out.append(pw)
    return out


def _read_source(base: Path, src: dict) -> list[str]:
    path = _resolve(base, src.get("path", ""))
    kind = src.get("kind")
    if kind == "text":
        return _read_text_source(path)
    if kind == "json_pw":
        return _read_json_pw(path)
    if kind == "json_key":
        return _read_json_key(path, str(src.get("key", "")))
    if kind == "json_values":
        return _read_json_values(path)
    if kind == "json_strings":
        return _read_json_strings(path)
    if kind == "json_field":
        return _read_json_field(path, str(src.get("field", "")))
    if kind == "json_nested_hits":
        return _read_nested_hits(path)
    if kind == "json_pairs_first":
        return _read_pairs_first(path)
    if kind == "pdf_table":
        return _read_pdf_table(path)
    if kind == "xlsx":
        return _read_xlsx(path)
    return []


def _load_manifest(base: Path) -> dict:
    p = _resolve(base, MANIFEST_REL)
    if p.exists():
        try:
            data = json.loads(_read_text(p))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
    data = json.loads(json.dumps(DEFAULT_MANIFEST, ensure_ascii=False))
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
    except OSError:
        pass
    return data


def _is_noise_pw(s: str) -> bool:
    """明显不是密码的说明性文字 / URL 碎片，别混进总本。"""
    if not s or any(ch.isspace() for ch in s):
        return True
    low = s.lower()
    return (s.startswith(("·", "#", "//")) or "http" in low
            or "://" in low or low.startswith("sheet"))


def _dedup(seq) -> list[str]:
    seen = set()
    out = []
    for v in seq:
        pw = _clean_pw(v)
        if pw and not _is_noise_pw(pw) and pw not in seen:
            seen.add(pw)
            out.append(pw)
    return out


def _atomic_write(path: Path, text: str) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{threading.get_ident()}.tmp")
        tmp.write_text(text, encoding="utf-8", newline="\n")
        tmp.replace(path)
        return True
    except OSError:
        return False


def sync_master(base: Path, quiet: bool = False, force: bool = False) -> dict:
    """把清单里的来源汇总成总密码本 + 命中本。返回统计（不抛异常）。"""
    base = Path(base).resolve()
    manifest = _load_manifest(base)
    pdir = base / "passwords"
    master = pdir / MASTER_NAME
    hits_file = pdir / HITS_NAME

    candidates: list[str] = []
    sources_detail = []
    for src in sorted(manifest.get("candidate_sources", []),
                      key=lambda s: (int(s.get("priority", 999)), str(s.get("path", "")))):
        vals = _read_source(base, src)
        candidates.extend(vals)
        sources_detail.append({"key": src.get("key"), "kind": src.get("kind"),
                               "path": src.get("path"), "count": len(vals)})
    for src in manifest.get("generic_dicts", []):
        if src.get("enabled"):
            vals = _read_text_source(_resolve(base, src.get("path", "")))
            candidates.extend(vals)
            sources_detail.append({"key": src.get("key"), "kind": "generic_dict",
                                   "path": src.get("path"), "count": len(vals)})
    # 高命中本必须排在最前面（跑批时先试它）。清单里没配 / 换了文件名也要认。
    hotp = hot_path(base)
    covered = {str(_resolve(base, s.get("path", "")))
               for s in manifest.get("candidate_sources", [])}
    if hotp.exists() and str(hotp) not in covered:
        vals = _read_text_source(hotp)
        candidates = list(vals) + candidates
        sources_detail.insert(0, {"key": "<已脱敏>", "kind": "text",
                                  "path": str(hotp), "count": len(vals)})
    candidates = _dedup(candidates)

    # 命中顺序：现有命中本（最新在最上）保持不动，再并入各处缓存命中。
    hits: list[str] = []
    hits_detail = []
    for src in manifest.get("hit_sources", []):
        vals = _read_source(base, src)
        hits.extend(vals)
        hits_detail.append({"key": src.get("key"), "path": src.get("path"),
                            "count": len(vals)})
    hits = _dedup(hits)

    master_text = (
        "# 总密码本（自动汇总，勿手改；下次同步会按清单覆盖）\n"
        "# 候选密码全集。跑批时先试「高命中密码本」，再试这里的其余条目。\n"
        "# 运行时新命中先进 99_命中回灌.txt；一轮跑完由 finalize_round 提升进\n"
        "# 高命中本，并随下次同步进入本文件 —— 所以这里始终是全集。\n"
        f"# 共 {len(candidates)} 条；来源与数量见 cache/master_vault_state.json\n"
        + "\n".join(candidates) + "\n"
    )
    hits_text = (
        "# 统一命中本（最新在最上面；新命中由程序自动插到第一行）\n"
        "# 命中走独立优先段，不进总密码本的候选下标。\n"
        + "\n".join(hits) + "\n"
    )

    written = []
    with _file_lock(master) as lock_master:
        if lock_master and (force or not master.exists() or
                            _read_text(master) != master_text):
            if _atomic_write(master, master_text):
                written.append(MASTER_NAME)
    with _file_lock(hits_file) as lock_hits:
        if lock_hits and (force or not hits_file.exists() or
                          _read_text(hits_file) != hits_text):
            if _atomic_write(hits_file, hits_text):
                written.append(HITS_NAME)

    state = {
        "synced_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "candidates": len(candidates),
        "hits": len(hits),
        "written": written,
        "candidate_sources": sources_detail,
        "hit_sources": hits_detail,
    }
    try:
        st = _resolve(base, STATE_REL)
        st.parent.mkdir(parents=True, exist_ok=True)
        st.write_text(json.dumps(state, ensure_ascii=False, indent=1), "utf-8")
    except OSError:
        pass

    if not quiet:
        print(f"[密码本] 候选 {len(candidates)} 条 / 命中 {len(hits)} 条"
              + (f"，更新 {', '.join(written)}" if written else "，无变化"))
    return state


def hot_path(base: Path) -> Path:
    """高命中本的位置：优先无日期后缀的标准名，否则取现存的第一个，都没有就新建。"""
    pdir = Path(base) / "passwords"
    try:
        cands = sorted(p for p in pdir.glob(HOT_GLOB) if p.is_file())
    except OSError:
        cands = []
    for p in cands:
        if p.stem == Path(HOT_NAME).stem:
            return p
    return cands[0] if cands else pdir / HOT_NAME


def finalize_round(base: Path, vault=None, quiet: bool = False) -> dict:
    """一轮跑批结束后的收尾（用户第 4 条：下次重跑是新的轮回）。

    做两件事，都幂等：
      1) 把「命中本（含历史 pwcache）」里高命中本还没有的密码，插到高命中本最上面；
      2) 重新同步总密码本 —— 高命中本是候选来源的第一位，所以新命中同时进入
         总密码本（全集），下次跑批：先高命中，再总本其余。
    不抛异常：收尾失败绝不能影响已经解出来的成果。
    """
    base = Path(base).resolve()
    pdir = base / "passwords"
    promoted: list[str] = []
    try:
        if vault is None:
            vault = Vault(base / "cache", hits_file=pdir / HITS_NAME,
                          hot_file=hot_path(base))
        elif getattr(vault, "hot_file", None) is None:
            vault.hot_file = hot_path(base)
        promoted = vault.promote_hits_to_hot()
    except Exception as exc:                      # noqa: BLE001
        if not quiet:
            print(f"[密码本] 高命中本收尾跳过: {exc}")
    try:
        state = sync_master(base, quiet=True)
    except Exception as exc:                      # noqa: BLE001
        if not quiet:
            print(f"[密码本] 总本同步跳过: {exc}")
        state = {"candidates": 0, "hits": 0, "written": []}
    out = {"promoted": promoted,
           "candidates": state.get("candidates", 0),
           "hits": state.get("hits", 0),
           "written": state.get("written", [])}
    if not quiet:
        if promoted:
            print(f"[密码本] 新命中 {len(promoted)} 条已并入高命中本："
                  + "、".join(promoted[:6]) + (" …" if len(promoted) > 6 else ""))
        print(f"[密码本] 高命中 {len(getattr(vault, 'hot', []) or [])} 条 / "
              f"总本 {out['candidates']} 条 / 命中 {out['hits']} 条")
    return out


if __name__ == "__main__":
    import sys
    root = Path(__file__).resolve().parent.parent
    s = sync_master(root, quiet=False, force="--force" in sys.argv)
    print(json.dumps({"candidates": s["candidates"], "hits": s["hits"],
                      "written": s["written"]}, ensure_ascii=False))