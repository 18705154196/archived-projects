"""真实数据只读度量脚本（交付物；不改任何产品代码、不落任何样本）。

用途：量化「多正片夹」口径在真实数据上的影响，回答 team-lead 的问题——
  1. 总视频夹数 / 单正片夹数 / 多正片夹数 / 最终入组数各是多少；
  2. 阈值从 50% 放宽到 35%，入组数变化多少、有没有引入明显误判主视频。

做法：
  · 夹级分类直接调生产函数 `videos.classify_folder`（零 I/O），保证口径一致；
  · 「入组数」用真实 `VideoAnalyzer.run()` 跑两遍（MAIN_SHARE=0.50 / 0.35），
    为了不读满 20GB，把 cmp_cap 压到 1MB（分组只看 head_fp 桶 + 关系，
    触顶只影响证据级别不影响"是否同组"）；
  · 全程只读：不写库（library=None）、不删不改。

用法：
  PYTHONPATH=D:/file-dedupe/src python tests/measure_real_data.py
"""
import json
import os
import sys
import time

_PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_PROJ, "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fdpaths                       # noqa: E402  落盘根总闸
from dedupe2 import util, videos as V

MB = 1024 ** 2
GB = 1024 ** 3
TREES = [fdpaths.path(fdpaths.FIXTURES), r"D:\qq-video-collector\output"]
SKIP_DIRS = {".git", "__pycache__", "$RECYCLE.BIN", "System Volume Information"}


class Rec(object):
    """最小 FileRec 替身：只提供 VideoFile 需要的字段。"""
    __slots__ = ("path", "name", "size", "mtime", "serial", "vol", "kind",
                 "drive", "ext")

    def __init__(self, path, size, mtime, kind):
        self.path = path
        self.name = os.path.basename(path)
        self.size = int(size)
        self.mtime = float(mtime)
        self.serial = 0
        self.vol = util.drive_of(path)
        self.kind = kind
        self.drive = self.vol
        _, ext = util.split_name_ext(self.name)
        self.ext = (ext or "").lower()


def ext_of(path):
    return (os.path.splitext(path)[1] or "").lower()


def walk_folders(root):
    """{folder: [(path, size, mtime)]}，只收直接子文件（与扫描器一致）。"""
    out = {}
    for cur, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        items = []
        for nm in files:
            p = os.path.join(cur, nm)
            try:
                st = os.stat(p)
            except OSError:
                continue
            items.append((p, st.st_size, st.st_mtime))
        out[cur] = items
    return out


def classify(folders, roots, share):
    """按给定 share 做夹级分类，返回每夹的 (n_video, total, vmax, multi)。"""
    old = V.MAIN_SHARE
    V.MAIN_SHARE = share
    res = {}
    try:
        for folder, items in folders.items():
            if not items:
                continue
            vfs = []
            for p, size, mt in items:
                kind = "video" if (ext_of(p) in V.VIDEO_EXTS) else "other"
                vfs.append(V.VideoFile(Rec(p, size, mt, kind), folder=folder))
            try:
                _roles, main, multi, prot = V.classify_folder(
                    vfs, {"folder": folder, "roots": roots})
            except Exception as exc:      # 分类异常单独记账，不静默
                res[folder] = {"error": repr(exc)}
                continue
            vids = sorted([v.size for v in vfs if v.kind == "video"], reverse=True)
            if not vids:
                continue
            res[folder] = {
                "n_video": len(vids),
                "total": sum(vids),
                "vmax": vids[0],
                "v2": vids[1] if len(vids) > 1 else 0,
                "multi": bool(multi),
                "protected": bool(prot),
                "main": (main.name if main is not None else None),
            }
    finally:
        V.MAIN_SHARE = old
    return res


