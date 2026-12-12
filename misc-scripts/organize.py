# -*- coding: utf-8 -*-
"""
一键整理归档程序 (link-organizer)
=================================
把若干 .docx / .txt / .md 文档里的资源链接、解压码、BT-Tracker、中文注释、大小、
「删/掉」已删除标记等，统一扫描、跨文件去重、合并历史数据，并生成：
  - 链接去重与密码库.xlsx  (多工作表归档)
  - BT-Tracker清单.txt      (每行一个，可直接粘进 BT 客户端)

设计目标：
  - 增量合并：已处理过的文件不会重复计数；新加的文件只追加增量。
  - 非常规字解压码：支持 解压码 / 解压🐴 / 解鸭码 / 解鸭🐴 / 提取码 / 密码 / 访问码 / 米玛
    等变体（含 emoji 标记），密码值支持中英文/数字混合。
  - 一键运行：把新文件丢进 INBOX 目录，双击「运行.bat」即可；也可 `python organize.py 文件1 文件2 ...` 指定。

所有处理仅做本地技术整理，不对内容做任何合规评判，成果不外传。
"""

import os, re, sys, json, glob, zipfile
from collections import Counter, OrderedDict, defaultdict

# ============================ 配置 ============================
BASE = os.path.dirname(os.path.abspath(__file__))
STORE_DIR = os.path.join(BASE, "store")
STORE = os.path.join(STORE_DIR, "data.json")
# 无参数运行时扫描的“投放箱”：把新文件放这里即可增量整理
INBOX = r"D:\WorkBuddy\inbox"
# 最终成果归档目录
ARCHIVE = r"E:\WorkBuddy\archive\deliverables\整合文档去重链接并提取解压码成密码库"
OUT_XLSX = os.path.join(ARCHIVE, "链接去重与密码库.xlsx")
OUT_TXT = os.path.join(ARCHIVE, "BT-Tracker清单.txt")

PAN_HOSTS = ("pan.quark.cn", "pan.baidu.com", "pan.xunlei.com", "drive.uc.cn",
             "mypikpak.com", "aliyundrive.com", "quark.cn", "xunlei.com", "uc.cn", "pikpak")

# ============================ 文本读取 ============================
def read_text(path):
    """通用文本读取：自动探测编码（utf-8 / gbk 等）。"""
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk", "latin1"):
        try:
            return raw.decode(enc)
        except Exception:
            pass
    return raw.decode("utf-8", "ignore")

def read_docx_text(path):
    """读取 docx，返回与旧流程一致的分段纯文本（每段一行，HYPERLINK 字段内联保留）。"""
    try:
        with zipfile.ZipFile(path) as z:
            xml = z.read("word/document.xml").decode("utf-8", "ignore")
        txt = re.sub(r"<w:p[ >]", "\n", xml)
        txt = re.sub(r"<w:br[^>]*>", "\n", txt)
        txt = re.sub(r"<[^>]+>", "", txt)
        txt = (txt.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
                   .replace("&quot;", '"').replace("&apos;", "'"))
        return txt
    except Exception as e:
        print(f"  [docx] 读取失败 {path}: {e}")
        return ""

def _cell_str(v):
    """单元格值统一转字符串（整数型浮点去掉 .0）。"""
    if v is None:
        return ""
    if isinstance(v, float) and v == int(v):
        return str(int(v))
    return str(v).strip()


def read_sheet_text(path):
    """.xls / .xlsx 读取：按 sheet 打归属标签输出纯文本。
    - 单列 sheet：sheet 名做标签
    - 多列 sheet：每列首行（人名/系列名）做标签，避免多列内容串味
    - 标签行紧贴每条链接上方，保证注释能正确关联
    """
    ext = os.path.splitext(path)[1].lower()
    sheets = []
    try:
        if ext == ".xls":
            import xlrd
            book = xlrd.open_workbook(path)
            for sh in book.sheets():
                rows = [[sh.cell_value(r, c) for c in range(sh.ncols)] for r in range(sh.nrows)]
                sheets.append((sh.name, rows))
        else:
            import openpyxl
            wb = openpyxl.load_workbook(path, data_only=True)
            for ws in wb.worksheets:
                rows = [list(r) for r in ws.iter_rows(values_only=True)]
                sheets.append((ws.title, rows))
    except Exception as e:
        print(f"  [excel] 读取失败 {path}: {e}")
        return ""

    lines = []
    for name, rows in sheets:
        if not rows:
            continue
        ncols = max(len(r) for r in rows) if rows else 1
        if ncols <= 1:
            label = f"【{name}】"
            for r in rows:
                v = _cell_str(r[0] if r else "")
                if not v:
                    continue
                if v.lower().startswith(("magnet:", "http://", "https://", "udp://", "ws://", "wss://")):
                    lines.append(label)
                lines.append(v)
        else:
            for c in range(ncols):
                head = _cell_str(rows[0][c]) if rows[0] else ""
                label = f"【{name}-{head}】" if head else f"【{name}-列{c + 1}】"
                for r in rows[1:]:
                    if c >= len(r):
                        continue
                    v = _cell_str(r[c])
                    if not v:
                        continue
                    if v.lower().startswith(("magnet:", "http://", "https://", "udp://", "ws://", "wss://")):
                        lines.append(label)
                    lines.append(v)
        lines.append("")
    return "\n".join(lines)


def load_file(path):
    """按扩展名分派，返回 (text, is_docx)。"""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".docx":
        return read_docx_text(path), True
    if ext in (".xls", ".xlsx"):
        return read_sheet_text(path), False
    return read_text(path), False

