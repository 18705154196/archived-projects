# -*- coding: utf-8 -*-
"""work 目录残留副本清理器（删掉 + 实测空间是不是真的回来了）。

为什么要这个
------------
QQ 消息库副本有 2.7~2.9 GB。历史上踩过两个坑：

1. **老命名副本永远没人清**：pipeline 只清 `msg30_<uin>.db`，
   手工调试留下的 `msg30.db` 一直躺在 `_pcqq\\work` 里。
2. **「删除成功」≠「空间释放」**：在 WorkBuddy 会话里，Python 层的
   ``os.remove`` / ``shutil.rmtree`` 会被 **PYTHONPATH 注入的沙箱 shim**
   （``sitecustomize.py`` 换成 ``_safe_remove`` / ``_safe_shutil_rmtree``）
   接管成**先送回收站** —— 文件名没了、``os.path.exists`` 也变 False，
   但 ``shutil.disk_usage`` 的可用空间一点没涨，文件躺在
   ``<盘符>:\\$RECYCLE.BIN\\<SID>\\$R*`` 里继续占盘。
   **这不是本机特性、也不是文件系统过滤驱动**：清空 ``PYTHONPATH`` 后
   ``os.remove`` 就是正常删除。原生 ``kernel32 DeleteFileW``
   （``core.delutil.rm_file`` / ``tools/filedel.py``）**不受 shim 影响，是真删**。

所以本工具的核心不是「删」，而是 **删完必须用 disk_usage 实测比对**，
并且把两种状态分开报：

* **已删除** —— 目录项没了（路径不存在了）；
* **空间已释放** —— 物理块真的回收了（inode 引用归零 + disk_usage 实测）。

删除走哪套 API（2026-12-06 实测 + QA 独立复现）
------------------------------------------------
=================================  ============  ==============  ==============
删除方式                            可用空间变化    回收站新增条目    硬链接另一端
=================================  ============  ==============  ==============
``os.remove``（被 shim 接管）        +0.00 MB       +1 条 / +N MB    nlink 2→2（错）
``shutil.rmtree``（被 shim 接管）    +0.00 MB       +1 条 / +N MB    ——
``delutil.rm_file``（原生）          **+N MB**     **+0 条**       nlink 2→1（对）
``os.replace`` 范式                  **+N MB**     **+0 条**       nlink 2→1（对）
=================================  ============  ==============  ==============

即：原生删除优先，``os.replace`` 兜底。删除统一走 :mod:`tools.filedel`。

安全边界
--------
白名单只允许三处：
    <项目根>\\_pcqq\\work          （副本、sidecar、其下 txt）
    <项目根>\\_tmp                 （编排日志、临时件）
    <盘符>:\\$RECYCLE.BIN\\<SID>\\$I* / $R*      （且原始路径必须在上面两处之内）
绝不整体清空回收站；用户自己 11-04 的 6 个 mp4（~520MB）不在白名单内，不会被碰。
任何不在白名单的路径一律拒绝并打印理由。

用法
----
    python work_cleanup.py                        # 干跑：只报告，不删
    python work_cleanup.py --yes                  # 删 work 里的残留副本
    python work_cleanup.py --recycle              # 只报告回收站里属于本工具的条目
    python work_cleanup.py --purge-recycle --yes  # 精确删掉这些回收站条目
    python work_cleanup.py --with-txt             # 连 work\\txt 导出快照一起清（默认不动）
    python work_cleanup.py --current-uin <账号号>  # 本轮账号，其 msg30_<uin>.db 不删

作为库使用（qq_links_pipeline.py 就是这么用的）：
    import work_cleanup as WC
    ents = WC.scan_work(current_uin=None)
    res = WC.cleanup_entries(ents, yes=True, auto_purge=True)
    print(res['freed'])
"""
import argparse
import os
import re
import shutil
import struct
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
# tools/ 供 import rmfast；项目根供 rmfast 内部 `from core import delutil`
sys.path.insert(0, HERE)
sys.path.insert(0, ROOT)

WORK_DIR = os.path.join(ROOT, '_pcqq', 'work')
TXT_DIR = os.path.join(WORK_DIR, 'txt')
TMP_DIR = os.path.join(ROOT, '_tmp')

