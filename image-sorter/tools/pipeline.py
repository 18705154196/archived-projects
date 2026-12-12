# -*- coding: utf-8 -*-
"""
离线图片分类流水线（断点续跑）。

分两阶段，信号先落库，决策后算：
  阶段 A：人脸 + 画风 + 成人向 + 感知哈希   （约 290ms/张）
  阶段 B：CLIP 内容零样本（非人物细分/截图识别）（约 230ms/张）

子命令：
  import      从 candidates.csv 导入待处理清单
  a           跑阶段 A（多进程）
  b           跑阶段 B（多进程）
  decide      按库里的信号算最终分类，出 CSV + 统计
  status      看进度

设计要点：模型只管产分数，规则只管读分数。规则改了跑 decide 即可，不用重跑模型。
"""
import os
import sys
import csv
import json
import time
import sqlite3
import argparse
import multiprocessing as mp

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

DB = r"D:\image-sorter\db\images.db"
CAND = r"D:\image-sorter\report\candidates.csv"

SCHEMA = """
CREATE TABLE IF NOT EXISTS img(
  path TEXT PRIMARY KEY,
  source TEXT, size INTEGER, mtime INTEGER, ext TEXT,
  w INTEGER, h INTEGER, alpha INTEGER, phash TEXT,
  kind TEXT, det TEXT, face_n INTEGER, face_score REAL, face_ratio REAL,
  photo_json TEXT, anime_json TEXT, clip_json TEXT,
  adult INTEGER, edge INTEGER,
  stage INTEGER DEFAULT 0, err TEXT, ts REAL
);
CREATE INDEX IF NOT EXISTS idx_stage ON img(stage);
CREATE INDEX IF NOT EXISTS idx_source ON img(source);
"""


def conn():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    c = sqlite3.connect(DB, timeout=60)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    c.executescript(SCHEMA)
    return c


