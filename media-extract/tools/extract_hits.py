# -*- coding: utf-8 -*-
r"""把库里所有命中项搬到一个归档根目录，带内容去重与断点续跑。

为什么单独写一个、不用界面上的按钮：
  1. 界面接口把整批清单丢进一个线程，30k 文件时既看不到进度也停不下来；
  2. 这里按「档位 → 大小 → 头尾采样 → 全量 SHA256」逐级去重，重复图只搬一份；
  3. 每搬完一个就立刻写 extracted 标记，中途断了再跑不会重复搬。

已经搬过一次、想换个地方重新搬：
    python\python.exe tools\extract_hits.py --reset --tiers adult          # 只预览
    python\python.exe tools\extract_hits.py --reset --tiers adult --yes    # 真的清标记
重置只清数据库里的标记，磁盘上的源文件和归档副本都不会被删改。

档位写错（例如把 adult 打成 aduit）或者一个有效值都不给时，程序会直接
中止并以退出码 2 结束，不会顺手按三档全搬 —— 剪切模式删源不可逆，不猜。
不带 --tiers 才是三档全搬（默认行为不变）。
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import paths                      # noqa: E402
from core import dedupe as dd               # noqa: E402
from core import extract as ex              # noqa: E402
from core import delutil                    # noqa: E402
from core.store import Store                # noqa: E402

TIER_NAME = {"adult": "成人向", "edge": "擦边", "suspect": "疑似"}
VALID_TIERS = ("adult", "edge", "suspect")

# --kind 用的视频后缀（与归集器保持一致）
VIDEO_EXTS = {".mp4", ".flv", ".mkv", ".avi", ".mov", ".wmv", ".ts",
              ".m4v", ".3gp", ".rmvb", ".rm", ".mpg", ".mpeg", ".webm"}


def human(b):
    return f"{b / 2**30:.2f} GB" if b >= 2**30 else f"{b / 2**20:.1f} MB"


def show_tiers(raw):
    """把 --tiers 的原始值渲染成一行给人看的话（用于中止提示）。"""
    items = list(raw or [])
    if not items:
        return "（一个值都没有）"
    shown = "、".join(repr(x) for x in items)
    return shown if len(shown) <= 120 else shown[:117] + "..."


def pick_tiers(raw):
    """把 --tiers 的原始值收敛成白名单顺序的档位列表，一个都不剩就返回空。

    拼错/大小写不一致/空串都丢掉并打印提示。只要最终一个有效档位都不剩，
    就返回空列表让调用方中止（main 里 return 2）——
    搬运和重置都走这条路：手抖把 adult 打成 aduit 时，
    绝不能顺手按三档全开去搬（剪切不可逆）或去清标记。
    不带 --tiers 时 argparse 的默认值就是三档全开，所以默认行为不变。
    """
    wanted, dropped = [], []
    for it in raw or []:
        t = (it or "").strip().lower()
        if not t:
            continue
        if t in VALID_TIERS:
            if t not in wanted:
                wanted.append(t)
        else:
            dropped.append(it)
    if dropped:
        print(f"  ！无法识别的档位已忽略：{'、'.join(dropped)}"
              f"（只认 {' / '.join(VALID_TIERS)}）")
    if not wanted:
        print(f"  ！没有识别到有效档位：{show_tiers(raw)}")
        print(f"     只接受 {' / '.join(VALID_TIERS)}，多个用空格分隔，"
              f"例如 --tiers adult edge")
        print("     为确保不误搬（剪切模式下删源不可逆），本次已中止，退出码 2；")
        print("     库和磁盘上的文件都没有任何改动。")
        return []
    return [t for t in VALID_TIERS if t in wanted]


def do_reset(tiers, yes):
    """重置已搬运标记：只改数据库里的 extracted 列，不删不改任何文件。

    不加 --yes 时只统计并打印，一条记录都不写，退出码仍是 0，
    方便先看清楚「会清掉多少」再决定。
    """
    print("=== 重置搬运标记（只清库里的标记，磁盘上的文件一个都不动）===")
    print(f"范围：{'、'.join(TIER_NAME.get(t, t) for t in tiers)}")
    st = Store()
    try:
        counts = st.count_extracted(tiers)
        total = sum(counts.values())
        for t in tiers:
            print(f"  {TIER_NAME.get(t, t)}：已搬过 {counts.get(t, 0):,} 条")
        print(f"合计 {total:,} 条")
        if total == 0:
            print("\n当前所选档位没有已搬过的记录，无需重置。")
            return 0
        if not yes:
            print("\n[预览] 未加 --yes，库没有发生任何写入，标记还是原样。")
            print("确认要清掉这些标记，请照下面这条执行（末尾加 --yes）：")
            print(f"  python\\python.exe tools\\extract_hits.py --reset"
                  f" --tiers {' '.join(tiers)} --yes")
            return 0
        done = st.reset_extracted(tiers)
        print("\n=== 已重置 ===")
        for t in tiers:
            print(f"  {TIER_NAME.get(t, t)}：{done.get(t, 0):,} 条")
        print(f"合计 {sum(done.values()):,} 条改回「未搬运」；"
              f"原始文件、归档目录里的副本都没有任何改动。")
        print("\n下一步可执行：tools\\extract_hits.py --tiers adult --out <目录>")
        return 0
    finally:
        st.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=paths.OUT, help="归档根目录")
    ap.add_argument("--per-drive", action="store_true",
                    help="每个源盘各自建暂存根（跨盘只能复制，这样硬链接即 0 字节）")
    ap.add_argument("--mode", choices=["link", "copy", "move"], default="link")
    ap.add_argument("--tiers", nargs="*", default=["adult", "edge", "suspect"])
    ap.add_argument("--kind", choices=["video", "image"],
                    help="只搬某一类：video 视频 / image 图片。"
                         "不给就两类一起搬（默认行为不变）")
    ap.add_argument("--no-dedupe", action="store_true", help="跳过去重（快，但重复图会各搬一份）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--reset", action="store_true",
                    help="把所选档位的「已搬运」标记清零（只改库，不动文件）；"
                         "不加 --yes 只预览")
    ap.add_argument("--yes", action="store_true",
                    help="配合 --reset 使用：确认真的写库")
    args = ap.parse_args()

    # 档位参数拼错/为空时一律中止（退出码 2），绝不回退三档全开：
    # 搬运会删源、重置会改标记，两种都不可逆，不能靠猜。
    tiers = pick_tiers(args.tiers)
    if not tiers:
        return 2

    if args.reset:
        # 重置是独立模式：不读 --out / --mode，也不走后面的搬运流程
        return do_reset(tiers, args.yes)

    if args.yes:
        print("  ！--yes 只在 --reset 时有意义，本次搬运忽略它")
    args.tiers = tiers

    out = args.out
    print(f"归档根：{out if not args.per_drive else '按源盘分建'}   "
          f"方式：{args.mode}   去重：{'否' if args.no_dedupe else '是'}")

    def root_of(path):
        """源盘在 D 就落项目的 out；其它盘在各自盘根建暂存目录。

        跨盘只能复制，50GB 视频复制一份纯属浪费；同盘硬链接是 0 字节。
        最终「剥离」时再统一收拢到一个地方即可。
        """
        if not args.per_drive:
            return out
        drive = os.path.splitdrive(path)[0].upper()
        if drive in ("D:", ""):
            return out
        return os.path.join(drive + os.sep, "媒体提取")

    st = Store()
    rows = st.pending_tiers(args.tiers)
    if args.kind:
        # 视频和图片常常要落到不同位置（视频体积大、通常单独一个盘），
        # 所以按扩展名分成两批搬；判定库里没有单独的 kind 字段可用，这里按后缀判。
        want_video = args.kind == "video"
        before = len(rows)
        rows = [r for r in rows
                if (os.path.splitext(r[0])[1].lower() in VIDEO_EXTS) == want_video]
        print(f"按类型过滤[{args.kind}]：{before:,} → {len(rows):,}")
    if not rows:
        print("没有待搬运的命中项")
        return 0
    print(f"待搬运 {len(rows):,} 个")

    # 视频缩略图：对应视频也在清单里时，缩略图不单独搬（内容重复、视频本体更完整）
    rows, mirror = ex.drop_mirror_thumbs(rows)
    if mirror:
        print(f"其中 {len(mirror):,} 张是视频缩略图（对应视频已收录），不单独搬")
        for p in mirror:
            # 剪切模式下这些缩略图不搬就不能标已处理，否则它们会留在原地被遗忘
            st.mark_extracted(p, args.mode != "move")
    if args.limit:
        rows = rows[:args.limit]

    # ---- 去重：先算好哪些是重复副本，只保留一份
    dup_of = {}
    if not args.no_dedupe:
        by_tier = {}
        for p, t, _sc in rows:
            by_tier.setdefault(t, []).append(p)
        for t, ps in by_tier.items():
            t0 = time.time()
            print(f"  去重[{TIER_NAME.get(t, t)}] {len(ps):,} 个 ...", flush=True)
            n_g = 0
            for g in dd.group_duplicates(ps, lambda m: print("   ", m, flush=True)):
                n_g += 1
                keeper = dd.pick_keeper(g)
                for p in g:
                    if p != keeper:
                        dup_of[p] = keeper
            print(f"    成组 {n_g:,}，重复副本 {sum(1 for p in ps if p in dup_of):,}，"
                  f"{time.time() - t0:.0f}s", flush=True)

    # ---- 逐个落盘
    ok = dupn = fail = 0
    by_how = {}
    by_tier_n = {}
    total_b = 0
    t0 = time.time()
    for i, (path, tier, _sc) in enumerate(rows, 1):
        if path in dup_of:
            # 内容与保留项完全一致：复制/链接模式下不动源文件，只标已处理
            if args.mode == "move" and delutil.rm_file(path):
                st.mark_extracted(path, True)
                dupn += 1
            else:
                st.mark_extracted(path, True)
                dupn += 1
            continue
        try:
            dst, how = ex.place(path, root_of(path), tier, args.mode)
        except Exception as e:                                  # noqa: BLE001
            dst, how = None, f"{type(e).__name__}: {e}"
        if dst:
            st.mark_extracted(path, True)
            ok += 1
            by_how[how] = by_how.get(how, 0) + 1
            by_tier_n[tier] = by_tier_n.get(tier, 0) + 1
            try:
                total_b += os.path.getsize(dst)
            except OSError:
                pass
        else:
            fail += 1
            if fail <= 20:
                print(f"  失败 {path}：{how}")
        if i % 200 == 0:
            el = time.time() - t0
            print(f"  [{i:,}/{len(rows):,}] 成 {ok:,} 重 {dupn:,} 败 {fail} "
                  f"{i / el:.0f} 个/秒", flush=True)

    st.close()
    print("\n=== 归集结果 ===")
    print(f"落盘 {ok:,}   重复副本跳过 {dupn:,}   失败 {fail}")
    for t in args.tiers:
        if by_tier_n.get(t):
            print(f"  {TIER_NAME.get(t, t)}：{by_tier_n[t]:,}")
    print(f"方式 {by_how}")
    print(f"体积 {human(total_b)}   耗时 {(time.time() - t0) / 60:.1f} 分钟")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.exit(main())
