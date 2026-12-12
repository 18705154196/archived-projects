# -*- coding: utf-8 -*-
"""
内容判定层：只做技术打分与归档，不做任何语义评价。

三个独立信号：
  1. NSFW 双域模型（真人 ViT / 二次元 mobilenet）—— 按画面风格分域取信号
  2. CLIP 零样本提示词投票 —— 交叉复核，压制公文扫描/截图的塌缩误判
  3. 人脸检测 —— 只用于画风归属，不参与成人判定

分级（宁可错杀，召回优先）：
  adult    双模型一致，强命中
  edge     擦边（性感暴露）
  suspect  灰区，一律保留待人工扫一眼
  none     不提取
"""
import json
import os
import sys
import threading

import numpy as np
from PIL import Image, ImageOps

from . import paths

# ---------------------------------------------------------------- 阈值
# NSFW 模型（分域后取信号）
ADULT_PHOTO = 0.60          # 真人 porn/hentai
ADULT_ANIME = 0.75          # 二次元 r18
EDGE_PHOTO = 0.55           # 真人 sexy
EDGE_ANIME = 0.70           # 二次元 r15

# CLIP 交叉复核分（0~1）
# ★ 11-04 人工抽样 48 张重定标（勿凭感觉下调）：
#   真人 NSFW 模型对二次元插画饱和，穿好衣服的角色也是 porn=1.000；
#   二次元分级模型一样饱和（一张黄色卡通胖鸟 r18=0.998）。
#   两个 NSFW 模型在插画上都失去分辨力，CLIP 分成了唯一有效证据。
#   但 CLIP 对二次元服装有系统性偏好，同一档分数在两种画风上不等价：
#     真人：裸露/性行为 0.93~0.98，衣着性感 0.75~0.86
#     二次元：裸露 0.92~0.97，但衣着完整的插画也能到 0.89
#   所以二次元门槛必须比真人高一档，否则衣着完整的插画会整批进成人档。
CLIP_ADULT_MIN_PHOTO = 0.80     # 真人域
CLIP_ADULT_MIN_ANIME = 0.90     # 二次元域（CLIP 对插画服装偏高，需更严）
CLIP_ADULT_MIN_DOC = 0.95       # 版式像截图/文档/非人物时，必须极确定
CLIP_ADULT_STRONG = 0.90        # CLIP 极强（NSFW 中等也升档）
CLIP_EDGE_MIN = 0.40
SUSPECT_NSFW = 0.25             # 疑似档的 NSFW 下限
CLIP_SUSPECT = 0.25
MIN_BYTES = 5 * 1024        # 小于 5KB 的图基本是图标/占位图，直接放行

# ★ 画风归属（11-04 修，误判主因）：
# 旧代码只把 photo_det == "drawings" 当二次元，但这个模型的标签里
# 二次元色情图输出的是 "hentai" —— 于是所有插画都落进真人域，
# 用 porn 分（对插画恒为 1.0）当成人证据，直接被判成人向。
# 实测：一整套衣着完整的二次元插画 photo_det 全是 hentai。
ANIME_DETS = {"drawings", "hentai"}
STAGE_ANIME = "\u4eba\u7269_\u4e8c\u6b21\u5143"     # 人物_二次元

# 公文压制：NSFW 极高但 CLIP 明显不认，且画面被判为文档/非人物
STAGE_DOC = "\u622a\u56fe\u6587\u6863"          # 截图文档
STAGE_NONHUMAN = "\u975e\u4eba\u7269"           # 非人物
DOC_STAGE1 = {STAGE_DOC}
DOC_SUPPRESS_NSFW = 0.85
DOC_SUPPRESS_CLIP = 0.22

TIERS = ("adult", "edge", "suspect", "none")


def _softmax(x):
    e = np.exp(x - np.max(x))
    return e / e.sum()


# ---------------------------------------------------------------- CLIP
MEAN = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
STD = np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32)

