# -*- coding: utf-8 -*-
"""彻底真重复副本（只处理 dup_kind='dup'，疑似重复一动不动）。

设计原则（为什么不直接删）：
  1. 真重复是 SHA1 相同、或 pHash 命中且像素级复核通过（MAE<=0.010）的副本，
     但仍可能是"同一张图的不同压缩版本"——保留者按像素数最大选，
     万一某个组的保留者本身有问题，直接删就找不回了。
  2. 所以统一走**同盘改名进隔离区**：Windows 同卷 MoveFile 只改目录项，
     瞬时完成、不复制、不额外占空间，且随时可以整体搬回。
  3. 确认无误后，清空隔离区目录即可真正释放空间（见 --purge-quarantine）。

用法：
  --dry                 只出计划与统计，不动文件
  --apply               执行移动到隔离区
  --restore <清单.csv>  按清单把文件搬回原位（回滚）
"""
import argparse
import csv
import os
import sqlite3
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from gui.archiver import _rows, build_plan  # noqa: E402

QUARANTINE_DIRNAME = "_dup_quarantine"
BATCH = 800  # 每批提交数量（用户要求：单批控制在 1000 以内）


def _existing_cols(conn):
    return {r[1] for r in conn.execute("PRAGMA table_info(files)")}


def ensure_cols(db):
    """给库补上 purged / qpath 两列（幂等）。"""
    conn = sqlite3.connect(db)
    cols = _existing_cols(conn)
    added = []
    if "purged" not in cols:
        conn.execute("ALTER TABLE files ADD COLUMN purged INTEGER DEFAULT 0")
        added.append("purged")
    if "qpath" not in cols:
        conn.execute("ALTER TABLE files ADD COLUMN qpath TEXT")
        added.append("qpath")
    conn.commit()
    conn.close()
    return added


def quarantine_root(drive):
    """隔离区根目录：每个盘各一个，保证同盘改名。"""
    return f"{drive}\\" + QUARANTINE_DIRNAME


def qpath_for(path):
    """原路径 -> 隔离区路径（保留相对目录结构，方便回滚与人工核对）。"""
    drive, rest = os.path.splitdrive(os.path.abspath(path))
    rest = rest.lstrip("\\/")
    return os.path.join(quarantine_root(drive), rest)


def build_targets(db):
    """返回 (targets, skipped)。

    targets: [(path, size, cat, keeper)]  —— 需要移走的副本
    skipped: [(path, reason)]
    """
    rows = _rows(db)
    plan = build_plan(rows, keep_dup=True)  # 与归档同一套择优口径
    by_path = {r[0]: r for r in rows}

    # 先把保留者集合算出来
    keepers = {note.split("→ ", 1)[1] for p, c, s, w, h, act, note in plan
               if act == "dup" and "→ " in note}

    targets, skipped = [], []
    for p, c, s, w, h, act, note in plan:
        if act != "dup":
            continue
        keeper = note.split("→ ", 1)[1] if "→ " in note else ""
        if not keeper:
            skipped.append((p, "无保留者指向"))
            continue
        if keeper == p:
            skipped.append((p, "保留者指向自身"))
            continue
        # 保留者必须真实存在，否则整组不动（宁可少删，不可误删）
        if not os.path.exists(keeper):
            skipped.append((p, f"保留者不存在: {keeper}"))
            continue
        if not os.path.exists(p):
            skipped.append((p, "源文件已不存在"))
            continue
        if QUARANTINE_DIRNAME in p.lower():
            skipped.append((p, "已在隔离区内"))
            continue
        src_drive = os.path.splitdrive(p)[0].upper()
        dst_drive = os.path.splitdrive(qpath_for(p))[0].upper()
        if src_drive != dst_drive and src_drive != "C:":
            skipped.append((p, f"跨盘({src_drive}->{dst_drive})，拒绝移动"))
            continue
        targets.append((p, s or 0, c, keeper))
    return targets, skipped, by_path, keepers


def write_manifest(targets, path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["原路径", "隔离区路径", "保留者路径", "分类", "字节"])
        for p, s, c, keeper in targets:
            w.writerow([p, qpath_for(p), keeper, c, s])
    return path


def check_existing_qpaths(db, targets):
    """已经移过的（库里有 qpath）不再重复处理。"""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    cols = _existing_cols(conn)
    done = set()
    if "qpath" in cols:
        done = {r[0] for r in conn.execute(
            "SELECT path FROM files WHERE qpath IS NOT NULL AND qpath!=''")}
    conn.close()
    return [t for t in targets if t[0] not in done], len([t for t in targets if t[0] in done])


