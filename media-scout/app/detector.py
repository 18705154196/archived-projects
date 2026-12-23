# -*- coding: utf-8 -*-
"""专用检测器：给"人物"这类有现成监督模型的目标用，替代 CLIP 的零样本猜测。

依据（2026-12-16 实测，300 张真库）：
    CLIP ViT-B 判人物 11 张，YOLO 只确证 6 张（55%）
    CLIP ViT-L 判人物 41 张，YOLO 确证 29 张（71%）
    但该批里 YOLO 实际检出有人 72 张 —— 也就是说 CLIP-L 的召回只有 40%
    也就是说："人物"用 CLIP 做，既不够准也不够全；换有监督检测器才对。

两个模型分工（都是纯 CPU、离线）：
    PersonDetector（YOLOv10n，9MB，COCO person）22ms/张 —— 判"图里有人形"
    FaceDetector（YuNet，232KB）11.7ms/张 —— 判"图里有真人脸"

人脸这一路是后补的：抽样复核发现 YOLO 把"猫"判成 person 0.683、把卡通人物
判成 0.859，单靠 YOLO 召回上去了但噪声也上去了。实测 YuNet 对卡通/猫给 0.000，
对真人脸（含表情包上贴的人脸、截图里的头像）给 0.85~0.91 —— 两者分工互补。
"""
import os
import numpy as np
import onnxruntime as ort
import cv2

INPUT = 640
PERSON = 0                    # COCO 里 person


def _root():
    return os.environ.get("MEDIACLIP_MODEL_ROOT") or r"C:\本地模型区\models"


def _default_person():
    return os.path.join(_root(), "yolov10n", "model.onnx")


def _default_face():
    return os.path.join(_root(), "yunet", "face_detection_yunet_2023mar.onnx")


def _default_gender():
    return os.path.join(_root(), "genderage", "genderage.onnx")


def _default_nsfw():
    return os.path.join(_root(), "nudenet", "320n.onnx")


def _to_bgr(img):
    """统一三种输入：图片路径 / PIL.Image（RGB，core.load_image 的产物）/ BGR ndarray。
    实测踩过的坑：只吃 ndarray 时，服务里传 PIL 会静默失败，分数保持 CLIP 原值。"""
    if isinstance(img, str):
        data = np.fromfile(img, dtype=np.uint8)
        return cv2.imdecode(data, cv2.IMREAD_COLOR)
    if hasattr(img, "convert"):          # PIL.Image
        return cv2.cvtColor(np.array(img.convert("RGB")), cv2.COLOR_RGB2BGR)
    im = np.asarray(img)
    if im.ndim == 2:
        im = cv2.cvtColor(im, cv2.COLOR_GRAY2BGR)
    return im


class PersonDetector:
    """按置信度返回 0~1：图里最像人的那个框的置信度；没人返回 0。"""

    def __init__(self, model_path=None, threads=8, conf=0.25):
        self.path = model_path or _default_person()
        if not os.path.isfile(self.path):
            raise FileNotFoundError("缺少人形检测模型：%s" % self.path)
        so = ort.SessionOptions()
        so.intra_op_num_threads = max(1, int(threads))
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.sess = ort.InferenceSession(self.path, so,
                                         providers=["CPUExecutionProvider"])
        self.iname = self.sess.get_inputs()[0].name
        self.conf = float(conf)

    def info(self):
        return {"model": os.path.basename(self.path), "input": INPUT,
                "classes": "COCO(80)", "target": "person"}

    def _prep(self, img):
        im = _to_bgr(img)
        if im is None:
            return None
        h, w = im.shape[:2]
        k = min(INPUT / float(w), INPUT / float(h))
        nw, nh = max(1, int(round(w * k))), max(1, int(round(h * k)))
        r = cv2.resize(im, (nw, nh), interpolation=cv2.INTER_LINEAR)
        canvas = np.full((INPUT, INPUT, 3), 114, np.uint8)     # letterbox 灰边
        dx, dy = (INPUT - nw) // 2, (INPUT - nh) // 2
        canvas[dy:dy + nh, dx:dx + nw] = r
        x = canvas[:, :, ::-1].astype(np.float32) / 255.0     # BGR -> RGB
        return np.ascontiguousarray(x.transpose(2, 0, 1)[None])

    def score(self, img):
        x = self._prep(img)
        if x is None:
            return 0.0
        out = self.sess.run(None, {self.iname: x})[0]
        best = 0.0
        for row in out[0]:
            sc = float(row[4])
            if sc < self.conf:
                continue
            if int(round(float(row[5]))) == PERSON and sc > best:
                best = sc
        return best

    def boxes(self, img):
        """返回所有 person 框（按置信度降序），坐标换算回原图。

        为什么要框而不只是分数：龟壳、树干、布纹都能被 YOLO 判成 person 0.8+，
        光看分数分不开；但"人"的框通常高瘦（h/w ≥ 1.4）、占画面比例也不会太扁。
        拿来当第二重证据比单纯抬阈值可靠（抬阈值会误伤真背影）。
        """
        im = _to_bgr(img)
        if im is None:
            return []
        h0, w0 = im.shape[:2]
        x = self._prep(im)
        if x is None:
            return []
        out = self.sess.run(None, {self.iname: x})[0]
        k = min(INPUT / float(w0), INPUT / float(h0))
        nw, nh = max(1, int(round(w0 * k))), max(1, int(round(h0 * k)))
        dx, dy = (INPUT - nw) // 2, (INPUT - nh) // 2
        res = []
        for row in out[0]:
            sc = float(row[4])
            if sc < self.conf:
                continue
            if int(round(float(row[5]))) != PERSON:
                continue
            a, b, c, d = (float(row[0]), float(row[1]), float(row[2]), float(row[3]))
            if c > a and d > b:                    # xyxy
                x0, y0, x1, y1 = a, b, c, d
            else:                                  # cxcywh
                x0, y0, x1, y1 = a - c / 2, b - d / 2, a + c / 2, b + d / 2
            res.append({"score": sc,
                        "box": [(x0 - dx) / k, (y0 - dy) / k,
                                (x1 - x0) / k, (y1 - y0) / k]})
        res.sort(key=lambda q: -q["score"])
        return res


