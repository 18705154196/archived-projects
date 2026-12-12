# -*- coding: utf-8 -*-
"""把 tools/ 里的功能以函数形式暴露给界面。

用进程内调用而不是起子进程，原因：打包成 exe 后 sys.executable 就是本体，
再拿它去跑 .py 脚本会重新拉起界面，跑不通。
"""
import os
import sys
import sqlite3

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TOOLS = os.path.join(ROOT, "tools")
for p in (ROOT, TOOLS):
    if p not in sys.path:
        sys.path.insert(0, p)


def gen_review(db, site, sample=150, no_thumbs=False):
    """生成核对页，返回输出目录。"""
    import report_site
    return report_site.build_site(db, site, sample=sample, no_thumbs=no_thumbs)


def run_redecide(db, dry=False):
    """只重算判定规则，不重跑模型。"""
    import redecide
    conn = sqlite3.connect(db, timeout=30)
    try:
        redecide.redecide(conn, dry=dry)
        conn.commit()
    finally:
        conn.close()


def run_dedup(db, dry=False):
    """重复图检测（只写 dup_of / dup_kind 两列）。"""
    import dedup
    conn = sqlite3.connect(db, timeout=30)
    try:
        dedup.run_dedup(conn, dry=dry, verbose=True)
        conn.commit()
    finally:
        conn.close()