def summarize(tag, folders, roots):
    c50 = classify(folders, roots, 0.50)
    c35 = classify(folders, roots, 0.35)
    ok50 = {k: v for k, v in c50.items() if "error" not in v}
    ok35 = {k: v for k, v in c35.items() if "error" not in v}

    def count(d, key):
        return sum(1 for v in d.values() if v.get(key))

    out = {
        "tree": tag,
        "video_folders": len(ok50),
        "video_files": sum(v["n_video"] for v in ok50.values()),
        "protected_folders": count(ok50, "protected"),
        "single_main_50": len(ok50) - count(ok50, "multi") - count(ok50, "protected"),
        "multi_main_50": count(ok50, "multi"),
        "multi_main_35": count(ok35, "multi"),
        "errors": len(c50) - len(ok50),
        "rescued": [],
        "near_tie": [],
    }
    for folder, v in ok50.items():
        if v.get("protected") or not v.get("multi"):
            continue
        v35 = ok35.get(folder) or {}
        if v35.get("multi"):
            continue
        r1 = v["vmax"] / float(v["total"]) if v["total"] else 0
        r2 = v["v2"] / float(v["total"]) if v["total"] else 0
        item = {"dir": folder, "n": v["n_video"],
                "total": util.human_size(v["total"]),
                "top1": util.human_size(v["vmax"]),
                "top1_share": round(r1, 3),
                "top2_share": round(r2, 3),
                "tie": round(v["vmax"] / float(v["v2"] or 1), 2)}
        out["rescued"].append(item)
        if item["tie"] < 1.15:
            out["near_tie"].append(item)
    out["rescued_count"] = len(out["rescued"])
    out["near_tie_count"] = len(out["near_tie"])
    return out


def real_groups(root, share, cap=1 * MB):
    """真跑一遍归集，只数"组数 / 多正片夹 / 读盘"，不写库。"""
    old = V.MAIN_SHARE
    V.MAIN_SHARE = share
    t0 = time.time()
    try:
        folders = walk_folders(root)
        recs = []
        for folder, items in folders.items():
            for p, size, mt in items:
                kind = "video" if (ext_of(p) in V.VIDEO_EXTS) else "other"
                recs.append(Rec(p, size, mt, kind))
        ana = V.VideoAnalyzer(
            None, cfg={"cmp_cap": cap, "cmp_seconds": 60,
                       "io_budget": 24 * GB, "use_cache": False})
        out = ana.run(recs, roots=[root])
        groups = out.get("groups") or []
        return {
            "share": share,
            "groups": len(groups),
            "groups_with_2plus": sum(1 for g in groups if g.get("count", 0) >= 2),
            "parts": sum(int(g.get("count") or 0) for g in groups),
            "multi_main_folders": out.get("stats", {}).get(
                "video_multi_main_folders"),
            "video_parts": out.get("stats", {}).get("video_parts"),
            "io": util.human_size(out.get("stats", {}).get("video_io_bytes") or 0),
            "seconds": round(time.time() - t0, 1),
        }
    finally:
        V.MAIN_SHARE = old


