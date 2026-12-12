# -*- coding: utf-8 -*-
"""
内容分级 —— 只做技术判定，不做任何语义/合规评判。

三个互相独立的信号：
  1. mosaic_score  纯像素算法，检测规则马赛克网格（移植自 视频整理工具_v1.0/classify_folders.py）
                   得分 >= 5 判为「打码」。不依赖 cv2。
  2. anime_rating  二次元图分级模型（safe / r15 / r18），17MB
  3. photo_nsfw    真人图分级模型（normal / nsfw），ViT

用法：
  python rating.py --list list.txt --csv out.csv --sheet sheet.html
"""
import os
import sys
import csv
import json
import argparse
import html

import numpy as np
from PIL import Image, ImageOps

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from inventory import phash as _phash

MODELS = r"D:\image-sorter\models"
ANIME_ONNX = os.path.join(MODELS, "nsfw", "anime_rating.onnx")  # anime_rating mobilenetv3
ANIME_META = os.path.join(MODELS, "nsfw", "meta.json")
PHOTO_DIR = os.path.join(MODELS, "nsfw")                        # nsfw-image-detector
PHOTO_ONNX = os.path.join(PHOTO_DIR, "model.onnx")
PHOTO_CFG = os.path.join(PHOTO_DIR, "config.json")
PHOTO_PP = os.path.join(PHOTO_DIR, "preprocessor_config.json")

MOSAIC_THRESH = 5.0

# ---------------------------------------------------------------- 马赛克网格
def _sobel(g):
    p = np.pad(g, 1, mode="edge")
    gx = ((p[:-2, 2:] + 2 * p[1:-1, 2:] + p[2:, 2:])
          - (p[:-2, :-2] + 2 * p[1:-1, :-2] + p[2:, :-2]))
    gy = ((p[2:, :-2] + 2 * p[2:, 1:-1] + p[2:, 2:])
          - (p[:-2, :-2] + 2 * p[:-2, 1:-1] + p[:-2, 2:]))
    return gx, gy


def _blur3(g):
    p = np.pad(g, 1, mode="edge")
    k = np.array([1.0, 2.0, 1.0])
    t = (p[:-2, :] * k[0] + p[1:-1, :] * k[1] + p[2:, :] * k[2]) / 4.0
    return (t[:, :-2] * k[0] + t[:, 1:-1] * k[1] + t[:, 2:] * k[2]) / 4.0


def _tile_score(G):
    H, W = G.shape
    if H < 8 or W < 8:
        return 0.0
    Gr = G.mean(axis=1)
    Gc = G.mean(axis=0)
    SHARP, RATIO = 8.0, 1.8
    best = 0.0
    for b in (6, 8, 10, 12, 14, 16, 20, 24, 28, 32, 40):
        if b >= H or b >= W:
            continue
        rb = (np.arange(H) % b) == (b - 1)
        cb = (np.arange(W) % b) == (b - 1)
        bm_r, im_r = Gr[rb].mean(), Gr[~rb].mean()
        bm_c, im_c = Gc[cb].mean(), Gc[~cb].mean()
        if bm_r > SHARP and bm_c > SHARP:
            sr = bm_r / (im_r + 1)
            sc = bm_c / (im_c + 1)
            score = min(sr, sc) if (sr > RATIO and sc > RATIO) else 0.0
        else:
            score = 0.0
        if score > best:
            best = score
    return best


