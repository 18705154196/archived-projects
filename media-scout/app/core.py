# -*- coding: utf-8 -*-
"""
MediaScout 核心引擎
中文 CLIP（ONNX Runtime，纯 CPU）零样本判别 —— 全程本地推理，不联网
"""
import os, sys, json, math, subprocess, tempfile, shutil, threading
import numpy as np
from PIL import Image, ImageOps

# 坏视频（moov 头缺失、下载不完整、被截断）回落到 OpenCV 时，
# OpenCV 的 C++ 层会直接往 stderr 刷 "moov atom not found" / "raised OpenCV exception"，
# 这些不是程序出错，却被用户当成崩溃。必须在 import cv2 之前关掉它的日志。
os.environ.setdefault("OPENCV_LOG_LEVEL", "SILENT")
os.environ.setdefault("OPENCV_VIDEOIO_DEBUG", "0")
os.environ.setdefault("OPENCV_FFMPEG_LOGLEVEL", "-8")

try:
    Image.MAX_IMAGE_PIXELS = 300_000_000
except Exception:
    pass

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL_ROOT = os.environ.get("MEDIACLIP_MODEL_ROOT") or r"C:\本地模型区\models"
MODEL_NAME = "chinese-clip-vit-base-patch16"
DEFAULT_MODEL = os.path.join(MODEL_ROOT, MODEL_NAME)

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".gif", ".avif", ".jfif"}
VIDEO_EXT = {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".ts", ".m4v", ".webm", ".mpg", ".mpeg", ".rmvb", ".3gp"}

_CV_QUIET = [False]


def _quiet_cv(cv2=None):
    """关掉 OpenCV 的 C++ 日志：坏视频回落解码时它会直接往 stderr 刷
    'moov atom not found' / 'raised OpenCV exception'，看着像程序崩了。"""
    if _CV_QUIET[0]:
        return
    _CV_QUIET[0] = True
    try:
        import cv2 as _c
    except Exception:
        return
    for fn in (lambda: _c.setLogLevel(0),
               lambda: _c.utils.logging.setLogLevel(_c.utils.logging.LOG_LEVEL_SILENT)):
        try:
            fn()
        except Exception:
            pass

# 用于对比的"无关描述"锚点：命中最相近的一条作为基准，
# 避免模型对一切描述都给高分。
# 关键约束：负锚只能描述"这张图没有可用内容"，绝不能和目标类别语义重叠。
# 早期版本里写过"软件界面或按钮的截图""一张表格或线条图"，结果直接和
# "屏幕截图""文档与表格"两类抢分，把真命中的分数压到阈值以下。
NEG_TEXTS = [
    "一片纯色或空白的画面",
    "模糊失焦、看不清内容的画面",
    "重复排列的几何纹理图案",
    "低分辨率的马赛克图像",
    "杂乱无章、没有主体的背景",
    "空无一物的墙面或桌面",
]

IMG_MEAN = np.array([0.48145466, 0.4578275, 0.40821073], dtype=np.float32)
IMG_STD = np.array([0.26862954, 0.26130258, 0.27577711], dtype=np.float32)
IMG_SIZE = 224
TEXT_LEN = 52
# 余弦差 -> sigmoid 的温度。实测余弦差集中在 0.00~0.05，
# 温度 0.02 时：0.02 -> 0.73，0.03 -> 0.82，0.045 -> 0.90，可判别区间最舒展。
COS_TEMP = 0.02


def aggregate_frames(sc, k=2):
    """按类聚合多帧得分：取最强的 k 帧均值。

    直接用 max 会让"帧数越多分数越高"——48 帧的片子天然比 10 帧的高一截，
    阈值就失准。top-k 均值口径与帧数无关，也压掉单帧抖动。
    """
    if sc.shape[0] <= k:
        return sc.max(axis=0)
    part = np.partition(sc, -k, axis=0)[-k:]
    return part.mean(axis=0)


def ffmpeg_path():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg")


def load_image(path):
    """带 EXIF 方向校正、支持中文路径与超大图"""
    try:
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im)
            return im.convert("RGB")
    except Exception:
        pass
    try:
        import cv2
        data = np.fromfile(path, dtype=np.uint8)
        arr = cv2.imdecode(data, cv2.IMREAD_COLOR)
        if arr is not None:
            return Image.fromarray(arr[:, :, ::-1])
    except Exception:
        pass
    return None


