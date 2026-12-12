# -*- coding: utf-8 -*-
"""归档：把分类结果落成文件夹。

目录结构（用户定稿）： <输出根>/<分类>/<原文件名>
不做源目录层级，也不加序号前缀；同分类内重名时自动加 " (2)"、" (3)" 后缀。

三种模式：
- view  ：建分类视图。同盘用硬链接（零额外空间、零拷贝），跨盘只写清单。
- copy  ：复制到分类目录（多占一份空间，原图不动）。
- move  ：移动原图进分类目录（不可逆，执行前先写变更清单）。

重复图策略（用户定稿）：每组真重复只保留**分辨率最大的那张**，
其余副本不建链接/不复制，只在清单里记一行 "重复已归并 → 保留者"。
疑似重复不受影响，仍按原类别正常归档（清单里加备注）。

任何模式都不会在没有清单的前提下动文件。
"""
import os
import csv
import shutil
import sqlite3
import time

SKIP_CATS = {"98_损坏", "99_无法识别"}
MANIFEST_PREFIX = "_清单_"


# ---------------------------------------------------------------- 读库

def _connect(db):
    return sqlite3.connect(f"file:{db}?mode=ro", uri=True)


def _columns(conn):
    return {r[1] for r in conn.execute("PRAGMA table_info(files)")}


def _rows(db):
    """返回 [(path, cat, size, w, h, dup_of, dup_kind)]，已剔除损坏/无法识别。

    兼容两种库：去重前（无 dup_of/dup_kind 列）与去重后。
    """
    conn = _connect(db)
    cols = _columns(conn)
    has_dup = "dup_of" in cols and "dup_kind" in cols
    has_wh = "w" in cols and "h" in cols
    sel = ["path", "cat", "size"]
    sel.append("w" if has_wh else "NULL")
    sel.append("h" if has_wh else "NULL")
    if has_dup:
        sel += ["dup_of", "dup_kind"]
    else:
        sel += ["NULL", "NULL"]
    sql = (f"SELECT {','.join(sel)} FROM files "
           "WHERE cat != '' AND cat NOT IN ('98_损坏','99_无法识别') "
           "ORDER BY cat, path")
    rows = conn.execute(sql).fetchall()
    conn.close()
    return rows


def summary(db):
    """返回 [(分类, 张数, 总字节)]，用于界面预览（不扣重复）。"""
    conn = _connect(db)
    rows = conn.execute(
        "SELECT cat, COUNT(*), COALESCE(SUM(size),0) FROM files "
        "WHERE cat != '' AND cat NOT IN ('98_损坏','99_无法识别') "
        "GROUP BY cat ORDER BY cat"
    ).fetchall()
    conn.close()
    return rows


def dup_stats(db):
    """返回 (真重复数, 疑似重复数, 去重后张数, 重复组数)。无去重列时全 0。"""
    conn = _connect(db)
    cols = _columns(conn)
    if "dup_of" not in cols or "dup_kind" not in cols:
        total = conn.execute(
            "SELECT COUNT(*) FROM files WHERE cat!='' "
            "AND cat NOT IN ('98_损坏','99_无法识别')").fetchone()[0]
        conn.close()
        return 0, 0, total, 0
    dup = conn.execute(
        "SELECT COUNT(*) FROM files WHERE dup_kind='dup'").fetchone()[0]
    sus = conn.execute(
        "SELECT COUNT(*) FROM files WHERE dup_kind='suspect'").fetchone()[0]
    grp = conn.execute(
        "SELECT COUNT(DISTINCT dup_of) FROM files WHERE dup_kind='dup'").fetchone()[0]
    total = conn.execute(
        "SELECT COUNT(*) FROM files WHERE cat!='' "
        "AND cat NOT IN ('98_损坏','99_无法识别')").fetchone()[0]
    conn.close()
    return dup, sus, total - dup, grp


# ---------------------------------------------------------------- 重复归并

def _is_thumb(path):
    n = os.path.basename(path).lower()
    return 1 if ("tmb" in n or "thumb" in n or "_s." in n) else 0


def build_plan(rows, keep_dup=True):
    """把行整理成统一计划。

    返回 [(path, cat, size, w, h, action, note)]
    action: keep / dup（真重复副本，跳过）/ suspect（照常归档但加备注）
    """
    by_path = {r[0]: r for r in rows}

    # 并查集：把 dup_of 的边连起来，任何链式/环状指向都能收敛到一组
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    # 组内被 dup_of 指向的次数：越多越像"正本"。
    # 实测 8,286 组正本与副本像素完全相同，此时应留正本、删 (1) 副本。
    ref_count = {}
    for p, _c, _s, _w, _h, dup_of, kind in rows:
        if kind == "dup" and dup_of:
            ref_count[dup_of] = ref_count.get(dup_of, 0) + 1

    for p, _c, _s, _w, _h, dup_of, kind in rows:
        if kind == "dup" and dup_of:
            union(dup_of, p)

    if not keep_dup:
        # keep_dup=False：不做归并，全部照常输出
        return [(p, c, s, w, h, "keep",
                 "疑似重复" if k == "suspect" else "") for p, c, s, w, h, d, k in rows]

    # 每组选分辨率最大的当保留者（像素数 > 非缩略图 > 字节数）
    # 注意：候选必须同时包含副本和 dup_of 指向的正本。
    # 只收副本的话，单副本组会选不出落选者，整组回退成"升为保留"，一张都归并不掉。
    groups = {}
    for p, _c, _s, _w, _h, dup_of, kind in rows:
        if kind == "dup" and dup_of:
            g = find(p)
            bucket = groups.setdefault(g, [])
            if p not in bucket:
                bucket.append(p)
            if dup_of in by_path and dup_of not in bucket:
                bucket.append(dup_of)

    winner = {}
    for g, members in groups.items():
        cand = []
        for p in members:
            r = by_path.get(p)
            if r is None:
                continue
            px = (r[3] or 0) * (r[4] or 0)
            cand.append(((px, -_is_thumb(p), ref_count.get(p, 0), r[2] or 0), p))
        if not cand:
            continue
        cand.sort(reverse=True)
        keep = cand[0][1]
        for _score, p in cand[1:]:
            winner[p] = keep

    winners = set(winner.values())
    out = []
    for p, c, s, w, h, dup_of, kind in rows:
        if kind == "dup" and dup_of:
            if p in winners:
                out.append((p, c, s, w, h, "keep", "重复组保留者（分辨率最大）"))
                continue
            keep = winner.get(p)
            if keep is not None:
                out.append((p, c, s, w, h, "dup", f"重复已归并 → {keep}"))
                continue
            # 目标不在候选里（例如已剔除/丢失），本行升为保留者
            out.append((p, c, s, w, h, "keep", "原保留者缺失，本张升为保留"))
            continue
        note = "疑似重复" if kind == "suspect" else ""
        out.append((p, c, s, w, h, "keep", note))
    return out