class FaceDetector:
    """YuNet（OpenCV 自带轻量人脸模型，232KB）：返回图中最高的人脸置信度。

    作用：区分"真人"和"卡通人物/表情包/猫"。实测 300 张真库抽样：
        猫（YOLO 判 0.683）  → YuNet 0.000
        动漫人物（YOLO 0.859）→ YuNet 0.000
        推特截图（YOLO 0.569）→ YuNet 0.853（截图里有真人头像）
        贴真人脸表情包（YOLO 0.555）→ YuNet 0.905
    注意 OpenCV 读不了中文路径，构造时把模型复制到临时目录再用。
    """

    SIDE = 640

    def __init__(self, model_path=None, score_thr=0.6):
        self.path = model_path or _default_face()
        if not os.path.isfile(self.path):
            raise FileNotFoundError("缺少人脸检测模型：%s" % self.path)
        import shutil, tempfile
        self._tmp = os.path.join(tempfile.gettempdir(),
                                 "yunet_" + os.path.basename(self.path))
        if (not os.path.exists(self._tmp)
                or os.path.getsize(self._tmp) != os.path.getsize(self.path)):
            shutil.copy2(self.path, self._tmp)
        self.thr = float(score_thr)
        self._cache = {}

    def info(self):
        return {"model": os.path.basename(self.path), "input": self.SIDE,
                "target": "face"}

    def _det(self, w, h):
        key = (w, h)
        d = self._cache.get(key)
        if d is None:
            d = cv2.FaceDetectorYN_create(self._tmp, "", (w, h), self.thr, 0.3, 5000)
            self._cache[key] = d
        else:
            d.setInputSize((w, h))
        return d

    def faces(self, img):
        """返回人脸列表（按置信度降序，坐标已换算回原图）。

        [{"box":[x,y,w,h], "score":.., "lm":[[x,y]×5]}]，
        lm 是 YuNet 的五个关键点（右眼、左眼、鼻尖、右嘴角、左嘴角），
        性别分类要靠它做五点对齐——实测对齐后准确率 74% → 84%。
        """
        im = _to_bgr(img)
        if im is None:
            return []
        h0, w0 = im.shape[:2]
        k = self.SIDE / float(max(w0, h0))
        if k < 1:
            im = cv2.resize(im, (int(w0 * k), int(h0 * k)), interpolation=cv2.INTER_AREA)
        h, w = im.shape[:2]
        _, faces = self._det(w, h).detect(im)
        if faces is None or len(faces) == 0:
            return []
        sx, sy = w0 / float(w), h0 / float(h)
        out = []
        for f in faces:
            sc = float(f[14])
            if sc < self.thr:
                continue
            out.append({
                "box": [float(f[0]) * sx, float(f[1]) * sy,
                        float(f[2]) * sx, float(f[3]) * sy],
                "score": sc,
                "lm": [[float(f[4 + i * 2]) * sx, float(f[5 + i * 2]) * sy]
                       for i in range(5)],
            })
        out.sort(key=lambda d: -d["score"])
        return out

    def score(self, img):
        fs = self.faces(img)
        return float(fs[0]["score"]) if fs else 0.0