def video_duration(path):
    import cv2
    _quiet_cv(cv2)
    try:
        cap = cv2.VideoCapture(path)
        if cap.isOpened():
            fps = cap.get(cv2.CAP_PROP_FPS) or 0
            n = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
            cap.release()
            if fps > 1 and n > 1:
                return float(n / fps)
    except Exception:
        pass
    ff = ffmpeg_path()
    if not ff:
        return 0.0
    try:
        out = subprocess.run([ff, "-hide_banner", "-i", path], capture_output=True,
                             text=True, errors="ignore", timeout=30).stderr
        for line in out.splitlines():
            if "Duration:" in line:
                hh, mm, ss = line.split("Duration:")[1].split(",")[0].strip().split(":")
                return int(hh) * 3600 + int(mm) * 60 + float(ss)
    except Exception:
        pass
    return 0.0


ONESHOT_MAX_DUR = float(os.environ.get("MEDIACSCOUT_ONESHOT_MAX") or 90.0)

def auto_frame_count(dur, interval=15.0, min_frames=6, max_frames=48):
    """按时长决定抽帧数：平均每 interval 秒一帧，夹在 min~max 之间。
    避免长视频仍只抽 10 帧（2 小时片 = 每 12 分钟一帧，基本必漏）。
    """
    if dur <= 0:
        return min_frames
    n = int(math.ceil(dur / max(1.0, interval)))
    return max(min_frames, min(max_frames, n))


def video_frames(path, n_frames=None, long_edge=512, interval=15.0,
                 min_frames=6, max_frames=48):
    """只要帧（旧调用保持兼容）。"""
    return video_frames_ex(path, n_frames, long_edge, interval,
                           min_frames, max_frames)[1]