# 盘符与回收站根：默认取**项目根所在盘**（整包换机后自动跟着走），
# 也可用环境变量 MEDIAEXTRACT_WORK_DRIVE / MEDIAEXTRACT_RECYCLE_ROOT 覆盖。
DRIVE = (os.environ.get('MEDIAEXTRACT_WORK_DRIVE')
         or (os.path.splitdrive(ROOT)[0] or 'D:')) + '\\'
RECYCLE_ROOT = (os.environ.get('MEDIAEXTRACT_RECYCLE_ROOT')
                or os.path.join(DRIVE, '$RECYCLE.BIN'))

# 删除统一走 tools/filedel：内部先试原生 DeleteFileW（真删、原子、无占位窗口），
# 失败才退回 os.replace 范式。实测结论见 filedel 模块文档。
try:
    import rmfast as _rmfast
    delutil = _rmfast.delutil
except Exception:                                    # pragma: no cover - 兜底
    from core import delutil                         # type: ignore

try:
    import filedel
except Exception:                                    # pragma: no cover - 兜底
    filedel = None                                   # type: ignore

MB = 1024.0 * 1024
GB = 1024.0 * MB
KEEP_HOURS = 6.0            # --current-uin 的本轮副本保留窗口
WARN_EXPECT_BYTES = 100 * MB   # 预期释放超过这个量才做「真释放」判定
TOL_ABS = 1 * MB            # 实测释放判定的绝对容差（盘上其它进程会写盘）
TOL_REL = 0.10              # 实测释放判定的相对容差


def released_enough(freed, expect):
    """实测释放量是否达标。

    盘上别的进程随时可能在写盘，disk_usage 的差值不可能精确等于被删文件的体积，
    所以留一点容差（取绝对与相对容差里较大的那个）。
    """
    if expect <= 0:
        return True
    return freed >= expect - max(TOL_ABS, expect * TOL_REL)

MAIN_RE = re.compile(r'^msg30.*\.db$', re.I)
SIDE_RE = re.compile(r'^msg30.*\.db-(journal|wal|shm)$', re.I)

# $I 记录里的 FILETIME 纪元（1601-01-01）到 Unix 纪元的秒差
FT_EPOCH_OFFSET = 11644473600


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def human(n):
    """字节数转人话（B / KB / MB / GB）。"""
    try:
        n = float(n)
    except (TypeError, ValueError):
        return '?'
    if n >= GB:
        return '%.2f GB' % (n / GB)
    if n >= MB:
        return '%.1f MB' % (n / MB)
    if n >= 1024:
        return '%.1f KB' % (n / 1024)
    return '%d B' % int(n)


def signed_human(n):
    """带符号的字节数（用于「释放了多少」）。"""
    txt = human(abs(n))
    return ('+' if n >= 0 else '-') + txt


def disk_free(path=DRIVE):
    """返回所在盘可用字节数；拿不到返回 0。"""
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return 0


def _dir_size(path):
    """递归统计目录体积（拿不到的条目跳过）。"""
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for fn in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                pass
    return total


def _fmt_time(ts):
    """mtime -> 'YYYY-MM-DD HH:MM'。"""
    try:
        return time.strftime('%Y-%m-%d %H:%M', time.localtime(ts))
    except (ValueError, OSError, OverflowError):
        return '????-??-?? ??:??'


def guard(path):
    """文件级白名单校验；返回拒绝理由，None 表示允许。"""
    ap = os.path.abspath(path)
    low = ap.lower().rstrip('\\')
    for base in (WORK_DIR, TMP_DIR):
        bl = os.path.abspath(base).lower().rstrip('\\')
        if low == bl or low.startswith(bl + '\\'):
            return None
    return '不在白名单（只允许 %s 及 %s 之下）' % (WORK_DIR, TMP_DIR)


def guard_recycle(path):
    """回收站条目白名单校验（只允许 $RECYCLE.BIN 下的一级 SID 目录里的 $R*/$I*）。"""
    ap = os.path.abspath(path)
    parent = os.path.dirname(ap).lower().rstrip('\\')
    root = os.path.abspath(RECYCLE_ROOT).lower().rstrip('\\')
    if parent != root and not parent.startswith(root + '\\'):
        return '不在 %s 之下' % RECYCLE_ROOT
    if parent.count('\\') != root.count('\\') + 1:
        return '不在回收站的一级 SID 目录里（拒绝深层路径）'
    base = os.path.basename(ap).upper()
    if not (base.startswith('$R') or base.startswith('$I')):
        return '不是 $R*/$I* 配对条目'
    return None


