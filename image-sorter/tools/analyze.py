# -*- coding: utf-8 -*-
"""从 enum.csv 里筛出「值得整理的候选图片库」，并标注来源。只读。"""
import csv, os, json, collections, argparse

JUNCTION_ROOTS = [
    r"c:\documents and settings",
    r"c:\users\administrator\local settings",
    r"c:\users\administrator\application data",
]
DROP_EXT = {".svg", ".ico", ".eps"}

# 白名单：用户数据来源
def source_of(path):
    low = path.lower()
    if "tencent files" in low and "\\image\\" in low:
        qq = path.split(os.sep)
        try:
            i = qq.index("Tencent Files")
            acc = qq[i + 1]
        except Exception:
            acc = "?"
        return f"QQ图片_{acc}"
    if "tencent files" in low and "\\filerecv" in low:
        return "QQ接收文件"
    if "xwechat_files" in low:
        if "\\msg\\attach" in low:
            return "微信图片"
        if "\\msg\\video" in low:
            return "微信视频缩略图"
        if "\\msg\\" in low:
            return "微信其他"
        return "微信其他"
    if "\\desktop\\" in low:
        return "桌面"
    if "\\downloads\\" in low:
        return "下载"
    if "\\pictures\\" in low:
        return "图片库"
    if "\\documents\\" in low:
        return "文档"
    if low.startswith("g:\\信息公开"):
        return "工作_信息公开"
    if low.startswith("g:\\报件材料"):
        return "工作_报件材料"
    return "其他"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", default=r"D:\image-sorter\report\enum.csv")
    ap.add_argument("--out", dest="out", default=r"D:\image-sorter\report")
    args = ap.parse_args()

    rows = list(csv.DictReader(open(args.inp, encoding="utf-8-sig")))
    kept, dropped = [], collections.Counter()
    for r in rows:
        p = r["path"]
        low = p.lower()
        ext = r["ext"].lower()
        if any(low.startswith(j) for j in JUNCTION_ROOTS):
            dropped["目录联接重复"] += 1
            continue
        if "\\appdata\\" in low:
            dropped["AppData程序资源"] += 1
            continue
        if ext in DROP_EXT:
            dropped["矢量/图标"] += 1
            continue
        r["source"] = source_of(p)
        kept.append(r)

    by_src = collections.Counter()
    bytes_src = collections.Counter()
    for r in kept:
        by_src[r["source"]] += 1
        bytes_src[r["source"]] += int(r["size"])

    print(f"枚举总计 {len(rows):,}")
    print(f"剔除 {sum(dropped.values()):,}： {dict(dropped)}")
    print(f"剩余候选 {len(kept):,} 张\n")
    print(f"{'来源':<18}{'张数':>9}{'体积':>12}")
    for s, n in by_src.most_common():
        print(f"{s:<18}{n:>9,}{bytes_src[s]/2**20:>10.0f}MB")

    out_csv = os.path.join(args.out, "candidates.csv")
    with open(out_csv, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=["path", "name", "ext", "size", "mtime", "group", "hint", "source"])
        w.writeheader()
        for r in kept:
            w.writerow({k: r.get(k, "") for k in w.fieldnames})

    with open(os.path.join(args.out, "sources.json"), "w", encoding="utf-8") as f:
        json.dump({"kept": len(kept), "dropped": dict(dropped),
                   "by_source": [{"source": s, "count": n, "bytes": bytes_src[s]}
                                 for s, n in by_src.most_common()]}, f, ensure_ascii=False, indent=2)
    print(f"\n已写 {out_csv}")


if __name__ == "__main__":
    main()
