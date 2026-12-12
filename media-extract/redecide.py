# -*- coding: utf-8 -*-
"""改规则后重新分档：不重跑模型，只按库里的原始分数重算档位，秒级完成。

用法：
  python redecide.py --dry      # 只看变化，不写库
  python redecide.py            # 写库
  python redecide.py --stats    # 只看当前分布
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core import judge as J  # noqa: E402
from core.store import Store  # noqa: E402


def decide_from_scores(s):
    """从存库的原始分数重算档位，规则与 judge._decide 保持一致。

    ★ 画风必须重新推断，不能沿用库里的 kind 列：
    旧版把 photo_det == "drawings" 当二次元，漏了 "hentai"，
    导致插画被写死成 photo。若沿用旧 kind，重算只会重复同一个错误。
    """
    na = s.get("nsfw_adult")
    ne = s.get("nsfw_edge")
    ca = s.get("clip_adult")
    ce = s.get("clip_edge")
    stage = s.get("stage1")

    # 视频聚合记录只有四个最高分，没有画风/版式信息，重算会失真 -> 保持原判
    if not s.get("photo_det") and not s.get("stage1"):
        return None, "no_kind"

    kind = J.derive_kind(s)

    # 画风变了就按新画风重取 NSFW 信号（旧库的 na 是按错画风算出来的）
    if kind != (s.get("kind") or "photo") or na is None:
        na, ne = J.nsfw_signals(kind,
                                s.get("porn") or 0.0, s.get("sexy") or 0.0,
                                s.get("r18") or 0.0, s.get("r15") or 0.0)

    if na is None:
        return None, "no_scores"
    if ca is None:
        # 没跑过 CLIP 的（低分直接放行），保持原判
        return ("none", "low_nsfw") if na < 0.12 and (ne or 0) < 0.25 else (None, "no_clip")

    th_adult = J.ADULT_ANIME if kind == "anime" else J.ADULT_PHOTO
    th_edge = J.EDGE_ANIME if kind == "anime" else J.EDGE_PHOTO
    visual_doc = stage in J.DOC_STAGE1 or stage == J.STAGE_NONHUMAN
    th_clip = J.CLIP_ADULT_MIN_ANIME if kind == "anime" else J.CLIP_ADULT_MIN_PHOTO
    if visual_doc:
        th_clip = max(th_clip, J.CLIP_ADULT_MIN_DOC)

    if na >= th_adult and ca >= th_clip:
        return "adult", "nsfw_clip_agree"
    if ca >= J.CLIP_ADULT_STRONG and ca >= th_clip and na >= 0.30:
        return "adult", "clip_strong"
    if ne >= th_edge and ce >= J.CLIP_EDGE_MIN:
        return "edge", "nsfw_clip_agree"
    if ce >= 0.55 and na >= 0.15:
        return "edge", "clip_edge"
    if ne >= 0.85 and ce >= 0.30:
        return "edge", "nsfw_edge_high"
    if na >= J.SUSPECT_NSFW or ca >= J.CLIP_SUSPECT or ce >= J.SUSPECT_NSFW or ne >= 0.45:
        return "suspect", "gray_zone"
    if visual_doc and na >= 0.60:
        return "suspect", "doc_like_high_nsfw"
    return "none", "below_all"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true", help="只看变化，不写库")
    ap.add_argument("--stats", action="store_true", help="只看当前分布，不重算")
    ap.add_argument("--reset", action="store_true",
                    help="重算后把三档的「已搬运」标记全部清零"
                         "（归档目录已被删掉、要整体重搬时用）")
    args = ap.parse_args()

    s = Store()
    if args.stats:
        for t, v in sorted(s.stats().items()):
            print(f"  {t:10s} {v['n']:>7,} 个  {v['bytes']/2**30:>8.2f} GB")
        return

    rows = s.conn.execute("select path,tier,reason,scores from files").fetchall()
    manual = s.manual_paths()
    changes = []
    skipped = {}
    for path, tier, reason, sc in rows:
        if path in manual:
            continue          # 人工改过的档位，规则重算不许覆盖
        if not sc:
            continue
        try:
            scores = json.loads(sc)
        except Exception:
            continue
        new_tier, new_reason = decide_from_scores(scores)
        if new_tier is None:
            skipped[new_reason] = skipped.get(new_reason, 0) + 1
            continue
        if new_tier != tier:
            changes.append((tier, new_tier, path, reason, new_reason))

    if skipped:
        print("跳过（不重算）：" + "，".join(f"{k} {v:,}" for k, v in skipped.items()))

    if not changes:
        print("没有变化。")
        if not args.dry and args.reset:
            _reset_flags(s)
        return

    from collections import Counter
    c = Counter((a, b) for a, b, *_ in changes)
    print(f"共 {len(changes):,} 条变化：")
    for (a, b), n in c.most_common():
        print(f"  {a:8s} -> {b:8s}  {n:>6,}")
    if args.dry:
        print("\n（dry-run，未写库）")
        return

    with s._lock:
        for _, new_tier, path, _, new_reason in changes:
            s.conn.execute("update files set tier=?, reason=?, extracted=0 where path=?",
                           (new_tier, new_reason, path))
        s.conn.commit()
    print("\n已写库（档位变过的记录，搬运标记已清零）。")

    print("\n=== 重算后分布 ===")
    for t, v in sorted(s.stats().items()):
        print(f"  {t:10s} {v['n']:>7,} 个  {v['bytes']/2**30:>8.2f} GB")

    if args.reset:
        _reset_flags(s)


def _reset_flags(s):
    """把三档的搬运标记全清零：归档目录删掉后要整体重搬时必须做。"""
    from core.store import DEFAULT_TIERS
    done = s.reset_extracted(DEFAULT_TIERS)
    total = sum(done.values())
    print(f"\n已清搬运标记 {total:,} 条"
          f"（成人向 {done.get('adult', 0):,} / 擦边 {done.get('edge', 0):,}"
          f" / 疑似 {done.get('suspect', 0):,}），下次搬运会重新落盘。")


if __name__ == "__main__":
    main()