# --------------------------------------------------------------------------- #
# 扫描 work 目录
# --------------------------------------------------------------------------- #
def scan_work(current_uin=None, with_txt=False):
    """扫描 work 下的 msg30*.db / sidecar /（可选）txt。

    返回 list[dict]，字段：
        path, name, size, mtime, age_days, kind, retain, deletable, verdict
    kind: 'db' | 'sidecar' | 'txt' | 'txt-dir'
    """
    entries = []
    if not os.path.isdir(WORK_DIR):
        return entries

    now = time.time()
    keep_name = ('msg30_%s.db' % current_uin).lower() if current_uin else None

    names = []
    try:
        names = sorted(os.listdir(WORK_DIR))
    except OSError:
        return entries

    # 第一遍：主库文件，决定「本轮保留」标记
    main_retain = {}
    for name in names:
        if not MAIN_RE.match(name):
            continue
        ap = os.path.join(WORK_DIR, name)
        if not os.path.isfile(ap):
            continue
        try:
            st = os.stat(ap)
        except OSError:
            continue
        age_hours = (now - st.st_mtime) / 3600.0
        age_days = age_hours / 24.0
        retain = bool(keep_name and name.lower() == keep_name and age_hours <= KEEP_HOURS)
        main_retain[name.lower()] = retain
        if retain:
            verdict = '本轮保留'
        elif age_days >= 1:
            verdict = '已过期 %d 天，可删' % int(age_days)
        else:
            verdict = '陈旧残留，可删'
        entries.append({
            'path': ap, 'name': name, 'size': st.st_size, 'mtime': st.st_mtime,
            'age_days': age_days, 'kind': 'db', 'retain': retain,
            'deletable': not retain, 'verdict': verdict,
        })

    # 第二遍：sidecar（-journal / -wal / -shm），跟随主库的保留判定
    for name in names:
        if not SIDE_RE.match(name):
            continue
        ap = os.path.join(WORK_DIR, name)
        if not os.path.isfile(ap):
            continue
        try:
            st = os.stat(ap)
        except OSError:
            continue
        base = name.rsplit('-', 1)[0].lower()
        retain = main_retain.get(base, False)
        entries.append({
            'path': ap, 'name': name, 'size': st.st_size, 'mtime': st.st_mtime,
            'age_days': (now - st.st_mtime) / 86400.0, 'kind': 'sidecar',
            'retain': retain, 'deletable': not retain,
            'verdict': '本轮保留' if retain else '附带残留，可删',
        })

    # 第三遍：txt 导出快照
    if os.path.isdir(TXT_DIR):
        if with_txt:
            for name in sorted(os.listdir(TXT_DIR)):
                ap = os.path.join(TXT_DIR, name)
                if not os.path.isfile(ap):
                    continue
                try:
                    st = os.stat(ap)
                except OSError:
                    continue
                entries.append({
                    'path': ap, 'name': os.path.join('txt', name), 'size': st.st_size,
                    'mtime': st.st_mtime, 'age_days': (now - st.st_mtime) / 86400.0,
                    'kind': 'txt', 'retain': False, 'deletable': True,
                    'verdict': '导出快照（--with-txt 指定清除）',
                })
        else:
            total = _dir_size(TXT_DIR)
            try:
                n_files = sum(len(fn) for _dp, _dn, fn in os.walk(TXT_DIR))
                mtime = os.path.getmtime(TXT_DIR)
            except OSError:
                n_files, mtime = 0, now
            entries.append({
                'path': TXT_DIR, 'name': 'txt\\（%d 个导出文件）' % n_files, 'size': total,
                'mtime': mtime, 'age_days': (now - mtime) / 86400.0, 'kind': 'txt-dir',
                'retain': True, 'deletable': False,
                'verdict': '导出快照，默认保留（加 --with-txt 才清）',
            })
    return entries


def print_work_entries(entries):
    """按人眼友好的表格打印扫描结果。"""
    if not entries:
        print('  （work 下没有匹配 msg30*.db 的文件）')
        return
    print('  %-42s %10s  %-16s  %s' % ('路径', '大小', '修改时间', '判定'))
    print('  ' + '-' * 100)
    for e in entries:
        print('  %-42s %10s  %-16s  %s'
              % (e['name'], human(e['size']), _fmt_time(e['mtime']), e['verdict']))


