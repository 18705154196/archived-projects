"""按新的证件判定规则，重新判定一个已完成任务里的图片，并就地搬移。

用法：
  python tools\复检证件.py --task 4                    # 只按关键词复检（秒级）
  python tools\复检证件.py --task 4 --ocr --workers 6  # 连读字一起（多线程，快）
  python tools\复检证件.py --task 4 --ocr --dry-run    # 只看会怎么动，不落地

只动两类的行：``证件``（判错的退回``图片``）与``图片``（判出的搬进``证件``）。
搬移都是同盘 ``os.replace``，不复制，不改内容。

读字这一步每张独立，用线程池并发；落盘和改库串行走，避免抢数据库锁。
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import classify, common, store as store_mod  # noqa: E402

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".heic"}


def next_volume(out_root: str, cat: str, limit: int) -> str:
    base = os.path.join(out_root, cat)
    nums = sorted(int(d) for d in os.listdir(base) if d.isdigit()) if os.path.isdir(base) else []
    if not nums:
        os.makedirs(base, exist_ok=True)
        return "001"
    last = nums[-1]
    d = os.path.join(base, "%03d" % last)
    used = len([f for f in os.listdir(d) if os.path.isfile(os.path.join(d, f))])
    if limit and used >= limit:
        last += 1
    os.makedirs(os.path.join(base, "%03d" % last), exist_ok=True)
    return "%03d" % last


def judge_one(judge, row):
    dst = str(row["dst_path"])
    if judge.match_keywords(str(row.get("src_path") or ""), os.path.basename(dst)):
        return True
    if judge.mode != "ocr":
        return False
    return judge.match_ocr_text(dst)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", type=int, required=True)
    ap.add_argument("--db", default=os.path.join(common.project_root(), "data", "taskhub.db"))
    ap.add_argument("--ocr", action="store_true", help="启用读字判定（慢，但准）")
    ap.add_argument("--workers", type=int, default=4, help="读字并发数（默认 4）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only-in", default="", help="只复检现在在这个类里的（如 证件）")
    args = ap.parse_args()

    cfg = common.load_config()
    if args.ocr:
        cfg.setdefault("idcard", {})["mode"] = "ocr"
    judge = classify.IdCardJudge(cfg)
    limits = cfg.get("limits") or {}
    lim_img = int(limits.get("image") or 0)
    lim_id = int(limits.get("idcard") or 0)

    st = store_mod.Store(args.db, cfg)
    task = st.get_task(args.task)
    if not task:
        print("任务不存在")
        return 2
    out_root = str(task.get("out_root"))

    rows = []
    for r in st.iter_files(args.task, states=["placed"]):
        if str(r.get("category")) not in ("图片", "证件"):
            continue
        if args.only_in and str(r.get("category")) != args.only_in:
            continue
        ext = os.path.splitext(str(r.get("dst_path") or ""))[1].lower()
        # .dat 是解密后的微信原图（内容是真图，只是沿用源扩展名）；无扩展名同理按内容判。
        if ext not in IMAGE_EXT and ext not in ("", ".dat"):
            continue
        if not os.path.isfile(str(r.get("dst_path") or "")):
            continue
        rows.append(r)

    total = len(rows)
    print("待复检图片: %d 张（模式 %s，并发 %d）" % (total, judge.mode, args.workers), flush=True)

    t0 = time.time()
    results = {}
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [(int(r["id"]), pool.submit(judge_one, judge, r)) for r in rows]
        for fid, fut in futures:
            try:
                results[fid] = bool(fut.result())
            except Exception:  # noqa: BLE001 - 单张出错就当不是证件
                results[fid] = False
            done += 1
            if done % 2000 == 0:
                rate = done / max(1e-6, time.time() - t0)
                left = (total - done) / max(1e-6, rate)
                print("读字 %d/%d（%.0f 张/秒，剩约 %.1f 分钟）"
                      % (done, total, rate, left / 60.0), flush=True)

    print("读字完成，用时 %.1f 分钟；开始搬文件" % ((time.time() - t0) / 60), flush=True)
    moved = 0
    for r in rows:
        fid = int(r["id"])
        is_id = results.get(fid, False)
        cat = str(r.get("category"))
        target = "证件" if is_id else "图片"
        if target == cat:
            continue
        dst = str(r["dst_path"])
        vol = next_volume(out_root, target, lim_id if target == "证件" else lim_img)
        new_dir = os.path.join(out_root, target, vol)
        os.makedirs(new_dir, exist_ok=True)
        new_path = os.path.join(new_dir, os.path.basename(dst))
        n = 2
        while os.path.exists(new_path):
            stem, ext = os.path.splitext(os.path.basename(dst))
            new_path = os.path.join(new_dir, "%s (%d)%s" % (stem, n, ext))
            n += 1
        print("%s -> %s   %s" % (cat, target, os.path.basename(dst)[:60]), flush=True)
        if not args.dry_run:
            os.replace(dst, new_path)
            st.mark_state(fid, "placed", dst_path=new_path,
                          category=target, volume="%s/%s" % (target, vol))
        moved += 1
        if moved % 100 == 0:
            print("... 已搬 %d 件" % moved, flush=True)

    st.close()
    print("完成：复检 %d 张，搬移 %d 张%s，总用时 %.1f 分钟"
          % (total, moved, "（dry-run，未落地）" if args.dry_run else "",
             (time.time() - t0) / 60))
    return 0


if __name__ == "__main__":
    sys.exit(main())