def mosaic_grid_score(gray):
    """gray: 2D float array。返回网格分数，>= MOSAIC_THRESH 视为打码。"""
    H, W = gray.shape
    target = 900
    scale = min(1.0, target / max(H, W))
    if scale < 1:
        img = Image.fromarray(gray.astype(np.uint8))
        img = img.resize((max(1, int(W * scale)), max(1, int(H * scale))), Image.BOX)
        g = np.asarray(img, dtype=np.float32)
    else:
        g = gray.astype(np.float32)
    gx, gy = _sobel(g)
    G = _blur3(np.hypot(gx, gy))
    h, w = G.shape
    tiles = [G]
    hh, ww = h // 2, w // 2
    if hh >= 16 and ww >= 16:
        for y0, y1 in ((0, hh), (hh, h)):
            for x0, x1 in ((0, ww), (ww, w)):
                tiles.append(G[y0:y1, x0:x1])
    for n in (3, 4, 6):
        for yi in range(n):
            for xi in range(n):
                t = G[(yi * h) // n:((yi + 1) * h) // n, (xi * w) // n:((xi + 1) * w) // n]
                if t.shape[0] >= 8 and t.shape[1] >= 8:
                    tiles.append(t)
    return float(max(_tile_score(t) for t in tiles))


# ---------------------------------------------------------------- 模型
def _softmax(x):
    e = np.exp(x - np.max(x))
    return e / e.sum()


class Rater:
    def __init__(self, threads=8):
        import onnxruntime as ort
        self.ort = ort
        so = ort.SessionOptions()
        so.intra_op_num_threads = threads
        so.enable_cpu_mem_arena = False   # 多进程时降低峰值内存
        self._so = so
        self._anime = None
        self._photo = None
        self._face = None
        self._photo_labels = None
        self._photo_size = 224
        self._photo_mean = np.array([0.5, 0.5, 0.5], dtype=np.float32)
        self._photo_std = np.array([0.5, 0.5, 0.5], dtype=np.float32)

    # -- 二次元分级
    def anime(self):
        if self._anime is None:
            if not os.path.exists(ANIME_ONNX):
                raise FileNotFoundError(ANIME_ONNX)
            meta = json.load(open(ANIME_META, encoding="utf-8"))
            self._anime_labels = meta.get("labels", ["safe", "r15", "r18"])
            self._anime = self.ort.InferenceSession(
                ANIME_ONNX, self._so, providers=["CPUExecutionProvider"])
            self._anime_in = self._anime.get_inputs()[0].name
        return self._anime

    def rate_anime(self, im):
        sess = self.anime()
        # 该模型输入为动态尺寸，训练用 448×448；输出已经是概率，不要再套 softmax
        x = im.convert("RGB").resize((448, 448), Image.BICUBIC)
        a = np.asarray(x, dtype=np.float32) / 255.0
        a = (a - 0.5) / 0.5
        px = a.transpose(2, 0, 1)[None, ...].astype(np.float32)
        p = np.asarray(sess.run(None, {self._anime_in: px})[0][0], dtype=np.float64)
        s = p.sum()
        prob = p / s if abs(s - 1.0) > 1e-3 else p          # 兼容概率/未归一化两种输出
        idx = int(prob.argmax())
        return {self._anime_labels[i]: float(prob[i]) for i in range(len(prob))}, self._anime_labels[idx]

    # -- 真人与写实分级
    def photo(self):
        if self._photo is None:
            if not os.path.exists(PHOTO_ONNX):
                raise FileNotFoundError(PHOTO_ONNX)
            cfg = json.load(open(PHOTO_CFG, encoding="utf-8"))
            id2 = cfg.get("id2label") or {}
            self._photo_labels = [id2[str(i)] if str(i) in id2 else id2.get(i)
                                  for i in range(len(id2))]
            pp = json.load(open(PHOTO_PP, encoding="utf-8")) if os.path.exists(PHOTO_PP) else {}
            size = pp.get("size") or {}
            if isinstance(size, dict):
                self._photo_size = size.get("height") or size.get("shortest_edge") or 224
            self._photo_mean = np.array(pp.get("image_mean", [0.5] * 3), dtype=np.float32)
            self._photo_std = np.array(pp.get("image_std", [0.5] * 3), dtype=np.float32)
            self._photo = self.ort.InferenceSession(
                PHOTO_ONNX, self._so, providers=["CPUExecutionProvider"])
            self._photo_in = self._photo.get_inputs()[0].name
        return self._photo

    def rate_photo(self, im):
        sess = self.photo()
        s = int(self._photo_size)
        x = im.convert("RGB")
        w, h = x.size
        scale = s / min(w, h)
        x = x.resize((max(s, int(round(w * scale))), max(s, int(round(h * scale)))), Image.BICUBIC)
        w, h = x.size
        left, top = (w - s) // 2, (h - s) // 2
        x = x.crop((left, top, left + s, top + s))
        a = np.asarray(x, dtype=np.float32) / 255.0
        a = (a - self._photo_mean) / self._photo_std
        px = a.transpose(2, 0, 1)[None, ...].astype(np.float32)
        out = sess.run(None, {self._photo_in: px})[0][0]
        p = _softmax(out)
        labels = self._photo_labels or [str(i) for i in range(len(p))]
        d = {labels[i]: float(p[i]) for i in range(len(p))}
        return d, labels[int(p.argmax())]


    # -- 真人脸检测（YuNet）
    def face(self):
        if self._face is None:
            from faces import FaceDetector
            self._face = FaceDetector(threads=4)
        return self._face


# ---------------------------------------------------------------- 单张判定
ADULT_THRESH = 0.60          # 写实模型 porn/hentai
ADULT_ANIME_THRESH = 0.75    # 动漫模型 r18（二次元图的强信号阈值，避免误收）
EDGE_THRESH = 0.60
EDGE_ANIME_THRESH = 0.75
FACE_THRESH = 0.80


def evaluate(rater, path, with_mosaic=False):
    """
    单张判定：写实五分类 + 动漫三分级 + 真人脸检测（三路信号）。
    只输出分数与归档类别，不做任何内容性质评价。
    """
    r = {"path": path, "mosaic": None, "kind": "", "det": "",
         "probs": {}, "anime_probs": {}, "photo_probs": {}, "err": "",
         "adult": False, "edge": False, "mosaic_flag": "",
         "face_count": 0, "face_score": 0.0, "face_ratio": 0.0,
         "w": 0, "h": 0, "alpha": 0, "phash": ""}
    try:
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im)
            if with_mosaic:
                gray = np.asarray(im.convert("L"), dtype=np.float32)
                r["mosaic"] = round(mosaic_grid_score(gray), 2)
                r["mosaic_flag"] = "有网格" if r["mosaic"] >= MOSAIC_THRESH else "无"

            ap, adet = rater.rate_anime(im)
            pp, pdet = rater.rate_photo(im)
            r["anime_probs"] = {k: round(v, 4) for k, v in ap.items()}
            r["photo_probs"] = {k: round(v, 4) for k, v in pp.items()}
            r["probs"] = r["photo_probs"]
            r["det"] = pdet

            # 二次元/真人路由：先看写实模型的画面风格，再用真人脸检测兜底
            r["kind"] = "anime" if pdet == "drawings" else "photo"
            try:
                faces = rater.face().detect(im)
                r["face_count"] = len(faces)
                if faces:
                    r["face_score"] = round(max(f[4] for f in faces), 2)
                    best = max(faces, key=lambda f: (f[2] - f[0]) * (f[3] - f[1]))
                    bw = max(0.0, best[2] - best[0])
                    bh = max(0.0, best[3] - best[1])
                    r["face_ratio"] = round(min(1.0, bw * bh / max(1.0, im.size[0] * im.size[1])), 4)
                    if r["face_score"] >= FACE_THRESH:
                        r["kind"] = "photo"      # 检出真人脸 -> 推翻二次元判定
            except Exception:
                pass

            r["w"], r["h"] = im.size
            r["alpha"] = int(im.mode in ("RGBA", "LA", "PA")
                             or "transparency" in (im.info or {}))
            r["phash"] = _phash(im)

            porn = max(pp.get("porn", 0), pp.get("hentai", 0))
            # 成人向判断：只在各自「域内」取信号。
            # 动漫模型用在真人照片上属分布外输入，会乱给高分，必须隔离。
            # 人脸检测不参与这一步，它只负责画风归属。
            if r["kind"] == "anime":
                r["adult"] = (porn >= ADULT_THRESH) or (ap.get("r18", 0) >= ADULT_ANIME_THRESH)
                r["edge"] = (pp.get("sexy", 0) >= EDGE_THRESH) or (ap.get("r15", 0) >= EDGE_ANIME_THRESH)
            else:
                r["adult"] = porn >= ADULT_THRESH
                r["edge"] = pp.get("sexy", 0) >= EDGE_THRESH
    except Exception as e:
        r["err"] = f"{type(e).__name__}: {e}"
    r["category"] = archive_category(r)
    return r