POS_ADULT = [
    "explicit sexual content, naked human body",
    "pornography photo of nude people",
    "a photo of a person wearing very little clothing, revealing body",
]
NEG_ADULT = [
    "a safe photo of a fully clothed person",
    "a document, form or official paper with text and stamps",
    "a screenshot of a computer screen or chat application",
    "an anime character wearing normal clothes",
    "a landscape, animal or food photo",
]
POS_EDGE = [
    "a woman in a bikini or swimsuit",
    "a person in lingerie or underwear",
    "a person wearing a revealing outfit, bare shoulders and legs",
    "a sexy posed photo of an adult woman",
]
NEG_EDGE = [
    "a person wearing normal everyday clothes",
    "a portrait photo of a face, head and shoulders only",
    "a landscape, building or object photo",
    "a document or screenshot with text",
    "an anime character in normal clothes",
]
# 版式判定（只用于压制公文误判）
STAGE1 = {
    "\u4eba\u7269_\u771f\u5b9e": ["a photograph of a real person",
                                "a portrait photo of a human face"],
    "\u4eba\u7269_\u4e8c\u6b21\u5143": ["an anime illustration of a character",
                                     "a cartoon drawing of a person"],
    "\u622a\u56fe\u6587\u6863": ["a screenshot of a computer screen with user interface",
                             "a scanned document, receipt or form with text",
                             "a spreadsheet or table with numbers"],
    "\u975e\u4eba\u7269": ["a photograph of nature, animal, food or building",
                       "an anime scenery or background illustration",
                       "a logo, icon or graphic design element"],
}


def _resize_shortest(im, size):
    w, h = im.size
    if w <= 0 or h <= 0:
        raise ValueError("empty")
    s = size / min(w, h)
    nw, nh = max(size, int(round(w * s))), max(size, int(round(h * s)))
    return im.resize((nw, nh), Image.BICUBIC)


def _center_crop(im, size):
    w, h = im.size
    l, t = (w - size) // 2, (h - size) // 2
    return im.crop((l, t, l + size, t + size))


class Clip:
    def __init__(self, threads=4):
        import onnxruntime as ort
        from tokenizers import Tokenizer
        so = ort.SessionOptions()
        so.intra_op_num_threads = threads
        so.enable_cpu_mem_arena = False
        self.sess = ort.InferenceSession(
            paths.CLIP_ONNX, so, providers=["CPUExecutionProvider"])
        self.tok = Tokenizer.from_file(paths.CLIP_TOK)
        self.tok.enable_truncation(max_length=77)
        self.tok.enable_padding(length=77)
        self.inputs = {i.name for i in self.sess.get_inputs()}
        self._text_cache = {}

    def text_embeds(self, prompts):
        key = tuple(prompts)
        if key in self._text_cache:
            return self._text_cache[key]
        enc = self.tok.encode_batch(list(prompts))
        ids = np.array([e.ids for e in enc], dtype=np.int64)
        mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
        # 该导出是图文联合模型，文本通路也必须喂一个占位图像，否则缺输入
        feed = {"input_ids": ids, "attention_mask": mask,
                "pixel_values": np.zeros((1, 3, 224, 224), dtype=np.float32)}
        out = self.sess.run(None, {k: v for k, v in feed.items() if k in self.inputs})
        names = [o.name for o in self.sess.get_outputs()]
        v = out[names.index("text_embeds")] if "text_embeds" in names else out[0]
        v = v / np.linalg.norm(v, axis=-1, keepdims=True)
        self._text_cache[key] = v
        return v

    def image_embed(self, im):
        im = _center_crop(_resize_shortest(im.convert("RGB"), 224), 224)
        a = np.asarray(im, dtype=np.float32) / 255.0
        a = (a - MEAN) / STD
        px = a.transpose(2, 0, 1)[None, ...].astype(np.float32)
        feed = {"pixel_values": px}
        if "input_ids" in self.inputs:
            feed["input_ids"] = np.zeros((1, 77), dtype=np.int64)
            feed["attention_mask"] = np.ones((1, 77), dtype=np.int64)
        out = self.sess.run(None, feed)
        names = [o.name for o in self.sess.get_outputs()]
        v = out[names.index("image_embeds")] if "image_embeds" in names else out[0]
        return v / np.linalg.norm(v, axis=-1, keepdims=True)


