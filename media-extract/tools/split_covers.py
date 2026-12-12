# -*- coding: utf-8 -*-
"""把 output\\_未分组 里的封面图与视频分开。

原结构:  _未分组\\<日期>\\<文件>
新结构:  _未分组\\视频\\<日期>\\*.mp4
         _未分组\\封面\\<日期>\\*.png

同盘 os.replace 是改名，不复制、不占额外空间。
默认只预演，加 --go 才真正移动。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import collections

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import localcfg   # noqa: E402  路径/账号配置（环境变量 > 本机私有配置 > 默认值）

OUT = localcfg.path('qq_collector_out')
OUT = os.path.dirname(OUT) if OUT else OUT      # 归集器输出根（私聊子目录的上一级）
ROOT = os.path.join(OUT, '_未分组')
IDX = localcfg.path('qq_collector_index')

VID_EXT = {'.mp4', '.flv', '.mov', '.mkv', '.avi', '.wmv', '.m4v', '.ts', '.webm', '.3gp'}
IMG_EXT = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp'}
SUBDIR = {'vid': '视频', 'img': '封面'}


def classify(name: str) -> str:
    e = os.path.splitext(name)[1].lower()
    if e in VID_EXT:
        return 'vid'
    if e in IMG_EXT:
        return 'img'
    return 'other'


def scan():
    """返回 [(src, kind, date)]，跳过已经在 视频/封面 子目录里的。"""
    rows = []
    if not os.path.isdir(ROOT):
        return rows
    for d in sorted(os.listdir(ROOT)):
        dp = os.path.join(ROOT, d)
        if not os.path.isdir(dp) or d in ('视频', '封面', '其他'):
            continue
        for f in sorted(os.listdir(dp)):
            fp = os.path.join(dp, f)
            if os.path.isfile(fp):
                rows.append((fp, classify(f), d))
    return rows


def plan(rows):
    moves = []
    stat = collections.Counter()
    used = set()
    for src, kind, date in rows:
        stat[kind] += 1
        if kind == 'other':
            continue
        dst_dir = os.path.join(ROOT, SUBDIR[kind], date)
        name = os.path.basename(src)
        dst = os.path.join(dst_dir, name)
        if dst in used or os.path.exists(dst):
            stem, ext = os.path.splitext(name)
            n = 2
            while True:
                cand = os.path.join(dst_dir, '%s (%d)%s' % (stem, n, ext))
                if cand not in used and not os.path.exists(cand):
                    dst = cand
                    break
                n += 1
        used.add(dst)
        moves.append((src, dst, kind, date))
    return moves, stat


def do_move(moves):
    ok = fail = 0
    errs = []
    for src, dst, kind, date in moves:
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.replace(src, dst)
            ok += 1
        except Exception as e:
            fail += 1
            if len(errs) < 10:
                errs.append('%s -> %s : %s' % (src, dst, e))
    return ok, fail, errs


def fix_index(moves):
    """把 index.db 里记录的旧目标路径改成新路径（按文件名对应）。"""
    by_name = {}
    for src, dst, kind, date in moves:
        by_name.setdefault(os.path.basename(dst), []).append(dst)
        by_name.setdefault(os.path.basename(src), []).append(dst)
    if not os.path.exists(IDX):
        return 0, 'index.db 不存在'
    try:
        c = sqlite3.connect(IDX)
        rows = list(c.execute("select rowid, dst_path from collected where dst_path is not null"))
        n = 0
        for rowid, dst_path in rows:
            base = os.path.basename(dst_path.replace('/', '\\'))
            cand = by_name.get(base)
            if not cand:
                continue
            if dst_path.replace('/', '\\') == cand[0]:
                continue
            c.execute('update collected set dst_path=? where rowid=?', (cand[0], rowid))
            n += 1
        c.commit()
        c.close()
        return n, ''
    except Exception as e:
        return 0, str(e)


def main(argv):
    go = '--go' in argv
    rows = scan()
    moves, stat = plan(rows)
    total = sum(os.path.getsize(m[0]) for m in moves) if moves else 0

    print('扫描 %d 个文件：视频 %d / 封面 %d / 其它 %d'
          % (len(rows), stat['vid'], stat['img'], stat['other']))
    by_date = collections.Counter((k, d) for _, _, k, d in moves)
    print('\n%-10s %-6s %s' % ('日期', '类别', '数量'))
    for (k, d) in sorted(by_date, key=lambda x: (x[1], x[0])):
        print('%-10s %-6s %d' % (d, SUBDIR[k], by_date[(k, d)]))
    print('\n合计 %.2f GB（同盘移动，不产生复制开销）' % (total / 2 ** 30))

    if not go:
        print('\n[预演] 加 --go 执行')
        return 0

    ok, fail, errs = do_move(moves)
    print('\n移动成功 %d，失败 %d' % (ok, fail))
    for e in errs:
        print('  ', e)
    n, err = fix_index(moves)
    print('index.db 路径更新 %d 条 %s' % (n, ('(%s)' % err) if err else ''))
    return 0 if fail == 0 else 1


USAGE = r"""split_covers.py —— 把 output\_未分组 里的封面图与视频分到不同子目录

原结构:  _未分组\<日期>\<文件>
新结构:  _未分组\视频\<日期>\*.mp4
         _未分组\封面\<日期>\*.png

用法:
    python tools/split_covers.py            # 预演（只统计，不移动）
    python tools/split_covers.py --go       # 真正移动（同盘 os.replace，不复制）
    python tools/split_covers.py --help     # 只打印本帮助
"""

if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    # --help 必须只打印帮助：否则会被忽略后直接进主流程
    #（retry_forever 会启动无限重判循环、mem_probe 会真跑一轮判定）
    if '-h' in sys.argv or '--help' in sys.argv:
        print(USAGE)
        raise SystemExit(0)
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.exit(main(sys.argv[1:]))