def apply_move(db, targets):
    """按批移动，每批 < 1000。返回 (moved, failed)。"""
    conn = sqlite3.connect(db)
    moved, failed = [], []
    t0 = time.time()
    batch = []

    def flush(b):
        if not b:
            return
        conn.executemany("UPDATE files SET purged=1, qpath=? WHERE path=?",
                         [(q, p) for p, q, _k in b])
        conn.commit()

    for i, (p, s, c, keeper) in enumerate(targets, 1):
        q = qpath_for(p)
        try:
            os.makedirs(os.path.dirname(q), exist_ok=True)
            if os.path.exists(q):
                base, ext = os.path.splitext(q)
                n = 2
                while os.path.exists(f"{base}__{n}{ext}"):
                    n += 1
                q = f"{base}__{n}{ext}"
            os.rename(p, q)  # 同盘 = 改目录项，瞬时
            moved.append((p, q, keeper))
            batch.append((p, q, keeper))
        except Exception as e:
            failed.append((p, str(e)))
            continue
        if len(batch) >= BATCH:
            flush(batch)
            batch = []
            el = time.time() - t0
            print(f"  进度 {i:,}/{len(targets):,}  已移 {len(moved):,}  失败 {len(failed)}  "
                  f"{i/max(el,1e-6):.0f} 个/秒", flush=True)
    flush(batch)
    conn.close()
    return moved, failed


def restore(db, manifest):
    """按清单把文件从隔离区搬回原位。"""
    n_ok = n_bad = 0
    conn = sqlite3.connect(db)
    with open(manifest, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            src, dst = row["隔离区路径"], row["原路径"]
            if not os.path.exists(src):
                if os.path.exists(dst):
                    continue
                n_bad += 1
                continue
            try:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                if os.path.exists(dst):
                    n_bad += 1
                    continue
                os.rename(src, dst)
                conn.execute("UPDATE files SET purged=0, qpath=NULL WHERE path=?", (dst,))
                n_ok += 1
            except Exception:
                n_bad += 1
    conn.commit()
    conn.close()
    return n_ok, n_bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "index.db"))
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--restore", metavar="CSV")
    ap.add_argument("--out", default=os.path.join(ROOT, "report"))
    args = ap.parse_args()

    if args.restore:
        ok, bad = restore(args.db, args.restore)
        print(f"回滚完成：搬回 {ok:,} 个，跳过/失败 {bad:,} 个")
        return

    added = ensure_cols(args.db)
    if added:
        print(f"数据库新增列：{', '.join(added)}")

    targets, skipped, _by_path, keepers = build_targets(args.db)
    targets, already = check_existing_qpaths(args.db, targets)

    total_bytes = sum(t[1] for t in targets)
    print(f"确定重复副本：{len(targets):,} 个，{total_bytes/2**30:.2f} GB")
    print(f"涉及重复组  ：{len(keepers):,} 组（每组保留分辨率最大的那张）")
    if already:
        print(f"已处理过    ：{already:,} 个（跳过）")
    if skipped:
        print(f"校验未通过  ：{len(skipped):,} 个（不动）")
        for p, why in skipped[:8]:
            print(f"    - {os.path.basename(p)}: {why}")

    if args.dry or not args.apply:
        by_drive = {}
        for p, s, _c, _k in targets:
            d = os.path.splitdrive(p)[0].upper()
            n, b = by_drive.get(d, (0, 0))
            by_drive[d] = (n + 1, b + s)
        print("\n按盘分布（隔离区就近建在同盘）：")
        for d in sorted(by_drive, key=lambda x: -by_drive[x][0]):
            n, b = by_drive[d]
            print(f"  {d}  {n:>6,} 个  {b/2**30:>6.2f} GB  -> {quarantine_root(d)}")
        print("\n（未执行。加 --apply 才会真的移动）")
        return

    ts = time.strftime("%Y%m%d_%H%M")
    mf = os.path.join(args.out, f"重复清理清单_{ts}.csv")
    # 先写清单再动文件：任何模式下都不允许无清单操作
    write_manifest(targets, mf)
    print(f"清单已写：{mf}")

    print(f"\n开始移动（每批 {BATCH}）…")
    moved, failed = apply_move(args.db, targets)
    print(f"\n完成：移动 {len(moved):,} 个，失败 {len(failed):,} 个")
    for p, e in failed[:5]:
        print(f"    ! {os.path.basename(p)}: {e}")

    # 把实际成功的结果补回清单（含改名冲突后的真实隔离路径）
    with open(mf, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["原路径", "隔离区路径", "保留者路径", "分类", "字节"])
        for p, q, keeper in moved:
            w.writerow([p, q, keeper, "", ""])
    print(f"清单已更新为实际结果：{mf}")
    print("\n注意：隔离区仍占用空间。核对无误后清空隔离区才真正释放。")


if __name__ == "__main__":
    main()
