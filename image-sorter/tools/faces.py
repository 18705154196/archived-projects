# -*- coding: utf-8 -*-
"""
真人脸检测（YuNet，228KB，纯 CPU）。

用途：为「真人 vs 二次元」提供独立证据。
YuNet 是真人脸检测器，对动漫脸基本不响应，所以：
  检测到真人脸  -> 说明是真人/实拍
  检测不到      -> 不能反推，仍需结合风格模型

输入固定 640×640，按长宽比 letterbox（黑边填充）避免人脸被拉伸变形。
"""
import os
import numpy as np

import onnxruntime as ort
from PIL import Image

MODEL = r"D:\image-sorter\models\yunet.onnx"
INPUT = 640
STRIDES = (8, 16, 32)


class FaceDetector:
    def __init__(self, threads=4, score_thresh=0.75, nms_thresh=0.3):
        so = ort.SessionOptions()
        so.intra_op_num_threads = threads
        so.enable_cpu_mem_arena = False   # 多进程时降低峰值内存
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self.sess = ort.InferenceSession(MODEL, so, providers=["CPUExecutionProvider"])
        self.iname = self.sess.get_inputs()[0].name
        self.score_thresh = score_thresh
        self.nms_thresh = nms_thresh

    # ------------------------------------------------------------------
    def detect(self, im, max_side=1600):
        """im: PIL Image。返回 [(x1,y1,x2,y2,score), ...]，坐标对应缩放后的图。"""
        im = im.convert("RGB")
        w, h = im.size
        if max(w, h) > max_side:
            s = max_side / max(w, h)
            im = im.resize((max(1, int(w * s)), max(1, int(h * s))), Image.BILINEAR)
            w, h = im.size

        scale = min(INPUT / w, INPUT / h)
        nw, nh = int(round(w * scale)), int(round(h * scale))
        canvas = Image.new("RGB", (INPUT, INPUT), (0, 0, 0))
        pad_x = (INPUT - nw) // 2
        pad_y = (INPUT - nh) // 2
        canvas.paste(im.resize((nw, nh), Image.BILINEAR), (pad_x, pad_y))

        a = np.asarray(canvas, dtype=np.float32)
        px = a.transpose(2, 0, 1)[None, ...]

        outs = self.sess.run(None, {self.iname: px})
        names = [o.name for o in self.sess.get_outputs()]
        got = dict(zip(names, outs))

        boxes, scores = [], []
        for s in STRIDES:
            cls = got[f"cls_{s}"].reshape(-1)
            obj = got[f"obj_{s}"].reshape(-1)
            bbox = got[f"bbox_{s}"].reshape(-1, 4)
            sc = np.sqrt(np.clip(cls, 0, None) * np.clip(obj, 0, None))
            keep = sc >= self.score_thresh
            if not keep.any():
                continue
            fh = INPUT // s
            fw = INPUT // s
            idx = np.arange(fh * fw)
            row = idx // fw
            col = idx % fw
            cx = (col + bbox[:, 0]) * s
            cy = (row + bbox[:, 1]) * s
            bw = np.exp(bbox[:, 2]) * s
            bh = np.exp(bbox[:, 3]) * s
            x1 = cx - bw / 2
            y1 = cy - bh / 2
            for i in np.nonzero(keep)[0]:
                boxes.append([x1[i], y1[i], x1[i] + bw[i], y1[i] + bh[i]])
                scores.append(float(sc[i]))

        if not boxes:
            return []

        boxes = np.asarray(boxes, dtype=np.float32)
        scores = np.asarray(scores, dtype=np.float32)
        keep = _nms(boxes, scores, self.nms_thresh)
        boxes, scores = boxes[keep], scores[keep]

        # 去掉 letterbox 的黑边并映射回原图坐标
        out = []
        for (x1, y1, x2, y2), sc in zip(boxes, scores):
            out.append((
                float((x1 - pad_x) / scale),
                float((y1 - pad_y) / scale),
                float((x2 - pad_x) / scale),
                float((y2 - pad_y) / scale),
                float(sc),
            ))
        return out

    def count(self, im):
        """返回 (人脸数, 最大置信度)。"""
        faces = self.detect(im)
        if not faces:
            return 0, 0.0
        return len(faces), max(f[4] for f in faces)


def _nms(boxes, scores, thresh):
    x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
    areas = np.maximum(0, x2 - x1) * np.maximum(0, y2 - y1)
    order = scores.argsort()[::-1]
    keep = []
    while order.size > 0:
        i = order[0]
        keep.append(i)
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        w = np.maximum(0.0, xx2 - xx1)
        h = np.maximum(0.0, yy2 - yy1)
        inter = w * h
        ovr = inter / (areas[i] + areas[order[1:]] - inter + 1e-9)
        order = order[1:][ovr <= thresh]
    return keep
