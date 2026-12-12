# -*- coding: utf-8 -*-
"""多 QQ 账号本地缓存归集：扫描 → 内容去重 → 按年月归并。

特点：
  * 只读源缓存，绝不修改 QQ 文件
  * 内容 MD5 去重（QQ 的 32hex 文件名即内容 MD5，命中可直接取用；否则现算）
  * 跨账号天然合并：同一视频被多个号转发，只落一份
  * SQLite 索引做增量，重复运行不会重搬

用法:
  python collect_local.py                     # 预演（只统计，不复制）
  python collect_local.py --go                # 执行
  python collect_local.py --go --with-group    # 连群图原图一起收（默认只收私聊图）
  python collect_local.py --go --watch 30      # 每 30 秒增量扫一轮
"""
import argparse
import hashlib
import os
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import localcfg   # noqa: E402  路径/账号配置（环境变量 > 本机私有配置 > 默认值）

QQ_BASE = localcfg.path('qq_root')
OUT = localcfg.path('local_cache_dir')
IDX = os.path.join(OUT, '_index.db')

VIDEO_EXT = {'.mp4', '.mov', '.flv', '.mkv', '.avi', '.m4v', '.wmv', '.ts'}
IMAGE_EXT = {'.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.heic'}
HEX32 = re.compile(r'^[0-9A-Fa-f]{32}$')

MAGIC = [
    (b'\xff\xd8\xff', '.jpg'),
    (b'\x89PNG\r\n\x1a\n', '.png'),
    (b'GIF8', '.gif'),
    (b'BM', '.bmp'),
    (b'\x00\x00\x00', '.heic'),   # 粗略：ftyp 在 4..8
]
FTYP = {b'heic': '.heic', b'heix': '.heic', b'mif1': '.heic',
        b'avif': '.avif', b'webp': '.webp'}


def sniff_image(path, ext):
    """按文件头判断真实图片类型；识别不出返回 None"""
    if ext in IMAGE_EXT:
        return ext
    try:
        with open(path, 'rb') as f:
            head = f.read(16)
    except OSError:
        return None
    if len(head) < 12:
        return None
    for m, e in MAGIC:
        if head.startswith(m):
            if m == b'\x00\x00\x00':
                tag = head[8:12]
                return FTYP.get(tag)
            return e
    if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
        return '.webp'
    return None

SCHEMA = """
CREATE TABLE IF NOT EXISTS files(
  md5 TEXT PRIMARY KEY, kind TEXT, ext TEXT, size INTEGER,
  dst TEXT, first_time INTEGER
);
CREATE TABLE IF NOT EXISTS sources(
  md5 TEXT, uin TEXT, src TEXT, mtime INTEGER,
  PRIMARY KEY(md5, uin, src)
);
CREATE INDEX IF NOT EXISTS idx_src ON sources(md5);
CREATE TABLE IF NOT EXISTS srcstat(
  src TEXT PRIMARY KEY, size INTEGER, mtime INTEGER, md5 TEXT
);
"""


def open_db():
    os.makedirs(OUT, exist_ok=True)
    c = sqlite3.connect(IDX)
    c.executescript(SCHEMA)
    c.commit()
    return c


def md5_file(p, chunk=1 << 20):
    h = hashlib.md5()
    with open(p, 'rb') as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def find_accounts():
    """返回 [(uin, dir)]，目录里必须有 Video 或 Image"""
    out = []
    if not os.path.isdir(QQ_BASE):
        return out
    for name in os.listdir(QQ_BASE):
        d = os.path.join(QQ_BASE, name)
        if not os.path.isdir(d) or not re.fullmatch(r'\d{5,12}', name):
            continue
        if any(os.path.isdir(os.path.join(d, s)) for s in
               ('Video', 'Image', os.path.join('nt_qq', 'nt_data', 'Video'))):
            out.append((name, d))
    return sorted(out)


def iter_files(uin, base, with_group):
    """生成 (kind, path)"""
    # 视频：两处
    for sub in ('Video', os.path.join('nt_qq', 'nt_data', 'Video')):
        d = os.path.join(base, sub)
        if not os.path.isdir(d):
            continue
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.is_file() and os.path.splitext(e.name)[1].lower() in VIDEO_EXT:
                        yield 'video', e.path
        except OSError:
            pass
    # 图片：C2C 递归（扩展名不可靠，交给文件头嗅探）
    d = os.path.join(base, 'Image', 'C2C')
    if os.path.isdir(d):
        for path in walk_files(d, skip_thumb=False):
            yield 'image', path
    # 群图：默认跳过缩略图
    if with_group:
        d = os.path.join(base, 'Image', 'Group2')
        if os.path.isdir(d):
            for path in walk_files(d, skip_thumb=True):
                yield 'image', path