# ============================ 正则 ============================
http_re = re.compile(r'https?://[^\s"\'<>）)】\]]+')
magnet_re = re.compile(r'magnet:\?xt=urn:btih:[A-Za-z0-9]+')
quark_short_re = re.compile(r'/~[A-Za-z0-9]+~/?')
# BT-Tracker（含 udp/ws/wss 协议，独立 announce 地址）
# 注意：中间段排除 & ，以免磁链内嵌的复合串 udp://A:6969&tr=udp://B:6969/announce 被误吞成一个 tracker
tracker_re = re.compile(r'(?:udp|wss?)://[^\s"\'<>&）)】\]]+/announce[a-z0-9./?=_-]*')
hyperlink_re = re.compile(r'HYPERLINK\s+"([^"]+)"')

# ---- 解压码 / 提取码 / 访问码（支持非常规字标记，如 解鸭🐴）----
# 密码值字符集：排除空白、中英文标点、全角冒号/句号、URL 结构符等
# 注意：不要把 "http" 拆成字母放进排除集（h/t/p 会变成被排除的单字母，导致密码被截断）；
#       真正的 URL 由 clean_pw 的 "http" in pw 判断拦截。
_pw_class = r'[^\s，。、）)/:.：．　\u3000\u201c\u201d\uff1f\uff01\uff0c\uff08\uff09]{1,30}'
# 标准标记（值通常为英文/数字）
_pw_marker_std = r'解(?:压|鸭)密?[码马🐴]?|提取[码🐴]?|密码|访问码|米玛'
pw_pat_colon = re.compile(r'(?:' + _pw_marker_std + r')[:：]\s*(' + _pw_class + r')')
pw_pat_alnum = re.compile(r'(?:' + _pw_marker_std + r')\s*([A-Za-z0-9]{1,30})')
# 非常规字标记（emoji 🐴 结尾）：允许中文/混合密码值（如 解鸭🐴唯ai雪莉酒）
_pw_marker_emoji = r'解[压鸭]?🐴|提取🐴|密🐴'
pw_pat_cjk = re.compile(r'(?:' + _pw_marker_emoji + r')\s*([一-鿿A-Za-z0-9_]{1,12})')

# 下载状态标记（已/yi 等明确已下载写法；✔✓ 不算）
marker_re = re.compile(r'(已下[载过]?|已存[过]?|已收[过]?|下载过|存过|\(已\)|（已）|【已】|\byi\b)', re.IGNORECASE)

# ============================ 工具 ============================
# openpyxl / XML 不允许的控制字符（\x00-\x08 \x0b \x0c \x0e-\x1f），写入前必须剥离
_ILLEGAL_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')

# 内容分类关键词（无码系）：无码/無码/无モザイク、无修正/無修正、去码/去モザイク
def link_tags(ctx):
    """根据上下文文本返回该链接的内容分类标签（无码系）。"""
    tags = []
    if re.search(r'无码|無码|无モザイク', ctx):
        tags.append("无码")
    if re.search(r'无修正|無修正', ctx):
        tags.append("无修正")
    if re.search(r'去码|去モザイク', ctx):
        tags.append("去码")
    return tags

def normalize_key(url):
    u = url.strip().rstrip('#').rstrip('/').rstrip('#')
    if u.lower().startswith("magnet:"):
        key = u.lower()
        m = re.search(r'btih:([A-Za-z0-9]+)', key)
        if m:
            key = re.sub(r'btih:[A-Za-z0-9]+', 'btih:' + m.group(1).upper(), key)
        return key
    return u.lower().rstrip('/').rstrip('.')

def classify(url):
    u = url.lower()
    if u.startswith("magnet:"):
        return "磁力链接"
    if u.startswith(("udp:", "ws:", "wss:")) or "/announce" in u:
        return "BT-Tracker"
    m = re.search(r'https?://([^/]+)/?', u)
    host = m.group(1) if m else ""
    if any(h in host for h in PAN_HOSTS):
        return "网盘"
    return "网页/资源站"

def clean_pw(pw, kw):
    if not pw:
        return None, None
    if "http" in pw or "https" in pw or "//" in pw or "/" in pw or ":" in pw:
        return None, None
    if any(ord(c) > 0xFFFF for c in pw):   # 非 BMP emoji（如 🚪）视为噪声
        return None, None
    if len(pw) > 30:
        return None, None
    # 噪声过滤：明显的非密码词、内嵌标点、过长的纯中文（多为句子片段）
    if pw in ("传送", "无需", "无", "同上", "见下方", "见上"):
        return None, None
    if any(ch in "，。、；：？！" for ch in pw):
        return None, None
    if re.search(r'[一-鿿]', pw) and len(pw) > 12:
        return None, None
    ptype = "网盘提取码" if ("提取" in kw or "访问" in kw) else "解压密码"
    return pw, ptype