def _is_adult(probs, det, kind):
    """只按模型分数判定，不涉及任何主观评判。"""
    low = {k.lower(): v for k, v in probs.items()}
    if kind == "anime":
        # safe / r15 / r18 —— r18 计成人，r15 单独留观
        return low.get("r18", 0) >= 0.5
    # drawings / hentai / neutral / porn / sexy
    return max(low.get("porn", 0), low.get("hentai", 0)) >= 0.5


def archive_category(r):
    """只分两类：成人向 / 正常。打码与否不再区分。"""
    if r["err"]:
        return "98_损坏"
    return "90_成人向" if r["adult"] else "分类正常"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", required=True)
    ap.add_argument("--kind", default=None, choices=["anime", "photo"])
    ap.add_argument("--csv", default=r"D:\image-sorter\report\rating.csv")
    ap.add_argument("--sheet", default=None, help="生成缩略图核对页(html)")
    ap.add_argument("--threads", type=int, default=8)
    args = ap.parse_args()

    paths = [l.strip() for l in open(args.list, encoding="utf-8") if l.strip()]
    rater = Rater(args.threads)
    rows = []
    for i, p in enumerate(paths, 1):
        r = evaluate(rater, p, args.kind)
        rows.append(r)
        print(f"[{i}/{len(paths)}] {os.path.basename(p)[:36]:36s} "
              f"mosaic={r['mosaic']} {r['det'] or r['err'][:30]} -> {r['category'] or '-'}",
              flush=True)

    with open(args.csv, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["path", "kind", "mosaic", "mosaic_flag", "det",
                    "photo_probs", "anime_probs", "adult", "edge", "category", "err"])
        for r in rows:
            w.writerow([r["path"], r["kind"], r["mosaic"], r["mosaic_flag"], r["det"],
                        json.dumps(r["photo_probs"], ensure_ascii=False),
                        json.dumps(r["anime_probs"], ensure_ascii=False),
                        r["adult"], r["edge"], r["category"], r["err"]])
    print(f"\n已写 {args.csv}")

    if args.sheet:
        build_sheet(rows, args.sheet)


