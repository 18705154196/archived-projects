# -*- coding: utf-8 -*-
"""QQ 消息 → organizer 口径的链接/密码库归档表。

为什么这么绕：
    1. `D:\\organizer\\organize.py` 是本项目既定的**口径标准**（链接分类、解压码变体、
       BT-Tracker、删/掉残片、注释/大小关联、去重规则），必须**原样复用**，
       否则同一批数据在两套工具里出来的结果会不一样。
    2. 但它的 `build_outputs()` 依赖 openpyxl，本机离线装不上
       （`pip install openpyxl` 报 No matching distribution）。
    3. 所以：**提取层 import organize 的函数原样调用，输出层用 tools/xlsxwriter_lite.py
       照抄它的 9 个工作表规格**（列名/列宽/冻结/筛选/高亮全部一致）。

累积库（_store.json）为什么必须原子写
-------------------------------------
老写法 ``json.dump(store, open(path, 'w'))`` 会**先把旧文件截断**再慢慢写；
进程写到一半被杀（Ctrl+C / 断电 / 崩溃），旧库没了、新库还是半截。
2026-12-06 实测 `F:\\媒体提取\\链接整理\\_store.json` 正是这样被截断的：
2.43 MB，末行停在 `"downloaded": false`，整个 json 解析不了 ——
累积的链接/密码基线一次性全丢。所以现在改成：
**写临时文件 → fsync → os.replace 原子覆盖**，并在覆盖前留一份滚动 .bak。

用法:
    qq_links.py <消息txt目录> [--out 输出目录] [--store 累积库.json]
               [--baseline 基线库.json] [--reset]
    qq_links.py --help
"""
import json
import os
import re
import shutil
import sys
import urllib.parse as up
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import localcfg   # noqa: E402  路径/账号配置（环境变量 > 本机私有配置 > 默认值）

# organizer 口径模块所在目录（可被 MEDIAEXTRACT_ORGANIZER_DIR 覆盖）
ORGANIZER_DIR = localcfg.path('organizer_dir')
if ORGANIZER_DIR and ORGANIZER_DIR not in sys.path:
    sys.path.insert(0, ORGANIZER_DIR)

from xlsxwriter_lite import Workbook, S   # noqa: E402

DEFAULT_OUT = localcfg.path('archive_link_dir')

#: organizer 口径模块（按需载入，缺了要给出可操作的提示）
O = None


def need_organizer():
    """载入 organizer 口径模块；找不到就报错退出（并说明怎么配）。"""
    global O
    if O is not None:
        return O
    try:
        import organize as _O
    except ImportError as exc:
        raise SystemExit(
            '找不到 organizer 口径模块 organize.py。\n'
            '  它是链接分类 / 解压码提取的**口径标准**，必须原样复用，不能自己重写。\n'
            '  解决办法（任选其一）：\n'
            '    1) 设环境变量 MEDIAEXTRACT_ORGANIZER_DIR 指向它的目录\n'
            '    2) 在 tools\\_local_config.json 里配 "organizer_dir"\n'
            '  当前查找路径: %s\n  原始错误: %s' % (ORGANIZER_DIR, exc))
    O = _O
    return O

# ---------------------------------------------------------------- 营销/追踪域名
# QQ 聊天里混进来的通知类、营销类链接（医院短信平台、电商邮件 CDN、出行 APP 追踪、
# 图床、友盟统计等）。这些不是「资源」，但也不该悄悄删掉——
# 统一打上「营销/追踪」标签，主表可筛选，数据仍在。
_MARKET_PAT = re.compile(
    r'(srsgxqrmyy\.cn|nos-jd\.163yun\.com|mail-integrity|xchuxing\.com|'
    r'img\.chery\.cn|umeng\.com|cnzz\.com|doubleclick|googlesyndication|'
    r'mail\.qq\.com/cgi-bin|exmail\.qq\.com/cgi-bin|'
    r'imgcache\.qq\.com|nos\.163\.com/\w+l|'
    r'sms\.|notice\.|push\.|track\.|analytic)', re.I)


