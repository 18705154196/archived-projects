# -*- coding: utf-8 -*-
"""路径定位：兼容源码运行与打包运行（绿色版整合包）。"""
import os
import sys


def app_root():
    """项目根目录。打包后为本程序所在目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


ROOT = app_root()
MODELS = os.path.join(ROOT, "models")
BIN = os.path.join(ROOT, "bin")
DATA = os.path.join(ROOT, "data")
OUT = os.path.join(ROOT, "out")
LOGS = os.path.join(ROOT, "logs")

FFMPEG = os.path.join(BIN, "ffmpeg.exe")
FFPROBE = os.path.join(BIN, "ffprobe.exe")

NSFW_DIR = os.path.join(MODELS, "nsfw")
ANIME_ONNX = os.path.join(NSFW_DIR, "anime_rating.onnx")
ANIME_META = os.path.join(NSFW_DIR, "meta.json")
PHOTO_ONNX = os.path.join(NSFW_DIR, "model.onnx")
PHOTO_CFG = os.path.join(NSFW_DIR, "config.json")
PHOTO_PP = os.path.join(NSFW_DIR, "preprocessor_config.json")

CLIP_DIR = os.path.join(MODELS, "clip-b32")
CLIP_ONNX = os.path.join(CLIP_DIR, "model_quantized.onnx")
CLIP_TOK = os.path.join(CLIP_DIR, "tokenizer.json")

DB_PATH = os.path.join(DATA, "index.db")


def ensure_dirs():
    for d in (DATA, OUT, LOGS):
        os.makedirs(d, exist_ok=True)