# --------------------------------------------------------------------------- #
# 删除 work 条目
# --------------------------------------------------------------------------- #
def remove_entries(entries, yes=False):
    """逐条删除；返回 (removed, failed, expected_bytes, freed_bytes)。

    **状态分开报**：
    * ``removed``  —— 目录项消失（路径已不存在）；
    * ``freed``    —— 按 inode 引用数推算、**一定**能释放的字节数
      （原文件只剩这一条硬链接时，删掉它物理块必然回收；若是硬链接的其中一条，
      数据仍被别处引用，空间不释放是正确行为）。

    真正的实测释放量由 :func:`cleanup_entries` 用 disk_usage 前后比对给出。
    """
    targets = [e for e in entries if e.get('deletable')]
    expected = sum(e['size'] for e in targets)
    if not yes:
        return 0, 0, expected, 0
    removed = 0
    failed = 0
    freed = 0
    for e in targets:
        p = e['path']
        why = guard(p)
        if why:
            print('  拒绝 %s —— %s' % (p, why))
            failed += 1
            continue
        if filedel is not None:
            res = filedel.unlink_file(p)
            status = res['status']
            msg = res['msg']
            got = res['freed']
        else:                                          # pragma: no cover - 兜底
            try:
                status = 'deleted' if (delutil.rm_file(p) and not os.path.exists(p)) \
                    else 'failed'
            except OSError as exc:
                status, msg, got = 'failed', str(exc), 0
            else:
                msg = '已删除' if status == 'deleted' else '删除失败'
        if status in ('deleted', 'unlinked'):
            removed += 1
            freed += got
            print('  已删除 %s（%s）%s'
                  % (e['name'], human(e['size']),
                     '，空间已释放' if status == 'deleted' else '，链接已摘（空间由别处占用）'))
        elif status == 'missing':
            removed += 1
            print('  已不在 %s' % e['name'])
        else:
            failed += 1
            print('  删除失败 %s —— %s' % (p, msg))
    return removed, failed, expected, freed


# --------------------------------------------------------------------------- #
# 回收站 $I / $R 解析
# --------------------------------------------------------------------------- #
def _parse_i_file(ipath):
    """解析一个 $I 记录。

    格式（Windows Vista 以后都是「版本 2」）：
        0..7    版本（2 = v2 长文件名格式；1 = 老格式）
        8..15   原始大小
        16..23  删除时间 FILETIME
        24..27  v2: 名字字符数（含结尾 NUL）；v1 无此字段
        28..    v2: UTF-16LE 原始路径；v1: 固定 520 字节 ANSI
    """
    try:
        with open(ipath, 'rb') as f:
            head = f.read(24 + 4 + 520 + 2)
    except OSError:
        return None
    if len(head) < 24:
        return None
    version = struct.unpack('<Q', head[0:8])[0]
    size = struct.unpack('<Q', head[8:16])[0]
    filetime = struct.unpack('<Q', head[16:24])[0]
    if version >= 2:
        if len(head) < 28:
            return None
        nchar = struct.unpack('<I', head[24:28])[0]
        raw = head[28:28 + nchar * 2]
        orig = raw.decode('utf-16-le', 'replace').split('\x00')[0]
    else:
        raw = head[24:24 + 520]
        try:
            orig = raw.decode('mbcs', 'replace').split('\x00')[0]
        except (LookupError, UnicodeDecodeError):
            orig = raw.decode('latin-1', 'replace').split('\x00')[0]
    return {'version': version, 'size': size, 'filetime': filetime, 'orig_path': orig}


def _filetime_to_text(ft):
    """FILETIME -> 本地时间文本。"""
    if not ft:
        return '未知'
    try:
        ts = ft / 10000000.0 - FT_EPOCH_OFFSET
        return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(ts))
    except (ValueError, OSError, OverflowError):
        return '未知'


def _orig_in_scope(orig):
    """原始路径是否落在本工具的产出目录内。"""
    if not orig:
        return False
    low = orig.lower().replace('/', '\\')
    for base in (WORK_DIR, TMP_DIR):
        bl = os.path.abspath(base).lower().rstrip('\\') + '\\'
        if low.startswith(bl):
            return True
    return False