def detail(tree):
    """逐夹明细 + 阈值敏感性网格（只读，不跑比对）。"""
    folders = walk_folders(tree)
    rows = []
    for folder, items in folders.items():
        vids = []
        for p, size, mt in items:
            if ext_of(p) in V.VIDEO_EXTS:
                vids.append(size)
        if not vids:
            continue
        vids.sort(reverse=True)
        total = sum(vids)
        rows.append({
            "dir": folder.replace(tree, "."),
            "n": len(vids),
            "total": util.human_size(total),
            "top1_share": round(vids[0] / float(total), 3),
            "top2_share": round((vids[1] / float(total)) if len(vids) > 1 else 0, 3),
            "tie": round(vids[0] / float(vids[1]) if len(vids) > 1 else 0, 2),
            "median": util.human_size(vids[len(vids) // 2]),
        })
    rows.sort(key=lambda r: -r["n"])
    print("\n===== 逐夹明细：%s =====" % tree)
    for r in rows:
        print(json.dumps(r, ensure_ascii=False))

    print("\n----- 阈值敏感性（能进归集的夹数 / 被排除的夹数）-----")
    grid = []
    for th in (0.50, 0.35, 0.25, 0.15, 0.10, 0.05):
        inc = [r for r in rows if r["top1_share"] >= th]
        grid.append({"th": th, "folders_in": len(inc),
                     "folders_excluded": len(rows) - len(inc)})
        print(json.dumps(grid[-1], ensure_ascii=False))

    print("\n----- 若改成「n_video ≤ K 才按多正片排除」-----")
    for k in (2, 3, 5, 8, 10, 10 ** 6):
        inc = [r for r in rows
               if r["n"] <= k or r["top1_share"] >= 0.50]
        files = sum(r["n"] for r in inc)
        print(json.dumps({"K": ("∞" if k > 1000 else k),
                          "folders_in": len(inc),
                          "excluded": len(rows) - len(inc),
                          "files_in": files}, ensure_ascii=False))
    return rows


def dup_potential(tree):
    """被排除夹里的文件到底有没有重复？只看 (size, 头 256KB) 分桶，零写入。

    这一步回答的是"排除多正片夹"的真实代价：
    如果被排除的 258 个文件里有大量 (size, head_fp) 相同的桶，
    那就说明"整夹排除"把本该成组的重复对也一起丢了。
    """
    from dedupe2 import hashing
    folders = walk_folders(tree)
    buckets = {}
    folder_flag = {}
    for folder, items in folders.items():
        k = folder
        folder_flag[k] = None
        for p, size, mt in items:
            if ext_of(p) not in V.VIDEO_EXTS:
                continue
            try:
                fp = hashing.head_fp(p, size)   # 必须带 size，否则恒 None
            except Exception:
                fp = None
            buckets.setdefault((size, fp), []).append((p, folder))

    # 标出每个夹在 50% 规则下是否被判"多正片"
    for folder, items in folders.items():
        vids = [sz for p, sz, mt in items if ext_of(p) in V.VIDEO_EXTS]
        if not vids:
            continue
        total = sum(vids)
        folder_flag[folder] = (max(vids) < total * 0.50)

    dup = [v for v in buckets.values() if len(v) > 1]
    dup_files = sum(len(v) for v in dup)
    cross = [v for v in dup if len(set(f for _p, f in v)) > 1]
    in_multi = [v for v in dup if any(folder_flag.get(f) for _p, f in v)]
    print("\n===== 重复潜力：%s =====" % tree)
    print(json.dumps({
        "video_files": sum(len(v) for v in buckets.values()),
        "dup_buckets": len(dup),
        "dup_files": dup_files,
        "cross_folder_buckets": len(cross),
        "buckets_touching_multi_main_folders": len(in_multi),
        "multi_main_folders": sum(1 for v in folder_flag.values() if v),
    }, ensure_ascii=False))
    print("  最大的 5 个重复桶：")
    for v in sorted(dup, key=lambda x: -len(x))[:5]:
        dirs = sorted(set(os.path.dirname(p).replace(tree, ".") for p, _f in v))
        print("   n=%d size=%.1fMB dirs=%r"
              % (len(v), os.path.getsize(v[0][0]) / float(MB), dirs[:4]))


def main(argv):
    rows = []
    for tree in TREES:
        if not os.path.isdir(tree):
            print("跳过（不存在）：%s" % tree)
            continue
        folders = walk_folders(tree)
        rows.append(summarize(tree, folders, [tree]))
    print(json.dumps(rows, ensure_ascii=False, indent=2))

    print("\n===== 真跑归集（cmp_cap=1MB 只为提速，分组口径不变）=====")
    live = []
    for tree in TREES:
        if not os.path.isdir(tree):
            continue
        for share in (0.50, 0.35):
            live.append(dict(real_groups(tree, share), tree=tree))
    print(json.dumps(live, ensure_ascii=False, indent=2))

    for tree in TREES:
        if os.path.isdir(tree):
            detail(tree)
            dup_potential(tree)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