# ============================ 单文件提取 ============================
def extract_file(text, src, is_docx):
    """提取单个文件的内容，返回本文件的局部结果（用于增量合并）。"""
    res = {
        "links": OrderedDict(),   # key -> {url,type,count,pwd,jieya,src}
        "pw": Counter(),          # (pw,type) -> count
        "pw_src": defaultdict(set),
        "deleted": [],            # 本文件发现的 删/掉 btih 残片
        "notes": {},              # key -> note
        "sizes": {},              # key -> size
        "downloaded": set(),      # 标记为本文件已下载的 link key
        "nonlinks": [],           # 非链接信息性文本（资源说明/群聊对话/裸域名等）
    }

    def add_link_local(url, jieya=None, ctx_tags=None):
        url = url.strip()
        if not url:
            return
        # 拆分磁链风格复合 tracker：http(s)://host/announce&tr=udp://...&tr=http://...
        # 这种串是被 http_re 整体捕获的，需切成独立的 announce 地址，否则无法单独粘进客户端
        if "/announce" in url and "&tr=" in url:
            for part in url.split("&tr="):
                if part:
                    add_link_local(part, jieya, ctx_tags)
            return
        if is_docx and url.lower().startswith("magnet:"):
            pass
        key = normalize_key(url)
        if key not in res["links"]:
            rec = {"url": url, "type": classify(url), "count": 0,
                   "pwd": "", "jieya": "", "src": src, "tags": []}
            res["links"][key] = rec
        r = res["links"][key]
        r["count"] += 1
        if ctx_tags:
            for t in ctx_tags:
                if t not in r["tags"]:
                    r["tags"].append(t)
        m = re.search(r'[?&#]pwd=([A-Za-z0-9]+)', url)
        if m and not r["pwd"]:
            r["pwd"] = m.group(1)
            res["pw"][(m.group(1), "网盘访问码")] += 1
            res["pw_src"][(m.group(1), "网盘访问码")].add(src)
        if jieya and not r["jieya"]:
            r["jieya"] = jieya

    def add_pw_local(pw, ptype):
        if not pw:
            return
        res["pw"][(pw, ptype)] += 1
        res["pw_src"][(pw, ptype)].add(src)

    # ---- 逐行：密码追踪 + 链接提取 + jieya 关联 ----
    last = [None]  # (value, ln)
    # 剥离非法控制字符，避免后续写入 xlsx 时报 IllegalCharacterError
    lines = [_ILLEGAL_RE.sub("", ln) for ln in text.splitlines()]

    # 计算某行链接的上下文标签（取前 2 行 + 当前行，识别「无码/无修正/去码」分类）
    def ctx_tags(ln0):
        lo = max(0, ln0 - 3)
        ctx = " ".join(lines[lo:ln0]) + " " + lines[ln0 - 1]
        return link_tags(ctx)
    for ln, line in enumerate(lines, 1):
        for m in pw_pat_colon.finditer(line):
            pw, pt = clean_pw(m.group(1), m.group(0))
            if pw:
                add_pw_local(pw, pt); last[0] = (pw, ln)
        for m in pw_pat_alnum.finditer(line):
            pw, pt = clean_pw(m.group(1), m.group(0))
            if pw:
                add_pw_local(pw, pt); last[0] = (pw, ln)
        for m in pw_pat_cjk.finditer(line):
            pw, pt = clean_pw(m.group(1), m.group(0))
            if pw:
                add_pw_local(pw, pt); last[0] = (pw, ln)
        jieya = last[0][0] if (last[0] and ln - last[0][1] <= 3) else None
        ct = ctx_tags(ln)
        if is_docx:
            for u in hyperlink_re.finditer(line):
                add_link_local(u.group(1), jieya, ct)
            for u in tracker_re.finditer(line):
                add_link_local(u.group(0), jieya, ct)
        else:
            for m in http_re.finditer(line):
                add_link_local(m.group(0), jieya, ct)
            for m in magnet_re.finditer(line):
                add_link_local(m.group(0), jieya, ct)
            for m in quark_short_re.finditer(line):
                add_link_local("夸克短码:" + m.group(0), jieya, ct)
            for u in tracker_re.finditer(line):
                add_link_local(u.group(0), jieya, ct)

    # ---- 下载标记（已/yi）----
    for ln, line in enumerate(lines, 1):
        if marker_re.search(line):
            for key, r in res["links"].items():
                if r["url"] in line:
                    res["downloaded"].add(key)

    # ---- 已删除 btih 残片（删/掉 插在哈希中间）----
    hexrun = re.compile(r'[0-9a-fA-F]+')
    for i, line in enumerate(lines, 1):
        if "删" in line or "掉" in line or "删除" in line:
            h = "".join(hexrun.findall(line))
            if len(h) >= 20:
                res["deleted"].append({
                    "raw_fragment": line.strip(),
                    "recovered_hash": h,
                    "recovered_magnet": "magnet:?xt=urn:btih:" + h,
                    "hash_len": len(h),
                    "line": i,
                    "src": src,
                })

    # ---- 中文注释 / 标题 + 大小，关联到本文件的链接 ----
    title_lines = [(i, lines[i-1].strip()) for i in range(1, len(lines)+1)
                   if is_title(lines[i-1].strip())]
    for i, line in enumerate(lines, 1):
        found = []
        if is_docx:
            for m in hyperlink_re.finditer(line):
                found.append(m.group(1))
        else:
            for m in magnet_re.finditer(line):
                found.append(m.group(0))
            for m in http_re.finditer(line):
                found.append(m.group(0))
        if not found:
            continue
        notes = [t for (ln, t) in title_lines if i-2 <= ln <= i-1]
        note = " ".join(notes)
        size = ""
        for j in range(i+1, min(i+3, len(lines)+1)):
            if is_size(lines[j-1].strip()):
                size = lines[j-1].strip(); break
        for u in found:
            key = normalize_key(u)
            if note and key not in res["notes"]:
                res["notes"][key] = note
            if size and key not in res["sizes"]:
                res["sizes"][key] = size

    # 已删除残片的注释（结构：哈希行 → 注释行 → 下一哈希行）
    frag_positions = []
    for d in res["deleted"]:
        for i, line in enumerate(lines, 1):
            if d["raw_fragment"] in line:
                frag_positions.append((i, d["recovered_hash"]))
    delnotes = res.setdefault("_delnotes", {})
    for (ln, t) in title_lines:
        if not t:
            continue
        best = None; bestdist = 99
        for (fl, h) in frag_positions:
            dist = abs(ln - fl)
            if dist <= 2:
                if best is None or dist < bestdist or (dist == bestdist and fl < best[0]):
                    best = (fl, h); bestdist = dist
        if best:
            h = best[1]
            if h in delnotes:
                delnotes[h] = delnotes[h] + " " + t
            else:
                delnotes[h] = t

    # ---- 非链接信息性文本（资源说明/群聊对话/裸域名等），去重进表 ----
    res["nonlinks"] = collect_nonlinks(lines)

    return res

# ============================ 注释/大小 辅助判定 ============================
def is_size(s):
    s = s.strip()
    if not s:
        return False
    return bool(re.match(r'^[\d.]+[GTKM]?B?$', s, re.I)) and len(s) <= 12