class GenderDetector:
    """InsightFace genderage.onnx（1.3MB）：96x96 人脸 → [female, male, age]。

    纯 CPU，单张 <1ms；找脸由 FaceDetector（YuNet）负责，本类只做属性判定。

    预处理是实测出来的，两处反直觉：
    1. **输入保持 0~255 原始像素，不做归一化**。按 (x-127.5)/127.5 喂进去时，
       输出几乎恒定（age 永远 35、男女概率都在 0.5~0.68），像坏模型；
       ONNX 图内部自带 Sub/Mul，外部直接给原始值才对。
    2. **RGB 顺序**（BGR 换一下）比 BGR 稳：24 号样本 BGR 0.48/0.52 拿不准，RGB 0.95 判对。
    3. **五点对齐**比按框裁剪准：19 张人工标注真人脸，按框 14/19、对齐后 16/19。
       错的那三张是仰躺大角度和一张模糊老照片。
    """

    SIDE = 96
    # arcface 五点模板缩到 96（原模板按 112 设计）
    ARC96 = np.array([[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366],
                      [41.5493, 92.3655], [70.7299, 92.2041]], np.float32) * (96.0 / 112.0)

    def __init__(self, model_path=None, threads=4, face=None):
        self.path = model_path or _default_gender()
        if not os.path.isfile(self.path):
            raise FileNotFoundError("缺少性别模型：%s" % self.path)
        so = ort.SessionOptions()
        so.intra_op_num_threads = max(1, int(threads))
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.sess = ort.InferenceSession(self.path, so,
                                         providers=["CPUExecutionProvider"])
        self.iname = self.sess.get_inputs()[0].name
        self._face = face or FaceDetector()

    def info(self):
        return {"model": os.path.basename(self.path), "input": self.SIDE,
                "target": "gender"}

    def _crop(self, im, face):
        """优先五点对齐；关键点不可用时退回按框裁剪（外扩 25%）。"""
        lm = face.get("lm")
        if lm:
            M, _ = cv2.estimateAffinePartial2D(np.asarray(lm, np.float32), self.ARC96,
                                               method=cv2.LMEDS)
            if M is not None and np.isfinite(M).all():
                return cv2.warpAffine(im, M, (self.SIDE, self.SIDE),
                                      flags=cv2.INTER_LINEAR, borderValue=(0, 0, 0))
        x, y, w, h = face["box"]
        pad = 0.25
        cx, cy = x + w / 2.0, y + h / 2.0
        w2, h2 = w * (1 + 2 * pad), h * (1 + 2 * pad)
        x0, y0 = max(0, int(cx - w2 / 2)), max(0, int(cy - h2 / 2))
        x1, y1 = min(im.shape[1], int(cx + w2 / 2)), min(im.shape[0], int(cy + h2 / 2))
        crop = im[y0:y1, x0:x1]
        if crop.size == 0:
            return None
        return cv2.resize(crop, (self.SIDE, self.SIDE), interpolation=cv2.INTER_LINEAR)

    def predict(self, img, faces=None):
        """返回 {"female","male","age","face"}；没人脸时 female/male 都是 0。"""
        empty = {"female": 0.0, "male": 0.0, "age": None, "face": 0.0}
        im = _to_bgr(img)
        if im is None:
            return empty
        fs = faces if faces is not None else self._face.faces(im)
        if not fs:
            return empty
        crop = self._crop(im, fs[0])
        if crop is None or crop.size == 0:
            return empty
        # BGR -> RGB，保持 0~255（模型内部自带归一化，见类注释）
        x = np.ascontiguousarray(crop[:, :, ::-1].astype(np.float32).transpose(2, 0, 1)[None])
        out = self.sess.run(None, {self.iname: x})[0][0]
        two = np.asarray(out[:2], dtype=np.float32)
        e = np.exp(two - two.max())
        p = e / e.sum()
        return {"female": float(p[0]), "male": float(p[1]),
                "age": float(out[2]) * 100.0, "face": float(fs[0]["score"])}


