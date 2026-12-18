# -*- coding: utf-8 -*-
"""
MediaScout 阈值校准工具
------------------------------------------------------------
用途：在你自己的素材上量一遍各类得分，看看现有阈值是否合适。
不会修改任何文件，只打印统计结果。

用法（在 C:\\本地模型区\\MediaScout 目录下）：
    runtime\\py312\\python.exe tools\\校准.py "E:\\某个素材目录" [样本数]

读法：
  max     该类在所有帧/图里的最高分 —— 现有阈值要高于"负样本的 max"
  top2    最强 2 帧均值 —— 程序实际用于视频判定的口径
  ≥阈值   有多少帧超过 rules.json 里的阈值

建议：
  1) 找一批"确定不含目标元素"的素材，跑一遍；
  2) 看该类的 max/top2，把 min_score 设成比它高 0.03~0.05；
  3) 再找几个"确定含有"的，确认分数确实更高。
"""
import os, sys, json

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))
from core import ClipOnnx, walk_media, load_image, video_frames, aggregate_frames
import numpy as np

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return
    root = sys.argv[1]
    limit = int(sys.argv[2]) if len(sys.argv) > 2 else 6
    if not os.path.isdir(root):
        print("目录不存在:", root)
        return

    rules = json.load(open(os.path.join(BASE, "config", "rules.json"), encoding="utf-8"))
    presets = rules["presets"]
    print(f"载入 {len(presets)} 个识别项，扫描 {root}（每类最多取 {limit} 个样本）\n")

    eng = ClipOnnx()
    eng.set_classes([(p["name"], p["prompts"]) for p in presets])
    names = [p["name"] for p in presets]
    thr = {p["name"]: max(float(rules.get("default_threshold", 0.72)), float(p.get("min_score") or 0))
           for p in presets}

    imgs, vids = walk_media(root, "both", 0)
    imgs = [p for p in imgs if os.path.getsize(p) >= 1024][:limit]
    vids = [p for p in vids if os.path.getsize(p) >= 1024][:limit]

    rows = []      # (tag, np.array(frames, classes))
    for p in imgs:
        im = load_image(p)
        if im is None:
            continue
        rows.append(("img", eng.score([im])))
    for v in vids:
        frs = video_frames(v)
        if not frs:
            continue
        rows.append(("vid", eng.score([f[1] for f in frs])))

    if not rows:
        print("没找到可识别的素材")
        return

    print(f"{'类别':<12}{'现有阈值':>8}{'图 max':>9}{'视频 max':>10}{'视频 top2':>10}{'超阈值帧':>10}")
    print("-" * 62)
    for j, n in enumerate(names):
        iv = [r[1][:, j] for r in rows if r[0] == "img"]
        vv = [r[1][:, j] for r in rows if r[0] == "vid"]
        imax = max((x.max() for x in iv), default=float("nan"))
        vmax = max((x.max() for x in vv), default=float("nan"))
        vtop = max((float(aggregate_frames(x.reshape(-1, 1), k=2)[0]) for x in vv), default=float("nan"))
        over = sum(int((x >= thr[n]).sum()) for x in iv + vv)
        f = lambda x: "  -  " if x != x else f"{x:.3f}"
        print(f"{n:<12}{thr[n]:>8.2f}{f(imax):>9}{f(vmax):>10}{f(vtop):>10}{over:>10}")

    print("\n如果某类的『视频 top2』已接近或超过『现有阈值』，说明该阈值偏低，"
          "建议上调到 top2 最大值 +0.03~0.05。")


if __name__ == "__main__":
    main()