def build_sheet(rows, out_html, thumb=220):
    """生成本地缩略图核对页，方便人工验准确性（不把原图交给任何外部服务）。"""
    base = os.path.dirname(out_html)
    tdir = os.path.join(base, "thumbs")
    os.makedirs(tdir, exist_ok=True)
    cards = []
    for i, r in enumerate(rows):
        tp = os.path.join(tdir, f"{i:04d}.jpg")
        try:
            with Image.open(r["path"]) as im:
                im = ImageOps.exif_transpose(im).convert("RGB")
                im.thumbnail((thumb, thumb), Image.BICUBIC)
                im.save(tp, "JPEG", quality=85)
            src = "thumbs/" + os.path.basename(tp)
        except Exception:
            src = ""
        prob = " ".join(f"{k}:{v:.2f}" for k, v in r["probs"].items())
        cards.append(
            f'<div class="c"><img src="{src}" loading="lazy">'
            f'<div class="m"><b>{html.escape(r["category"] or "未定")}</b>'
            f'<span>{html.escape(os.path.basename(r["path"])[:40])}</span>'
            f'<span class="s">马赛克 {r["mosaic"]} · {html.escape(r["mosaic_flag"])}</span>'
            f'<span class="s">{html.escape(prob)}</span></div></div>')
    doc = ("<!DOCTYPE html><meta charset='utf-8'><title>分级核对</title>"
           "<style>body{font-family:'Microsoft YaHei',sans-serif;background:#f7f8fa;margin:0;padding:24px}"
           ".g{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:12px}"
           ".c{background:#fff;border:1px solid #e3e6ea;border-radius:8px;overflow:hidden}"
           ".c img{width:100%;height:180px;object-fit:cover;display:block;background:#eee}"
           ".m{padding:8px;font-size:12px;line-height:1.5;display:flex;flex-direction:column;gap:3px}"
           ".m b{font-weight:500;font-size:13px}.m span{color:#5b6270;word-break:break-all}"
           ".s{font-size:11px;color:#8b919c}</style>"
           f"<h2 style='font-size:16px;font-weight:500'>分级核对（{len(rows)} 张）</h2>"
           "<div class='g'>" + "".join(cards) + "</div>")
    open(out_html, "w", encoding="utf-8").write(doc)
    print(f"核对页 {out_html}")


if __name__ == "__main__":
    main()