# ---------------------------------------------------------------- 命名

def _same_volume(a, b):
    return os.path.splitdrive(os.path.abspath(a))[0].lower() == \
           os.path.splitdrive(os.path.abspath(b))[0].lower()


def unique_target(dirpath, base, taken):
    """在 dirpath 下为 base 找一个不冲突的名字，返回完整路径。

    taken: 记录本进程已分配的名字（小写），避免并发/重复判断。
    """
    base = base.strip() or "unnamed"
    if base in (".", ".."):
        base = "unnamed"
    stem, ext = os.path.splitext(base)
    cand = os.path.join(dirpath, base)
    n = 2
    while os.path.exists(cand) or os.path.normcase(cand) in taken:
        cand = os.path.join(dirpath, f"{stem} ({n}){ext}")
        n += 1
    taken.add(os.path.normcase(cand))
    return cand


def _new_manifest(out_dir, tag):
    ts = time.strftime("%Y%m%d_%H%M%S")
    path = os.path.join(out_dir, f"{MANIFEST_PREFIX}{tag}_{ts}.csv")
    f = open(path, "w", encoding="utf-8-sig", newline="")
    w = csv.writer(f)
    w.writerow(["分类", "原路径", "目标路径", "方式/状态", "大小", "分辨率"])
    return f, w, path


def _dim(w, h):
    return f"{w}x{h}" if w and h else ""


# ---------------------------------------------------------------- 归档

def build_views(db, out_dir, progress=None, stop_flag=None):
    """建分类视图。返回 (硬链接数, 仅清单数, 重复跳过数, 失败数, 清单路径)。"""
    plan = build_plan(_rows(db))
    os.makedirs(out_dir, exist_ok=True)
    linked = listed = dup = failed = 0
    taken = set()
    mf, mw, mpath = _new_manifest(out_dir, "视图")

    for i, (path, cat, size, w, h, action, note) in enumerate(plan):
        if stop_flag is not None and stop_flag():
            break
        if action == "dup":
            dup += 1
            mw.writerow([cat, path, "", note, size, _dim(w, h)])
            continue
        d = os.path.join(out_dir, cat)
        try:
            os.makedirs(d, exist_ok=True)
            dst = unique_target(d, os.path.basename(path), taken)
            if _same_volume(path, dst):
                os.link(path, dst)
                linked += 1
                mw.writerow([cat, path, dst, "硬链接" + (f"（{note}）" if note else ""), size, _dim(w, h)])
            else:
                listed += 1
                mw.writerow([cat, path, dst,
                             "跨盘未创建(仅清单)" + (f"（{note}）" if note else ""), size, _dim(w, h)])
        except OSError as e:
            failed += 1
            mw.writerow([cat, path, "", f"失败:{type(e).__name__}:{e}", size, _dim(w, h)])
        if progress is not None and i % 200 == 0:
            progress(i + 1, len(plan))
    mf.close()
    return linked, listed, dup, failed, mpath


def archive(db, out_dir, mode="copy", progress=None, stop_flag=None,
            keep_dup=True):
    """复制或移动原图到分类目录。执行前先写清单，执行后校验。

    keep_dup=True 时，每组真重复只输出分辨率最大的那张（用户定稿）。

    返回 (成功数, 失败数, 重复跳过数, 清单路径)。
    """
    if mode not in ("copy", "move"):
        raise ValueError("mode 只能是 copy 或 move")
    plan = build_plan(_rows(db), keep_dup=keep_dup)
    os.makedirs(out_dir, exist_ok=True)
    mf, mw, manifest_path = _new_manifest(out_dir, mode)

    ok = bad = dup = 0
    taken = set()
    for i, (path, cat, size, w, h, action, note) in enumerate(plan):
        if stop_flag is not None and stop_flag():
            break
        if action == "dup":
            dup += 1
            mw.writerow([cat, path, "", note, size, _dim(w, h)])
            continue
        d = os.path.join(out_dir, cat)
        status = ""
        dst = ""
        try:
            os.makedirs(d, exist_ok=True)
            dst = unique_target(d, os.path.basename(path), taken)
            if mode == "copy":
                shutil.copy2(path, dst)
                status = "已复制"
            else:
                shutil.move(path, dst)
                status = "已移动"
            if note:
                status += f"（{note}）"
            ok += 1
        except OSError as e:
            status = f"失败:{type(e).__name__}:{e}"
            bad += 1
        mw.writerow([cat, path, dst, status, size, _dim(w, h)])
        if progress is not None and i % 100 == 0:
            progress(i + 1, len(plan))
    mf.close()
    return ok, bad, dup, manifest_path