def mark_marketing(store):
    """给营销/追踪类链接打标签。返回打标数量。"""
    n = 0
    for l in store['links']:
        if l['type'] in ('磁力链接', 'BT-Tracker'):
            continue
        if _MARKET_PAT.search(l['url']):
            tags = l.setdefault('tags', [])
            if '营销/追踪' not in tags:
                tags.append('营销/追踪')
                n += 1
    return n



# ============================================================ 输入
# 消息导出文件里有两类行不是正文：
#   1) `【QQ】发送者 时间` 段头（老 QQ 走 Msg3.0.db 导出、新 QQ 走界面文本，格式一致）
#   2) `（卡片未展开，以上仅为预览）` 卡片兜底标记
# organizer 的注释规则是「取链接上方 1~2 行」，这两类行会被当成资源标题写进
# 「注释」列（实测 4 条链接被污染成 `【QQ】张三(L1) 2026/11/16 09:57`）。
#   · 段头：整行置空 —— 置空而非删除，保留行号与消息边界，避免上一条消息的
#     尾行被当成下一条链接的注释。
#   · 卡片标记：**只剥标记子串、不置空整行** —— 卡片预览链接就写在同一行，
#     整行置空会把链接一起丢掉。
_META_LINE_RE = re.compile(r'^\s*【QQ】')
_CARD_MARK = '（卡片未展开，以上仅为预览）'


def strip_meta(text):
    """把段头置空、卡片兜底标记剥掉，返回新文本（不动同行的链接）。"""
    out = []
    for ln in text.splitlines():
        if _META_LINE_RE.match(ln):
            out.append('')
            continue
        if _CARD_MARK in ln:
            ln = ln.replace(_CARD_MARK, '').strip()
        out.append(ln)
    return '\n'.join(out)


def read_txt(path):
    """消息导出文件（UTF-8）。剥掉非法控制字符，organizer 内部还会再剥一次。"""
    raw = open(path, 'rb').read()
    text = None
    for enc in ('utf-8', 'utf-8-sig', 'gb18030'):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            pass
    if text is None:
        text = raw.decode('utf-8', 'ignore')
    return strip_meta(text)


def scan_dir(txt_dir, store):
    """逐个 txt 走 organizer 的 extract_file + merge_file_result（增量）"""
    org = need_organizer()
    done = set(store.get('processed_files', []))
    files = sorted(f for f in os.listdir(txt_dir) if f.lower().endswith('.txt'))
    n_new = n_skip = 0
    for f in files:
        p = os.path.join(txt_dir, f)
        sig = '%s|%d' % (f, os.path.getsize(p))
        if sig in done:
            n_skip += 1
            continue
        text = read_txt(p)
        fres = org.extract_file(text, f, False)
        org.merge_file_result(store, fres, p)
        done.add(sig)
        n_new += 1
        print('  %-30s 链接 %4d  密码 %3d' %
              (f, len(fres['links']), len(fres['pw'])), flush=True)
    store['processed_files'] = sorted(done)
    return n_new, n_skip


# --------------------------------------------------------------------------- #
# 累积库的读写（原子写 + 损坏恢复）
# --------------------------------------------------------------------------- #
def new_store():
    """空累积库。"""
    return {'version': 2, 'processed_files': [],
            'links': [], 'passwords': [], 'deleted': [], 'nonlinks': []}


def list_backups(store_path):
    """列出累积库同目录下所有可用的备份文件（``.bak`` / ``.bak-*``）。

    损坏时的排查提示要**指名道姓**告诉用户「哪个文件能用」，
    否则用户只能自己翻目录猜。
    """
    d = os.path.dirname(os.path.abspath(store_path))
    base = os.path.basename(store_path)
    out = []
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return out
    for nm in names:
        if nm == base:
            continue
        if not nm.startswith(base + '.bak'):
            continue
        p = os.path.join(d, nm)
        try:
            sz = os.path.getsize(p)
        except OSError:
            continue
        out.append((p, sz))
    return out