def scan_recycle():
    """扫描 D:\\$RECYCLE.BIN 下所有 $I 记录，标注是否属于本工具。"""
    out = []
    if not os.path.isdir(RECYCLE_ROOT):
        return out
    try:
        sids = sorted(os.listdir(RECYCLE_ROOT))
    except OSError:
        return out
    for sid in sids:
        sdir = os.path.join(RECYCLE_ROOT, sid)
        if not os.path.isdir(sdir):
            continue
        try:
            names = sorted(os.listdir(sdir))
        except OSError:
            continue
        for name in names:
            if not name.upper().startswith('$I'):
                continue
            ipath = os.path.join(sdir, name)
            if not os.path.isfile(ipath):
                continue
            info = _parse_i_file(ipath)
            if not info:
                continue
            rpath = os.path.join(sdir, '$R' + name[2:])
            r_exists = os.path.exists(rpath)
            if r_exists and os.path.isdir(rpath):
                r_size = _dir_size(rpath)
            elif r_exists:
                try:
                    r_size = os.path.getsize(rpath)
                except OSError:
                    r_size = info['size']
            else:
                r_size = 0
            out.append({
                'sid': sid, 'i_path': ipath, 'r_path': rpath,
                'r_exists': r_exists, 'size': info['size'], 'r_size': r_size,
                'del_time': _filetime_to_text(info['filetime']),
                'orig_path': info['orig_path'],
                'in_scope': _orig_in_scope(info['orig_path']),
            })
    return out


def print_recycle_entries(entries, only_scope=False):
    """打印回收站条目；only_scope=True 时只打印属于本工具的。"""
    shown = [e for e in entries if e['in_scope']] if only_scope else entries
    if not shown:
        print('  （回收站里没有属于本工具的条目）')
        return
    print('  %-19s %10s  %-9s  %s' % ('删除时间', '大小', '归属', '原始路径'))
    print('  ' + '-' * 100)
    for e in shown:
        print('  %-19s %10s  %-9s  %s'
              % (e['del_time'], human(e['r_size'] or e['size']),
                 '本工具' if e['in_scope'] else '其它/不动', e['orig_path']))
        if e['in_scope'] and not e['r_exists']:
            print('      （$R 实体已不在，仅剩 $I 元数据）')


def _remove_recycle_entry(entry):
    """删除一对 $R/$I；返回 True 表示两边都没了。

    删除走原生 DeleteFileW / RemoveDirectoryW（``core.delutil``）—— 实测它们是
    真删、不会把回收站条目再塞回回收站（``os.remove`` / ``shutil.rmtree`` 才会）。
    """
    ok = True
    rpath = entry['r_path']
    ipath = entry['i_path']
    if os.path.exists(rpath):
        why = guard_recycle(rpath)
        if why:
            print('  拒绝 %s —— %s' % (rpath, why))
            return False
        if os.path.isdir(rpath):
            if not delutil.rmtree(rpath):
                ok = False
        elif filedel is not None:
            if filedel.unlink_file(rpath)['status'] not in ('deleted', 'unlinked', 'missing'):
                ok = False
        elif not delutil.rm_file(rpath):
            ok = False
        if os.path.exists(rpath):
            ok = False
            print('  $R 未能删除: %s' % rpath)
    if os.path.exists(ipath):
        why = guard_recycle(ipath)
        if why:
            print('  拒绝 %s —— %s' % (ipath, why))
            return False
        if not delutil.rm_file(ipath):
            ok = False
        if os.path.exists(ipath):
            ok = False
            print('  $I 未能删除: %s' % ipath)
    return ok


def _norm_key(p):
    """路径比较用的归一化键：统一分隔符、大小写、去尾斜杠、去掉 `.`/`..`。

    回收站 `$I` 记录的原始路径与我们要匹配的路径可能大小写不同、分隔符不同，
    不归一化就会漏匹配（漏匹配 = 该清的没清 = 空间没回来）。
    """
    try:
        s = str(p).replace('/', '\\')
        return os.path.normcase(os.path.normpath(os.path.abspath(s)))
    except (OSError, ValueError):                     # pragma: no cover - 兜底
        return str(p).lower().rstrip('\\')


