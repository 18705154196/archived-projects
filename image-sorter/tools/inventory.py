# -*- coding: utf-8 -*-
"""
P0 只读体检：扫描本机图片，只收集信息，绝不修改任何文件。

子命令：
  enum   仅枚举（快，只 stat 不打开文件）
  probe  对采样图片读取头部元数据 + 感知哈希（较慢）

用法：
  python inventory.py enum --out D:\\image-sorter\\report
  python inventory.py probe --out D:\\image-sorter\\report --sample 8000
"""
import os
import sys
import io
import csv
import json
import time
import random
import argparse
from collections import Counter, defaultdict

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

RASTER = {".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".gif", ".bmp", ".webp",
          ".tif", ".tiff", ".heic", ".heif", ".avif", ".ico", ".tga", ".jxl"}
RAW = {".cr2", ".cr3", ".nef", ".arw", ".dng", ".orf", ".raf", ".rw2", ".srw", ".pef", ".raw"}
DESIGN = {".psd", ".psb", ".ai", ".xcf", ".sketch", ".fig", ".cdr"}
VECTOR = {".svg", ".eps"}
IMG_EXT = RASTER | RAW | DESIGN | VECTOR

SKIP_DIRS = {
    "windows", "program files", "program files (x86)", "programdata",
    "$recycle.bin", "system volume information", "recovery", "perflogs",
    "msocache", "windowsapps", "drivers", "appdata", "node_modules",
    ".git", ".svn", ".venv", "venv", "env", "__pycache__", ".cache",
    ".gradle", ".nuget", "anaconda3", "miniconda3", ".conda", "boot",
    "efi", "config.msi", "onedrivetemp", "temp", "tmp", "cache",
    "package cache", "$windows.~bt", "$windows.~ws", "windows.old",
    ".workbuddy", "image-sorter",
}

# 文件名里常见的来源/类型线索
NAME_HINTS = [
    ("截图", "screenshot_cn"), ("屏幕截图", "screenshot_cn"), ("截屏", "screenshot_cn"),
    ("screenshot", "screenshot_en"), ("snipaste", "screenshot_en"), ("screen_shot", "screenshot_en"),
    ("微信截图", "wechat_shot"), ("qq截图", "qq_shot"), ("wx_camera", "wechat_camera"),
    ("mmexport", "wechat_export"), ("wechat", "wechat_other"),
    ("img_", "camera_name"), ("dsc", "camera_name"), ("dscf", "camera_name"),
    ("mvimg", "android"), ("svid", "android"), ("pixel", "android"),
    ("wallpaper", "wallpaper"), ("壁纸", "wallpaper"),
    ("表情", "sticker"), ("sticker", "sticker"), ("emoji", "sticker"),
    ("头像", "avatar"), ("avatar", "avatar"),
    ("logo", "logo"), ("icon", "icon"),
    ("生成", "aigc_name"), ("ai_", "aigc_name"), ("sd_", "aigc_name"),
    ("comfy", "aigc_name"), ("midjourney", "aigc_name"), ("mj_", "aigc_name"),
]


def guess_hint(name):
    low = name.lower()
    hits = []
    for k, v in NAME_HINTS:
        if k in low:
            hits.append(v)
    return "|".join(sorted(set(hits)))


def iter_images(root):
    """递归枚举图片，跳过系统/程序/缓存目录。只读。"""
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            n = e.name.lower()
                            if n in SKIP_DIRS or n.startswith("$") or n.startswith("."):
                                continue
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            ext = os.path.splitext(e.name)[1].lower()
                            if ext in IMG_EXT:
                                st = e.stat(follow_symlinks=False)
                                yield e.path, e.name, ext, st.st_size, int(st.st_mtime)
                    except OSError:
                        continue
        except OSError:
            continue


def group_of(path):
    """取盘符 + 前两级目录作为归组键，用于报告里看图片都堆在哪。"""
    parts = path.split(os.sep)
    if len(parts) >= 4:
        return os.sep.join(parts[:3])
    return os.sep.join(parts[:-1])