def load_store(store_path):
    """载入累积库；主库损坏时自动回退到备份。

    返回 (store 或 None, 实际用到的路径)。
    库文件损坏时**不静默从零开始** —— 那等于把累积的去重基线一次性丢掉。
    """
    candidates = [store_path, store_path + '.bak']
    candidates += [p for p, _sz in list_backups(store_path)]
    seen = set()
    for path in candidates:
        key = os.path.normcase(path)
        if key in seen:
            continue
        seen.add(key)
        if not os.path.exists(path):
            continue
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except (ValueError, OSError) as exc:
            print('  [警告] 累积库读取失败 %s —— %s' % (path, exc))
            continue
        if not isinstance(data, dict):
            print('  [警告] 累积库结构异常（顶层不是对象）: %s' % path)
            continue
        # 必须是「像样的 store」：至少有 links 或 passwords 之一。
        # 否则一个「能解析但不是 store」的 json 会被当成空库接受，
        # 结果就是静默从零开始 —— 正是要避免的那种失败。
        if not ('links' in data or 'passwords' in data):
            print('  [警告] 不是累积库（缺 links/passwords 字段）: %s' % path)
            continue
        if os.path.normcase(path) != os.path.normcase(store_path):
            print('  [恢复] 主库损坏，已从备份恢复：%s' % path)
        return data, path
    return None, ''