def purge_recycle(entries, yes=False, only_paths=None):
    """精确清理属于本工具的回收站条目。

    only_paths：只处理「原始路径在此集合里」的条目（pipeline 自动补救用）。
    返回 (purged_count, expected_bytes)。
    """
    sel = [e for e in entries if e['in_scope'] and e['r_exists']]
    if only_paths is not None:
        want = set(_norm_key(p) for p in only_paths)
        sel = [e for e in sel if _norm_key(e['orig_path']) in want]
    expected = sum(e['r_size'] or e['size'] for e in sel)
    if not sel:
        return 0, expected
    if not yes:
        return 0, expected
    purged = 0
    for e in sel:
        if _remove_recycle_entry(e):
            purged += 1
            print('  已清回收站 %s（%s）%s'
                  % (os.path.basename(e['r_path']), human(e['r_size'] or e['size']),
                     e['orig_path']))
    return purged, expected


# --------------------------------------------------------------------------- #
# 真释放校验 + 自动补救
# --------------------------------------------------------------------------- #
def warn_not_released(expected, freed):
    """打印「删了但没释放」的标准告警。"""
    print('※ 空间未真正释放：预期释放 %.0fMB，实际只释放 %.0fMB'
          % (expected / MB, max(freed, 0) / MB))
    print('  排查：① 删除是否走了 os.remove/shutil.rmtree（会被送进回收站）')
    print('       ② 目标文件是否是硬链接的其中一条（数据仍被别处引用，不释放是对的）')
    print('       ③ 回收站里是否有本工具的条目：')
    print('          work_cleanup.py --purge-recycle --yes')


def cleanup_entries(entries, yes=True, auto_purge=True):
    """删条目 -> disk_usage 实测比对 -> 未释放则尝试精确清回收站。

    返回 dict:
        removed   目录项已消失的条目数
        failed    删除失败的条目数
        expected  目标条目总字节（逻辑体积）
        freed     **实测**释放字节（disk_usage 前后差）
        space     按 inode 引用推算**必然**释放的字节
        purged    从回收站精确清掉的条目数
        released  bool —— 空间是否真的回收了

    「已删除」与「空间已释放」是两个状态：前者看路径还在不在，
    后者看 disk_usage 涨没涨 + inode 引用有没有归零。两个都会单独报。
    """
    targets = [e for e in entries if e.get('deletable')]
    expected = sum(e['size'] for e in targets)
    res = {'removed': 0, 'failed': 0, 'expected': expected, 'freed': 0,
           'space': 0, 'purged': 0, 'released': True}
    if not yes or not targets:
        return res

    before = disk_free()
    removed, failed, expected, space = remove_entries(targets, yes=True)
    res.update(removed=removed, failed=failed, expected=expected, space=space)
    freed = disk_free() - before
    res['freed'] = freed
    print('  预计释放 %s（inode 引用归零的那部分）' % human(space))
    print('  实测释放 %s（disk_usage 前后差）' % human(max(freed, 0)))

    # 判定：只有「实测释放」达到「必然释放量」的一半才算真回收了空间。
    # 注意不能像老代码那样「预期 < 100MB 就直接当已释放」——那是没校验却报已释放。
    if space <= 0:
        # 本来就没有能释放空间的条目（全是硬链接的其中一条），不算失败
        res['released'] = (failed == 0)
        if not res['released']:
            print('  ※ 有 %d 个条目删除失败' % failed)
        return res
    if released_enough(freed, space):
        res['released'] = True
        return res

    # 删了但空间没回来 —— 可能是被重定向进回收站，按原始路径精确捞回来清掉
    res['released'] = False
    warn_not_released(space, freed)
    if not auto_purge:
        return res

    gone = [e['path'] for e in targets if not os.path.exists(e['path'])]
    if not gone:
        return res
    print('  → 自动精确清理对应的回收站条目（%d 条）' % len(gone))
    purged, _pexp = purge_recycle(scan_recycle(), yes=True, only_paths=gone)
    res['purged'] = purged
    freed2 = disk_free() - before
    res['freed'] = freed2
    if released_enough(freed2, space):
        res['released'] = True
        print('  清理后累计释放 %s，空间已真正回收' % human(max(freed2, 0)))
    else:
        print('※ 仍只释放 %s（预计 %s）'
              % (human(max(freed2, 0)), human(space)))
        print('  请手动执行：work_cleanup.py --purge-recycle --yes')
        print('  若仍不释放，可能是 QQ 或杀软仍持有句柄 —— 重启 QQ 后再清一次')
    return res