def video_frames_ex(path, n_frames=None, long_edge=512, interval=15.0,
                    min_frames=6, max_frames=48):
    """均匀抽帧 -> (时长秒, [(time_sec, PIL.Image)])
    n_frames=None 时按时长自动决定帧数。

    两条路：
    - 短视频（≤ ONESHOT_MAX_DUR）走**一条 ffmpeg 命令抽满全部帧**（fps 滤镜）。
      原来每帧起一次 ffmpeg，6 帧就是 6 次进程创建 + 6 次容器解析，
      Windows 上光启动就几百毫秒——这是短视频吞吐的主要浪费。
    - 长视频仍逐点 seek：2 小时片顺序解码太贵，只解单帧反而更快。

    时长顺带返回：抽帧前本来就要读一次，短视频判定直接用，不额外开文件。
    """
    dur = video_duration(path)
    n_frames = int(n_frames) if n_frames else auto_frame_count(dur, interval, min_frames, max_frames)
    frames = []
    ff = ffmpeg_path()
    if ff and dur > 0:
        tmp = tempfile.mkdtemp(prefix="ms_")
        try:
            if dur <= ONESHOT_MAX_DUR:
                # 一条命令：按 dur/n_frames 的间隔出帧，再缩到 long_edge
                step = max(0.05, dur / max(1, n_frames))
                pat = os.path.join(tmp, "g_%03d.jpg")
                cmd = [ff, "-y", "-v", "error", "-i", path,
                       "-vf", f"fps=1/{step:.4f},scale='min({long_edge},iw)':-2",
                       "-frames:v", str(n_frames), pat]
                try:
                    subprocess.run(cmd, capture_output=True, timeout=180)
                except Exception:
                    pass
                names = sorted(n for n in os.listdir(tmp) if n.startswith("g_"))
                for i, nm in enumerate(names):
                    fp = os.path.join(tmp, nm)
                    try:
                        if os.path.getsize(fp) <= 512:
                            continue
                        with Image.open(fp) as im:
                            frames.append((min(dur, i * step), im.convert("RGB")))
                    except Exception:
                        pass
            if not frames:
                for i in range(n_frames):
                    t = dur * (i + 0.5) / n_frames
                    out = os.path.join(tmp, f"f_{i:03d}.jpg")
                    cmd = [ff, "-y", "-v", "error", "-ss", f"{t:.3f}", "-i", path,
                           "-frames:v", "1", "-vf", f"scale='min({long_edge},iw)':-2", out]
                    try:
                        subprocess.run(cmd, capture_output=True, timeout=90)
                    except Exception:
                        continue
                    if os.path.exists(out) and os.path.getsize(out) > 512:
                        try:
                            with Image.open(out) as im:
                                frames.append((t, im.convert("RGB")))
                        except Exception:
                            pass
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if frames:
            return dur, frames

    # 回退：OpenCV 顺序解码抽样
    import cv2
    _quiet_cv(cv2)
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        return dur, []
    try:
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        if total <= 0:
            total = int(fps * 60)
        gap = max(1, total // max(1, n_frames))
        for i in range(n_frames):
            cap.set(cv2.CAP_PROP_POS_FRAMES, i * gap)
            ok, fr = cap.read()
            if not ok:
                break
            frames.append((i * gap / max(1e-6, fps), Image.fromarray(fr[:, :, ::-1])))
    finally:
        cap.release()
    return dur, frames


def video_thumb(path, at=None, long_edge=360):
    """抓一帧作为视频缩略图（列表里视频卡片不再显示破图）"""
    dur = video_duration(path)
    t = at if at is not None else (min(3.0, dur * 0.05) if dur > 0 else 1.0)
    ff = ffmpeg_path()
    if ff:
        tmp = tempfile.mkdtemp(prefix="mt_")
        try:
            out = os.path.join(tmp, "t.jpg")
            cmd = [ff, "-y", "-v", "error", "-ss", f"{t:.3f}", "-i", path,
                   "-frames:v", "1", "-vf", f"scale='min({long_edge},iw)':-2", out]
            subprocess.run(cmd, capture_output=True, timeout=45)
            if os.path.exists(out) and os.path.getsize(out) > 256:
                with Image.open(out) as im:
                    return im.convert("RGB")
        except Exception:
            pass
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    try:
        import cv2
        cap = cv2.VideoCapture(path)
        if cap.isOpened():
            try:
                cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
                ok, fr = cap.read()
                if not ok:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                    ok, fr = cap.read()
                if ok and fr is not None:
                    im = Image.fromarray(fr[:, :, ::-1])
                    im.thumbnail((long_edge, long_edge), resample=1)
                    return im
            finally:
                cap.release()
    except Exception:
        pass
    return None


def fit_crop(im, size=IMG_SIZE):
    """等比缩放到短边=size，再中心裁剪。直接拉伸会把人脸 / 车身这类宽高比敏感的目标压扁。"""
    w, h = im.size
    if w <= 0 or h <= 0:
        return im.resize((size, size), Image.BICUBIC)
    s = float(size) / float(min(w, h))
    nw, nh = max(1, int(round(w * s))), max(1, int(round(h * s)))
    im = im.resize((nw, nh), Image.BICUBIC)
    x, y = (nw - size) // 2, (nh - size) // 2
    return im.crop((x, y, x + size, y + size))


class ClipOnnx:
    """中文 CLIP 零样本引擎（ONNX Runtime CPU）"""

    def __init__(self, model_dir=None, quantized=True, threads=None, neg_texts=None):
        import onnxruntime as ort
        from tokenizers import Tokenizer
        model_dir = model_dir or DEFAULT_MODEL
        cand = ["onnx/model_quantized.onnx", "onnx/model_fp32.onnx", "onnx/model.onnx"]
        if not quantized:
            cand = ["onnx/model_fp32.onnx", "onnx/model.onnx", "onnx/model_quantized.onnx"]
        path = None
        for c in cand:
            p = os.path.join(model_dir, c)
            if os.path.exists(p) and os.path.getsize(p) > 1024 * 1024:
                path = p
                break
        if path is None:
            raise FileNotFoundError(f"未找到模型文件，请检查：{model_dir}\\onnx\\")

        so = ort.SessionOptions()
        n = threads or max(4, min(8, (os.cpu_count() or 8) - 2))
        so.intra_op_num_threads = n
        so.inter_op_num_threads = 1
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        so.log_severity_level = 3
        self.sess = ort.InferenceSession(path, so, providers=["CPUExecutionProvider"])
        self.model_path = path
        self.threads = n
        self.quantized = quantized

        # 模型目录里若已有拆好的视觉 / 文本子图，就用它们：
        # 联合图每次推理都必须喂全部输入，等于每批图都把文本编码器重算一遍，
        # 识别项一多（描述 90+ 条）扫描就慢一半。拆开后文本只在建类别时算一次。
        self.vision = self.text_sess = None
        if quantized:
            d = os.path.dirname(path)
            vp = os.path.join(d, "vision_int8.onnx")
            tp = os.path.join(d, "text_int8.onnx")
            if os.path.exists(vp) and os.path.getsize(vp) > 1048576 \
                    and os.path.exists(tp) and os.path.getsize(tp) > 1048576:
                try:
                    self.vision = ort.InferenceSession(vp, so, providers=["CPUExecutionProvider"])
                    self.text_sess = ort.InferenceSession(tp, so, providers=["CPUExecutionProvider"])
                except Exception:
                    self.vision = self.text_sess = None

        self.tok = Tokenizer.from_file(os.path.join(model_dir, "tokenizer.json"))
        self.tok.enable_truncation(max_length=TEXT_LEN)
        self.tok.enable_padding(length=TEXT_LEN, pad_id=0, pad_token="[PAD]")

        self.names = []
        self.owner = None
        self.text_ids = None
        self.text_mask = None
        self.neg_texts = list(neg_texts or NEG_TEXTS)
        self.n_neg = len(self.neg_texts)

    # ---------------- 文本侧 ----------------
    def set_classes(self, classes):
        """classes: [(显示名, [中文描述, ...])] 或 [(显示名, [描述...], [专属负锚...])]

        专属负锚只压自己这一类的分数，用来治"肉色被当成裸露""货架被当成商品"
        这种类内误报，不会连累其他类别。
        """
        self.names, flat, owner = [], [], []
        cls_neg = []
        for ci, item in enumerate(classes):
            name, prompts = item[0], item[1]
            extra = item[2] if len(item) > 2 else None
            ps = [p.strip() for p in (prompts or []) if p and p.strip()] or [name]
            self.names.append(name)
            for p in ps:
                flat.append(p)
                owner.append(ci)
            cls_neg.append([p.strip() for p in (extra or []) if p and p.strip()])
        for p in self.neg_texts:
            flat.append(p)
        n_global_neg_start = len(flat) - len(self.neg_texts)
        neg_owner = []          # 专属负锚在 owner 里记 -1，位置单独记
        for ci, ps in enumerate(cls_neg):
            for p in ps:
                flat.append(p)
                owner.append(-1)
                neg_owner.append(ci)
        enc = self.tok.encode_batch(flat)
        self.text_ids = np.array([e.ids for e in enc], dtype=np.int64)
        self.text_mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
        self.owner = np.array(owner, dtype=np.int64)
        self.cls_idx = [np.where(self.owner == ci)[0] for ci in range(len(self.names))]
        self.n_neg = len(self.neg_texts)
        self.n_pos = n_global_neg_start
        self.neg_slice = slice(n_global_neg_start, n_global_neg_start + len(self.neg_texts))
        # 每类专属负锚的列号
        neg_owner = np.array(neg_owner, dtype=np.int64)
        self.cls_neg_idx = []
        for ci in range(len(self.names)):
            pos = np.where(neg_owner == ci)[0]
            start = n_global_neg_start + len(self.neg_texts)
            self.cls_neg_idx.append(pos + start if pos.size else np.array([], dtype=np.int64))

        # 预先算好文本向量：图文相似度用余弦直接算，
        # 不用 logits_per_image（那是在"当前这批文本"里做 softmax，
        # 勾选的类别数一变、分数就整体漂移，阈值会失效）
        # 注意：INT8 量化模型的输出还会随"一次喂多少条文本"抖动约 0.005~0.01 余弦，
        # 在 temp=0.02 下足以让概率摆动 0.1。所以这里逐条编码并按文本缓存，
        # 同一句话永远以 batch=1 得到同一个向量 —— 分数只取决于画面和这句话本身，
        # 与"这次勾选了几个类别"无关（自定义识别项增删不会改写旧结果）。
        self.texts = flat          # 用于 explain()：把命中的列号还原成那句描述
        self.text_emb = self._enc_texts(flat)
        return self

    def _enc_texts(self, texts):
        """逐条编码 + 永久缓存，返回 (N, D) 的 L2 归一化向量。"""
        if not hasattr(self, "_emb_cache"):
            self._emb_cache = {}
        miss = [t for t in dict.fromkeys(texts) if t not in self._emb_cache]
        for t in miss:
            enc = self.tok.encode_batch([t])
            ids = np.array([e.ids for e in enc], dtype=np.int64)
            mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
            if self.text_sess is not None:
                emb = self.text_sess.run(["text_embeds"], {
                    "input_ids": ids, "attention_mask": mask,
                })[0]
            else:
                dummy = np.zeros((1, 3, IMG_SIZE, IMG_SIZE), dtype=np.float32)
                emb = self.sess.run(["text_embeds"], {
                    "pixel_values": dummy, "input_ids": ids, "attention_mask": mask,
                })[0]
            self._emb_cache[t] = self._l2(emb.astype(np.float32))[0].copy()
        return np.stack([self._emb_cache[t] for t in texts]).astype(np.float32)

    @staticmethod
    def _l2(a):
        n = np.linalg.norm(a, axis=-1, keepdims=True)
        n[n == 0] = 1.0
        return a / n

    # ---------------- 图像侧 ----------------
    @staticmethod
    def prep(images, mode="stretch"):
        arr = np.empty((len(images), 3, IMG_SIZE, IMG_SIZE), dtype=np.float32)
        for i, im in enumerate(images):
            im = im.convert("RGB")
            if im.size != (IMG_SIZE, IMG_SIZE):
                if mode == "crop":
                    im = fit_crop(im, IMG_SIZE)
                else:
                    im = im.resize((IMG_SIZE, IMG_SIZE), Image.BICUBIC)
            a = np.asarray(im, dtype=np.float32) / 255.0
            a = (a - IMG_MEAN) / IMG_STD
            arr[i] = a.transpose(2, 0, 1)
        return arr

    @staticmethod
    def tiles_of(im, level=0):
        """把一张图切成多块：0=整图；1=+中心 60%；2=+2x2 四宫格。
        画面里的目标往往只占一小块，整图缩放后判别信号会被稀释。
        """
        im = im.convert("RGB")
        out = [im]
        if level >= 1:
            w, h = im.size
            cw, ch = int(w * 0.62), int(h * 0.62)
            x, y = (w - cw) // 2, (h - ch) // 2
            out.append(im.crop((x, y, x + cw, y + ch)))
        if level >= 2:
            w, h = im.size
            for i in range(2):
                for j in range(2):
                    out.append(im.crop((i * w // 2, j * h // 2,
                                        (i + 1) * w // 2, (j + 1) * h // 2)))
        return out

    def score(self, images, batch=1, temp=None, tiles=0, agg="max", pre="stretch",
              tta=False, raw=False, explain=False):
        """images -> (N, K) 每类 0~1 概率（多标签独立，非互斥）

        逐类算"与该类最像的描述"的余弦，减去与"无关描述"的最大余弦，
        差值经温度缩放后 sigmoid。余弦与类别数量无关，阈值才稳定。

        batch 默认 1：INT8 量化模型的激活量化尺度会随"同批有哪几张图"变化，
        同一张图混在别的图里可能从 0.70 变成 0.83。实测逐张反而比凑 8 张更快
        （18ms vs 20ms/张），所以这里固定一张一算，保证"试跑看到多少分、
        正式扫描就是多少分"，重复扫描结果完全一致。

        agg="top2"：每类取前两条描述均值，压掉单条描述的偶然高分
        pre="crop"：等比缩放后中心裁剪，避免宽高比被拉伸
        tta=True：追加水平翻转，两次取更强（成本翻倍）
        raw=True：返回 sigmoid 前的余弦差，用于阈值标定与 A/B 对比
        explain=True：额外返回每类"最像的那句描述"，用于向用户解释判定依据
                      （返回 (prob, why)，why[i][ci] = (描述, 该描述分数)）
        """
        if not images or self.owner is None:
            return (np.zeros((0, len(self.names)), dtype=np.float32), []) if explain \
                else np.zeros((0, len(self.names)), dtype=np.float32)
        temp = float(temp if temp is not None else COS_TEMP)
        batch = 1          # 强制逐张，忽略调用方传的批量（原因见 docstring）

        expanded, owner_idx, flipped = [], [], []
        for i, im in enumerate(images):
            for t in self.tiles_of(im, tiles):
                expanded.append(t)
                owner_idx.append(i)
                flipped.append(False)
                if tta:
                    expanded.append(t.transpose(Image.FLIP_LEFT_RIGHT))
                    owner_idx.append(i)
                    flipped.append(True)

        n_pos = self.n_pos
        n_cls = len(self.names)
        best = np.full((len(images), n_cls), -1e9, dtype=np.float32)
        best_f = np.full((len(images), n_cls), -1e9, dtype=np.float32)
        bw = np.full((len(images), n_cls), -1, dtype=np.int64)   # 命中的描述列号
        bw_f = np.full((len(images), n_cls), -1, dtype=np.int64)

        for s in range(0, len(expanded), batch):
            chunk = expanded[s:s + batch]
            if self.vision is not None:
                ie = self.vision.run(["image_embeds"], {
                    "pixel_values": self.prep(chunk, pre),
                })[0].astype(np.float32)
            else:
                ie = self.sess.run(["image_embeds"], {
                    "pixel_values": self.prep(chunk, pre),
                    "input_ids": self.text_ids,
                    "attention_mask": self.text_mask,
                })[0].astype(np.float32)
            cos = self._l2(ie) @ self.text_emb.T              # (B, T) 余弦
            diff = cos[:, :n_pos] - cos[:, self.neg_slice].max(axis=1, keepdims=True)
            for bi in range(diff.shape[0]):
                gi = owner_idx[s + bi]
                row = diff[bi]
                crow = cos[bi]
                tgt = best_f if flipped[s + bi] else best
                tw = bw_f if flipped[s + bi] else bw
                for ci in range(n_cls):
                    idx = self.cls_idx[ci]
                    if idx.size == 0:
                        continue
                    col = -1
                    if explain:
                        seg = row[idx]
                        k = int(np.argmax(seg))
                        col = int(idx[k])
                    if agg == "top2" and idx.size >= 2:
                        v = float(np.partition(row[idx], -2)[-2:].mean())
                    else:
                        v = float(row[idx].max())
                    ni = self.cls_neg_idx[ci]
                    if ni.size:
                        # 类专属负锚：若"这类描述"和负锚比"无关描述"更像，
                        # 就以专属负锚为基准，压掉本类的误报
                        v = min(v, float(crow[idx].max() - crow[ni].max()))
                    if v > tgt[gi, ci]:
                        tgt[gi, ci] = v
                        if explain:
                            tw[gi, ci] = col

        m = np.maximum(best, best_f)
        if raw:
            return m
        prob = 1.0 / (1.0 + np.exp(-m / temp))
        if not explain:
            return prob
        why = []
        for i in range(len(images)):
            row_w = []
            for ci in range(n_cls):
                col = int(bw_f[i, ci]) if best_f[i, ci] > best[i, ci] else int(bw[i, ci])
                txt = self.texts[col] if 0 <= col < len(self.texts) else ""
                row_w.append((txt, round(float(prob[i, ci]), 3)))
            why.append(row_w)
        return prob, why

    def info(self):
        return {
            "model": os.path.basename(self.model_path),
            "size_mb": round(os.path.getsize(self.model_path) / 1048576, 1),
            "threads": self.threads,
            "classes": len(self.names),
            "split": self.vision is not None,
        }


def walk_media(root, mode="both", max_files=0, skip_dirs=()):
    """遍历素材目录，返回 (images, videos)"""
    imgs, vids = [], []
    skip = {os.path.normcase(os.path.abspath(s)) for s in skip_dirs if s}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if not d.startswith(".") and os.path.normcase(os.path.join(dirpath, d)) not in skip
                       and d not in ("$RECYCLE.BIN", "System Volume Information")]
        for fn in filenames:
            ext = os.path.splitext(fn)[1].lower()
            p = os.path.join(dirpath, fn)
            if mode in ("both", "image") and ext in IMAGE_EXT:
                imgs.append(p)
            elif mode in ("both", "video") and ext in VIDEO_EXT:
                vids.append(p)
            if max_files and (len(imgs) + len(vids)) >= max_files:
                return imgs, vids
    return imgs, vids