class NsfwDetector:
    """NudeNet 320n（YOLOv8n 基座，12MB，onnxruntime CPU 约 10ms/帧）。

    解决的是 CLIP 零样本判"裸露"不可靠的问题：CLIP 靠"画面像不像那句描述"，
    对泳装、床照、局部特写这类全靠猜；NudeNet 是部位检测器，直接输出
    「哪个部位、暴露还是遮挡、置信度多少」，不需要看到脸。
    实测（正样本 = 此前 CLIP 判裸露的导出副本 15 个）：
        exposed 部位检出 6/15 —— 其余 9 个多是泳装/遮挡， NudeNet 如实报 COVERED
        （如 FEMALE_BREAST_COVERED 0.83），与"裸露(含泳装)"口径互补
    另一面更重要：E:\视频\015 里 3 个 CLIP 从未判裸露的片子，NudeNet 报出了
    BUTTOCKS_EXPOSED / FEMALE_BREAST_EXPOSED 0.63~0.72 —— 正是这批漏检。

    score() 只取 exposed 六类的最高分；COVERED 类不参与（穿衣服的人也会给
    BREAST_COVERED，当裸露分数会大误报）。想看依据用 last_label。
    """

    # 模型输出的 30 个标签里，这六个是"暴露"（判定裸露的唯一依据）
    EXPOSED = ("FEMALE_BREAST_EXPOSED", "FEMALE_GENITALIA_EXPOSED",
               "BUTTOCKS_EXPOSED", "ANUS_EXPOSED",
               "MALE_GENITALIA_EXPOSED", "MALE_BREAST_EXPOSED")

    def __init__(self, model_path=None, conf=0.30):
        self.path = model_path or _default_nsfw()
        if not os.path.isfile(self.path):
            raise FileNotFoundError("缺少裸露检测模型：%s" % self.path)
        from nudenet import NudeDetector
        self.det = NudeDetector(model_path=self.path)
        self.conf = float(conf)
        self.last_label = None      # 最近一次命中的部位标签（解释用）

    def info(self):
        return {"model": os.path.basename(self.path), "target": "nsfw"}

    def detect(self, img):
        """返回 [{"class","score"}...]，只保留 conf 以上的检出（坐标不返回，省内存）。"""
        im = _to_bgr(img)
        if im is None:
            return []
        out = []
        try:
            for d in self.det.detect(np.ascontiguousarray(im)):
                if float(d.get("score", 0)) >= self.conf:
                    out.append({"class": str(d.get("class")),
                                "score": float(d.get("score"))})
        except Exception:
            return []
        return out

    def score(self, img):
        """暴露部位的最高置信度；没有任何 exposed 检出时 0.0。"""
        best, lab = 0.0, None
        for d in self.detect(img):
            if d["class"] in self.EXPOSED and d["score"] > best:
                best, lab = d["score"], d["class"]
        self.last_label = lab
        return best


class HogPerson:
    """HOG + SVM 行人检测（OpenCV 自带，不要模型文件、不用下载）：返回最高框的分数。

    为什么加它：视频里大量"手托乌龟/手托鱼"，YOLOv10n 会把龟壳 + 手指判成
    person 0.83~0.92（实测 E:\\视频\\032 的 33 张命中帧，几乎全是这种情况）。
    HOG 认的是"整身轮廓"，对手部特写几乎全给 0：
        负样本 33 张（手 / 龟 / 鱼特写）→ 32 张 0.000，最高 0.319
    代价：正面站立、背影、走路能检出；大头照、坐姿、俯拍、远景常给 0。
    所以它只当"没检到人脸时的第二重证据"，不当主判据。
    """

    def __init__(self, side=480):
        self.side = int(side)
        self._hog = None

    def info(self):
        return {"kind": "hog", "side": self.side}

    def _get(self):
        if self._hog is None:
            h = cv2.HOGDescriptor()
            h.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
            self._hog = h
        return self._hog

    def score(self, img):
        im = _to_bgr(img)
        if im is None:
            return 0.0
        h, w = im.shape[:2]
        k = min(1.0, self.side / float(max(h, w) or 1))
        if k < 1.0:
            im = cv2.resize(im, (max(16, int(w * k)), max(16, int(h * k))))
        gray = cv2.cvtColor(im, cv2.COLOR_BGR2GRAY)
        try:
            _, weights = self._get().detectMultiScale(gray, winStride=(8, 8),
                                                      padding=(8, 8), scale=1.05)
        except Exception:
            return 0.0
        if len(weights) == 0:
            return 0.0
        return float(np.asarray(weights).reshape(-1).max())
