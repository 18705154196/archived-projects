# -*- coding: utf-8 -*-
"""彻底清空重复副本：删视图硬链接 + 删隔离区 + 收空目录。

前置：tools/dedup_purge.py --apply 已把副本移入隔离区，且校验通过。
本脚本不可逆。执行前请确认 report/重复清理清单_*.csv 已生成。

用法：
  --dry    只统计将删多少
  --apply  真删
"""
import argparse
import os
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BATCH = 800
VIEW_DUP_DIR = os.path.join(ROOT, "分类结果", "97_重复图")
QROOTS = [r"D:\_dup_quarantine", r"G:\_dup_quarantine", r"C:\_dup_quarantine"]


def walk_files(top):
    out = []
    for root, _dirs, files in os.walk(top):
        for f in files:
            out.append(os.path.join(root, f))
    return out


def delete_batch(paths, label):
    """分批删除，返回 (ok, failed)。"""
    ok = bad = 0
    fails = []
    t0 = time.time()
    for i, p in enumerate(paths, 1):
        try:
            os.remove(p)
            ok += 1
        except FileNotFoundError:
            ok += 1
        except Exception as e:
            bad += 1
            if len(fails) < 8:
                fails.append((p, str(e)))
        if i % BATCH == 0:
            el = time.time() - t0
            print(f"  {label} {i:,}/{len(paths):,}  成功 {ok:,} 失败 {bad}  "
                  f"{i/max(el,1e-6):.0f} 个/秒", flush=True)
    print(f"  {label} 完成 {ok:,}/{len(paths):,}，失败 {bad}")
    for p, e in fails:
        print(f"    ! {os.path.basename(p)}: {e}")
    return ok, bad


def remove_empty_dirs(top):
    """深度倒序删空目录。"""
    removed = 0
    for root, dirs, files in os.walk(top, topdown=False):
        if root == top:
            continue
        try:
            if not os.listdir(root):
                os.rmdir(root)
                removed += 1
        except OSError:
            pass
    try:
        if os.path.isdir(top) and not os.listdir(top):
            os.rmdir(top)
    except OSError:
        pass
    return removed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "index.db"))
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    # 1. 视图里的 97_重复图
    view_files = walk_files(VIEW_DUP_DIR) if os.path.isdir(VIEW_DUP_DIR) else []
    view_bytes = 0
    for p in view_files:
        try:
            view_bytes += os.path.getsize(p)
        except OSError:
            pass

    # 2. 隔离区
    q_files, q_bytes = [], 0
    per_drive = {}
    for q in QROOTS:
        if not os.path.isdir(q):
            continue
        fs = walk_files(q)
        b = 0
        for p in fs:
            try:
                b += os.path.getsize(p)
            except OSError:
                pass
        per_drive[q] = (len(fs), b)
        q_files += fs
        q_bytes += b

    print("=== 待删 ===")
    print(f"  视图 97_重复图 : {len(view_files):,} 个（硬链接，删了才算释放）")
    for q in per_drive:
        n, b = per_drive[q]
        print(f"  隔离区 {q:<22} {n:>6,} 个  {b/2**30:>5.2f} GB")
    print(f"  隔离区合计     : {len(q_files):,} 个  {q_bytes/2**30:.2f} GB")
    print(f"  -> 真正释放约  {q_bytes/2**30:.2f} GB")
    print()
    print("=== 保留 ===")
    print("  97_重复图 之外的所有视图目录、96_疑似重复、所有保留者：全部不动")
    print()

    if not args.apply:
        print("（未执行。加 --apply 才会真的删）")
        return

    print("开始删除…")
    v_ok, v_bad = delete_batch(view_files, "[视图]") if view_files else (0, 0)
    q_ok, q_bad = delete_batch(q_files, "[隔离区]") if q_files else (0, 0)

    print("\n收空目录…")
    d1 = remove_empty_dirs(VIEW_DUP_DIR) if os.path.isdir(VIEW_DUP_DIR) else 0
    d2 = 0
    for q in QROOTS:
        if os.path.isdir(q):
            d2 += remove_empty_dirs(q)
    print(f"  删除空目录 {d1 + d2:,} 个")

    # 3. 更新库：qpath 置空 + purged_at
    conn = sqlite3.connect(args.db)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
    if "purged_at" not in cols:
        conn.execute("ALTER TABLE files ADD COLUMN purged_at TEXT")
    ts = time.strftime("%Y-%m-%d %H:%M")
    n = conn.execute("UPDATE files SET qpath=NULL, purged_at=? WHERE purged=1", (ts,)).rowcount
    conn.commit()
    conn.close()
    print(f"  数据库标记 {n:,} 行已彻底删除（purged_at={ts}）")

    # 4. 复核：是否还有链接残留
    print("\n复核…")
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    keys = {"97_重复图": 0, "隔离区": 0}
    for (p,) in conn.execute("SELECT path FROM files WHERE dup_kind='dup'"):
        if "97_重复图" in p:
            keys["97_重复图"] += 1
    conn.close()
    left = sum(len(walk_files(q)) for q in QROOTS if os.path.isdir(q))
    print(f"  隔离区剩余文件 : {left:,}（应为 0）")
    print(f"  97_重复图 目录 : {'已删除' if not os.path.isdir(VIEW_DUP_DIR) else str(len(walk_files(VIEW_DUP_DIR))) + ' 个残留'}")
    print("\n完成。" if (left == 0 and v_bad == 0 and q_bad == 0) else "\n有残留，见上方明细。")


if __name__ == "__main__":
    main()
