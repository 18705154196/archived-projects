# -*- coding: utf-8 -*-
"""抽样普查：用 CLIP 估算整库的分类分布与置信度分布。只读。"""
import csv, os, sys, json, random, collections, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from clip_zero_shot import Clip, ORT_FP32

WANT = {"QQ图片_[QQ号已脱敏]", "QQ图片_[QQ号已脱敏]", "桌面", "工作_信息公开",
        "工作_报件材料", "图片库", "下载", "文档", "QQ接收文件"}


def main(n=400, seed=2026):
    rows = [r for r in csv.DictReader(open(r"D:\image-sorter\report\candidates.csv", encoding="utf-8-sig"))
            if r["source"] in WANT
            and "_tmb" not in r["name"].lower()
            and "\\emoji" not in r["path"].lower()]
    random.seed(seed)
    # 按来源等比例抽，保证长尾来源也有代表
    by = collections.defaultdict(list)
    for r in rows:
        by[r["source"]].append(r)
    pick = []
    for s, items in by.items():
        k = max(1, round(n * len(items) / len(rows)))
        pick += random.sample(items, min(k, len(items)))
    random.shuffle(pick)
    pick = pick[:n]
    print(f"候选 {len(rows):,}，抽样 {len(pick)}")

    m = Clip(8, ORT_FP32)
    out = []
    t0 = time.time()
    for i, r in enumerate(pick, 1):
        try:
            c = m.classify(r["path"])
            c["err"] = ""
        except Exception as e:
            c = {"stage1": "", "stage1_prob": 0, "stage2": "", "stage2_prob": 0,
                 "stage1_all": {}, "err": type(e).__name__}
        c.update({"path": r["path"], "source": r["source"], "size": r["size"]})
        out.append(c)
        if i % 50 == 0:
            print(f"  ... {i}/{len(pick)}  {time.time()-t0:.0f}s", flush=True)

    with open(r"D:\image-sorter\report\survey.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["path", "source", "stage1", "p1", "stage2", "p2", "err"])
        for c in out:
            w.writerow([c["path"], c["source"], c["stage1"], c["stage1_prob"],
                        c.get("stage2") or "", c.get("stage2_prob") or "", c["err"]])

    dist = collections.Counter(c["stage1"] for c in out)
    conf = collections.Counter()
    for c in out:
        p = c["stage1_prob"]
        if p >= 0.8:
            conf["高(>=0.80)"] += 1
        elif p >= 0.5:
            conf["中(0.50-0.80)"] += 1
        elif p >= 0.3:
            conf["低(0.30-0.50)"] += 1
        else:
            conf["很低(<0.30)"] += 1

    ok = [c for c in out if c["err"]]
    print(f"\n完成 {len(out)} 张，{time.time()-t0:.0f}s，失败 {len(ok)}")
    print("\n--- 一级分类分布 ---")
    for k, v in dist.most_common():
        print(f"  {k or '读取失败':12s} {v:>4}  {v/len(out)*100:>5.1f}%")
    print("\n--- 置信度分布 ---")
    for k, v in conf.most_common():
        print(f"  {k:14s} {v:>4}  {v/len(out)*100:>5.1f}%")
    print("\n--- 来源 × 分类 交叉 ---")
    cross = collections.defaultdict(collections.Counter)
    for c in out:
        cross[c["source"]][c["stage1"] or "失败"] += 1
    for s, cnt in cross.items():
        print(f"  {s}: " + ", ".join(f"{k}×{v}" for k, v in cnt.most_common()))

    with open(r"D:\image-sorter\report\survey.json", "w", encoding="utf-8") as f:
        json.dump({"n": len(out), "dist": dist, "conf": conf,
                   "cross": {k: dict(v) for k, v in cross.items()}}, f,
                  ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 400)