def cmd_enum(args):
    roots = args.roots or [f"{c}:\\" for c in "CDEFGH" if os.path.exists(f"{c}:\\")]
    os.makedirs(args.out, exist_ok=True)
    csv_path = os.path.join(args.out, "enum.csv")
    rows = 0
    total_bytes = 0
    by_ext = Counter()
    by_ext_bytes = Counter()
    by_group = Counter()
    by_group_bytes = Counter()
    by_leaf = Counter()
    by_drive = Counter()
    errors = 0
    t0 = time.time()

    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["path", "name", "ext", "size", "mtime", "group", "hint"])
        for root in roots:
            print(f"扫描 {root} ...", flush=True)
            for path, name, ext, size, mtime in iter_images(root):
                try:
                    g = group_of(path)
                    hint = guess_hint(name)
                    w.writerow([path, name, ext, size, mtime, g, hint])
                    rows += 1
                    total_bytes += size
                    by_ext[ext] += 1
                    by_ext_bytes[ext] += size
                    by_group[g] += 1
                    by_group_bytes[g] += size
                    by_leaf[os.path.dirname(path)] += 1
                    by_drive[path[:2]] += 1
                    if rows % 20000 == 0:
                        f.flush()
                        print(f"  ... 已枚举 {rows:,} 张，用时 {time.time()-t0:.0f}s", flush=True)
                except OSError:
                    errors += 1

    summary = {
        "roots": roots,
        "image_count": rows,
        "total_bytes": total_bytes,
        "errors": errors,
        "elapsed_sec": round(time.time() - t0, 1),
        "by_ext": [{"ext": k, "count": v, "bytes": by_ext_bytes[k]} for k, v in by_ext.most_common()],
        "by_group": [{"group": k, "count": v, "bytes": by_group_bytes[k]} for k, v in by_group.most_common(40)],
        "by_dir_top": [{"dir": k, "count": v} for k, v in by_leaf.most_common(40)],
        "by_drive": dict(by_drive),
    }
    with open(os.path.join(args.out, "enum.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    print(f"\n完成：{rows:,} 张图片，{total_bytes/2**30:.2f} GB，用时 {time.time()-t0:.0f}s")
    print(f"输出：{csv_path}")
    return 0


def cmd_probe(args):
    csv_in = args.input or os.path.join(args.out, "enum.csv")
    if not os.path.exists(csv_in):
        print(f"找不到 {csv_in}")
        return 2

    from PIL import Image, ImageOps

    all_rows = []
    with open(csv_in, encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            all_rows.append(r)
    print(f"枚举记录 {len(all_rows):,} 条")

    # 分层抽样：每个目录最多取 N 张，保证小目录也能被看到
    random.seed(42)
    by_dir = defaultdict(list)
    for r in all_rows:
        by_dir[os.path.dirname(r["path"])].append(r)

    cap = args.per_dir
    sample = []
    for d, items in by_dir.items():
        if len(items) <= cap:
            sample.extend(items)
        else:
            sample.extend(random.sample(items, cap))

    if len(sample) > args.sample:
        sample = random.sample(sample, args.sample)
    print(f"抽样 {len(sample):,} 张（每目录上限 {cap}）")

    out_csv = os.path.join(args.out, "probe.csv")
    stats = defaultdict(int)
    cam_make = Counter()
    ai_keys = Counter()
    fmt_counter = Counter()
    alpha_small = 0
    hashable = []
    t0 = time.time()

    with open(out_csv, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["path", "ext", "size", "w", "h", "fmt", "alpha", "cam",
                    "ai_meta", "ai_evidence", "hint", "phash", "err"])
        for i, r in enumerate(sample, 1):
            path = r["path"]
            rec = {"w": 0, "h": 0, "fmt": "", "alpha": 0, "cam": "",
                   "ai_meta": 0, "ai_ev": "", "phash": "", "err": ""}
            try:
                with Image.open(path) as im:
                    rec["fmt"] = im.format or ""
                    fmt_counter[rec["fmt"]] += 1
                    rec["w"], rec["h"] = im.size
                    if im.mode in ("RGBA", "LA", "PA") or "transparency" in (im.info or {}):
                        rec["alpha"] = 1

                    info = {str(k): str(v)[:200] for k, v in (im.info or {}).items()}
                    text = {}
                    try:
                        text = {str(k): str(v)[:400] for k, v in (im.text or {}).items()}
                    except Exception:
                        pass
                    blob = " ".join(list(info.values()) + list(text.values())).lower()

                    for key in ("parameters", "workflow", "prompt", "sd-metadata", "invokeai"):
                        if key in info or key in text:
                            rec["ai_meta"] = 1
                            rec["ai_ev"] = key
                            ai_keys[key] += 1
                    for sig in ("stable diffusion", "comfyui", "novelai", "midjourney",
                                "automatic1111", "dall-e", "dall·e", "invokeai", "flux"):
                        if sig in blob:
                            rec["ai_meta"] = 1
                            if not rec["ai_ev"]:
                                rec["ai_ev"] = sig
                            ai_keys[sig] += 1

                    try:
                        ex = im.getexif()
                        make = ex.get(271) or ""
                        model = ex.get(272) or ""
                        if make or model:
                            rec["cam"] = f"{make} {model}".strip()[:40]
                            cam_make[rec["cam"]] += 1
                        sw = str(ex.get(305) or "")
                        if any(s in sw.lower() for s in ("stable diffusion", "comfyui", "novelai", "midjourney")):
                            rec["ai_meta"] = 1
                            if not rec["ai_ev"]:
                                rec["ai_ev"] = "exif_software"
                    except Exception:
                        pass

                    if args.hash and rec["fmt"] in ("JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF"):
                        try:
                            rec["phash"] = phash(im)
                            hashable.append((path, rec["phash"], rec["w"] * rec["h"]))
                        except Exception:
                            pass

                    if rec["alpha"] and rec["w"] * rec["h"] <= 800 * 800:
                        alpha_small += 1
                    if rec["w"] * rec["h"] <= 16:
                        rec["err"] = "tiny"
            except Exception as e:
                rec["err"] = type(e).__name__

            w.writerow([path, r["ext"], r["size"], rec["w"], rec["h"], rec["fmt"],
                        rec["alpha"], rec["cam"], rec["ai_meta"], rec["ai_ev"],
                        r.get("hint", ""), rec["phash"], rec["err"]])
            if i % 500 == 0:
                print(f"  ... {i}/{len(sample)}  用时 {time.time()-t0:.0f}s", flush=True)

    # 感知哈希重复估计
    dup = analyze_dups(hashable) if hashable else {}

    summary = {
        "sampled": len(sample),
        "elapsed_sec": round(time.time() - t0, 1),
        "formats": dict(fmt_counter.most_common()),
        "camera_exif": sum(cam_make.values()),
        "camera_makes": dict(cam_make.most_common(15)),
        "ai_metadata_hits": dict(ai_keys.most_common()),
        "ai_metadata_files": sum(1 for _ in ai_keys),
        "alpha_small": alpha_small,
        "dup": dup,
    }
    with open(os.path.join(args.out, "probe.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    print(f"\n完成，用时 {time.time()-t0:.0f}s")
    return 0


def dct_matrix(n=32):
    import numpy as np
    c = np.zeros((n, n))
    for k in range(n):
        a = (1.0 / n) ** 0.5 if k == 0 else (2.0 / n) ** 0.5
        for x in range(n):
            c[k, x] = a * __import__("math").cos(__import__("math").pi * (2 * x + 1) * k / (2 * n))
    return c


_DCT = None


def phash(im):
    """64bit 感知哈希，返回 16 位十六进制。"""
    global _DCT
    import numpy as np
    if _DCT is None:
        _DCT = dct_matrix(32)
    g = im.convert("L").resize((32, 32), Image_LANCZOS())
    a = np.asarray(g, dtype=np.float32)
    d = _DCT @ a @ _DCT.T
    low = d[:8, :8].flatten()
    med = np.median(low[1:])
    bits = (low > med).astype(np.uint8)
    val = 0
    for b in bits:
        val = (val << 1) | int(b)
    return f"{val:016x}"


def Image_LANCZOS():
    from PIL import Image
    return getattr(Image, "Resampling", Image).LANCZOS


def analyze_dups(items, threshold=8):
    """汉明距离 <= threshold 视为近似重复，做并查集聚类。"""
    n = len(items)
    if n < 2:
        return {"pairs_checked": 0, "clusters": 0}
    vals = [int(h, 16) for _, h, _ in items]
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    # 先按前 16 位分桶降低比较量
    buckets = defaultdict(list)
    for i, v in enumerate(vals):
        buckets[(v >> 48)].append(i)
    for i in range(n):
        prefix = vals[i] >> 48
        cand = []
        for dp in (0, 1, -1, 2, -2, 3, -3):
            cand.extend(buckets.get(prefix + dp, []))
        for j in cand:
            if j <= i:
                continue
            if bin(vals[i] ^ vals[j]).count("1") <= threshold:
                union(i, j)

    groups = defaultdict(list)
    for i in range(n):
        groups[find(i)].append(i)
    clusters = [g for g in groups.values() if len(g) > 1]

    examples = []
    for g in sorted(clusters, key=lambda x: -len(x))[:8]:
        examples.append({
            "size": len(g),
            "files": [items[i][0] for i in g[:4]],
        })
    dup_files = sum(len(g) for g in clusters)
    return {
        "hashed": n,
        "clusters": len(clusters),
        "files_in_clusters": dup_files,
        "dup_ratio_est": round(dup_files / n, 4) if n else 0,
        "largest_cluster": max((len(g) for g in clusters), default=0),
        "examples": examples,
    }


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("enum")
    a.add_argument("--out", default=r"D:\image-sorter\report")
    a.add_argument("--roots", nargs="*", default=None)
    a.set_defaults(func=cmd_enum)

    b = sub.add_parser("probe")
    b.add_argument("--out", default=r"D:\image-sorter\report")
    b.add_argument("--input", default=None, help="指定输入 csv（默认 enum.csv）")
    b.add_argument("--sample", type=int, default=8000)
    b.add_argument("--per-dir", type=int, default=40)
    b.add_argument("--hash", action="store_true", default=True)
    b.set_defaults(func=cmd_probe)

    args = ap.parse_args()
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
