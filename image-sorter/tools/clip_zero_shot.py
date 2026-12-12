# -*- coding: utf-8 -*-
"""
CLIP 零样本分类（离线，纯 CPU）。
用法：
  python clip_zero_shot.py --images a.jpg b.png --json out.json
  python clip_zero_shot.py --list list.txt --json out.json --limit 50

说明：原版 CLIP 的分词器是英文 BPE，中文 prompt 基本失效，所以提示词一律用英文。
"""
import os
import sys
import json
import argparse

import numpy as np
import onnxruntime as ort
from PIL import Image
from tokenizers import Tokenizer

MODEL_DIR = r"D:\image-sorter\models\clip-b32"
ORT_FILE = os.path.join(MODEL_DIR, "model_quantized.onnx")
ORT_FP32 = os.path.join(MODEL_DIR, "model.onnx")
TOK_FILE = os.path.join(MODEL_DIR, "tokenizer.json")

MEAN = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
STD = np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32)

# 第一层：内容主体（互斥）
STAGE1 = {
    "人物_真实": [
        "a photograph of a real person",
        "a portrait photo of a human face",
        "a selfie or group photo of real people",
    ],
    "人物_二次元": [
        "an anime illustration of a character",
        "a cartoon drawing of a person",
        "a 3D rendered character or game model",
    ],
    "截图文档": [
        "a screenshot of a computer screen with user interface",
        "a screenshot of a phone chat app",
        "a scanned document, receipt or form with text",
    ],
    "设计素材": [
        "a logo on a plain or transparent background",
        "an icon, sticker or emoji graphic",
        "a flat graphic design element",
    ],
    "非人物_真实": [
        "a photograph of nature scenery or landscape",
        "a photograph of an animal",
        "a photograph of food",
        "a photograph of a building, street or city",
        "a photograph of an object or product",
    ],
    "非人物_二次元": [
        "an anime scenery or background illustration",
        "a cartoon drawing of a landscape or object",
    ],
}

# 第二层：细化（按第一层结果选一组）
STAGE2 = {
    "人物_二次元": {
        "anime_2d": ["a 2D anime illustration", "a manga drawing"],
        "render_3d": ["a 3D rendered character", "a CGI game model"],
        "western_cartoon": ["a western cartoon drawing"],
    },
    "非人物_真实": {
        "风景": ["a nature landscape photo", "a sky or sunset photo"],
        "动物": ["a photo of an animal or pet"],
        "食物": ["a photo of food or a meal"],
        "建筑街景": ["a photo of a building or street"],
        "物品": ["a photo of an object, product or vehicle"],
        "文字图表": ["a photo of a document, whiteboard or sign with text"],
    },
    "非人物_二次元": {
        "动漫场景": ["an anime background scenery"],
        "动漫物品": ["an anime style object or prop"],
    },
}