def save_store(store, store_path):
    """**原子**写累积库：写临时文件 → fsync → os.replace 覆盖。

    为什么必须原子：``json.dump(store, open(path, 'w'))`` 会先把旧文件截断再慢慢写，
    写到一半被杀（Ctrl+C / 断电 / 崩溃）就只剩半截 json，旧库也一起没了。
    2026-12-06 实测 `F:\\媒体提取\\链接整理\\_store.json` 就是这样被截断的
    （2.43 MB，末行停在 `"downloaded": false`，整个解析不了）。

    另外在覆盖前把上一份留成 ``.bak``（滚动一份），下次万一再坏还能救回来。
    """
    store_path = os.path.abspath(store_path)
    os.makedirs(os.path.dirname(store_path), exist_ok=True)
    tmp = store_path + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(store, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
    except (OSError, TypeError, ValueError) as exc:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise SystemExit('写累积库失败（已中止，原库未被改动）：%s' % exc)
    # 覆盖前留一份滚动备份
    if os.path.exists(store_path):
        try:
            shutil.copy2(store_path, store_path + '.bak')
        except OSError:
            pass
    os.replace(tmp, store_path)
    return store_path


# ============================================================ 输出（照抄 organize.build_outputs）
def build(store, xlsx_path, txt_path):
    links = store['links']
    pwds = store['passwords']
    deleted = store['deleted']
    type_counter = Counter(l['type'] for l in links)
    src_counter = Counter()
    for l in links:
        for s in l['src']:
            src_counter[s] += 1
    marked = sum(1 for l in links if l.get('downloaded'))
    del_count = len(deleted)
    censored_links = [l for l in links if l.get('tags')]

    TYPE_ORDER = {'网盘': 0, '磁力链接': 1, '网页/资源站': 2, 'BT-Tracker': 3}
    PW_TYPE_ORDER = {'解压密码': 0, '网盘提取码': 1, '网盘访问码': 2}
    wb = Workbook()

    # ---------------- Sheet 1 说明 ----------------
    ws = wb.sheet('说明')
    ws.widths([22, 100])
    rows = [
        ('链接去重与密码库整合报告', '', S.TITLE),
        ('生成时间', __import__('datetime').datetime.now().strftime('%Y-%m-%d %H:%M'), S.BOLD),
        ('来源文档', '；'.join(sorted(src_counter.keys())), S.BOLD),
        ('', '', S.BASE),
        ('处理说明', '仅做技术处理：跨文件整合、链接去重、提取解压码/访问码、按类型与下载状态分类。'
                    '不对内容做任何合规校验。', S.SUB),
        ('铁律', '本表为个人数据存档，严禁对外传播。', S.SUB),
        ('', '', S.BASE),
        ('数据来源', 'QQ 本地消息库 Msg3.0.db（解密副本，只读），150 个群会话。'
                    '每条消息以「【QQ】发送者(号码) 时间」元数据行开头，'
                    '正文按原顺序还原，链接上方的中文行作为注释/标题。', S.BASE),
        ('', '', S.BASE),
        ('去重后唯一链接总数', len(links), S.BOLD),
        ('  · 网盘', type_counter.get('网盘', 0), S.BASE),
        ('  · 磁力链接', type_counter.get('磁力链接', 0), S.BASE),
        ('  · 网页/资源站', type_counter.get('网页/资源站', 0), S.BASE),
        ('  · BT-Tracker', '%d（含 udp:// 协议，已单独列入「BT-Tracker清单」表）'
         % type_counter.get('BT-Tracker', 0), S.BASE),
        ('各来源去重后链接数', '；'.join('%s:%d' % (k, v) for k, v in src_counter.items()), S.BASE),
        ('', '', S.BASE),
        ('唯一密码总数', len(pwds), S.BOLD),
        ('  · 解压密码', sum(1 for p in pwds if p['type'] == '解压密码'), S.BASE),
        ('  · 网盘提取码', sum(1 for p in pwds if p['type'] == '网盘提取码'), S.BASE),
        ('  · 网盘访问码(分享码)', sum(1 for p in pwds if p['type'] == '网盘访问码'), S.BASE),
        ('', '', S.BASE),
        ('已下载标记(已/yi)', '已检测到显式「已/yi」下载标记的链接：%d 条' % marked, S.SUB),
        ('「删/掉」已删除标记', '另有 %d 条以「删/掉」插在 btih 哈希中间的磁链残片，'
                              '已抽为「已删除」状态（见『已删除清单』表）。' % del_count, S.SUB),
        ('重要提示', '若源文档无显式「已/yi」标记（[OK]仅为「鉴赏[OK]」装饰），'
                    '『状态标记』对正常链接统一记为「正常」。', S.SUB),
        ('', '', S.BASE),
        ('BT-Tracker清单', '独立工作表，按协议/主机/端口拆分，'
                          '可直接复制用于 BT 客户端「添加追踪服务器」。', S.BOLD),
        ('Sheet 说明', '『链接总表(去重)』全部去重链接（含「注释/标题」「大小」列与已删除标记，'
                       '橙色高亮）；『BT-Tracker清单』所有独立 tracker 地址；'
                       '『常用密码库』所有密码；『已删除清单』btih 残片还原（含注释）；'
                       '『下载状态分类』按状态汇总；『统计』类型与来源分布。', S.BASE),
        ('注释/标题列', '链接上方 1~2 行内的中文描述/标题，已尽量只挂到真实存在的链接上；'
                       '无描述者留空。', S.BASE),
        ('大小列', '链接下方紧邻的尺寸标注（如 8.6G），仅部分链接带有。', S.BASE),
        ('', '', S.BASE),
        ('非链接内容(资源说明)', '独立工作表，收录无法归为链接/密码/Tracker 的信息性文本'
                                '（资源说明、群聊对话、裸域名等），跨文件去重后共 %d 条。'
         % len(store.get('nonlinks', [])), S.BASE),
        ('内容分类-无码系', '新增「分类-无码无修正去码」表：链接注释/标题或邻近文本含'
                           '「无码/无修正/去码」关键词者归入；当前共 %d 条。' % len(censored_links),
         S.BASE),
    ]
    for a, b, st in rows:
        ws.append([a, b], st)

    # ---------------- Sheet 2 链接总表 ----------------
    ws2 = wb.sheet('链接总表(去重)')
    ws2.append(['序号', '链接', '类型', '注释/标题', '大小', '网盘访问码(pwd)',
                '关联解压码', '来源文件', '出现次数', '状态标记', '分类标签'], S.HEAD)

    def sort_key(item):
        delt = 1 if item.get('status', '正常') == '已删除(删/掉标记)' else 0
        t = TYPE_ORDER.get(item['type'], 9)
        return (delt, t, '+'.join(item['src']), item['url'])

    deleted_rows = [{
        'url': d['recovered_magnet'], 'type': '磁力(btih残片)',
        'note': d.get('note', ''), 'size': '', 'pwd': '', 'jieya': '',
        'src': d['src'], 'count': 1, 'status': '已删除(删/掉标记)',
    } for d in deleted]
    links_sorted = sorted(list(links) + deleted_rows, key=sort_key)
    for i, rec in enumerate(links_sorted, 1):
        status = '已下载' if rec.get('downloaded') else rec.get('status', '正常')
        rec['status'] = status
        st = S.BODY_HL if status == '已删除(删/掉标记)' else S.BODY
        ws2.append([i, rec['url'], rec['type'], rec.get('note', ''), rec.get('size', ''),
                    rec.get('pwd', ''), rec.get('jieya', ''), '+'.join(rec['src']),
                    rec['count'], status, ','.join(rec.get('tags', []))], st)
    ws2.widths([6, 60, 14, 50, 8, 16, 14, 24, 9, 18, 14])
    ws2.freeze('C2')
    ws2.autofilter()

    # ---------------- Sheet 3 密码库 ----------------
    ws3 = wb.sheet('常用密码库')
    ws3.append(['序号', '密码', '类型', '出现次数', '来源文件', '备注'], S.HEAD)
    pwds_sorted = sorted(pwds, key=lambda p: (PW_TYPE_ORDER.get(p['type'], 9), -p['count']))
    note_map = {'解压密码': '归档用解压/提取密码，优先尝试',
                '网盘提取码': '夸克等网盘分享提取码',
                '网盘访问码': '网盘链接 ?pwd= 分享访问码'}
    for i, p in enumerate(pwds_sorted, 1):
        ws3.append([i, p['pw'], p['type'], p['count'], '+'.join(p['src']),
                    note_map.get(p['type'], '')], S.BODY)
    ws3.widths([6, 22, 16, 10, 26, 34])
    ws3.freeze('A2')
    ws3.autofilter()

    # ---------------- Sheet 4 已删除清单 ----------------
    ws_del = wb.sheet('已删除清单(删-掉标记)')
    ws_del.append(['序号', '原始残片(含删/掉)', '还原哈希', '重建magnet',
                   '哈希长度', '注释', '来源文件', '行号'], S.HEAD)
    for i, x in enumerate(sorted(deleted, key=lambda d: d['recovered_hash'].lower()), 1):
        ws_del.append([i, x['raw_fragment'], x['recovered_hash'], x['recovered_magnet'],
                       x['hash_len'], x.get('note', ''), '+'.join(x['src']),
                       x.get('line', '')], S.BODY)
    ws_del.widths([6, 42, 40, 44, 9, 40, 24, 7])
    ws_del.freeze('A2')
    ws_del.autofilter()

    # ---------------- Sheet 5 BT-Tracker ----------------
    ws_tr = wb.sheet('BT-Tracker清单')
    ws_tr.append(['序号', '完整 Tracker 地址', '协议', '主机', '端口',
                  '来源文件', '出现次数'], S.HEAD)
    trackers = [l for l in links if l['type'] == 'BT-Tracker']
    for i, t in enumerate(sorted(trackers, key=lambda x: (x['url'].split('://', 1)[0],
                                                          x['url'])), 1):
        u = t['url']
        try:
            sp = up.urlsplit(u)
            scheme, host = sp.scheme or '', sp.hostname or ''
            port = sp.port if sp.port else ''
        except Exception:
            scheme = u.split('://', 1)[0] if '://' in u else ''
            m = re.search(r'://([^/:]+)(?::(\d{2,5}))?', u)
            host = m.group(1) if m else ''
            port = m.group(2) if m and m.group(2) else ''
        ws_tr.append([i, u, scheme, host, port, '+'.join(t['src']), t['count']], S.BODY)
    ws_tr.widths([6, 56, 8, 34, 7, 24, 9])
    ws_tr.freeze('A2')
    ws_tr.autofilter()

    # ---------------- Sheet 6 下载状态分类 ----------------
    ws4 = wb.sheet('下载状态分类')
    ws4.append(['下载状态', '链接数量', '说明'], S.HEAD)
    ws4.append(['已下载(已/yi标记)', marked, '链接后标注「已」/「yi」等明确已下载记号'], S.BODY)
    ws4.append(['未标记', len(links) - marked, '无显式下载标记（含可能已下载但未见标注者）'], S.BODY)
    ws4.append(['合计', len(links), ''], S.BODY)
    ws4.widths([22, 12, 60])

    # ---------------- Sheet 7 统计 ----------------
    ws5 = wb.sheet('统计')
    ws5.append(['维度', '分类', '数量'], S.HEAD)
    for t in ('网盘', '磁力链接', '网页/资源站', 'BT-Tracker'):
        ws5.append(['链接类型', t, type_counter.get(t, 0)], S.BODY)
    for t in ('解压密码', '网盘提取码', '网盘访问码'):
        ws5.append(['密码类型', t, sum(1 for p in pwds if p['type'] == t)], S.BODY)
    for s, v in src_counter.items():
        ws5.append(['来源文档', s, v], S.BODY)
    ws5.append(['链接状态', '已删除(删/掉标记)', del_count], S.BODY)
    ws5.append(['非链接内容', '资源说明/文本', len(store.get('nonlinks', []))], S.BODY)
    ws5.append(['内容分类', '无码系(无码/无修正/去码)', len(censored_links)], S.BODY)
    ws5.widths([12, 18, 10])

    # ---------------- Sheet 8 无码系分类 ----------------
    ws_cat = wb.sheet('分类-无码无修正去码')
    ws_cat.append(['序号', '链接', '类型', '分类标签', '注释/标题',
                   '来源文件', '状态标记'], S.HEAD)
    for i, l in enumerate(sorted(censored_links, key=lambda x: ('+'.join(x['src']),
                                                                x['url'])), 1):
        status = '已下载' if l.get('downloaded') else l.get('status', '正常')
        ws_cat.append([i, l['url'], l['type'], ','.join(l.get('tags', [])),
                       l.get('note', ''), '+'.join(l['src']), status], S.BODY)
    ws_cat.widths([6, 60, 14, 14, 50, 24, 18])
    ws_cat.freeze('A2')
    ws_cat.autofilter()

    # ---------------- Sheet 9 非链接内容 ----------------
    nonlinks = store.get('nonlinks', [])
    ws6 = wb.sheet('非链接内容(资源说明)')
    ws6.append(['序号', '内容文本', '来源文件', '出现次数'], S.HEAD)
    for i, x in enumerate(sorted(nonlinks, key=lambda x: ('+'.join(x['src']), x['text'])), 1):
        ws6.append([i, x['text'], '+'.join(x['src']), x['count']], S.BODY)
    ws6.widths([6, 92, 24, 10])
    ws6.freeze('A2')
    ws6.autofilter()

    os.makedirs(os.path.dirname(os.path.abspath(xlsx_path)), exist_ok=True)
    wb.save(xlsx_path)
    print('  [xlsx] %s  （链接 %d 行 / 密码 %d 行 / tracker %d 行）'
          % (xlsx_path, len(links_sorted), len(pwds_sorted), len(trackers)))

    # ---------------- BT-Tracker txt ----------------
    tr_sorted = sorted(set(t['url'] for t in trackers),
                       key=lambda u: (u.split('://', 1)[0], u))
    with open(txt_path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(tr_sorted) + '\n')
    print('  [txt ] %s  （%d 个 tracker）' % (txt_path, len(tr_sorted)))

    print('\n=== 成果 ===')
    print('  唯一链接 %d  网盘 %d / 磁力 %d / 网页 %d / Tracker %d'
          % (len(links), type_counter.get('网盘', 0), type_counter.get('磁力链接', 0),
             type_counter.get('网页/资源站', 0), type_counter.get('BT-Tracker', 0)))
    print('  唯一密码 %d  解压 %d / 提取码 %d / 访问码 %d'
          % (len(pwds), sum(1 for p in pwds if p['type'] == '解压密码'),
             sum(1 for p in pwds if p['type'] == '网盘提取码'),
             sum(1 for p in pwds if p['type'] == '网盘访问码')))
    print('  已删除残片 %d   已下载标记 %d' % (del_count, marked))
    print('  带注释 %d   带大小 %d'
          % (sum(1 for l in links if l.get('note')), sum(1 for l in links if l.get('size'))))
    print('  非链接内容 %d   无码系 %d'
          % (len(store.get('nonlinks', [])), len(censored_links)))
    return {'links': len(links), 'pw': len(pwds), 'trackers': len(trackers)}


USAGE = """qq_links.py —— QQ 消息 → organizer 口径的链接/密码库归档表

用法:
    python qq_links.py <消息txt目录> [选项]

选项:
    --out <目录>       输出目录（默认 %(out)s）
    --store <文件>     累积库 json（默认 <输出目录>\\_store.json）
    --baseline <文件>  organizer 基线库 json（首次建立累积库时并入）
    --reset            丢弃现有累积库，从基线重新开始
    --help             显示本帮助

路径（环境变量 > tools\\_local_config.json > 默认值）:
    MEDIAEXTRACT_ARCHIVE_LINK_DIR   输出目录
    MEDIAEXTRACT_ORGANIZER_DIR      organizer 口径模块所在目录
""" % {'out': DEFAULT_OUT}


def main():
    argv = sys.argv[1:]
    if not argv or '-h' in argv or '--help' in argv:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        print(USAGE)
        return 0 if argv else 2
    txt_dir = argv[0]
    out_dir = DEFAULT_OUT
    if '--out' in argv:
        out_dir = argv[argv.index('--out') + 1]
    store_path = os.path.join(out_dir, '_store.json')
    if '--store' in argv:
        store_path = argv[argv.index('--store') + 1]
    baseline = None
    if '--baseline' in argv:
        baseline = argv[argv.index('--baseline') + 1]
    reset = '--reset' in argv

    if reset or not os.path.exists(store_path):
        store = new_store()
        # ---- 以既有链接库为基线（organizer 的历史成果，不丢）----
        if baseline and os.path.exists(baseline):
            base = json.load(open(baseline, encoding='utf-8'))
            for k in ('links', 'passwords', 'deleted', 'nonlinks', 'processed_files'):
                if isinstance(base.get(k), list):
                    store[k] = base[k]
            print('已载入基线库 %s：链接 %d / 密码 %d / 已删 %d / 非链接 %d'
                  % (os.path.basename(baseline), len(store['links']),
                     len(store['passwords']), len(store['deleted']),
                     len(store['nonlinks'])))
    else:
        store, used = load_store(store_path)
        if store is None:
            baks = list_backups(store_path)
            print('错误：累积库 %s 已损坏，且没有可用的备份。' % store_path)
            print('      为避免丢掉全部去重基线，本次中止（原库未被改动）。')
            if baks:
                print('      同目录下找到这些备份，任选一个复制回主库后重跑：')
                for p, sz in baks:
                    print('        %s  (%.2f MB)' % (p, sz / 1048576))
            else:
                print('      恢复办法：把一份完整的 _store.json 复制回 %s 后重跑。'
                      % store_path)
            return 3
        store.setdefault('processed_files', [])
        store.setdefault('links', [])
        store.setdefault('passwords', [])
        store.setdefault('deleted', [])
        store.setdefault('nonlinks', [])
        print('沿用量：链接 %d / 密码 %d / 已删 %d / 非链接 %d'
              % (len(store['links']), len(store['passwords']),
                 len(store['deleted']), len(store.get('nonlinks', []))))

    print('扫描消息文件: %s' % txt_dir)
    n_new, n_skip = scan_dir(txt_dir, store)
    print('新增处理 %d 个文件，跳过 %d 个（已处理）' % (n_new, n_skip))

    org = need_organizer()
    n_tag = org.enrich_from_notes(store)
    if n_tag:
        print('从注释补打无码系标签 %d 处' % n_tag)
    n_mkt = mark_marketing(store)
    if n_mkt:
        print('标记营销/追踪类链接 %d 条（已打「营销/追踪」标签，主表可筛掉）' % n_mkt)

    os.makedirs(out_dir, exist_ok=True)
    save_store(store, store_path)
    print('累积库: %s' % store_path)

    build(store,
          os.path.join(out_dir, '链接去重与密码库.xlsx'),
          os.path.join(out_dir, 'BT-Tracker清单.txt'))
    return 0


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.exit(main())