# ------------------------------------------------------------------ import
def cmd_import(args):
    c = conn()
    n = 0
    with open(CAND, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            c.execute(
                """INSERT OR IGNORE INTO img(path,source,size,mtime,ext,stage)
                   VALUES(?,?,?,?,?,0)""",
                (r["path"], r["source"], int(r["size"]), int(r["mtime"]), r["ext"]))
            n += 1
    c.commit()
    total = c.execute("SELECT COUNT(*) FROM img").fetchone()[0]
    print(f"导入 {n} 条，库内共 {total:,} 条")
    c.close()


# ------------------------------------------------------------------ 阶段 A
_W = {}


def _init_a(threads):
    from rating import Rater
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = 200_000_000
    _W["r"] = Rater(threads)


def _work_a(path):
    """返回一行的信号字典。异常一律捕获，单张失败不影响整批。"""
    from rating import evaluate

    out = {"path": path, "stage": 1, "err": ""}
    try:
        r = evaluate(_W["r"], path)
        out.update({
            "kind": r["kind"], "det": r["det"],
            "face_n": r.get("face_count", 0), "face_score": r.get("face_score", 0.0),
            "face_ratio": r.get("face_ratio", 0.0),
            "photo_json": json.dumps(r["photo_probs"], ensure_ascii=False),
            "anime_json": json.dumps(r["anime_probs"], ensure_ascii=False),
            "adult": int(r["adult"]), "edge": int(r["edge"]),
            "w": r.get("w", 0), "h": r.get("h", 0),
            "alpha": r.get("alpha", 0), "phash": r.get("phash", ""),
            "err": r.get("err", ""),
        })
    except Exception as e:
        out["err"] = f"{type(e).__name__}: {e}"[:200]
    return out


def cmd_a(args):
    c = conn()
    rows = c.execute("SELECT path FROM img WHERE stage=0 ORDER BY path").fetchall()
    paths = [r[0] for r in rows]
    if args.limit:
        paths = paths[: args.limit]
    print(f"待处理 {len(paths):,} 张，{args.workers} 进程 × {args.threads} 线程")
    if not paths:
        return
    t0 = time.time()
    done = 0
    batch = []
    SQL = """UPDATE img SET stage=1, kind=?, det=?, face_n=?, face_score=?, face_ratio=?,
             photo_json=?, anime_json=?, adult=?, edge=?, w=?, h=?, alpha=?, phash=?,
             err=?, ts=? WHERE path=?"""
    with mp.Pool(args.workers, initializer=_init_a, initargs=(args.threads,)) as pool:
        for res in pool.imap_unordered(_work_a, paths, chunksize=8):
            batch.append((
                res.get("kind", ""), res.get("det", ""), res.get("face_n", 0),
                res.get("face_score", 0.0), res.get("face_ratio", 0.0),
                res.get("photo_json", ""), res.get("anime_json", ""),
                res.get("adult", 0), res.get("edge", 0),
                res.get("w", 0), res.get("h", 0), res.get("alpha", 0),
                res.get("phash", ""), res.get("err", ""), time.time(),
                res["path"]))
            done += 1
            if len(batch) >= 40:
                c.executemany(SQL, batch)
                c.commit()
                batch.clear()
                el = time.time() - t0
                speed = done / el
                eta = (len(paths) - done) / speed / 3600 if speed else 0
                print(f"  {done}/{len(paths)}  {speed:.1f} 张/秒  已用 {el/60:.0f} 分  预计剩余 {eta:.1f} 小时",
                      flush=True)
    if batch:
        c.executemany(SQL, batch)
        c.commit()
    print(f"阶段 A 完成 {done} 张，用时 {(time.time()-t0)/60:.0f} 分钟")
    c.close()


# ------------------------------------------------------------------ 阶段 B
def _init_b(threads):
    from clip_zero_shot import Clip, ORT_FP32
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = 200_000_000
    _W["c"] = Clip(threads, ORT_FP32)


def _work_b(path):
    out = {"path": path, "err": ""}
    try:
        out["clip_json"] = json.dumps(_W["c"].classify(path), ensure_ascii=False)
    except Exception as e:
        out["err"] = f"{type(e).__name__}: {e}"[:200]
    return out


def cmd_b(args):
    c = conn()
    where = args.where or "stage=1"
    rows = c.execute(f"SELECT path FROM img WHERE {where}").fetchall()
    paths = [r[0] for r in rows]
    print(f"待处理 {len(paths):,} 张，{args.workers} 进程 × {args.threads} 线程")
    if not paths:
        return
    t0 = time.time()
    done = 0
    batch = []
    SQL = "UPDATE img SET stage=2, clip_json=?, err=CASE WHEN ?='' THEN err ELSE ? END WHERE path=?"
    with mp.Pool(args.workers, initializer=_init_b, initargs=(args.threads,)) as pool:
        for res in pool.imap_unordered(_work_b, paths, chunksize=8):
            e = res.get("err", "")
            batch.append((res.get("clip_json") or "", e, e or "", res["path"]))
            done += 1
            if len(batch) >= 40:
                c.executemany(SQL, batch)
                c.commit()
                batch.clear()
                el = time.time() - t0
                speed = done / el
                print(f"  {done}/{len(paths)}  {speed:.1f} 张/秒  已用 {el/60:.0f} 分  预计剩余 {(len(paths)-done)/speed/3600 if speed else 0:.1f} 小时",
                      flush=True)
    if batch:
        c.executemany(SQL, batch)
        c.commit()
    print(f"阶段 B 完成 {done} 张，用时 {(time.time()-t0)/60:.0f} 分钟")
    c.close()


# ------------------------------------------------------------------ 状态
def cmd_status(args):
    c = conn()
    total = c.execute("SELECT COUNT(*) FROM img").fetchone()[0]
    for st, name in ((0, "未处理"), (1, "阶段A完成"), (2, "全流程完成")):
        n = c.execute("SELECT COUNT(*) FROM img WHERE stage=?", (st,)).fetchone()[0]
        print(f"  {name}: {n:,}")
    bad = c.execute("SELECT COUNT(*) FROM img WHERE err IS NOT NULL AND err!=''").fetchone()[0]
    print(f"  出错: {bad:,}  / 总计 {total:,}")
    c.close()


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("import"); p.set_defaults(func=cmd_import)
    p = sub.add_parser("a")
    p.add_argument("--workers", type=int, default=3)
    p.add_argument("--threads", type=int, default=2)
    p.add_argument("--limit", type=int, default=0, help="只跑前 N 张（冒烟测试用）")
    p.set_defaults(func=cmd_a)
    p = sub.add_parser("b")
    p.add_argument("--workers", type=int, default=2)
    p.add_argument("--threads", type=int, default=3)
    p.add_argument("--where", default="stage=1",
                   help="筛选条件，例如 \"stage=1 AND face_n=0 AND adult=0\"")
    p.set_defaults(func=cmd_b)
    p = sub.add_parser("status"); p.set_defaults(func=cmd_status)
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