class Clip:
    def __init__(self, threads=8, model_file=None):
        so = ort.SessionOptions()
        so.intra_op_num_threads = threads
        so.enable_cpu_mem_arena = False   # 多进程时降低峰值内存
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        path = model_file or ORT_FILE
        self.sess = ort.InferenceSession(path, so, providers=["CPUExecutionProvider"])
        self.tok = Tokenizer.from_file(TOK_FILE)
        self.tok.enable_truncation(max_length=77)
        self.tok.enable_padding(length=77)
        self.inputs = {i.name for i in self.sess.get_inputs()}
        self._cache = {}

    def text_embeds(self, prompts):
        key = tuple(prompts)
        if key in self._cache:
            return self._cache[key]
        enc = self.tok.encode_batch(list(prompts))
        ids = np.array([e.ids for e in enc], dtype=np.int64)
        mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
        feed = {"input_ids": ids, "attention_mask": mask}
        if "pixel_values" in self.inputs:
            feed["pixel_values"] = np.zeros((1, 3, 224, 224), dtype=np.float32)
        out = self.sess.run(None, {k: v for k, v in feed.items() if k in self.inputs})
        names = [o.name for o in self.sess.get_outputs()]
        vec = out[names.index("text_embeds")] if "text_embeds" in names else out[0]
        vec = vec / np.linalg.norm(vec, axis=-1, keepdims=True)
        self._cache[key] = vec
        return vec

    def image_embed(self, path):
        from PIL import ImageOps
        with Image.open(path) as im:
            # 必须按 EXIF 方向摆正，否则竖拍/旋转图会被侧着送进模型
            im = ImageOps.exif_transpose(im).convert("RGB")
            return self.embed_pil(im)

    def embed_pil(self, im):
        """直接接收已打开的 PIL 图，避免重复读盘。"""
        im = resize_shortest(im.convert("RGB"), 224)
        im = center_crop(im, 224)
        a = np.asarray(im, dtype=np.float32) / 255.0
        a = (a - MEAN) / STD
        px = a.transpose(2, 0, 1)[None, ...].astype(np.float32)
        feed = {"pixel_values": px}
        if "input_ids" in self.inputs:
            feed["input_ids"] = np.zeros((1, 77), dtype=np.int64)
            feed["attention_mask"] = np.ones((1, 77), dtype=np.int64)
        out = self.sess.run(None, feed)
        names = [o.name for o in self.sess.get_outputs()]
        vec = out[names.index("image_embeds")] if "image_embeds" in names else out[0]
        return vec / np.linalg.norm(vec, axis=-1, keepdims=True)

    def classify(self, path):
        emb = self.image_embed(path)[0]
        labels, scores = [], []
        for cls, prompts in STAGE1.items():
            tv = self.text_embeds(prompts).mean(axis=0)
            tv = tv / np.linalg.norm(tv)
            labels.append(cls)
            scores.append(float(emb @ tv))
        scores = np.array(scores)
        probs = softmax(scores * 100)
        best = labels[int(probs.argmax())]

        res = {
            "stage1": best,
            "stage1_prob": round(float(probs.max()), 4),
            "stage1_all": {l: round(float(p), 4) for l, p in zip(labels, probs)},
            "stage2": None,
            "stage2_prob": None,
            "stage2_all": None,
        }
        if best in STAGE2:
            l2, s2 = [], []
            for k, prompts in STAGE2[best].items():
                tv = self.text_embeds(prompts).mean(axis=0)
                tv = tv / np.linalg.norm(tv)
                l2.append(k)
                s2.append(float(emb @ tv))
            p2 = softmax(np.array(s2) * 100)
            res["stage2"] = l2[int(p2.argmax())]
            res["stage2_prob"] = round(float(p2.max()), 4)
            res["stage2_all"] = {k: round(float(p), 4) for k, p in zip(l2, p2)}
        return res


def resize_shortest(im, size):
    from PIL import Image as I
    w, h = im.size
    if w <= 0 or h <= 0:
        raise ValueError("empty image")
    scale = size / min(w, h)
    nw, nh = max(size, int(round(w * scale))), max(size, int(round(h * scale)))
    rs = getattr(I, "Resampling", I).BICUBIC
    return im.resize((nw, nh), rs)


def center_crop(im, size):
    w, h = im.size
    left = (w - size) // 2
    top = (h - size) // 2
    return im.crop((left, top, left + size, top + size))


def softmax(x):
    e = np.exp(x - x.max())
    return e / e.sum()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--images", nargs="*", default=[])
    ap.add_argument("--list", default=None, help="每行一个路径")
    ap.add_argument("--json", default=r"D:\image-sorter\report\clip_test.json")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--fp32", action="store_true", help="使用 fp32 模型（更准更慢）")
    args = ap.parse_args()

    paths = list(args.images)
    if args.list:
        with open(args.list, encoding="utf-8") as f:
            paths += [l.strip() for l in f if l.strip()]
    if args.limit:
        paths = paths[: args.limit]

    model = Clip(args.threads, ORT_FP32 if args.fp32 else ORT_FILE)
    print(f"模型输入: {sorted(model.inputs)}")
    results = []
    import time
    t0 = time.time()
    for i, p in enumerate(paths, 1):
        try:
            r = model.classify(p)
        except Exception as e:
            r = {"error": f"{type(e).__name__}: {e}"}
        r["path"] = p
        results.append(r)
        print(f"[{i}/{len(paths)}] {os.path.basename(p)[:50]:50s} "
              f"-> {r.get('stage1','ERR')} {r.get('stage1_prob','')} "
              f"{('/ ' + str(r.get('stage2'))) if r.get('stage2') else ''}", flush=True)

    el = time.time() - t0
    if paths:
        print(f"\n平均 {el/len(paths)*1000:.0f} ms/张（单张推理，含读盘）")
    with open(args.json, "w", encoding="utf-8") as f:
        json.dump({"elapsed_sec": round(el, 1),
                   "per_image_ms": round(el / max(1, len(paths)) * 1000),
                   "results": results}, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