def walk_files(root, skip_thumb=True):
    """os.scandir 递归（比 os.walk 快），可按 _tmb 过滤"""
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            if skip_thumb and '_tmb' in e.name:
                                continue
                            yield e.path
                    except OSError:
                        continue
        except OSError:
            continue


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--go', action='store_true', help='真正复制（默认只预演）')
    ap.add_argument('--with-group', action='store_true', help='连群图原图一起收')
    ap.add_argument('--watch', type=int, default=0, help='每 N 秒循环增量')
    ap.add_argument('--verify', action='store_true', help='对 32hex 文件名也重算 MD5 校验')
    args = ap.parse_args()

    accs = find_accounts()
    print('发现账号 %d 个: %s' % (len(accs), ', '.join(u for u, _ in accs)))
    if not accs:
        print('未发现账号目录'); return 1

    db = open_db()
    known = {r[0] for r in db.execute('select md5 from files')}
    print('索引已有 %d 个文件' % len(known))
    print('输出: %s   群图: %s' % (OUT, '收原图' if args.with_group else '不收'))
    print('-' * 70)

    while True:
        round_new = round_dup = round_fail = 0
        total_bytes = 0
        per_acc = {}
        t0 = time.time()
        plan = []

        srcstat = {r[0]: (r[1], r[2], r[3])
                   for r in db.execute('select src, size, mtime, md5 from srcstat')}
        stat_rows, src_rows = [], []

        for uin, base in accs:
            n_new = n_dup = n_skip = 0
            for kind, path in iter_files(uin, base, args.with_group):
                stem, ext = os.path.splitext(os.path.basename(path))
                ext = ext.lower()
                if kind == 'image':
                    real = sniff_image(path, ext)
                    if not real:
                        n_skip += 1
                        continue
                    ext = real
                try:
                    st = os.stat(path)
                except OSError:
                    round_fail += 1
                    continue
                prev = srcstat.get(path)
                if HEX32.match(stem) and not args.verify:
                    h = stem.lower()
                elif prev and prev[0] == st.st_size and prev[1] == int(st.st_mtime):
                    h = prev[2]
                else:
                    try:
                        h = md5_file(path)
                    except OSError:
                        round_fail += 1
                        continue
                stat_rows.append((path, st.st_size, int(st.st_mtime), h))
                if h in known:
                    n_dup += 1
                    src_rows.append((h, uin, path, int(st.st_mtime)))
                    continue
                known.add(h)
                n_new += 1
                plan.append({'md5': h, 'kind': kind, 'ext': ext, 'src': path,
                             'uin': uin, 'mtime': int(st.st_mtime),
                             'size': st.st_size,
                             'name': (stem + ext) if kind == 'image' else os.path.basename(path)})
                src_rows.append((h, uin, path, int(st.st_mtime)))
            per_acc[uin] = (n_new, n_dup, n_skip)

        if stat_rows:
            with db:
                db.executemany('insert or replace into srcstat(src,size,mtime,md5)'
                               ' values(?,?,?,?)', stat_rows)
                db.executemany('insert or ignore into sources(md5,uin,src,mtime)'
                               ' values(?,?,?,?)', [r for r in src_rows if r[0] in known])
            round_new += n_new
            round_dup += n_dup

        spend = time.time() - t0
        print('扫描 %.1f 秒：新增 %d，已存在 %d，失败 %d'
              % (spend, round_new, round_dup, round_fail))
        for uin, (a, b, c) in per_acc.items():
            print('   %-12s 新增 %5d  已存在 %5d  非图片 %3d' % (uin, a, b, c))
        if plan:
            by_kind = Counter(x['kind'] for x in plan)
            sz = sum(x['size'] for x in plan)
            print('   待复制: %s  合计 %.2f GB'
                  % (dict(by_kind), sz / 2 ** 30))

        if not args.go:
            print('\n预演结束（未复制）。确认无误后加 --go 执行。')
            return 0
        if not plan:
            print('没有新文件。')
            if not args.watch:
                return 0
            time.sleep(args.watch)
            continue

        # 执行复制
        ok = 0
        errs = []
        for i, x in enumerate(plan, 1):
            ym = time.strftime('%Y-%m', time.localtime(x['mtime']))
            sub = os.path.join(OUT, '视频' if x['kind'] == 'video' else '图片', ym)
            os.makedirs(sub, exist_ok=True)
            dst = os.path.join(sub, x['name'])
            n = 2
            while os.path.exists(dst) and md5_file(dst) != x['md5'] and n < 999:
                stem, ext = os.path.splitext(x['name'])
                dst = os.path.join(sub, '%s (%d)%s' % (stem, n, ext))
                n += 1
            try:
                if not os.path.exists(dst):
                    with open(x['src'], 'rb') as fi, open(dst, 'wb') as fo:
                        while True:
                            b = fi.read(4 << 20)
                            if not b:
                                break
                            fo.write(b)
                    try:
                        shutil_copystat(x['src'], dst)
                    except Exception:
                        pass
                with db:
                    db.execute('insert or replace into files(md5,kind,ext,size,dst,first_time)'
                               ' values(?,?,?,?,?,?)',
                               (x['md5'], x['kind'], x['ext'], x['size'], dst, int(time.time())))
                    db.execute('insert or ignore into sources(md5,uin,src,mtime)'
                               ' values(?,?,?,?)', (x['md5'], x['uin'], x['src'], x['mtime']))
                ok += 1
                total_bytes += x['size']
            except OSError as e:
                errs.append('%s -> %s' % (x['src'], e))
            if i % 200 == 0:
                print('   已复制 %d/%d' % (i, len(plan)), flush=True)

        print('复制完成：成功 %d，失败 %d，写入 %.2f GB，耗时 %.1f 秒'
              % (ok, len(errs), total_bytes / 2 ** 30, time.time() - t0))
        for e in errs[:5]:
            print('   失败:', e)

        if not args.watch:
            break
        print('等待 %d 秒后继续增量...' % args.watch, flush=True)
        time.sleep(args.watch)

    # 汇总
    c = Counter()
    for kind, n in db.execute('select kind, count(*) from files group by kind'):
        c[kind] = n
    print('\n索引合计:', dict(c))
    db.close()
    return 0


def shutil_copystat(src, dst):
    import shutil
    shutil.copystat(src, dst)


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.exit(main())