def is_title(s):
    if not s:
        return False
    low = s.lower()
    if any(k in low for k in ("http", "magnet:", "ftp", "://")):
        return False
    if "pan." in low or "www." in low:
        return False
    if is_size(s):
        return False
    runs = re.findall(r'[0-9a-fA-F]+', s)
    if runs and "".join(runs) == s.replace(" ", ""):
        return False
    if not re.search(r'[一-鿿]', s):
        return False
    if any(b in s for b in "【】（）()"):
        return True
    if len(re.findall(r'[一-鿿]', s)) >= 6:
        return True
    return False

# ============================ 非链接内容收集 ============================
_nl_url = re.compile(r'(https?://|magnet:|udp://|wss?://|/~[A-Za-z0-9]+~|HYPERLINK\s+")', re.I)
_nl_pw = re.compile(r'(解(?:压|鸭)密?[码马🐴]?|提取[码🐴]?|密码|访问码|米玛)')
# QQ 群聊导出的元数据行：如 「【群主】昵称(123) 2025/10/11 9:47:06」或「【潜水】昵称(123) 15:14:06」
_nl_meta = re.compile(r'^【[^】]{1,20}】[^\(]*\(\d+\)\s*(?:\d{4}/\d{1,2}/\d{1,2}\s*)?\d{1,2}:\d{2}')

def norm_nonlink(s):
    """归一化非链接文本用于去重：压缩空白，保留中文/大小写语义。"""
    s = s.strip().replace("　", " ").replace("\u3000", " ")
    s = re.sub(r'\s+', ' ', s)
    return s

def collect_nonlinks(lines):
    """收集无法归为链接/密码/Tracker 的信息性文本（资源说明、群聊资源对话、裸域名等）。"""
    out = []
    for line in lines:
        s = line.strip()
        if len(s) < 4:
            continue
        if _nl_url.search(s):
            continue
        if _nl_pw.search(s):
            continue
        if _nl_meta.match(s):
            continue
        cjk = len(re.findall(r'[一-鿿]', s))
        has_en = bool(re.search(r'[A-Za-z]{2,}', s))
        # 信息量判定：含足够中文 / 含【】 / 含裸域名 www. / 含英文词
        if not (cjk >= 4 or ('【' in s) or ('www.' in s.lower()) or has_en):
            continue
        if not re.search(r'[一-鿿A-Za-z0-9]', s):   # 至少含一个有效字符
            continue
        # 排除纯 btih 哈希（磁链片段，不是说明文字）
        if re.fullmatch(r'[0-9a-fA-F]{16,}', s.replace(" ", "")):
            continue
        # 排除表情刷屏（含 ≥2 个 emoji 且有效中文偏少，属于无意义刷屏）
        emoji_n = sum(1 for ch in s if ord(ch) > 0xFFFF)
        if emoji_n >= 2 and cjk < 12:
            continue
        out.append(s)
    return out

# ============================ 存储 / 合并 ============================
def load_store():
    if os.path.exists(STORE):
        try:
            return json.load(open(STORE, encoding="utf-8"))
        except Exception:
            pass
    return {"version": 2, "processed_files": [], "links": [], "passwords": [], "deleted": [], "nonlinks": []}