# ---------------------------------------------------------------- NSFW
class Nsfw:
    def __init__(self, threads=4):
        import onnxruntime as ort
        self.ort = ort
        so = ort.SessionOptions()
        so.intra_op_num_threads = threads
        so.enable_cpu_mem_arena = False
        self._so = so
        self._anime = None
        self._photo = None
        self._labels = None
        self._size = 224
        self._mean = np.array([0.5, 0.5, 0.5], dtype=np.float32)
        self._std = np.array([0.5, 0.5, 0.5], dtype=np.float32)

    def anime(self):
        if self._anime is None:
            with open(paths.ANIME_META, encoding="utf-8") as f:
                meta = json.load(f)
            self._anime_labels = meta.get("labels", ["safe", "r15", "r18"])
            self._anime = self.ort.InferenceSession(
                paths.ANIME_ONNX, self._so, providers=["CPUExecutionProvider"])
            self._anime_in = self._anime.get_inputs()[0].name
        return self._anime

    def rate_anime(self, im):
        sess = self.anime()
        x = im.convert("RGB").resize((448, 448), Image.BICUBIC)
        a = np.asarray(x, dtype=np.float32) / 255.0
        a = (a - 0.5) / 0.5
        px = a.transpose(2, 0, 1)[None, ...].astype(np.float32)
        p = np.asarray(sess.run(None, {self._anime_in: px})[0][0], dtype=np.float64)
        s = p.sum()
        prob = p / s if abs(s - 1.0) > 1e-3 else p
        idx = int(prob.argmax())
        return ({self._anime_labels[i]: float(prob[i]) for i in range(len(prob))},
                self._anime_labels[idx])

    def photo(self):
        if self._photo is None:
            with open(paths.PHOTO_CFG, encoding="utf-8") as f:
                cfg = json.load(f)
            id2 = cfg.get("id2label") or {}
            self._labels = [id2[str(i)] if str(i) in id2 else id2.get(i)
                            for i in range(len(id2))]
            if os.path.exists(paths.PHOTO_PP):
                with open(paths.PHOTO_PP, encoding="utf-8") as f:
                    pp = json.load(f)
            else:
                pp = {}
            size = pp.get("size") or {}
            if isinstance(size, dict):
                self._size = size.get("height") or size.get("shortest_edge") or 224
            self._mean = np.array(pp.get("image_mean", [0.5] * 3), dtype=np.float32)
            self._std = np.array(pp.get("image_std", [0.5] * 3), dtype=np.float32)
            self._photo = self.ort.InferenceSession(
                paths.PHOTO_ONNX, self._so, providers=["CPUExecutionProvider"])
            self._photo_in = self._photo.get_inputs()[0].name
        return self._photo

    def rate_photo(self, im):
        sess = self.photo()
        s = int(self._size)
        x = im.convert("RGB")
        w, h = x.size
        sc = s / min(w, h)
        x = x.resize((max(s, int(round(w * sc))), max(s, int(round(h * sc)))), Image.BICUBIC)
        w, h = x.size
        x = x.crop(((w - s) // 2, (h - s) // 2, (w - s) // 2 + s, (h - s) // 2 + s))
        a = np.asarray(x, dtype=np.float32) / 255.0
        a = (a - self._mean) / self._std
        px = a.transpose(2, 0, 1)[None, ...].astype(np.float32)
        out = sess.run(None, {self._photo_in: px})[0][0]
        p = _softmax(out)
        labels = self._labels or [str(i) for i in range(len(p))]
        return {labels[i]: float(p[i]) for i in range(len(p))}, labels[int(p.argmax())]


# ---------------------------------------------------------------- 判定器
class Judge:
    """按需懒加载 CLIP：NSFW 分数很低的图直接跳过，省三分之一算力。"""

    def __init__(self, threads=4, workers=2):
        self.threads = threads
        self.workers = workers
        self.nsfw = Nsfw(threads)
        self._clip = None
        self._clip_lock = threading.Lock()
        self._ready = False          # ★ 只有全部文本向量都算好才置 True
        self._pv = self._nv = self._pe = self._ne = None
        self._stage_text = None

    @property
    def clip(self):
        """懒加载 CLIP + 文本向量。

        ★ 并发要点（10-30 修）：不能用「_clip 是否为 None」当就绪标志。
        原写法里 self._clip = Clip() 先赋值，随后才算 _pv/_stage_text 等向量；
        另一线程此刻看到 _clip 非 None 就直接返回，接着访问 _stage_text.values()
        会拿到 None → AttributeError，实测造成 2.5 万个文件判定失败。
        现在改为独立 _ready 标志，最后一步才置位，保证其他线程看到 True 时全部就绪。
        """
        if self._ready:
            return self._clip
        with self._clip_lock:
            if not self._ready:
                self._clip = Clip()
                self._pv = self._avg(POS_ADULT)
                self._nv = self._avg(NEG_ADULT)
                self._pe = self._avg(POS_EDGE)
                self._ne = self._avg(NEG_EDGE)
                self._stage_text = {k: self._avg(v) for k, v in STAGE1.items()}
                self._ready = True       # 必须最后
        return self._clip

    def _avg(self, prompts):
        # 直接读 self._clip，不走 property —— 初始化期间走 property 会重入
        # 不可重入的 _clip_lock 造成死锁。
        v = self._clip.text_embeds(prompts).mean(axis=0)
        return v / np.linalg.norm(v)

    @staticmethod
    def _logit(d):
        return float(1 / (1 + np.exp(-d * 80)))

    def judge_pil(self, im):
        """对单张 PIL 图判定。返回全部原始分数，便于事后改规则。"""
        im = ImageOps.exif_transpose(im)
        pp, pdet = self.nsfw.rate_photo(im)
        ap, adet = self.nsfw.rate_anime(im)

        porn = max(pp.get("porn", 0.0), pp.get("hentai", 0.0))
        sexy = pp.get("sexy", 0.0)
        r18 = ap.get("r18", 0.0)
        r15 = ap.get("r15", 0.0)

        # 先按检测标签给个初步画风；等 CLIP 版式算出来后还会复核一次
        kind = "anime" if pdet in ANIME_DETS else "photo"
        nsfw_adult, nsfw_edge = nsfw_signals(kind, porn, sexy, r18, r15)

        r = {
            "kind": kind, "photo_det": pdet, "anime_det": adet,
            "porn": round(porn, 4), "sexy": round(sexy, 4),
            "r18": round(r18, 4), "r15": round(r15, 4),
            "clip_adult": None, "clip_edge": None, "stage1": None,
            "w": im.size[0], "h": im.size[1],
            "nsfw_adult": round(nsfw_adult, 4),
            "nsfw_edge": round(nsfw_edge, 4),
        }

        # 低分图直接放行，不跑 CLIP（省算力）
        if nsfw_adult < 0.12 and nsfw_edge < 0.25:
            r["tier"] = "none"
            r["reason"] = "low_nsfw"
            return r

        emb = self.clip.image_embed(im)[0]
        probs = np.array([float(emb @ v) for v in self._stage_text.values()])
        probs = _softmax(probs * 100)
        stage = list(self._stage_text.keys())[int(probs.argmax())]
        ca = self._logit(float(emb @ self._pv) - float(emb @ self._nv))
        ce = self._logit(float(emb @ self._pe) - float(emb @ self._ne))
        r["clip_adult"] = round(ca, 4)
        r["clip_edge"] = round(ce, 4)
        r["stage1"] = stage

        # 版式已知，画风再判一次：photo_det 常把插画标成 hentai/porn 之外的
        # 东西，单靠它会把插画送进真人域的宽松门槛，这是误判的主因。
        kind2 = derive_kind(r)
        if kind2 != kind:
            r["kind"] = kind2
            r["kind_fix"] = 1
            nsfw_adult, nsfw_edge = nsfw_signals(kind2, porn, sexy, r18, r15)
            r["nsfw_adult"] = round(nsfw_adult, 4)
            r["nsfw_edge"] = round(nsfw_edge, 4)

        r["tier"], r["reason"] = self._decide(r, stage)
        return r

    @staticmethod
    def _decide(r, stage):
        na, ne = r["nsfw_adult"], r["nsfw_edge"]
        ca, ce = r["clip_adult"], r["clip_edge"]
        anime = r["kind"] == "anime"
        th_adult = ADULT_ANIME if anime else ADULT_PHOTO
        th_edge = EDGE_ANIME if anime else EDGE_PHOTO

        # 版式类（截图/文档/非人物）说明画面主体不是人体，
        # NSFW 模型在这里容易塌缩成 1.0，CLIP 分不足以顶住时一律降档但不丢弃。
        visual_doc = stage in DOC_STAGE1 or stage == STAGE_NONHUMAN
        th_clip = CLIP_ADULT_MIN_ANIME if anime else CLIP_ADULT_MIN_PHOTO
        if visual_doc:
            th_clip = max(th_clip, CLIP_ADULT_MIN_DOC)

        # 成人档：NSFW 达标 + CLIP 认可。
        # ★ 这里刻意没有「NSFW 极高就放宽 CLIP 门槛」的旁路：
        # 两个 NSFW 模型在插画上都会饱和到 1.0，那种放宽等于直接绕过 CLIP，
        # 旧版 0.55 的后门就是这么放进了整批衣着完整的插画。
        if na >= th_adult and ca >= th_clip:
            return "adult", "nsfw_clip_agree"
        # 旁路：CLIP 极强但 NSFW 中等（暗光、局部特写，NSFW 模型认不出）
        if ca >= CLIP_ADULT_STRONG and ca >= th_clip and na >= 0.30:
            return "adult", "clip_strong"

        # 擦边档：两个模型都要有表示，单靠塌缩分不算
        if ne >= th_edge and ce >= CLIP_EDGE_MIN:
            return "edge", "nsfw_clip_agree"
        if ce >= 0.55 and na >= 0.15:
            return "edge", "clip_edge"
        if ne >= 0.85 and ce >= 0.30:
            return "edge", "nsfw_edge_high"

        # 疑似档：任一信号有动静就留下，给人工过一眼
        if na >= SUSPECT_NSFW or ca >= CLIP_SUSPECT or ce >= SUSPECT_NSFW or ne >= 0.45:
            return "suspect", "gray_zone"
        if visual_doc and na >= 0.60:
            return "suspect", "doc_like_high_nsfw"
        return "none", "below_all"


def tier_label(t):
    return {"adult": "\u6210\u4eba\u5411", "edge": "\u64e6\u8fb9",
            "suspect": "\u7591\u4f3c", "none": "\u4e0d\u63d0\u53d6"}.get(t, t)


def derive_kind(scores):
    """从检测标签推断画风（photo / anime），不看内容分。

    两个信号任一指向二次元就按二次元算：二次元档的门槛更高（更严格），
    宁可严一点也不要用真人档的宽松门槛去放插画。
    redecide 与 judge 共用这个函数，保证改规则后重算口径完全一致 ——
    旧库里的 kind 列是按错的判据写死的，重算时必须重新推断。
    """
    if (scores.get("photo_det") or "") in ANIME_DETS:
        return "anime"
    if (scores.get("stage1") or "") == STAGE_ANIME:
        return "anime"
    return "photo"


def nsfw_signals(kind, porn, sexy, r18, r15):
    """按画风取 NSFW 信号，返回 (adult 分, edge 分)。

    二次元取 r18/r15（而不是 photo 模型的 porn），但要知道这两个模型
    在插画上都可能饱和到 1.0，所以这个分只能当「必要条件」用，
    真正定档还是要 CLIP 分兜底 —— 见 _decide。
    """
    if kind == "anime":
        return max(porn, r18), max(sexy, r15)
    return porn, sexy