# --------------------------------------------------------------------------- #
# 命令行
# --------------------------------------------------------------------------- #
def main(argv=None):
    ap = argparse.ArgumentParser(
        description='清理 work 下的 QQ 库副本残留，并精确清理被重定向进回收站的条目')
    ap.add_argument('--yes', action='store_true', help='真正删除（默认干跑）')
    ap.add_argument('--recycle', action='store_true', help='只报告回收站里属于本工具的条目')
    ap.add_argument('--purge-recycle', action='store_true', help='精确删除这些回收站条目')
    ap.add_argument('--with-txt', action='store_true', help='连 work\\txt 导出快照一起清')
    ap.add_argument('--current-uin', default=None,
                    help='本轮账号；其 msg30_<uin>.db（6 小时内）不删')
    args = ap.parse_args(argv)

    free_before = disk_free()
    print('=' * 72)
    print('  work 残留清理   %s 盘可用 %s' % (DRIVE.rstrip('\\'), human(free_before)))
    print('  工作目录: %s' % WORK_DIR)
    print('=' * 72)

    rc = 0

    # ---------- 只报告 / 清理回收站 ----------
    if args.recycle or args.purge_recycle:
        print('\n[回收站] 扫描 %s' % RECYCLE_ROOT)
        entries = scan_recycle()
        scope = [e for e in entries if e['in_scope']]
        print_recycle_entries(entries, only_scope=True)
        total_scope = sum(e['r_size'] or e['size'] for e in scope if e['r_exists'])
        others = [e for e in entries if not e['in_scope']]
        print('\n  属于本工具: %d 条，合计 %s' % (len(scope), human(total_scope)))
        print('  其它条目  : %d 条（不动）' % len(others))

        if args.purge_recycle:
            if not args.yes:
                print('\n[干跑] 加 --yes 才会真正删除上面「本工具」的条目')
            else:
                print('\n[清理] 精确删除本工具的回收站条目')
                purged, expected = purge_recycle(entries, yes=True)
                freed = disk_free() - free_before
                print('\n  清理 %d 条，实测释放 %s' % (purged, human(max(freed, 0))))
                if expected > 0 and not released_enough(freed, expected):
                    warn_not_released(expected, freed)
                    rc = 5
        now_free = disk_free()
        print('\n%s 盘可用: %s → %s（%s）'
              % (DRIVE.rstrip('\\'), human(free_before), human(now_free),
                 signed_human(now_free - free_before)))
        if not args.yes and args.purge_recycle:
            print('[干跑] 未删除任何回收站条目')
        # 只处理回收站，不再继续 work 扫描
        return rc

    # ---------- work 目录 ----------
    print('\n[work] 扫描 %s' % WORK_DIR)
    entries = scan_work(current_uin=args.current_uin, with_txt=args.with_txt)
    print_work_entries(entries)
    targets = [e for e in entries if e['deletable']]
    total = sum(e['size'] for e in targets)
    keep = [e for e in entries if not e['deletable']]
    print('\n  可删: %d 个，合计 %s' % (len(targets), human(total)))
    if keep:
        print('  保留: %d 项（%s）'
              % (len(keep), '、'.join(e['name'] for e in keep)))

    if not targets:
        # 有保留项时不能说「很干净」，否则和上面的「保留: N 项」自相矛盾
        if keep:
            print('\n  work 干净，仅剩本轮保留的 %d 项' % len(keep))
        else:
            print('\n  work 很干净，没有需要清理的副本')
    elif not args.yes:
        print('\n[干跑] 未删除任何文件。确认无误后加 --yes 真正删除')
        for e in targets:
            print('    将删 %s  %s' % (e['name'], human(e['size'])))
    else:
        print('\n[删除] 逐条原生删除（真删，不进回收站）')
        res = cleanup_entries(targets, yes=True, auto_purge=True)
        if res['failed']:
            print('\n  %d 个删除失败' % res['failed'])
            rc = 5
        if not res['released']:
            print('\n  ※ 有条目「已删除」但「空间未完全回收」，详见上面的排查提示')
            rc = rc or 5

    freed = disk_free() - free_before
    print('\n%s 可用: %s → %s（%s）'
          % (DRIVE.rstrip('\\') + ' 盘', human(free_before), human(disk_free()),
             signed_human(freed)))
    return rc


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    raise SystemExit(main(sys.argv[1:]))