def save_store(store):
    os.makedirs(STORE_DIR, exist_ok=True)
    json.dump(store, open(STORE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

def merge_file_result(store, fres, src_path):
    S = {normalize_key(l["url"]): l for l in store["links"]}
    # ---- 链接合并 ----
    for key, r in fres["links"].items():
        if key in S:
            cur = S[key]
            cur["count"] += r["count"]
            if r["src"] not in cur["src"]:
                cur["src"].append(r["src"])
            if r["pwd"] and not cur["pwd"]:
                cur["pwd"] = r["pwd"]
            if r["jieya"] and not cur["jieya"]:
                cur["jieya"] = r["jieya"]
            for t in r.get("tags", []):
                cur.setdefault("tags", [])
                if t not in cur["tags"]:
                    cur["tags"].append(t)
        else:
            S[key] = {"url": r["url"], "type": r["type"], "pwd": r["pwd"],
                      "jieya": r["jieya"], "src": [r["src"]], "count": r["count"],
                      "tags": list(r.get("tags", [])),
                      "downloaded": False, "note": "", "size": "", "status": "正常"}
    # 注释/大小合并（只补空）
    for key, note in fres["notes"].items():
        if key in S and not S[key]["note"]:
            S[key]["note"] = note
    for key, size in fres["sizes"].items():
        if key in S and not S[key]["size"]:
            S[key]["size"] = size
    # 已下载标记
    for key in fres["downloaded"]:
        if key in S:
            S[key]["downloaded"] = True
    # ---- 父链接去重（截断的半截显示文本 -> 完整带参链接）----
    keys = list(S.keys())
    for k in keys:
        rec = S[k]
        if rec["type"] in ("网页/资源站", "网盘") and "?" not in rec["url"]:
            parent = None
            for k2 in S:
                if k2 != k and k2.startswith(k) and "?" in S[k2]["url"]:
                    parent = k2; break
            if parent:
                p = S[parent]
                p["src"] = list(dict.fromkeys(p["src"] + rec["src"]))
                p["count"] += rec["count"]
                if rec["jieya"] and not p["jieya"]: p["jieya"] = rec["jieya"]
                if rec["note"] and not p["note"]: p["note"] = rec["note"]
                if rec["size"] and not p["size"]: p["size"] = rec["size"]
                if rec["pwd"] and not p["pwd"]: p["pwd"] = rec["pwd"]
                if rec["downloaded"]: p["downloaded"] = True
                del S[k]
    store["links"] = list(S.values())

    # ---- 密码合并 ----
    P = {(p["pw"], p["type"]): {"count": p["count"], "src": list(p["src"])}
         for p in store["passwords"]}
    for (pw, ptype), n in fres["pw"].items():
        if (pw, ptype) in P:
            P[(pw, ptype)]["count"] += n
            for s in fres["pw_src"][(pw, ptype)]:
                if s not in P[(pw, ptype)]["src"]:
                    P[(pw, ptype)]["src"].append(s)
        else:
            P[(pw, ptype)] = {"count": n, "src": list(fres["pw_src"][(pw, ptype)])}
    store["passwords"] = [{"pw": pw, "type": t, "count": v["count"], "src": v["src"]}
                          for (pw, t), v in P.items()]

    # ---- 已删除合并 ----
    D = {d["recovered_hash"].lower(): d for d in store["deleted"]}
    for d in fres["deleted"]:
        k = d["recovered_hash"].lower()
        if k in D:
            if d["src"] not in D[k]["src"]:
                D[k]["src"].append(d["src"])
        else:
            D[k] = {"raw_fragment": d["raw_fragment"], "recovered_hash": d["recovered_hash"],
                    "recovered_magnet": d["recovered_magnet"], "hash_len": d["hash_len"],
                    "src": [d["src"]], "line": d["line"], "note": ""}
    # 注释
    for h, note in fres.get("_delnotes", {}).items():
        if h.lower() in D and not D[h.lower()]["note"]:
            D[h.lower()]["note"] = note
    store["deleted"] = list(D.values())

    # ---- 非链接内容合并 ----
    store.setdefault("nonlinks", [])
    src_name = os.path.basename(src_path)
    N = {norm_nonlink(x["text"]): x for x in store["nonlinks"]}
    for t in fres.get("nonlinks", []):
        k = norm_nonlink(t)
        if k in N:
            N[k]["count"] += 1
            if src_name not in N[k]["src"]:
                N[k]["src"].append(src_name)
        else:
            N[k] = {"text": t, "count": 1, "src": [src_name]}
    store["nonlinks"] = list(N.values())

    # 记录已处理文件
    ap = os.path.abspath(src_path)
    if ap not in store["processed_files"]:
        store["processed_files"].append(ap)

def merge_tags(store, fres, src_path=None):
    """仅合并「内容分类标签」到已有链接（按归一化 URL 匹配），不改动链接/密码/计数。
    用于在不重扫全量(--reset) 的前提下，为既有总表补充无码系等分类标签。"""
    S = {normalize_key(l["url"]): l for l in store["links"]}
    n = 0
    for key, r in fres["links"].items():
        tags = r.get("tags", [])
        if not tags:
            continue
        if key in S:
            cur = S[key]
            cur.setdefault("tags", [])
            for t in tags:
                if t not in cur["tags"]:
                    cur["tags"].append(t); n += 1
    return n

def enrich_from_notes(store):
    """对已有链接，根据其「注释/标题」字段补打无码系标签（覆盖无法重扫源文件的链接）。"""
    n = 0
    for l in store["links"]:
        note = l.get("note", "") or ""
        if not note:
            continue
        for t in link_tags(note):
            l.setdefault("tags", [])
            if t not in l["tags"]:
                l["tags"].append(t); n += 1
    return n

# ============================ 输出 ============================
def build_outputs(store):
    import urllib.parse as up
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    links = store["links"]; pwds = store["passwords"]; deleted = store["deleted"]
    type_counter = Counter(l["type"] for l in links)
    src_counter = Counter()
    for l in links:
        for s in l["src"]:
            src_counter[s] += 1
    marked = sum(1 for l in links if l.get("downloaded"))
    del_count = len(deleted)
    censored_links = [l for l in links if l.get("tags")]

    os.makedirs(ARCHIVE, exist_ok=True)

    # -------- XLSX --------
    HEAD_FILL = PatternFill("solid", fgColor="305496")
    HEAD_FONT = Font(bold=True, color="FFFFFF", size=11)
    TITLE_FONT = Font(bold=True, size=14, color="1F3864")
    SUB_FONT = Font(bold=True, size=11, color="305496")
    WRAP = Alignment(wrap_text=True, vertical="top")
    CENTER = Alignment(horizontal="center", vertical="center")
    THIN = Side(style="thin", color="BFBFBF")
    BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
    TYPE_ORDER = {"网盘": 0, "磁力链接": 1, "网页/资源站": 2, "BT-Tracker": 3}
    PW_TYPE_ORDER = {"解压密码": 0, "网盘提取码": 1, "网盘访问码": 2}

    def style_header(ws, row, ncols):
        for c in range(1, ncols+1):
            cell = ws.cell(row=row, column=c)
            cell.fill = HEAD_FILL; cell.font = HEAD_FONT
            cell.alignment = CENTER; cell.border = BORDER

    wb = Workbook()
    # Sheet 1 说明
    ws = wb.active; ws.title = "说明"
    ws.column_dimensions["A"].width = 22; ws.column_dimensions["B"].width = 100
    rows = [
        ("链接去重与密码库整合报告", ""),
        ("生成时间", __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M")),
        ("来源文档", "；".join(sorted(src_counter.keys()))),
        ("", ""),
        ("处理说明", "仅做技术处理：跨文件整合、链接去重、提取解压码/访问码、按类型与下载状态分类。不对内容做任何合规校验。"),
        ("铁律", "本表为个人数据存档，严禁对外传播。"),
        ("", ""),
        ("去重后唯一链接总数", len(links)),
        ("  · 网盘", type_counter.get("网盘", 0)),
        ("  · 磁力链接", type_counter.get("磁力链接", 0)),
        ("  · 网页/资源站", type_counter.get("网页/资源站", 0)),
        ("  · BT-Tracker", f"{type_counter.get('BT-Tracker', 0)}（含 udp:// 协议，已单独列入「BT-Tracker清单」表）"),
        ("各来源去重后链接数", "；".join(f"{k}:{v}" for k, v in src_counter.items())),
        ("", ""),
        ("唯一密码总数", len(pwds)),
        ("  · 解压密码", sum(1 for p in pwds if p["type"] == "解压密码")),
        ("  · 网盘提取码", sum(1 for p in pwds if p["type"] == "网盘提取码")),
        ("  · 网盘访问码(分享码)", sum(1 for p in pwds if p["type"] == "网盘访问码")),
        ("", ""),
        ("已下载标记(已/yi)", f"已检测到显式「已/yi」下载标记的链接：{marked} 条"),
        ("「删/掉」已删除标记", f"另有 {del_count} 条以「删/掉」插在 btih 哈希中间的磁链残片，已抽为「已删除」状态（见『已删除清单』表）。"),
        ("重要提示", "若源文档无显式「已/yi」标记（✔仅为「鉴赏✔」装饰），『状态标记』对正常链接统一记为「正常」。"),
        ("", ""),
        ("BT-Tracker清单", "独立工作表，按协议/主机/端口拆分，可直接复制用于 BT 客户端「添加追踪服务器」。"),
        ("Sheet 说明", "『链接总表(去重)』全部去重链接（含「注释/标题」「大小」列与已删除标记，橙色高亮）；『BT-Tracker清单』所有独立 tracker 地址；『常用密码库』所有密码；『已删除清单』btih 残片还原（含注释）；『下载状态分类』按状态汇总；『统计』类型与来源分布。"),
        ("注释/标题列", "链接上方 1~2 行内的中文描述/标题，已尽量只挂到真实存在的链接上；无描述者留空。"),
        ("大小列", "链接下方紧邻的尺寸标注（如 8.6G），仅部分链接带有。"),
        ("", ""),
        ("非链接内容(资源说明)", f"独立工作表，收录文档中无法归为链接/密码/Tracker 的信息性文本（如群聊资源对话、资源站名+裸域名说明、搜图工具名等），跨文件去重后共 {len(store.get('nonlinks', []))} 条。"),
        ("内容分类-无码系", f"新增「分类-无码无修正去码」表：链接注释/标题或邻近文本含「无码/无修正/去码」关键词者归入，便于筛选；当前共 {len(censored_links)} 条。"),
    ]
    r = 1
    for a, b in rows:
        ws.cell(row=r, column=1, value=a); ws.cell(row=r, column=2, value=b)
        if a == "链接去重与密码库整合报告":
            ws.cell(row=r, column=1).font = TITLE_FONT
        elif a.endswith("说明") or a in ("处理说明", "铁律", "重要提示", "已下载标记(已/yi)"):
            ws.cell(row=r, column=1).font = SUB_FONT
        else:
            ws.cell(row=r, column=1).font = Font(bold=True)
        ws.cell(row=r, column=2).alignment = WRAP
        r += 1

    # Sheet 2 链接总表
    ws2 = wb.create_sheet("链接总表(去重)")
    headers = ["序号", "链接", "类型", "注释/标题", "大小", "网盘访问码(pwd)", "关联解压码", "来源文件", "出现次数", "状态标记", "分类标签"]
    ws2.append(headers); style_header(ws2, 1, len(headers))
    def sort_key(item):
        delt = 1 if item.get("status", "正常") == "已删除(删/掉标记)" else 0
        t = TYPE_ORDER.get(item["type"], 9)
        return (delt, t, "+".join(item["src"]), item["url"])
    # 主表 = 正常链接 + 已删除(btih残片) 行（与旧版一致，已删除行橙色高亮）
    deleted_rows = [{
        "url": d["recovered_magnet"], "type": "磁力(btih残片)",
        "note": d.get("note", ""), "size": "", "pwd": "", "jieya": "",
        "src": d["src"], "count": 1, "status": "已删除(删/掉标记)"
    } for d in deleted]
    links_sorted = sorted(list(links) + deleted_rows, key=sort_key)
    for i, rec in enumerate(links_sorted, 1):
        status = "已下载" if rec.get("downloaded") else rec.get("status", "正常")
        rec["status"] = status
        ws2.append([i, rec["url"], rec["type"], rec.get("note", ""), rec.get("size", ""),
                    rec.get("pwd", ""), rec.get("jieya", ""), "+".join(rec["src"]),
                    rec["count"], status, ",".join(rec.get("tags", []))])
    widths = [6, 60, 14, 50, 8, 16, 14, 24, 9, 18, 14]
    for idx, w in enumerate(widths, 1):
        ws2.column_dimensions[get_column_letter(idx)].width = w
    ws2.freeze_panes = "C2"; ws2.auto_filter.ref = f"A1:K{ws2.max_row}"
    DEL_FILL = PatternFill("solid", fgColor="FCE4D6")
    for row in ws2.iter_rows(min_row=2, max_row=ws2.max_row):
        is_del = row[9].value == "已删除(删/掉标记)"
        for c in row:
            c.border = BORDER; c.alignment = WRAP
            if is_del:
                c.fill = DEL_FILL

    # Sheet 3 密码库
    ws3 = wb.create_sheet("常用密码库")
    h3 = ["序号", "密码", "类型", "出现次数", "来源文件", "备注"]
    ws3.append(h3); style_header(ws3, 1, len(h3))
    pwds_sorted = sorted(pwds, key=lambda p: (PW_TYPE_ORDER.get(p["type"], 9), -p["count"]))
    note_map = {"解压密码": "归档用解压/提取密码，优先尝试",
                "网盘提取码": "夸克等网盘分享提取码",
                "网盘访问码": "网盘链接 ?pwd= 分享访问码"}
    for i, p in enumerate(pwds_sorted, 1):
        ws3.append([i, p["pw"], p["type"], p["count"], "+".join(p["src"]), note_map.get(p["type"], "")])
    for idx, w in enumerate([6, 22, 16, 10, 26, 34], 1):
        ws3.column_dimensions[get_column_letter(idx)].width = w
    ws3.freeze_panes = "A2"; ws3.auto_filter.ref = f"A1:F{ws3.max_row}"
    for row in ws3.iter_rows(min_row=2, max_row=ws3.max_row):
        for c in row:
            c.border = BORDER; c.alignment = WRAP

    # Sheet 3.5 已删除清单
    ws_del = wb.create_sheet("已删除清单(删-掉标记)")
    hd = ["序号", "原始残片(含删/掉)", "还原哈希", "重建magnet", "哈希长度", "注释", "来源文件", "行号"]
    ws_del.append(hd); style_header(ws_del, 1, len(hd))
    for i, x in enumerate(sorted(deleted, key=lambda d: d["recovered_hash"].lower()), 1):
        ws_del.append([i, x["raw_fragment"], x["recovered_hash"], x["recovered_magnet"],
                       x["hash_len"], x.get("note", ""), "+".join(x["src"]), x.get("line", "")])
    for idx, w in enumerate([6, 42, 40, 44, 9, 40, 24, 7], 1):
        ws_del.column_dimensions[get_column_letter(idx)].width = w
    ws_del.freeze_panes = "A2"; ws_del.auto_filter.ref = f"A1:H{ws_del.max_row}"
    for row in ws_del.iter_rows(min_row=2, max_row=ws_del.max_row):
        for c in row:
            c.border = BORDER; c.alignment = WRAP

    # Sheet 3.8 BT-Tracker 清单
    ws_tr = wb.create_sheet("BT-Tracker清单")
    htr = ["序号", "完整 Tracker 地址", "协议", "主机", "端口", "来源文件", "出现次数"]
    ws_tr.append(htr); style_header(ws_tr, 1, len(htr))
    trackers = [l for l in links if l["type"] == "BT-Tracker"]
    trackers_sorted = sorted(trackers, key=lambda x: (x["url"].split("://", 1)[0], x["url"]))
    for i, t in enumerate(trackers_sorted, 1):
        u = t["url"]
        try:
            sp = up.urlsplit(u)
            scheme = sp.scheme or ""
            host = sp.hostname or ""
            port = sp.port if sp.port else ""
        except Exception:
            # 兜底：畸形 URL 时手动提取
            scheme = u.split("://", 1)[0] if "://" in u else ""
            m = re.search(r'://([^/:]+)(?::(\d{2,5}))?', u)
            host = m.group(1) if m else ""
            port = m.group(2) if m and m.group(2) else ""
        ws_tr.append([i, u, scheme, host, port, "+".join(t["src"]), t["count"]])
    for idx, w in enumerate([6, 56, 8, 34, 7, 24, 9], 1):
        ws_tr.column_dimensions[get_column_letter(idx)].width = w
    ws_tr.freeze_panes = "A2"; ws_tr.auto_filter.ref = f"A1:G{ws_tr.max_row}"
    for row in ws_tr.iter_rows(min_row=2, max_row=ws_tr.max_row):
        for c in row:
            c.border = BORDER; c.alignment = WRAP

    # Sheet 4 下载状态分类
    ws4 = wb.create_sheet("下载状态分类")
    ws4.append(["下载状态", "链接数量", "说明"]); style_header(ws4, 1, 3)
    ws4.append(["已下载(已/yi标记)", marked, "链接后标注「已」/「yi」等明确已下载记号"])
    ws4.append(["未标记", len(links) - marked, "无显式下载标记（含可能已下载但未见标注者）"])
    ws4.append(["合计", len(links), ""])
    for idx, w in enumerate([22, 12, 60], 1):
        ws4.column_dimensions[get_column_letter(idx)].width = w
    for row in ws4.iter_rows(min_row=2, max_row=ws4.max_row):
        for c in row:
            c.border = BORDER; c.alignment = WRAP

    # Sheet 5 统计
    ws5 = wb.create_sheet("统计")
    ws5.append(["维度", "分类", "数量"]); style_header(ws5, 1, 3)
    for t in ("网盘", "磁力链接", "网页/资源站", "BT-Tracker"):
        ws5.append(["链接类型", t, type_counter.get(t, 0)])
    for t in ("解压密码", "网盘提取码", "网盘访问码"):
        ws5.append(["密码类型", t, sum(1 for p in pwds if p["type"] == t)])
    for s, v in src_counter.items():
        ws5.append(["来源文档", s, v])
    ws5.append(["链接状态", "已删除(删/掉标记)", del_count])
    ws5.append(["非链接内容", "资源说明/文本", len(store.get("nonlinks", []))])
    ws5.append(["内容分类", "无码系(无码/无修正/去码)", len(censored_links)])
    for idx, w in enumerate([12, 18, 10], 1):
        ws5.column_dimensions[get_column_letter(idx)].width = w
    for row in ws5.iter_rows(min_row=2, max_row=ws5.max_row):
        for c in row:
            c.border = BORDER; c.alignment = CENTER

    # Sheet 5.5 无码系分类
    ws_cat = wb.create_sheet("分类-无码无修正去码")
    hcat = ["序号", "链接", "类型", "分类标签", "注释/标题", "来源文件", "状态标记"]
    ws_cat.append(hcat); style_header(ws_cat, 1, len(hcat))
    censored_sorted = sorted(censored_links, key=lambda x: ("+".join(x["src"]), x["url"]))
    for i, l in enumerate(censored_sorted, 1):
        status = "已下载" if l.get("downloaded") else l.get("status", "正常")
        ws_cat.append([i, l["url"], l["type"], ",".join(l.get("tags", [])),
                       l.get("note", ""), "+".join(l["src"]), status])
    for idx, w in enumerate([6, 60, 14, 14, 50, 24, 18], 1):
        ws_cat.column_dimensions[get_column_letter(idx)].width = w
    ws_cat.freeze_panes = "A2"; ws_cat.auto_filter.ref = f"A1:G{ws_cat.max_row}"
    for row in ws_cat.iter_rows(min_row=2, max_row=ws_cat.max_row):
        for c in row:
            c.border = BORDER; c.alignment = WRAP

    # Sheet 6 非链接内容（资源说明/文本）
    nonlinks = store.get("nonlinks", [])
    ws6 = wb.create_sheet("非链接内容(资源说明)")
    h6 = ["序号", "内容文本", "来源文件", "出现次数"]
    ws6.append(h6); style_header(ws6, 1, len(h6))
    nl_sorted = sorted(nonlinks, key=lambda x: ("+".join(x["src"]), x["text"]))
    for i, x in enumerate(nl_sorted, 1):
        ws6.append([i, x["text"], "+".join(x["src"]), x["count"]])
    for idx, w in enumerate([6, 92, 24, 10], 1):
        ws6.column_dimensions[get_column_letter(idx)].width = w
    ws6.freeze_panes = "A2"; ws6.auto_filter.ref = f"A1:D{ws6.max_row}"
    for row in ws6.iter_rows(min_row=2, max_row=ws6.max_row):
        for c in row:
            c.border = BORDER; c.alignment = WRAP

    wb.save(OUT_XLSX)
    print(f"  [xlsx] 已保存: {OUT_XLSX}  (链接 {ws2.max_row-1} 行, 密码 {ws3.max_row-1} 行)")

    # -------- TXT: BT-Tracker 清单（每行一个）--------
    tr_sorted = sorted(set(t["url"] for t in trackers),
                       key=lambda u: (u.split("://", 1)[0], u))
    with open(OUT_TXT, "w", encoding="utf-8") as f:
        f.write("\n".join(tr_sorted) + "\n")
    print(f"  [txt ] 已保存: {OUT_TXT}  (tracker {len(tr_sorted)} 个)")

    # 打印摘要
    print("\n=== 本次成果 ===")
    print(f"  唯一链接总数: {len(links)}  (网盘 {type_counter.get('网盘',0)} / 磁力 {type_counter.get('磁力链接',0)} / 网页 {type_counter.get('网页/资源站',0)} / Tracker {type_counter.get('BT-Tracker',0)})")
    print(f"  唯一密码总数: {len(pwds)}  (解压 {sum(1 for p in pwds if p['type']=='解压密码')} / 提取码 {sum(1 for p in pwds if p['type']=='网盘提取码')} / 访问码 {sum(1 for p in pwds if p['type']=='网盘访问码')})")
    print(f"  已删除(btih残片): {del_count}    已下载标记: {marked}")
    with_note = sum(1 for l in links if l.get("note"))
    with_size = sum(1 for l in links if l.get("size"))
    print(f"  带注释: {with_note}    带大小: {with_size}")
    print(f"  非链接内容(资源说明/文本): {len(store.get('nonlinks', []))}")
    print(f"  内容分类-无码系(无码/无修正/去码): {len(censored_links)}")

# ============================ 主流程 ============================
def main():
    args = sys.argv[1:]
    reset = "--reset" in args
    tags_mode = "--tags" in args
    args = [a for a in args if a not in ("--reset", "--tags")]

    store = load_store()
    if reset:
        print("[模式] 全量重建（清空历史合并数据）")
        store = {"version": 2, "processed_files": [], "links": [], "passwords": [], "deleted": [], "nonlinks": []}

    # 确定待处理文件
    if args:
        targets = [os.path.abspath(a) for a in args if os.path.exists(a)]
        for m in [a for a in args if not os.path.exists(a)]:
            print(f"  [警告] 文件不存在，已跳过: {m}")
    else:
        targets = []
        for ext in ("*.docx", "*.txt", "*.md", "*.xls", "*.xlsx"):
            for p in glob.glob(os.path.join(INBOX, ext)):
                targets.append(os.path.abspath(p))
        # 排除已在 store 中处理过的（增量）
        processed = set(os.path.abspath(p) for p in store["processed_files"])
        new_targets = [t for t in targets if t not in processed]
        print(f"[模式] 扫描投放箱 {INBOX}：共 {len(targets)} 个文件，其中新增 {len(new_targets)} 个待整理")
        targets = new_targets

    # ---- 仅打标签模式：扫描源文件补「无码系」等分类标签，不改动链接/密码/计数 ----
    if tags_mode:
        if targets:
            for path in targets:
                print(f"\n>> 打标签: {os.path.basename(path)}")
                text, is_docx = load_file(path)
                fres = extract_file(text, os.path.basename(path), is_docx)
                n = merge_tags(store, fres, path)
                print(f"   补充标签命中: {n} 处")
        else:
            print("没有用于打标签的文件（可用 `运行.bat --tags 文件1 文件2 ...` 指定源文件）。")
        # 再用已有注释兜底补标（覆盖无法重扫的源文件）
        m = enrich_from_notes(store)
        print(f"   依据注释补标: {m} 处")
        save_store(store)
        build_outputs(store)
        return

    if not targets:
        print("没有需要整理的新文件。如需全量重建请用 --reset。")
        if not reset:
            build_outputs(store)  # 仍刷新输出（如手动改了 store）
            return

    for path in targets:
        print(f"\n>> 处理: {os.path.basename(path)}")
        text, is_docx = load_file(path)
        print(f"   读取完成: {len(text)} 字符, {'docx' if is_docx else 'text'}")
        fres = extract_file(text, os.path.basename(path), is_docx)
        print(f"   提取: 链接 {len(fres['links'])} / 密码 {len(fres['pw'])} / 删-掉残片 {len(fres['deleted'])} / 注释 {len(fres['notes'])} / 大小 {len(fres['sizes'])}")
        merge_file_result(store, fres, path)

    save_store(store)
    print("\n[合并完成] 已更新本地数据库 store/data.json")
    build_outputs(store)

if __name__ == "__main__":
    main()
