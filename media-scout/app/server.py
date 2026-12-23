# -*- coding: utf-8 -*-
"""
MediaScout 本地媒体筛查台 v1.9
启动后仅监听 127.0.0.1，所有识别在本机完成，素材不出本机。

v1.9 相对 v1.8：人物改用"人脸优先 + 人体兜底"两个检测器（实测调出来的组合）
  - v1.8 把人物交给 YOLO 后召回上去了，但抽样复核发现误报也上来了：
    抓到的 6 张新命中里，1 张动漫人物、1 张推特截图（配图是动漫保安）、
    2 张熊猫头表情包、1 张猫（YOLO 判 person 0.683）、1 张无法核验。
    也就是说 YOLO 分不清"真人"和"画出来的人形"
  - 补一路人脸检测（YuNet，OpenCV 自带，232KB，11.7ms/张）。实测分工很清楚：
        猫（YOLO 0.683）       → YuNet 0.000
        动漫人物（YOLO 0.859）  → YuNet 0.000
        真人正脸               → YuNet 0.82~0.91
    但它认脸不认背影，单独用会漏"没露脸的人"
  - 最终口径：先问人脸，认出脸就直接算命中（图里有脸必然有人，顺带省下 22ms）；
    没脸才问人形检测器，兜住背影、侧身、身体局部
  - 实测 300 张真库（同一批图，人物类）：CLIP-B 11 / CLIP-L 41 / YOLO 72 /
    人脸 89 / v1.9 并集 120。人物检测平均耗时 27.3ms（只见人脸的图不跑 YOLO），
    整条流水 ≈ 47.9ms/张
  - 已知限制（数据留着，别再试）：画出来的人形（表情包、动漫、截图里的插画）
    仍会被判成人物，因为贴了真人脸的表情包 YuNet 也给 0.9 —— 这是"图里确实
    有真人脸"，属于口径问题而不是模型问题
  - 配置项：rules.json 的人物预设 detector 改成 person_face，min_score_detector
    0.5 管命中，face_threshold 0.6 管"算不算认出了脸"

v1.8 相对 v1.7：范围见 README

v1.7 相对 v1.6：可选高精度模型（大模型真的值不值，实测了）
  - 界面上多一个「识别模型」下拉：快速（ViT-B/16）/ 精确（ViT-L/14）。
    两套权重都放本机，切模型不用重启程序；大模型只在选中时才加载
  - 实测（同一批 300 张真图，纯 CPU）：
      速度   小 20.6ms/张（48 张/秒）→ 大 63.3ms/张（15.8 张/秒），3.06 倍
      召回   命中总数 61 → 130（2.1 倍）；人物 11→41、截图 16→33、文档 4→7、
             裸露 24→38、二维码 6→8、证件 0→2
    抽查小模型漏掉、大模型命中的图（碎屏手机上的快递面单、课程表、
    产品说明书页），大模型都判对了，是系统性漏检而非边界模糊
  - "小模型粗筛 + 大模型复核命中"这个两级流水也实测了，不划算：
    要接近大模型的召回，临界带得开到 0.25（55% 的图仍要过大模型），
    平均 55.6ms/张，只比全量大模型的 63.3ms 省 12%。原因是两模型的
    分歧不在于"分数卡在阈值附近"，而是小模型系统性给低分（常见 0.3~0.6），
    临界带根本覆盖不到。所以只保留"选一个模型全量跑"
  - 换模型会改变分数的绝对值，作业缓存按模型区分：用小模型扫了一半的目录，
    换大模型接着扫会重算该目录，不会拿小模型的旧分数凑数
  - 提醒：大模型的阈值/负锚目前沿用为小模型标定的那套，个别图会多报
    （实测浏览器 FTP 目录截图被大模型判二维码 0.924）。用大模型批量跑之前，
    建议先用「试跑看分数」核几条

v1.6 相对 v1.5：说清"为什么判中"
  - 每个命中项都带上依据：点开素材详情，能看到"因为「银行卡或信用卡」"
    这类说明，卡片上也悬停可见。调描述时不用再猜
  - 实测验证过、明确否决的三个提速/提精度方案（数据留在提交信息里）：
    多视图轮询（同图多视角取 max/mean）：真库 300 张上 max 让所有类命中数
      上涨 20~40%（多出来的基本是误报）、mean 无变化、切块 tiles=2 命中数
      翻 2~3 倍且慢 5 倍 → 不采用
    每类取"前二描述的均值"：真库命中数减半，但评估集仍全是真阳性；
      抽查被砍掉的图（表格图、FTP 目录截图）确认会漏掉正确命中 → 不采用
    重上更大模型（CN-CLIP ViT-L/14）：官方 Flickr30K-CN 零样本检索 R@1
      62.7→68.0（+5.3 点），但视觉侧算力约 3.5 倍，CPU 上慢 3~5 倍 →
      与"量大要快"冲突，保持 ViT-B/16
  - 二维码类额外验证：OpenCV detect() 会把表情包纹理误报（30/33 是假阳性），
    zbar/OpenCV 解码又只能认出"能扫的码"（300 张仅 3 张），而拍屏、模糊、
    变形的二维码解码不出却仍是二维码 → CLIP 的"看起来像"口径是对的，不改

v1.5 相对 v1.4：识别项自己定 + 分数可复现
  - 识别项不再写死：界面上「＋ 新建识别项」可填名称、描述（每行一条）、
    排除描述、该类阈值；自建项存 config/custom.json，重开程序还在；
    内置项可以隐藏（列表下方一键恢复），不再是"只能从这 7 个里挑"
  - 「试跑看分数」：拿所选目录前 8 张图，把正在编辑的元素和你勾选的元素
    一起打分，写完描述立刻知道准不准，不用整批扫一遍
  - 修掉两个让阈值飘的根因（这才是"同样一张图两次扫描分数不同"的原因）：
      文本侧：量化模型一次性喂多少条描述会改变输出向量，分数随"勾了几类"
              摆动 0.55→0.79；改为逐条编码 + 缓存，逐位固定
      图像侧：同批放哪几张图会改变激活尺度，同一张图混批 0.70、单张 0.83；
              改为逐张推理，实测比凑 8 张还快（18ms vs 20ms/张）
    结果：试跑看到的分数 = 正式扫描的分数（差 0.0000，有回归用例守着），
    重复扫描结果完全一致，增删识别项不会改写其它类的分数
  - 精度：评估集 12/13 符合预期（第 13 张是手机屏上的二维码，同时命中
    截图与二维码，属合理）。人物类加"猫狗五官/皮毛"负锚，猫不再被判人物
    （0.806 → 0.370，真人 0.894 不变）；证件/截图加"海报、衣物褶皱、纽扣"
    负锚治雨衣被当证件、广告图被当证件；证件阈值 0.85、二维码 0.86
  - 真实库 600 张复核：证件 2%、二维码 2.8%、裸露 4%、截图 15.8%
    （截图命中经抽查多为终端/聊天/网页截图，属真阳性）

v1.4 相对 v1.3：预设精简为 7 类
  - 人物（含儿童、男女老少）、证件、屏幕截图与聊天记录、文档、裸露（含泳装）、
    二维码（含条码）、风景
  - 无关描述锚点重写为"这张图没有内容"的说法，去掉"过曝/模糊/缩略图"这类
    与合影、截图天然接近的措辞——它们会把基准抬到天花板，压住所有真命中
  - 每类可配 neg_prompts 排掉本类易混内容：证件防钞票、裸露防肉色和生鲜、
    二维码防钞票纹理
  - 实测 6 张标注图全部过阈值，7 张负样本最高 0.696（低于 0.72）
  - 类数从 18 降到 7 不改变单图推理耗时，但进度回传体积降 41%、作业文件降 43%

v1.3 相对 v1.2：速度
  - 把联合 ONNX 拆成 视觉 / 文本 子图：联合图每次推理都必须喂全输入，
    等于每批图片都把文本编码器重算一遍，识别项越多越吃亏
  - 拆开后文本只在建立类别时算一次：10 张图 1.96s → 0.36s，
    973 张真实图片 25 个/秒；精度数值逐位一致
  - 拆图工具 tools\\拆模型.py；没有拆分文件时自动回退联图，不影响使用

v1.2 相对 v1.1：识别精度
  - 无关描述锚点由 3 条扩到 10 条，并去掉"界面截图""表格"这类会和目标类别
    抢分的措辞：原来它们直接把截图、文档类的真命中压到阈值以下
  - 宠物 / 风景 / 截图 / 香烟 / 汽车五类的描述由 3~4 条扩到 8~10 条，
    写具体场景和部位特写，"一只猫"这种泛描述是漏检主因
  - 新增"类专属负锚"：每类可在 rules.json 里配 neg_prompts，只压自己这一类的
    误报（如把生肉、穿衣服的人从"裸露"里排掉），不影响其他类别
  - 实测：8 张标注图全部过阈值（v1.0 只有 5 张），真实图库上裸露类误报
    12.5% → 6%，二维码误报 1.5% → 0.5%

v1.1 相对 v1.0：
  - 扫描进度增量落盘（每 25 个 / 每 4 秒），进程崩了或主动关闭都能续扫
  - 结果按"类别+提示词指纹"复用：改了识别项只重算受影响的部分
  - 单文件失败自动重试 2 次，失败原因写进 errors 而不是整批中断
  - 视频支持 Range 流式播放，前端可跳到命中时间点
  - 缩略图支持按需大图（详情页不再糊）
  - 按目录分组统计、CSV 带分组列、导出可选保留目录结构
"""
import os, sys, json, time, threading, csv, shutil, io, subprocess, socket, gc
import webbrowser, hashlib, mimetypes, re
import urllib.request
import ctypes
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from core import (ClipOnnx, load_image, video_frames, video_frames_ex,
                  video_duration, video_thumb, walk_media, auto_frame_count,
                  aggregate_frames, DEFAULT_MODEL, IMAGE_EXT, VIDEO_EXT)
from PIL import Image as PIL_Image

VERSION = "1.18.1"
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 多个实例（回归测试、A/B 对比）共用同一个 out/ 会互相覆盖断点、缩略图与上次扫描结果，
# 所以允许用 MEDIACSCOUT_OUT 指到独立目录，跑测试就不碰用户正在跑的任务。
OUT_DIR = os.environ.get("MEDIACSCOUT_OUT") or os.path.join(BASE, "out")
CFG_DIR = os.path.join(BASE, "config")
CUSTOM_PATH = os.path.join(CFG_DIR, "custom.json")
THUMB_DIR = os.path.join(OUT_DIR, "thumbs")
JOB_DIR = os.path.join(OUT_DIR, "jobs")
LOG_DIR = os.path.join(OUT_DIR, "logs")
LAST_FILE = os.path.join(OUT_DIR, "last_scan.json")
for _d in (OUT_DIR, THUMB_DIR, JOB_DIR, LOG_DIR):
    os.makedirs(_d, exist_ok=True)

SAVE_EVERY_N = 25        # 每处理多少个文件落一次盘
SAVE_EVERY_SEC = 4.0     # 或者每几秒落一次盘
RETRIES = 2              # 单文件失败重试次数

STATE = {
    "engine": None, "running": False, "stop": False,
    "phase": "idle", "msg": "就绪",
    "total": 0, "done": 0, "hits": 0,
    "results": [], "errors": [],
    "started": None, "elapsed": 0.0, "speed": 0.0,
    "classes": [], "thr_map": {}, "threshold": 0.72,
    "root": "", "roots": [], "root_one": "", "skipped": 0, "broken": 0,
    "saved_at": 0.0, "saved_n": 0, "resumed": 0, "retried": 0,
    "job": "", "model_key": "fast",
}
LOCK = threading.Lock()


def run_probe(body):
    """试跑校准：拿目录里前若干张图，给"正在编辑的识别项 + 已勾选的类"当场打分。

    只读不写，扫描进行中直接拒绝，避免和主任务抢模型状态。
    """
    if STATE["running"]:
        return {"ok": False, "msg": "正在扫描，等扫描结束再试跑"}
    root = (body.get("root") or "").strip().strip('"')
    classes = body.get("classes") or []
    if not root:
        return {"ok": False, "msg": "还没选素材目录，先在上方选择或粘贴一个目录"}
    if not os.path.exists(root):
        return {"ok": False, "msg": "目录不存在：" + root}
    if not classes:
        return {"ok": False, "msg": "至少写一条描述再试跑"}
    lim = max(1, min(30, int(body.get("limit") or 8)))
    files = []
    if os.path.isfile(root):
        files = [root]
    else:
        try:
            for name in sorted(os.listdir(root)):
                p = os.path.join(root, name)
                if os.path.isfile(p) and os.path.splitext(name)[1].lower() in IMAGE_EXT:
                    files.append(p)
                if len(files) >= lim:
                    break
        except Exception as e:
            return {"ok": False, "msg": f"读取目录失败：{e}"}
    if not files:
        return {"ok": False, "msg": "这个目录里没找到图片（试跑暂只支持图片，视频请用正式扫描）"}

    eng = get_engine(str(body.get("model") or "fast"))
    names = [str(c.get("name") or "未命名") for c in classes]
    eng.set_classes([(c.get("name"), c.get("prompts") or [c.get("name")],
                      c.get("neg_prompts") or []) for c in classes])
    t0 = time.time()
    items = []
    for p in files:
        im = load_image(p)
        if im is None:
            items.append({"path": p, "name": os.path.basename(p), "scores": None})
            continue
        sc = eng.score([im], batch=1)[0]
        items.append({"path": p, "name": os.path.basename(p),
                      "scores": {names[i]: round(float(sc[i]), 3) for i in range(len(names))}})
    return {"ok": True, "classes": names, "items": items,
            "ms": int((time.time() - t0) * 1000)}


def load_rules():
    """rules.json 是内置预设，custom.json 是用户自建的识别项 + 隐藏的预设。

    合并后一起下发，前端只认 presets，所以"内置 / 自建"在扫描链路上没有区别。
    """
    with open(os.path.join(CFG_DIR, "rules.json"), encoding="utf-8") as f:
        base = json.load(f)
    c = load_custom()
    hidden = set(c.get("hidden") or [])
    presets = [p for p in base.get("presets", []) if p.get("id") not in hidden]
    for it in c.get("items") or []:
        if (it.get("name") or "").strip():
            presets.append(it)
    out = dict(base)
    out["presets"] = presets
    out["hidden"] = sorted(hidden)
    out["custom_count"] = len(c.get("items") or [])
    out["builtin"] = [{"id": p.get("id"), "name": p.get("name")}
                      for p in base.get("presets", [])]
    return out


def det_lines():
    """类名 -> 检测器命中线，与扫描时的 eff_thr 同口径。

    导出 CSV / 复制命中时也走这条线：之前导出只认 max(全局, 类阈值)，
    人物类 0.5~0.72 之间那批（人脸/人体检测器判中的）会被漏掉，
    出现"界面显示命中、导出少一截"。
    时长类（shortvideo）不是分数判定，不能混进来，否则会被当成"≥0.5 就算命中"。
    """
    out = {}
    try:
        for p in (load_rules().get("presets") or []):
            dt = str(p.get("detector") or "").strip()
            if dt and dt not in ("duration", "broken"):
                out[p.get("name")] = float(p.get("min_score_detector") or 0.5)
    except Exception:
        pass
    return out


def brk_lines():
    """损坏视频类名（列表）。坏片不是分数判定的，命中靠行里的 broken 标记。"""
    try:
        return [p.get("name") for p in (load_rules().get("presets") or [])
                if str(p.get("detector") or "").strip() == "broken"]
    except Exception:
        return []


def dur_lines():
    """类名 -> 时长上限（秒）。短视频类纯按元数据判，不走任何模型。"""
    out = {}
    try:
        for p in (load_rules().get("presets") or []):
            if str(p.get("detector") or "").strip() == "duration":
                out[p.get("name")] = float(p.get("max_dur") or 5)
    except Exception:
        pass
    return out


def load_custom():
    try:
        with open(CUSTOM_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_custom(payload):
    """保存用户自建识别项。逐项清洗，避免空名、空描述、越界阈值写坏规则文件。"""
    items = []
    seen = set()
    for it in (payload.get("items") or []):
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()[:20]
        if not name or name in seen:
            continue
        seen.add(name)
        ps = [str(x).strip()[:60] for x in (it.get("prompts") or []) if str(x).strip()]
        ng = [str(x).strip()[:60] for x in (it.get("neg_prompts") or []) if str(x).strip()]
        try:
            ms = float(it.get("min_score") or 0)
        except Exception:
            ms = 0.0
        ms = max(0.0, min(0.99, ms))
        iid = str(it.get("id") or "").strip()
        if not iid.startswith("u_"):
            iid = "u_" + hashlib.md5(name.encode("utf-8")).hexdigest()[:8]
        items.append({"id": iid, "name": name, "prompts": ps[:12] or [name],
                      "neg_prompts": ng[:12], "min_score": round(ms, 2)})
    hidden = [str(x) for x in (payload.get("hidden") or []) if str(x).strip()]
    d = {"items": items, "hidden": hidden}
    tmp = CUSTOM_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CUSTOM_PATH)
    except Exception as e:
        return {"ok": False, "msg": f"写入失败：{type(e).__name__}: {e}"}
    return {"ok": True, "items": len(items), "hidden": len(hidden)}


MODEL_DIR_HQ = os.path.join(os.path.dirname(DEFAULT_MODEL),
                            "chinese-clip-vit-large-patch14")
MODEL_PRESETS = {
    "fast": ("快速（ViT-B/16）", DEFAULT_MODEL),
    "hq": ("精确（ViT-L/14，约慢 3 倍）", MODEL_DIR_HQ),
}


def model_choices():
    """给界面用的可选模型；目录不存在的不列出。"""
    out = []
    for key, (label, d) in MODEL_PRESETS.items():
        onnx_dir = os.path.join(d, "onnx")
        ok = os.path.isdir(onnx_dir) and any(
            os.path.getsize(os.path.join(onnx_dir, f)) > 1024 * 1024
            for f in os.listdir(onnx_dir) if f.endswith(".onnx"))
        out.append({"key": key, "label": label, "ready": bool(ok)})
    return out


DET_CACHE = {}

# 同时处理几个文件。瓶颈是 ONNX 推理与 ffmpeg 抽帧，两者都会释放 GIL，
# 所以线程就能真并行（实测 107 个视频：1 线程 44.1s → 2 线程 32.1s → 3 线程 30.1s
# → 4 线程 29.2s，越高越挤 CPU）。默认 3，留出余量让你边扫边干别的；
# 想榨满 16 核设 MEDIACSCOUT_WORKERS=4，想回到单线程设 1
WORKERS = max(1, int(os.environ.get("MEDIACSCOUT_WORKERS") or 3))


_DET_TLS = threading.local()
_DET_LOCK = threading.Lock()


def get_detector(kind):
    """专用检测器（有监督模型）按需加载：person=人形检测器，face=人脸检测器。

    每个线程各持一份：YuNet 的实例是"设尺寸→检测"这种有状态调用，
    两个线程共用一个会让结果互相串味（并行扫描时必须隔离）。
    模型文件很小（YuNet 0.3MB、genderage 1MB、YOLO 15MB），多一份代价可以忽略。
    """
    kind = (kind or "").strip().lower()
    if not kind:
        return None
    cache = getattr(_DET_TLS, "cache", None)
    if cache is None:
        cache = {}
        _DET_TLS.cache = cache
    if kind in cache:
        return cache[kind]
    with _DET_LOCK:
        if kind in cache:
            return cache[kind]
        n = max(1, WORKERS)
        if kind in ("person", "人物", "人"):
            from detector import PersonDetector
            cache[kind] = PersonDetector(threads=max(2, 8 // n))
        elif kind in ("face", "人脸"):
            from detector import FaceDetector
            cache[kind] = FaceDetector()
        elif kind in ("gender", "性别"):
            from detector import GenderDetector
            cache[kind] = GenderDetector(face=get_detector("face"))
        elif kind in ("hog", "hogperson", "人体"):
            from detector import HogPerson
            cache[kind] = HogPerson()
        elif kind in ("nsfw", "裸露", "nudenet"):
            from detector import NsfwDetector
            cache[kind] = NsfwDetector()
        else:
            return None
    return cache[kind]


def get_engine(which="fast"):
    which = which if which in MODEL_PRESETS else "fast"
    if "engines" not in STATE:
        STATE["engines"] = {}
    if which not in STATE["engines"]:
        label, mdir = MODEL_PRESETS[which]
        if not os.path.isdir(mdir):
            raise RuntimeError("模型目录不存在：%s" % mdir)
        STATE["msg"] = "正在加载%s模型（首次约 3~5 秒）..." % label
        STATE["engines"][which] = ClipOnnx(model_dir=mdir, quantized=True)
        STATE["engine"] = STATE["engines"][which]
        if STATE["phase"] == "idle" and str(STATE["msg"]).startswith("正在加载"):
            STATE["msg"] = "模型已就绪"
    return STATE["engines"][which]


def _size(p):
    try:
        return os.path.getsize(p)
    except Exception:
        return 0


def _mtime(p):
    try:
        return round(os.path.getmtime(p), 1)
    except Exception:
        return 0


# ------------------------- 多目录 -------------------------
def roots_of(cfg):
    """把 body 里的 root / roots 归一成一个去重、绝对化的目录列表。

    旧版只认单个 root（下拉/文本框一次一个），现在界面能贴多行，
    两个键都收：roots 优先，没有就退回 root，单目录时行为与旧版一致。
    """
    raw = cfg.get("roots")
    if raw is None:
        raw = [cfg.get("root") or ""]
    if isinstance(raw, str):
        raw = re.split(r"[\r\n;|]+", raw)
    out, seen = [], set()
    for r in raw:
        r = str(r or "").strip().strip('"').strip("'")
        if not r:
            continue
        a = os.path.abspath(r)
        k = os.path.normcase(a)
        if k in seen:
            continue
        seen.add(k)
        out.append(a)
    return out


def root_label(roots):
    if not roots:
        return ""
    if len(roots) == 1:
        return roots[0]
    return "%d 个目录" % len(roots)


def owner_root(p, roots, hint=""):
    """判断某个文件属于哪个素材根目录（多目录导出时用来分组）。"""
    if hint:
        return hint
    try:
        np = os.path.normcase(os.path.abspath(p))
    except Exception:
        return roots[0] if roots else ""
    hit = [r for r in roots
           if np.startswith(os.path.normcase(r.rstrip("\\/")) + os.sep)]
    return max(hit, key=len) if hit else (roots[0] if roots else "")


def root_tag(root):
    """多目录导出时给根目录一层名字，避免两个"031"互相覆盖。"""
    b = os.path.basename(os.path.normpath(root)) if root else ""
    return _safe(b or "根目录")


# ------------------------- 作业（断点）持久化 -------------------------
def job_path(root):
    if isinstance(root, (list, tuple)):
        src = "|".join(sorted(os.path.normcase(os.path.abspath(r)) for r in root))
    else:
        src = os.path.normcase(os.path.abspath(root))
    key = hashlib.md5(src.encode("utf-8")).hexdigest()[:16]
    return os.path.join(JOB_DIR, key + ".json")


def scan_sig(classes, model_key="fast"):
    """类别名 + 提示词 + 专属负锚 + 检测器配置 + 模型指纹。任一项改了就重算。

    检测器参数必须计入：人物的人脸线（face_threshold）直接改变"分数怎么来的"，
    不改指纹就会拿旧分数当新结果（配置生效但数字没变，v1.8 踩过一次）。

    时长类（短视频）单独用 dur_sig：它只影响视频，改它的阈值不该让几万张
    图片重推一遍。这里主动跳过 duration，避免"改个秒数=整库重扫"。
    """
    clip = [c for c in classes
            if str(c.get("detector") or "").strip() not in ("duration", "broken")]
    raw = json.dumps([(c.get("name"), list(c.get("prompts") or []),
                       list(c.get("neg_prompts") or []),
                       c.get("detector") or "", c.get("gender") or "",
                       float(c.get("face_threshold") or 0),
                       bool(c.get("need_body", True)),
                       float(c.get("hog_min") or 0.4)) for c in clip],
                     ensure_ascii=False, sort_keys=True)
    return hashlib.md5((model_key + "|" + raw).encode("utf-8")).hexdigest()[:12]


def dur_sig(classes):
    """短视频判定参数的指纹：只挂视频行，改秒数只让视频重算。"""
    pairs = [(c.get("name"), float(c.get("max_dur") or 0)) for c in classes
             if str(c.get("detector") or "").strip() == "duration"]
    return hashlib.md5(json.dumps(pairs, ensure_ascii=False, sort_keys=True)
                       .encode("utf-8")).hexdigest()[:12]


def _load_job(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _dump_job(path, obj):
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def _job_open(j):
    """这份断点还能不能续？
    旧版（≤1.17.2）把线程崩溃的作业误标成 finished，断点因此从界面消失
    （2026-12-22 用户实测：17381/23788 的活儿被记成"完成"，想续都找不到）。
    所以不能只看 finished 标记：done < total 就说明还有文件没处理过，仍然可续。"""
    if not j:
        return False
    try:
        return (not j.get("finished")) or int(j.get("done") or 0) < int(j.get("total") or 0)
    except Exception:
        return not j.get("finished")


def find_unfinished_job(root=None):
    """查未完成的作业：给 root 查指定目录，不给则找最近更新的一个。"""
    if root:
        j = _load_job(job_path(root))
        return j if _job_open(j) else {}
    best, best_t = {}, -1
    try:
        for fn in os.listdir(JOB_DIR):
            if not fn.endswith(".json"):
                continue
            j = _load_job(os.path.join(JOB_DIR, fn))
            if not _job_open(j):
                continue
            t = float(j.get("updated") or 0)
            if t > best_t:
                best, best_t = j, t
    except Exception:
        pass
    return best


def job_brief(j):
    if not j:
        return {"exists": False}
    roots = j.get("roots") or ([j["root"]] if j.get("root_one") else [])
    return {"exists": True, "root": j.get("root", ""), "roots": roots,
            "done": j.get("done", 0),
            "total": j.get("total", 0), "classes": j.get("classes", []),
            "sig": j.get("sig", ""), "count": len(j.get("results") or []),
            "time": datetime.fromtimestamp(j["updated"]).strftime("%Y-%m-%d %H:%M")
            if j.get("updated") else ""}


# ------------------------- 扫描任务 -------------------------
def _mem_avail_mb():
    """可用物理内存（MB），同时参考可用提交量，取较小值。
    取不到就返回一个大数，绝不影响主流程。"""
    try:
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        ms = MEMORYSTATUSEX()
        ms.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
            return 1e9
        return min(ms.ullAvailPhys, ms.ullAvailPageFile) / 1048576.0
    except Exception:
        return 1e9


_MEM_T = [0.0, True]

def _mem_ok(need_mb=700):
    """内存够不够做"补救"这种重活。2 秒缓存，避免每帧都问系统。
    已在 2026-12-22 实测崩溃后加：17k 文件扫到一半，三线程同时做
    分块/裁框放大，1.25MB 的数组都分配不出来，任务直接中断。"""
    now = time.time()
    if now - _MEM_T[0] > 2.0:
        _MEM_T[0] = now
        _MEM_T[1] = _mem_avail_mb() >= need_mb
        if not _MEM_T[1]:
            gc.collect()
    return _MEM_T[1]


def _wait_mem(min_mb=700, max_wait=180):
    """内存背压：可用内存低于 min_mb 就 gc + 暂停等一等，最多 max_wait 秒。
    2026-12-23 加：23:09 那次中断时可用物理内存真到 0（探测已实测正常），
    核显显存就是从同一块内存里划的，整机饿死连桌面显示都花了。
    宁可扫描慢一点，也不能把系统拖死——低水位时每个工作线程在这里排队，
    内存一缓过来自动继续，任务不中断、断点不用救。返回等待秒数（写日志）。"""
    waited = 0.0
    said = False
    while not STATE["stop"]:
        if _mem_avail_mb() >= min_mb:
            if said:
                _scan_log("BACKPRESSURE 水位恢复（等了 %d 秒），继续扫描" % int(waited))
            return waited
        if not said:
            gc.collect()
            _scan_log("BACKPRESSURE 可用内存低于 %d MB，暂停工作线程等系统缓过来（最多等 %d 秒）"
                      % (min_mb, max_wait))
            said = True
        if waited >= max_wait:
            _scan_log("BACKPRESSURE 等了 %d 秒仍在低水位，放行继续（重活会被内存闸跳过）" % int(waited))
            return waited
        time.sleep(1.0)
        waited += 1.0
    return waited


def _rss_mb():
    """本进程内存占用（MB），用于扫描日志里观察增长。
    2026-12-23 修：x64 下 psapi 裸调用会把 GetCurrentProcess 的伪句柄按
    32 位 int 传（真实参数是 64 位 HANDLE），调用必失败、永远返回 0，
    日志里"内存 0 MB"就是它。必须声明 argtypes 按指针传参。"""
    try:
        if not getattr(_rss_mb, "_ready", False):
            ps = ctypes.WinDLL("psapi")
            ps.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
            ps.GetProcessMemoryInfo.restype = wintypes.BOOL
            _rss_mb._ps = ps
            _rss_mb._ready = True
        class PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        ok = _rss_mb._ps.GetProcessMemoryInfo(
            ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
        return pmc.WorkingSetSize / 1048576.0 if ok else 0.0
    except Exception:
        return 0.0


def _scan_log(line):
    try:
        with open(os.path.join(LOG_DIR, f"scan_{datetime.now():%Y%m%d}.log"), "a",
                  encoding="utf-8") as f:
            f.write(f"[{datetime.now():%H:%M:%S}] {line}\n")
    except Exception:
        pass


def run_scan(cfg):
    model_key = str(cfg.get("model") or "fast")
    # 时长类（短视频）不参与 CLIP 打分：不进 prompts、不进 names、不写 scores，
    # 只在视频分支按元数据判命中（图片永远不命中）。这样"最高分"排序不被它污染。
    dur_map = {}
    brk = ""            # 损坏视频类名；空串 = 不收集损坏文件（仍记进 errors）
    clip_cfg = []
    for c in cfg["classes"]:
        dt = str(c.get("detector") or "").strip()
        if dt == "duration":
            dur_map[c["name"]] = float(c.get("max_dur") or 5)
        elif dt == "broken":
            brk = c["name"]
        else:
            clip_cfg.append(c)
    if not clip_cfg:
        raise RuntimeError("「短视频」「损坏视频」都只按文件本身判，"
                           "至少还要再勾一个识别项（人物 / 裸露 / 文档…）来跑模型")
    eng = get_engine(model_key)
    classes = [(c["name"], c["prompts"], c.get("neg_prompts") or []) for c in clip_cfg]
    eng.set_classes(classes)
    sig = scan_sig(cfg["classes"], model_key)
    dsig = dur_sig(cfg["classes"])
    names = [c[0] for c in classes]

    # 每类专属下限只取 rules 里的 min_score；全局阈值单独参与判定。
    # （v1.0 把扫描时的全局阈值也并进 thr_map，导致事后把滑块调低不生效）
    thr = float(cfg.get("threshold", 0.72))
    # 大模型有一套单独标定的下限（min_score_hq）：同批图上 L 系统性给高分，
    # 沿用为 B 标定的阈值会让每个类普遍多报。这套值按"命中数量与 B 一致"
    # 的分位对齐算出来（见 README 的 v1.9 说明），只在选精确模型时生效。
    use_hq = (model_key == "hq")
    thr_map = {c["name"]: float((c.get("min_score_hq") if use_hq else 0)
                                or c.get("min_score") or 0) for c in cfg["classes"]}

    # 有专用检测器的类（人物）：分数改由有监督模型给，阈值也用它自己的
    # （CLIP 零样本判"人物"实测召回只有 40%，见 detector.py 顶部数据）
    det_map = {}
    for c in cfg["classes"]:
        dt = str(c.get("detector") or "").strip()
        if dt and dt not in ("duration", "broken"):    # 元数据类不是模型，别混进检测器表
            det_map[c["name"]] = {
                "kind": dt,
                "min": float(c.get("min_score_detector") or (0.6 if dt == "gender" else 0.5)),
                "face": float(c.get("face_threshold") or (0.75 if dt == "gender" else 0.6)),
                "gender": c.get("gender"),      # gender 类：female / male
                # 没检到脸时要不要过一道 HOG 行人检测（默认过，压"手托乌龟"这类误报）
                "need_body": bool(c.get("need_body", True)),
                "hog_min": float(c.get("hog_min") or 0.4),
                # nsfw 类：CLIP 分数仍保留一条自己的命中线（高分照样算数），
                # 检测器分数与之取最大——两条证据链，谁先过线谁算
                "clip_min": float(thr_map[c["name"]] or 0),
            }

    # 人脸补救：远景小脸在人脸检测器里会被压没，开了就用「分块 + 放大」把它捞回来。
    # 代价是每个"没认出脸的帧"多跑 4 次检测，约慢 2.5 倍；关了完全回到旧行为。
    hires = bool(cfg.get("hires", True))

    # 启用「女性 / 男性」这类靠脸判定的类时，短视频抽帧要加密。
    # 6 帧用在 10 秒小视频上等于 1.7 秒一帧，而正脸常常只出现一两秒，直接错过。
    # 实测 E:\视频\015 的 54 个视频（同一套阈值）：6 帧命中 0 个、12 帧命中 5 个、
    # 12 帧再加大脸补救 18 个。图片不受影响。
    need_gender = any(v["kind"] == "gender" for v in det_map.values())
    vframes_min = (12 if need_gender else 6) if hires else 6

    def eff_thr(name):
        return det_map[name]["min"] if name in det_map else max(thr, thr_map[name])

    roots = roots_of(cfg)
    if not roots:
        raise RuntimeError("没有可扫描的目录")
    root = roots[0]
    rlabel = root_label(roots)
    mode = cfg.get("mode", "both")
    max_files = int(cfg.get("max_files", 0) or 0)
    frames_cfg = int(cfg.get("frames", 0) or 0)      # 0 = 按时长自动
    tiles = int(cfg.get("tiles", 0) or 0)            # 0/1/2 精细模式级别
    incremental = bool(cfg.get("incremental"))
    resume = bool(cfg.get("resume"))

    jp = job_path(roots)
    old = _load_job(jp) if (incremental or resume) else {}
    if old:
        old_roots = [os.path.normcase(os.path.abspath(r))
                     for r in (old.get("roots") or ([old.get("root")] if old.get("root") else []))]
        if set(old_roots) != set(os.path.normcase(r) for r in roots):
            old = {}

    with LOCK:
        STATE.update({"phase": "walk", "msg": "正在扫描目录...", "results": [],
                      "done": 0, "hits": 0, "errors": [], "threshold": thr,
                      "classes": names, "thr_map": thr_map, "root": rlabel,
                      "roots": list(roots), "root_one": root,
                      "skipped": 0, "broken": 0, "started": time.time(), "stop": False,
                      "resumed": 0, "retried": 0, "saved_at": 0.0, "saved_n": 0,
                      "job": jp, "model_key": model_key})

    imgs, vids, root_of = [], [], {}
    left = max_files
    for rr in roots:
        i2, v2 = walk_media(rr, mode, left if left else 0)
        for p in i2:
            root_of[p] = rr
        for p in v2:
            root_of[p] = rr
        imgs.extend(i2)
        vids.extend(v2)
        if max_files:
            left = max_files - (len(imgs) + len(vids))
            if left <= 0:
                break

    # 0 字节占位/未下载完的文件直接跳过，不当作识别失败
    before = len(imgs) + len(vids)
    imgs = [p for p in imgs if _size(p) >= 1024]
    vids = [p for p in vids if _size(p) >= 1024]
    broken = before - len(imgs) - len(vids)
    with LOCK:
        STATE["broken"] = broken

    # ---- 复用：同指纹 + 文件未被改动 ----
    prev, keep = {}, []
    if old:
        allowed = set(imgs) | set(vids)
        for r in old.get("results") or []:
            p = r.get("path")
            if not p or p not in allowed or not r.get("mtime"):
                continue
            if r.get("sig") and r["sig"] != sig:
                continue          # 识别项变过，旧分数不可比，重算
            # 视频还多一个"时长判定"指纹：只改了短视频的秒数就只重算视频
            if r.get("type") == "video" and r.get("dsig") != dsig:
                continue
            # 1.10 之前的作业没有时长字段：就地补读一次文件头（毫秒级），
            # 不为了一列时长把几百个视频整批重推
            if r.get("type") == "video" and r.get("dur") is None:
                try:
                    r["dur"] = round(float(video_duration(p)), 1)
                except Exception:
                    r["dur"] = 0.0
            # 1.10 之前的作业没有 root 字段：多目录导出要按它分组，就地补上
            if not r.get("root"):
                r["root"] = root_of.get(p) or root
            prev[p] = (r.get("size") or 0, r.get("mtime") or 0)
            keep.append(r)

    def fresh(p):
        if p not in prev:
            return True
        sz, mt = prev[p]
        try:
            st = os.stat(p)
        except Exception:
            return True
        return not (abs(st.st_size - sz) < 1 and abs(st.st_mtime - mt) < 1)

    total_all = len(imgs) + len(vids)
    imgs = [p for p in imgs if fresh(p)]
    vids = [p for p in vids if fresh(p)]
    skipped = total_all - (len(imgs) + len(vids))
    keep = [r for r in keep if not fresh(r["path"])]

    total = len(imgs) + len(vids)
    with LOCK:
        STATE["total"] = total + len(keep)
        STATE["done"] = len(keep)
        STATE["skipped"] = skipped
        STATE["resumed"] = len(keep)
        STATE["results"].extend(keep)
        STATE["hits"] = sum(1 for r in keep if r.get("hit"))
        STATE["phase"] = "scan"
        STATE["msg"] = (f"待处理：图片 {len(imgs)} 张，视频 {len(vids)} 个"
                        + (f"（续扫复用 {len(keep)} 个）" if keep else "")
                        + (f"（跳过 {broken} 个空/损坏文件）" if broken else ""))

    t0 = time.time()

    def snapshot(finished=False):
        with LOCK:
            el = time.time() - t0
            return {
                "version": 3, "sig": sig, "dsig": dsig, "root": rlabel,
                "roots": list(roots), "root_one": root, "classes": names,
                "dur_rules": dur_map,
                "model": model_key,
                "class_defs": [{"name": c[0], "prompts": c[1],
                                "neg_prompts": c[2] if len(c) > 2 else []}
                               for c in classes],
                "threshold": thr, "thr_map": thr_map, "mode": mode,
                "tiles": tiles, "frames": frames_cfg,
                "started": STATE["started"], "updated": time.time(),
                "finished": time.time() if finished else None,
                "total": STATE["total"], "done": STATE["done"],
                "results": list(STATE["results"]), "errors": list(STATE["errors"]),
            }

    stat = {"n": 0, "t": time.time()}

    def save(force=False, finished=False):
        now = time.time()
        with LOCK:
            grew = len(STATE["results"]) - stat["n"]
        if not force and grew < SAVE_EVERY_N and (now - stat["t"]) < SAVE_EVERY_SEC:
            return
        snap = snapshot(finished=finished)
        if _dump_job(jp, snap):
            with LOCK:
                STATE["saved_at"] = time.time()
                STATE["saved_n"] = len(snap["results"])
            stat["n"] = len(snap["results"])
            stat["t"] = now

    def push(row):
        with LOCK:
            STATE["results"].append(row)
            if row["hit"]:
                STATE["hits"] += 1
        mark_done()

    def mark_done(k=1):
        """done 按"已处理个数"累加，失败的文件也算处理过，进度才不会卡住"""
        with LOCK:
            STATE["done"] += k
            STATE["elapsed"] = time.time() - t0
            STATE["speed"] = STATE["done"] / max(1e-6, STATE["elapsed"])
        save()

    def progress(msg=None):
        with LOCK:
            STATE["elapsed"] = time.time() - t0
            STATE["speed"] = STATE["done"] / max(1e-6, STATE["elapsed"])
            if msg:
                STATE["msg"] = msg
            dn = STATE["done"]
        # 每 500 个记一次内存：万一再爆，日志里能看出是"慢慢涨"还是"突然尖峰"
        if dn and dn % 500 == 0 and dn != progress.last:
            progress.last = dn
            _scan_log("mem %d/%d rss=%dMB avail=%dMB"
                      % (dn, STATE["total"], round(_rss_mb()), round(_mem_avail_mb())))
    progress.last = -1

    def row_of(p, kind, sc, why=None, det_src=None):
        hits = [names[j] for j in range(len(names)) if sc[j] >= eff_thr(names[j])]
        row = {"path": p, "type": kind, "size": _size(p), "mtime": _mtime(p),
               "top": names[int(sc.argmax())],
               "top_score": round(float(sc.max()), 3),
               "scores": {names[j]: round(float(sc[j]), 3) for j in range(len(names))},
               "hit": bool(hits), "hits": hits, "time": None, "key": p, "sig": sig,
               "root": root_of.get(p) or root}
        # 记录"命中的类分别是被哪句描述认出来的"，让人知道分数该往哪调
        if why and hits:
            row["why"] = {n: (why[j][0][:40], why[j][1])
                          for j, n in enumerate(names) if n in hits}
            for n in hits:
                if n in det_map:
                    k = det_map[n].get("kind") or "person"
                    if k == "person_face":
                        _sv = (det_src or {}).get(n)
                        tip = ("用人脸检测器（YuNet）认出人脸"
                               if _sv == "face"
                               else ("用人形检测器（COCO person）+ HOG 行人检测双重确认"
                                     if _sv == "body"
                                     else "用人形检测器（COCO person）确认（严格校验已关闭：need_body=false）"))
                    elif k == "gender":
                        if (det_src or {}).get(n) == "noface":
                            tip = "没检出够清楚的人脸（人脸分 < %.2f），不判男女" % float(det_map[n].get("face") or 0.75)
                        elif (det_src or {}).get(n) == "shot_small":
                            tip = "画面是屏幕截图/聊天记录，头像里的小脸不当真人判男女"
                        else:
                            tip = ("用人脸性别分类器（genderage）判定，取图中人脸分最高的一张脸"
                                   + ("，判为女性" if (det_src or {}).get(n) == "female" else "，判为男性"))
                    else:
                        tip = "用人形检测器（COCO person）确认"
                    row["why"][n] = (tip, row["scores"][n])
        return row

    def apply_detectors(img, sc, path=""):
        """把有专用检测器的类，分数替换成检测器给的置信度（原地改 sc）。

        kind="person"      只用人形检测器
        kind="person_face" 人脸优先、人体兜底（v1.9）：
            先问人脸检测器（YuNet，11.7ms，232KB）。认出真人脸就直接命中，
                不用再跑人体检测器（省 22ms）——图里有脸就一定有人的道理，
                而且实测 YOLO 漏掉的有人脸图有 48 张，这一路能补回来
            没人脸才跑人形检测器（YOLOv10n/COCO person），兜住背影、侧身、
                身体局部这类看不见脸但确实是人的图
        """
        src = {}
        fcache = []          # 同一张图只找人脸一次（人物 + 性别共用 YuNet）
        fcache2 = {}         # 同理，性别也按"女性/男性"两个类共用一次推理

        def faces_of(im):
            if not fcache:
                fd = get_detector("face")
                fcache.append(fd.faces(im) if fd is not None else [])
            return fcache[0]

        # 第一轮：人形 / 人脸类，先回答"这张图里到底有没有人"
        has_person = False
        for cn, conf in det_map.items():
            if cn not in names:
                continue
            kind = conf.get("kind") or "person"
            if kind not in ("person_face", "person"):
                continue
            i = names.index(cn)
            try:
                if kind == "person_face":
                    fs = faces_of(img)
                    fsc = float(fs[0]["score"]) if fs else 0.0
                    fmin = float(conf.get("face") or 0.6)
                    # 短边 <16px 的框不当人脸：YuNet 在墙面字画、龟壳纹路上会出这种
                    # 小框（实测 16×21px、分 0.756），它会把"人物"点亮，进而给性别开门
                    tiny = bool(fs) and min(float(fs[0]["box"][2]),
                                            float(fs[0]["box"][3])) < 16.0
                    if fsc >= fmin and not tiny:
                        sc[i] = fsc
                        src[cn] = "face"
                    else:
                        # 没检到够清楚的脸：YOLO 说像人，再让 HOG 行人检测器复核一遍。
                        # 实测 032 的 33 张命中帧几乎全是"手托乌龟/鱼"，YOLO 给 0.83~0.92，
                        # 而 HOG 对其 32 张给 0.000（最高 0.319）——真站立/背影才过得了这关。
                        # 框只算一次存进 fcache2：后面"裁框补脸"用的就是同一批框，
                        # 再跑一遍 YOLO 纯浪费（实测省约 20ms/帧）
                        pd = get_detector("person")
                        pbs = pd.boxes(img) if pd is not None else []
                        fcache2["pboxes"] = pbs
                        fcache2["p"] = float(pbs[0]["score"]) if pbs else 0.0
                        yolo = fcache2["p"]
                        need_body = bool(conf.get("need_body", True))
                        hmin = float(conf.get("hog_min") or 0.4)
                        if need_body and yolo >= float(conf.get("min") or 0.5):
                            hg = get_detector("hog")
                            hs = float(hg.score(img)) if hg is not None else 0.0
                            src[cn] = ("body" if hs >= hmin
                                       else "hog_no:%.2f" % hs)
                            # 没过 HOG：分数砍半（一般落到命中线以下），
                            # 但保留分数痕迹，方便在"为什么没算人物"里看到
                            sc[i] = yolo if hs >= hmin else round(yolo * 0.5, 3)
                        else:
                            sc[i] = yolo
                            src[cn] = "body" if need_body else "body_only"
                else:
                    det = get_detector(kind)
                    if det is None:
                        continue
                    sc[i] = float(det.score(img))
                    src[cn] = "body"
                if float(sc[i]) >= float(conf.get("min") or 0.5):
                    has_person = True
            except Exception as e:
                _scan_log("DETECTOR FAIL %s %s: %s" % (cn, type(e).__name__, e))

        # 第二轮：裸露（NudeNet 部位检测，不需要看到脸）
        for cn, conf in det_map.items():
            if cn not in names:
                continue
            if (conf.get("kind") or "") != "nsfw":
                continue
            i = names.index(cn)
            try:
                # 两条证据链取最大：CLIP 分数达到它自己的线（0.86）就保留——
                # 泳装、湿身这类 NudeNet 报 COVERED 的它兜着；NudeNet 的
                # exposed 分数（线 0.6）负责捞 CLIP 漏掉的真暴露。
                # 注意不能用 0.6 去卡 CLIP 原始分：0.6~0.86 之间是 CLIP 的
                # 误报重灾区，直接放开会把误报放大好几倍。
                clip_keep = sc[i] if sc[i] >= float(conf.get("clip_min") or 0) else 0.0
                if clip_keep > 0:
                    # CLIP 已经高分：NudeNet 再跑也只会被 max 吃掉，直接省掉这帧的 10ms
                    sc[i] = clip_keep
                    src[cn] = "clip"
                    continue
                nd = get_detector("nsfw")
                if nd is None:
                    sc[i] = clip_keep          # 没装模型 → 退回纯 CLIP 口径
                    src[cn] = "clip"
                    continue
                s_n = float(nd.score(img))
                sc[i] = max(clip_keep, s_n)
                src[cn] = nd.last_label if s_n > clip_keep else "clip"
            except Exception as e:
                _scan_log("DETECTOR FAIL %s %s: %s" % (cn, type(e).__name__, e))

        # 第三轮：性别（要等第一轮知道"图里有没有人"）
        for cn, conf in det_map.items():
            if cn not in names:
                continue
            if (conf.get("kind") or "") != "gender":
                continue
            i = names.index(cn)
            try:
                # 判男女前先确认"真有一张够清楚的脸"，两道门：
                # 1) 人脸分 ≥ face_threshold（默认 0.75）
                # 2) 框的短边 ≥ 32px 且 ≥ 图短边 5%。实测鱼缸/龟壳上 YuNet 会
                #    检出 16×21px 的"脸"（分 0.756），性别模型照样给 0.89 的女性；
                #    真脸样本框宽中位 142px，这种小框纯噪点。
                # 人脸小但图里确实有人（人物类命中）时放行：远景里的真脸常只有二三十像素
                fmin = float(conf.get("face") or 0.75)
                fs = faces_of(img)
                # 图片/视频帧传进来的是 PIL.Image（没有 .shape），
                # 早先这里写 img.shape 会抛 AttributeError 被吞掉，性别整段不执行
                if hasattr(img, "shape"):
                    hh, ww = int(img.shape[0]), int(img.shape[1])
                else:
                    ww, hh = int(img.size[0]), int(img.size[1])
                # 截图/聊天记录抑制：画面本身是屏幕截图时，聊天头像、信息流
                # 封面里的小脸不当真人判男女——genderage 对着截图头像照样给
                # 1.00 的"女性"（2026-12-22 用户实测 Screenshot_* 全线误报）。
                # 判据两条取其一：CLIP 截图分过线，或文件名一眼就是截图
                # （Screenshot_* 这类命名）。只压小脸：截图里出现脸够大的
                # 真人自拍仍然照判。可按类关掉。
                if conf.get("suppress_screenshot", True):
                    fn = os.path.basename(path or "").lower()
                    name_shot = fn.startswith(("screenshot", "screen_shot", "screen_capture",
                                               "screencap", "截屏", "屏幕截图"))
                    if not name_shot and "屏幕截图与聊天记录" in names:
                        si = names.index("屏幕截图与聊天记录")
                        sline = max(float(thr), float((thr_map or {}).get("屏幕截图与聊天记录", 0) or 0))
                        name_shot = float(sc[si]) >= sline
                    if name_shot:
                        fbig = max((min(float(f["box"][2]), float(f["box"][3]))
                                    for f in (fs or [])), default=0.0)
                        if fbig < float(conf.get("shot_face_min") or 96.0):
                            sc[i] = 0.0
                            src[cn] = "shot_small"
                            continue
                big_need = max(36.0, 0.06 * min(hh, ww))     # 够大 = 直接判（分数线可放宽）
                small_need = max(20.0, 0.035 * min(hh, ww))  # 小脸的下限（噪点框多在 16px）
                pick = None
                pick_s = -1.0
                for f in (fs or []):
                    s_f = float(f["score"])
                    m = min(float(f["box"][2]), float(f["box"][3]))
                    # 大脸也要求过 fmin：实测龟壳上 YuNet 检出 99×151 的大框、
                    # 分 0.70，放宽到 0.6 就把它当脸判成女性了。宁缺勿滥。
                    # 取分最高的那个而不是第一个：一帧里常有好几张脸（背景路人、
                    # 屏幕里的脸），挑到糊的那张性别就判错。
                    if m >= big_need and s_f >= fmin and s_f > pick_s:
                        pick, pick_s = f, s_f
                if pick is None:
                    # 小脸这条路要"人体证据"：鱼缸/龟壳上 YuNet 会出 25~30px 的假脸
                    # （分 0.75 上下），尺寸和真人远景脸重叠，只能靠 YOLO 有没有人来分。
                    # 实测鱼缸 person 0~0.26，乌龟视频里的人 0.44~0.68。
                    cand = None
                    cand_s = -1.0
                    for f in (fs or []):
                        if (float(f["score"]) >= fmin
                                and min(float(f["box"][2]), float(f["box"][3])) >= small_need
                                and float(f["score"]) > cand_s):
                            cand, cand_s = f, float(f["score"])
                    if cand is not None:
                        if "p" not in fcache2:
                            pd = get_detector("person")
                            pbs = pd.boxes(img) if pd is not None else []
                            fcache2["pboxes"] = pbs
                            fcache2["p"] = float(pbs[0]["score"]) if pbs else 0.0
                        if fcache2["p"] >= 0.40:
                            pick = cand
                pick_img = img
                if pick is None and hires and _mem_ok() and hasattr(img, "crop"):
                    # 补救一级：2×2 分块。YuNet 会把整图长边压到 640 再找脸，
                    # 远景里的人脸本来就二三十像素，压完就没了；切成四块各自看点，
                    # 等效分辨率翻倍。实测 015 的 54 个视频：整图够格 12 个、分块后 20 个。
                    try:
                        fd0 = get_detector("face")
                        W0, H0 = int(img.size[0]), int(img.size[1])
                        if fd0 is not None and W0 >= 320 and H0 >= 320:
                            # 四块全看，取分最高的那块——只取第一块会挑到背景里
                            # 那张更糊的脸
                            for qi in (0, 1):
                                for qj in (0, 1):
                                    q = img.crop((W0 * qi // 2, H0 * qj // 2,
                                                  W0 * (qi + 1) // 2, H0 * (qj + 1) // 2))
                                    qn = max(24.0, 0.06 * min(q.size[0], q.size[1]))
                                    qf = fd0.faces(q) or []
                                    best_q = None
                                    for f in qf:
                                        if (float(f["score"]) >= fmin
                                                and min(float(f["box"][2]),
                                                        float(f["box"][3])) >= qn):
                                            if best_q is None or float(f["score"]) > float(best_q["score"]):
                                                best_q = f
                                    if best_q is not None and (
                                            pick is None
                                            or float(best_q["score"]) > float(pick["score"])):
                                        pick, pick_img = best_q, q
                    except Exception as e:
                        _scan_log("CROPFACE FAIL %s: %s" % (type(e).__name__, e))
                if pick is None and hires and _mem_ok() and hasattr(img, "crop"):
                    # 补救二级：拿人形框的上半身裁出来放大 2.5 倍再看。
                    # 只对 YOLO 认出人（≥0.35）的帧做，龟壳/鱼缸那类不会被拉进来。
                    try:
                        fd1 = get_detector("face")
                        W0, H0 = int(img.size[0]), int(img.size[1])
                        # 复用第一轮存下的人形框；没有才算（一般到这里都算过了）
                        pbs = fcache2.get("pboxes")
                        if pbs is None:
                            pd1 = get_detector("person")
                            pbs = pd1.boxes(img) if pd1 is not None else []
                            fcache2["pboxes"] = pbs
                        if fd1 is not None:
                            for pb in pbs[:2]:
                                if float(pb.get("score") or 0) < 0.35:
                                    continue
                                bx, by, bw, bh = [float(t) for t in pb["box"]]
                                if bw < 24 or bh < 48:
                                    continue
                                box = (max(0, int(bx - bw * 0.15)), max(0, int(by - bh * 0.05)),
                                       min(W0, int(bx + bw * 1.15)), min(H0, int(by + bh * 0.55)))
                                if box[2] - box[0] < 20 or box[3] - box[1] < 20:
                                    continue
                                c = img.crop(box)
                                c = c.resize((int(c.size[0] * 2.5), int(c.size[1] * 2.5)),
                                             PIL_Image.BICUBIC)
                                cn2 = max(24.0, 0.06 * min(c.size[0], c.size[1]))
                                for f in (fd1.faces(c) or []):
                                    if (float(f["score"]) >= fmin
                                            and min(float(f["box"][2]),
                                                    float(f["box"][3])) >= cn2):
                                        if pick is None or float(f["score"]) > float(pick["score"]):
                                            pick, pick_img = f, c
                    except Exception as e:
                        _scan_log("CROPFACE2 FAIL %s: %s" % (type(e).__name__, e))
                if pick is None:
                    sc[i] = 0.0
                    src[cn] = "noface"
                    continue
                if "g" not in fcache2:
                    gd = get_detector("gender")
                    fcache2["g"] = gd.predict(pick_img, [pick]) if gd is not None else None
                r = fcache2["g"]
                if not r:
                    continue
                which = conf.get("gender") or "female"
                sc[i] = float(r.get(which) or 0.0)
                src[cn] = which
            except Exception as e:
                _scan_log("DETECTOR FAIL %s %s: %s" % (cn, type(e).__name__, e))
        return src

    # ---- 图片：逐张推理，失败的单独重试 ----
    # B 提到外面：视频那边也算每帧的 batch，拆成函数后必须两边都看得见
    B = 1

    def process_images(list_):
        # 固定 B=1：量化模型下"同批有哪几张图"会让激活尺度漂移（同一张图 0.70~0.83），
        # 逐张才可复现，而且实测比凑 8 张更快（18ms vs 20ms/张）
        B = 1
        for s in range(0, len(list_), B):
            if STATE["stop"]:
                break
            _wait_mem()          # 内存背压：低水位先等系统缓过来，别把整机拖死
            batch = list_[s:s + B]
            loaded, ok_paths, bad = [], [], []
            for p in batch:
                im = load_image(p)
                if im is None:
                    bad.append(p)
                else:
                    loaded.append(im)
                    ok_paths.append(p)
            if loaded:
                sc, why = eng.score(loaded, batch=B, tiles=tiles, explain=True)
                for i, p in enumerate(ok_paths):
                    src = apply_detectors(loaded[i], sc[i], p) if det_map else {}
                    push(row_of(p, "image", sc[i], why[i], src))
            for p in bad:
                row = None
                for attempt in range(RETRIES):
                    time.sleep(0.25)
                    im = load_image(p)
                    if im is None:
                        continue
                    try:
                        sc1, why1 = eng.score([im], batch=1, tiles=tiles, explain=True)
                        src1 = apply_detectors(im, sc1[0], p) if det_map else {}
                        row = row_of(p, "image", sc1[0], why1[0], src1)
                        with LOCK:
                            STATE["retried"] += 1
                        break
                    except Exception:
                        continue
                if row:
                    push(row)
                else:
                    with LOCK:
                        STATE["errors"].append(f"{p} :: 解码失败（已重试 {RETRIES} 次）")
                    mark_done()
            with LOCK:
                cur = STATE["done"]
            progress(f"图片 {min(cur, STATE['total'])}/{STATE['total']}")

    def process_videos(list_):
        for vi, v in enumerate(list_):
            if STATE["stop"]:
                break
            _wait_mem()          # 内存背压：视频解码 + 多检测器最吃内存
            with LOCK:
                STATE["msg"] = f"视频 {vi+1}/{len(list_)}：{os.path.basename(v)[:40]}"
            row, err = None, None
            for attempt in range(RETRIES + 1):
                try:
                    dur, frs = video_frames_ex(v, n_frames=(frames_cfg or None),
                                               min_frames=vframes_min)
                    # 先四舍五入成 0.1 秒再判：界面/CSV 显示的就是这个值，
                    # 否则 4.96 秒会被后端判"＜5秒"、界面显示 5.0 秒不算，边界对不上
                    dur = round(float(dur), 1)
                    if not frs:
                        raise RuntimeError("抽帧为空")
                    sc = eng.score([f[1] for f in frs], batch=B, tiles=tiles)
                    # 有专用检测器的类，逐帧用检测器覆盖（视频里"有没有人"同样不该靠 CLIP）
                    srcv = {}
                    if det_map:
                        # 合并多帧的判定依据：具体标签（NudeNet 部位名 / female /
                        # face）压过泛泛的 clip / noface——不然某一帧检出了暴露
                        # 部位、后面一帧没有，"为什么命中"会被盖成"CLIP 高分"
                        def _src_rank(v):
                            if v in ("noface",):
                                return 0
                            if v in ("clip",) or (v or "").startswith("hog_no"):
                                return 1
                            return 2
                        for j in range(len(frs)):
                            s0 = apply_detectors(frs[j][1], sc[j], v)
                            for kk, vv in s0.items():
                                if kk not in srcv or _src_rank(vv) >= _src_rank(srcv[kk]) \
                                        or vv == "face":
                                    srcv[kk] = vv
                    # 帧数充足的视频，单帧闪现不算命中，至少 2 帧命中。
                    # 门槛从 6 抬到 20：6~19 帧是短视频的加密抽帧，帧间差不到一秒，
                    # 都算"同一时刻"，要求 2 帧等于同一条规则判两遍。
                    # 实测 015 那批卡在"只 1 帧过线"的有 8 个，放宽后全进来。
                    need2 = len(frs) >= (20 if hires else 6)
                    # 帧少的时候不能再"取最强 2 帧均值"——单帧 0.65 配一帧 0
                    # 平均下来只有 0.33，等于白判。取最强单帧（k=1）才是"任一瞬间看清就算"。
                    # 但这只对检测器类（人物/女性/男性）放开；CLIP 类仍用两帧均值，
                    # 否则"裸露/证件"这类零样本判定会整体变敏感，误报跟着涨。
                    cls_max = aggregate_frames(sc, k=(2 if need2 else 1))
                    if not need2:
                        base2 = aggregate_frames(sc, k=2)
                        for j, nm in enumerate(names):
                            if nm not in det_map:
                                cls_max[j] = base2[j]
                    best = int(cls_max.argmax())
                    hit_frames = []
                    for j in range(len(frs)):
                        up = [names[k] for k in range(len(names))
                              if sc[j][k] >= eff_thr(names[k])]
                        if up:
                            hit_frames.append((round(frs[j][0], 1), up))
                    # 帧数充足的视频，单帧闪现不算命中，至少 2 帧命中。
                    hits = [names[j] for j in range(len(names))
                            if cls_max[j] >= eff_thr(names[j])
                            and (not need2 or sum(1 for h in hit_frames if names[j] in h[1]) >= 2)]
                    # 短视频：纯按时长判。图片不参与，读不出时长的（0）也不冤判
                    if dur_map and dur > 0:
                        for dn, mx in dur_map.items():
                            if dur < mx and dn not in hits:
                                hits.append(dn)
                    times = sorted({t for t, up in hit_frames if any(n in hits for n in up)})
                    row = {"path": v, "type": "video", "size": _size(v), "mtime": _mtime(v),
                           "dur": round(float(dur), 1),
                           "top": names[best], "top_score": round(float(cls_max[best]), 3),
                           "scores": {names[j]: round(float(cls_max[j]), 3) for j in range(len(names))},
                           "hit": bool(hits), "hits": hits,
                           "time": times[0] if times else None,
                           "hit_times": times[:20],
                           "hit_frames": len(hit_frames), "frames": len(frs),
                           "key": v, "sig": sig, "dsig": dsig,
                           "root": root_of.get(v) or root}
                    if srcv and hits:
                        row["why"] = {}
                        for n in hits:
                            if n in det_map:
                                k = det_map[n].get("kind") or "person"
                                if k == "person_face":
                                    _sv = srcv.get(n)
                                    tip = ("用人脸检测器（YuNet）认出人脸"
                                           if _sv == "face"
                                           else ("用人形检测器（COCO person）+ HOG 行人检测双重确认"
                                                 if _sv == "body"
                                                 else "用人形检测器（COCO person）确认（严格校验已关闭：need_body=false）"))
                                elif k == "nsfw":
                                    _sv2 = srcv.get(n)
                                    tip = ("NudeNet 检出暴露部位 %s"
                                           % (_sv2 or "未知") if _sv2 not in (None, "clip")
                                           else "CLIP 高分命中（NudeNet 未检出暴露部位）")
                                elif k == "gender":
                                    if srcv.get(n) == "noface":
                                        tip = ("全片没检出够清楚的人脸（人脸分 < %.2f），不判男女"
                                               % float(det_map[n].get("face") or 0.75))
                                    else:
                                        tip = ("用人脸性别分类器（genderage）判定，取全片置信最高的一帧"
                                               + ("，判为女性" if srcv.get(n) == "female" else "，判为男性"))
                                else:
                                    tip = "用人形检测器（COCO person）确认"
                                row["why"][n] = (tip, row["scores"][n])
                    for dn, mx in dur_map.items():
                        if dn in row["hits"]:
                            row.setdefault("why", {})[dn] = (
                                "时长 %.1f 秒，短于 %.0f 秒判为短视频（仅按时长，不看画面）" % (dur, mx), 1.0)
                    # 部分损坏：时长读得出来，但画面只解出一小半（尾部截断、索引坏）
                    if brk:
                        exp = int(frames_cfg) if frames_cfg else auto_frame_count(
                            dur, min_frames=vframes_min)
                        if exp >= 4 and len(frs) < exp * 0.5:
                            row["broken"] = True
                            if brk not in row["hits"]:
                                row["hits"].append(brk)
                            row["hit"] = True
                            row.setdefault("why", {})[brk] = (
                                "能读出时长，但 %d 帧只解出 %d 帧，画面可能不完整"
                                % (exp, len(frs)), 1.0)
                    if attempt:
                        with LOCK:
                            STATE["retried"] += 1
                    break
                except Exception as e:
                    err = f"{type(e).__name__}: {e}"
                    if attempt < RETRIES:
                        time.sleep(0.5)
            if row:
                push(row)
            elif brk:
                # 完全打不开的也留一行结果：坏片最该被"筛出来"，
                # 只写进 errors 的话界面列不出来，还得翻日志
                push({"path": v, "type": "video", "size": _size(v), "mtime": _mtime(v),
                      "dur": 0, "top": brk, "top_score": 1.0, "scores": {},
                      "hit": True, "hits": [brk], "broken": True,
                      "why": {brk: ("打不开或解不出画面：%s" % (err or "无画面"), 1.0)},
                      "key": v, "sig": sig, "dsig": dsig,
                      "root": root_of.get(v) or root})
            else:
                with LOCK:
                    STATE["errors"].append(f"{v} :: {err}")
                mark_done()
            progress()


    # ---- 驱动：按 WORKERS 分片并行（1 = 与旧版完全相同的串行行为）----
    def _lane(ip, vp):
        process_images(ip)
        process_videos(vp)

    nw = WORKERS if WORKERS > 1 else 1
    crashed = []
    if nw > 1 and (len(imgs) + len(vids)) > 8:
        def _split(lst, n):
            if not lst:
                return []
            n = max(1, min(n, len(lst)))
            size = (len(lst) + n - 1) // n
            return [lst[i:i + size] for i in range(0, len(lst), size)]

        iparts = _split(imgs, nw)
        vparts = _split(vids, nw)
        while len(iparts) < nw:
            iparts.append([])
        while len(vparts) < nw:
            vparts.append([])
        with ThreadPoolExecutor(max_workers=nw) as ex:
            futs = [ex.submit(_lane, ip, vp) for ip, vp in zip(iparts, vparts)]
            for f in as_completed(futs):
                try:
                    f.result()
                except Exception as e:
                    # 线程死了绝不能算"完成"：剩下的文件一行都没处理过，
                    # 报完成会让断点被当成功删掉，用户想续扫都无从续起
                    crashed.append(e)
                    _scan_log("WORKER FAIL %s: %s" % (type(e).__name__, e))
                    _scan_log("WORKER FAIL 内存 %s MB，可用 %s MB"
                              % (round(_rss_mb()), round(_mem_avail_mb())))
    else:
        process_images(imgs)
        process_videos(vids)

    # 用户中途点停止：作业必须保持"未完成"，否则下次没法续扫
    # 线程崩掉（多为内存不足）同理：没跑完的绝不能记成"完成"
    stopped = bool(STATE["stop"])
    aborted = bool(crashed) and STATE["done"] < STATE["total"]
    with LOCK:
        STATE["phase"] = "stopped" if stopped else ("error" if aborted else "done")
        STATE["running"] = False
        STATE["elapsed"] = time.time() - t0
        head = "已停止" if stopped else ("中断" if aborted else "完成")
        tail = ""
        if stopped:
            tail = "；断点已保存，可点「继续上次扫描」"
        elif aborted:
            tail = ("；有线程因内存不足中断（%s），剩余 %d 个未处理，"
                    "断点已保存，可点「继续上次扫描」"
                    % (type(crashed[0]).__name__, STATE["total"] - STATE["done"]))
        STATE["msg"] = (f"{head}：处理 {STATE['done']}/{STATE['total']} 个"
                        f"（复用 {STATE['resumed']}，空/损坏 {STATE['broken']}，"
                        f"失败 {len(STATE['errors'])}），命中 {STATE['hits']} 个，"
                        f"耗时 {STATE['elapsed']:.0f}s" + tail)
        if aborted:
            STATE["errors"].append("中断原因：%s: %s（内存 %s MB，可用 %s MB）"
                                   % (type(crashed[0]).__name__, crashed[0],
                                      round(_rss_mb()), round(_mem_avail_mb())))
    unfinished = stopped or aborted
    save(force=True, finished=not unfinished)
    _save_last(snapshot(finished=not unfinished))
    _scan_log(f"root={root} total={STATE['total']} done={STATE['done']} "
              f"hits={STATE['hits']} errors={len(STATE['errors'])} "
              f"elapsed={STATE['elapsed']:.0f}s tiles={tiles} thr={thr} "
              f"rss={round(_rss_mb())}MB {('STOPPED' if stopped else ('ABORTED' if aborted else 'DONE'))}")


def _save_last(obj):
    try:
        tmp = LAST_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, LAST_FILE)
    except Exception:
        pass


def _load_last():
    try:
        with open(LAST_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def current_results():
    """当前结果：优先内存；程序重启后内存为空，则回落到上次保存的结果"""
    with LOCK:
        if STATE["results"]:
            return list(STATE["results"]), list(STATE["classes"]), dict(STATE["thr_map"])
    last = _load_last()
    return (last.get("results") or [], last.get("classes") or [], last.get("thr_map") or {})


def group_of(path, root):
    """按素材根目录下的第一层子目录分组（文件直接在根目录则归"(根目录)"）"""
    try:
        rel = os.path.relpath(path, root) if root else os.path.basename(path)
    except Exception:
        return "(未知)"
    if rel.startswith(".."):
        return os.path.dirname(path)
    parts = rel.split(os.sep)
    return parts[0] if len(parts) > 1 else "(根目录)"


# ------------------------- HTTP -------------------------
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            with open(os.path.join(BASE, "app", "ui.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if u.path == "/api/meta":
            rules = load_rules()
            try:
                info = get_engine().info()
            except Exception as e:
                info = {"error": str(e)}
            info["version"] = VERSION
            info["out_dir"] = OUT_DIR
            return self._json({"rules": rules, "model": info,
                               "models": model_choices(),
                               "out_dir": OUT_DIR, "model_dir": DEFAULT_MODEL})
        if u.path == "/api/status":
            with LOCK:
                d = {k: STATE.get(k) for k in ("phase", "msg", "total", "done", "hits",
                                           "elapsed", "speed", "threshold", "thr_map",
                                           "classes", "root", "roots", "root_one",
                                           "skipped", "broken", "running",
                                           "saved_at", "saved_n", "resumed", "retried", "model_key")}
                d["results"] = STATE["results"]
                d["errors"] = STATE["errors"][:20]
            return self._json(d)
        if u.path == "/api/last":
            d = _load_last()
            d["results"] = (d.get("results") or [])[:20000]
            return self._json(d)
        if u.path == "/api/job":
            root = unquote(q.get("root", [""])[0]).strip()
            return self._json(job_brief(find_unfinished_job(root or None)))
        if u.path == "/thumb":
            return self._thumb(unquote(q.get("p", [""])[0]),
                               int(q.get("w", ["360"])[0] or 360))
        if u.path == "/api/video":
            return self._video(unquote(q.get("p", [""])[0]))
        if u.path == "/api/frame":
            return self._frame(unquote(q.get("p", [""])[0]),
                               float(q.get("t", ["1"])[0] or 1))
        if u.path == "/api/ls":
            # 界面里的"目录勾选器"靠它列子目录：path 空 → 返回盘符
            return self._json(list_dirs(q.get("p", [""])[0] or ""))
        if u.path == "/api/open":
            target = unquote(q.get("p", [""])[0])
            if os.path.exists(target):
                os.startfile(target)
                return self._json({"ok": True})
            return self._json({"ok": False}, 404)
        if u.path == "/api/reveal":
            target = unquote(q.get("p", [""])[0])
            if os.path.exists(target):
                subprocess.Popen(["explorer", "/select,", os.path.normpath(target)])
                return self._json({"ok": True})
            return self._json({"ok": False}, 404)
        if u.path == "/api/csv":
            return self._csv(float(q.get("thr", ["0.72"])[0]), q.get("root", [""])[0])
        self._send(404, "not found", "text/plain")

    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            body = {}

        if u.path == "/api/pick":
            try:
                return self._json({"path": pick_dir()})
            except Exception as e:
                return self._json({"path": "", "error": f"{type(e).__name__}: {e}"})
        if u.path == "/api/exists":
            # 批量查"文件还在吗"：手动删掉的原件，界面把对应卡片变白标"已删除"
            paths = body.get("paths") or []
            if not isinstance(paths, list):
                paths = []
            paths = paths[:3000]
            missing = [p for p in paths if isinstance(p, str) and not os.path.isfile(p)]
            return self._json({"missing": missing})
        if u.path == "/api/rules/save":
            r = save_custom(body)
            if r.get("ok"):
                r["rules"] = load_rules()
            return self._json(r)
        if u.path == "/api/probe":
            try:
                return self._json(run_probe(body))
            except Exception as e:
                return self._json({"ok": False, "msg": f"{type(e).__name__}: {e}"})
        if u.path == "/api/scan":
            if STATE["running"]:
                return self._json({"ok": False, "msg": "已有任务在运行"})
            roots = roots_of(body)
            if not roots:
                return self._json({"ok": False, "msg": "请先选一个素材目录"})
            miss = [r for r in roots if not os.path.isdir(r)]
            if miss:
                return self._json({"ok": False,
                                   "msg": "这些目录不存在：\n" + "\n".join(miss[:5])})
            body["roots"] = roots
            body["root"] = roots[0]
            if not (body.get("classes") or []):
                return self._json({"ok": False, "msg": "请至少选择一个识别项"})
            if not [c for c in body["classes"]
                    if str(c.get("detector") or "").strip() not in ("duration", "broken")]:
                return self._json({"ok": False, "msg": "「短视频」「损坏视频」只按文件本身判，"
                                                       "至少还要再勾一个识别项（人物 / 裸露 / 文档…）"})
            STATE["running"] = True
            # 先切到"准备中"，避免界面轮询到上一轮的 done 状态
            with LOCK:
                STATE.update({"phase": "walk", "msg": "正在启动...", "results": [],
                              "done": 0, "hits": 0, "total": 0, "stop": False})

            def worker():
                try:
                    run_scan(body)
                except Exception as e:
                    import traceback
                    _scan_log("SCAN ERROR " + traceback.format_exc().replace("\n", " | "))
                    with LOCK:
                        STATE["phase"] = "error"
                        STATE["msg"] = f"出错：{type(e).__name__}: {e}"
                finally:
                    STATE["running"] = False

            threading.Thread(target=worker, daemon=True).start()
            return self._json({"ok": True})
        if u.path == "/api/stop":
            STATE["stop"] = True
            return self._json({"ok": True})
        if u.path == "/api/export":
            return self._json(export_hits(body))
        if u.path == "/api/opendir":
            d = body.get("dir") or OUT_DIR
            if os.path.isdir(d):
                os.startfile(d)
                return self._json({"ok": True})
            return self._json({"ok": False})
        self._send(404, "not found", "text/plain")

    # --- 缩略图（带磁盘缓存，视频抓一帧，支持按需大图） ---
    def handle_one_request(self):
        # 浏览器轮询中途刷新/关页会把连接掐断（WinError 10054），
        # 不拦的话黑窗口每几秒刷一屏无害 traceback
        try:
            super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError, TimeoutError):
            self.close_connection = True

    def _thumb(self, p, w=360):
        if not p or not os.path.isfile(p):
            return self._send(404, b"", "image/jpeg")
        w = max(160, min(2048, int(w)))
        ext = os.path.splitext(p)[1].lower()
        try:
            key = hashlib.md5(f"{p}|{os.path.getsize(p)}|{int(os.path.getmtime(p))}|{w}"
                              .encode("utf-8")).hexdigest()
        except Exception:
            key = hashlib.md5(f"{p}|{w}".encode("utf-8")).hexdigest()
        cache = os.path.join(THUMB_DIR, key + ".jpg")
        try:
            if os.path.exists(cache) and os.path.getsize(cache) > 256:
                with open(cache, "rb") as f:
                    return self._send(200, f.read(), "image/jpeg")
        except Exception:
            pass

        im = video_thumb(p, long_edge=w) if ext in VIDEO_EXT else load_image(p)
        if im is None:
            return self._send(404, b"", "image/jpeg")
        try:
            im.thumbnail((w, w), resample=1)
            buf = io.BytesIO()
            im.convert("RGB").save(buf, "JPEG", quality=82)
            data = buf.getvalue()
            try:
                with open(cache, "wb") as f:
                    f.write(data)
            except Exception:
                pass
            self._send(200, data, "image/jpeg", {"Cache-Control": "max-age=86400"})
        except Exception:
            self._send(404, b"", "image/jpeg")

    # --- 抓指定时间点的一帧（命中帧预览） ---
    def _frame(self, p, t):
        if not p or not os.path.isfile(p):
            return self._send(404, b"", "image/jpeg")
        im = video_thumb(p, at=max(0.0, t), long_edge=720)
        if im is None:
            return self._send(404, b"", "image/jpeg")
        try:
            buf = io.BytesIO()
            im.convert("RGB").save(buf, "JPEG", quality=82)
            self._send(200, buf.getvalue(), "image/jpeg")
        except Exception:
            self._send(404, b"", "image/jpeg")

    # --- 视频流（支持 Range，可拖动进度条 / 跳到命中时间） ---
    def _video(self, p):
        if not p or not os.path.isfile(p):
            return self._send(404, b"", "text/plain")
        size = os.path.getsize(p)
        ctype = mimetypes.guess_type(p)[0] or "application/octet-stream"
        start, end = 0, size - 1
        rng = self.headers.get("Range") or ""
        m = re.match(r"bytes=(\d*)-(\d*)", rng.strip())
        code = 200
        if m:
            if m.group(1):
                start = int(m.group(1))
            if m.group(2):
                end = int(m.group(2))
            elif not m.group(1):
                start = 0
            if not m.group(1) and m.group(2):   # bytes=-5000 末尾 N 字节
                start = max(0, size - int(m.group(2)))
                end = size - 1
            end = min(end, size - 1)
            if start > end:
                start = 0
            code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with open(p, "rb") as f:
                f.seek(start)
                left = length
                while left > 0 and not self.wfile.closed:
                    chunk = f.read(min(262144, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except Exception:
            pass

    def _csv(self, thr, root=""):
        rows, names, thr_map = current_results()
        last = _load_last()
        roots = [r for r in (last.get("roots") or []) if r]
        if not roots and (root or last.get("root")):
            roots = [root or last.get("root")]
        if root:
            roots = [root]
        root = roots[0] if roots else ""
        multi = len(roots) > 1
        dline = det_lines()
        drules = dur_lines()
        bnames = brk_lines()
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["分组", "相对路径", "路径", "类型", "大小MB", "时长s", "修改时间",
                    "最高类别", "最高分", "当前阈值命中", "命中帧时间(s)"] + names)
        for r in rows:
            hits = [n for n in names
                    if float(r["scores"].get(n, 0)) >= dline.get(n, max(thr, thr_map.get(n, 0)))]
            # 短视频按时长判，和扫描时同一条线
            dv = r.get("dur")
            if r.get("type") == "video" and dv:
                for n, mx in drules.items():
                    if dv < mx and n not in hits:
                        hits.append(n)
            if r.get("broken"):
                for n in bnames:
                    if n not in hits:
                        hits.append(n)
            ow = owner_root(r["path"], roots, r.get("root") or "")
            try:
                rel = os.path.relpath(r["path"], ow) if ow else r["path"]
            except Exception:
                rel = r["path"]
            if multi:
                rel = os.path.join(os.path.basename(os.path.normpath(ow or "")), rel)
            w.writerow([group_of(r["path"], ow), rel, r["path"], r["type"],
                        round((r.get("size") or 0) / 1048576, 2),
                        dv if dv else "",
                        r.get("mtime") or "", r.get("top"), r.get("top_score"),
                        "、".join(hits), r.get("time") if r.get("time") is not None else ""]
                       + [r["scores"].get(n, "") for n in names])
        data = ("\ufeff" + buf.getvalue()).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition",
                         f'attachment; filename="scan_{datetime.now():%Y%m%d_%H%M}.csv"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass


class _BrowseInfoW(ctypes.Structure):
    """SHBrowseForFolderW 所需的 BROWSEINFO 结构（Unicode 版）。"""
    _fields_ = [
        ("hwndOwner", wintypes.HWND),
        ("pidlRoot", ctypes.c_void_p),
        ("pszDisplayName", wintypes.LPWSTR),
        ("lpszTitle", wintypes.LPCWSTR),
        ("ulFlags", wintypes.UINT),
        ("lpfn", ctypes.c_void_p),
        ("lParam", wintypes.LPARAM),
        ("iImage", ctypes.c_int),
    ]


# BIF_RETURNONLYFSDIRS | BIF_NEWDIALOGSTYLE | BIF_EDITBOX
_BIF_FLAGS = 0x00000001 | 0x00000040 | 0x00000010


def list_dirs(path):
    """列出一层子目录，给界面里的"目录勾选器"用（只读、不递归、不碰文件内容）。

    path 为空 → 返回盘符列表（对应"回到此电脑"）；
    返回 files 是当前目录里的文件个数，帮用户确认没选错层级。
    """
    path = (path or "").strip().strip('"')
    try:
        if not path:
            try:
                drives = list(os.listdrives())          # Python 3.12+
            except AttributeError:
                import string
                drives = [d + ":\\" for d in string.ascii_uppercase
                          if os.path.exists(d + ":\\")]
            return {"ok": True, "path": "", "parent": "", "files": 0,
                    "dirs": [{"name": d, "path": d} for d in drives], "drives": True}
        p = os.path.abspath(os.path.expandvars(path))
        if not os.path.isdir(p):
            return {"ok": False, "path": path, "error": "目录不存在：%s" % p}
        dirs, nfiles = [], 0
        with os.scandir(p) as it:
            for e in it:
                try:
                    if e.is_dir():
                        dirs.append({"name": e.name, "path": e.path})
                    elif e.is_file():
                        nfiles += 1
                except OSError:
                    continue
        dirs.sort(key=lambda x: x["name"].lower())
        parent = os.path.dirname(p.rstrip("\\/"))
        if not parent or parent == p:      # 盘符根 → 上一级是盘符列表
            parent = ""
        return {"ok": True, "path": p, "parent": parent, "dirs": dirs, "files": nfiles}
    except PermissionError:
        return {"ok": False, "path": path, "error": "没有权限读取：%s" % path}
    except Exception as e:
        return {"ok": False, "path": path, "error": "%s: %s" % (type(e).__name__, e)}


def pick_dir():
    """弹出 Windows 原生目录选择框。

    直接通过 ctypes 调用 Shell32 的 SHBrowseForFolderW，不再经 powershell
    中转：避免执行策略 / STA / 代码页导致的中文乱码与"点了没反应"。
    返回用户选中的目录；取消返回空串；异常由调用方捕获并提示。
    """
    shell32 = ctypes.windll.shell32
    ole32 = ctypes.windll.ole32
    # 64 位下必须显式声明指针类型：ctypes 默认 restype=c_int 会截断 PIDL 指针，
    # 导致"真正选中目录"时 SHGetPathFromIDListW 拿到坏指针而崩溃。
    shell32.SHBrowseForFolderW.argtypes = [ctypes.POINTER(_BrowseInfoW)]
    shell32.SHBrowseForFolderW.restype = ctypes.c_void_p
    shell32.SHGetPathFromIDListW.argtypes = [ctypes.c_void_p, wintypes.LPWSTR]
    shell32.SHGetPathFromIDListW.restype = wintypes.BOOL
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None

    display = ctypes.create_unicode_buffer(260)
    info = _BrowseInfoW()
    info.hwndOwner = None
    info.pidlRoot = None
    info.pszDisplayName = ctypes.cast(display, wintypes.LPWSTR)
    info.lpszTitle = "选择要筛查的素材目录"
    info.ulFlags = _BIF_FLAGS
    info.lpfn = None
    info.lParam = 0
    info.iImage = 0

    pidl = shell32.SHBrowseForFolderW(ctypes.byref(info))
    if not pidl:
        return ""  # 用户取消
    try:
        path = ctypes.create_unicode_buffer(1024)
        if shell32.SHGetPathFromIDListW(pidl, path):
            return path.value
        return ""
    finally:
        ole32.CoTaskMemFree(pidl)


def _fsig(p, size):
    """内容指纹：大小 + 首 64KB + 尾 64KB。copy2 保留 mtime，所以导出树的
    副本之间连 mtime 都一样；不同内容撞上这套指纹的概率可忽略。
    读不了（文件被占用/消失）返回 None，调用方按"不去重"处理。"""
    try:
        h = hashlib.blake2b(digest_size=10)
        with open(p, "rb") as f:
            h.update(f.read(65536))
            if size and size > 131072:
                f.seek(-65536, os.SEEK_END)
                h.update(f.read(65536))
        return h.hexdigest()
    except Exception:
        return None


def export_hits(cfg):
    """按"前端当前阈值"把命中文件复制到 out/导出_时间/类别/ 下
    阈值以界面为准，避免界面显示命中、导出却漏掉（或反之）。
    keep_tree=True 时保留素材目录内的相对路径，便于回溯来源。
    """
    thr = float(cfg.get("threshold", 0.72))
    thr_map = cfg.get("thr_map") or {}
    only = set(cfg.get("classes") or [])
    keep_tree = bool(cfg.get("keep_tree"))
    wipe = bool(cfg.get("delete_src"))       # 导出成功后删原文件（每个文件复制全成功才删）
    results, _, saved_map = current_results()
    last = _load_last()
    roots = [r for r in (last.get("roots") or []) if r]
    if not roots and last.get("root"):
        roots = [last["root"]]
    root = roots[0] if roots else ""
    multi = len(roots) > 1
    if not thr_map:
        thr_map = saved_map
    picked = []
    dline = det_lines()
    drules = dur_lines()
    bnames = brk_lines()
    # 结果区"时长"筛选直接导出：只挑视频且短于该秒数，不看类别
    below = float(cfg.get("dur_below") or 0)
    for r in results:
        isvid = (r.get("type") == "video")
        dv = float(r.get("dur") or 0)
        if below > 0:
            if isvid and dv > 0 and dv < below:
                picked.append((r, "时长_lt_%gs" % below))
            continue
        for c, v in r["scores"].items():
            if only and c not in only:
                continue
            line = dline.get(c)
            if line is None:
                line = max(thr, float(thr_map.get(c, 0) or 0))
            if float(v) >= line:
                picked.append((r, c))
        for c, mx in drules.items():
            if only and c not in only:
                continue
            if isvid and dv > 0 and dv < mx:
                picked.append((r, c))
        if r.get("broken"):
            for c in bnames:
                if only and c not in only:
                    continue
                picked.append((r, c))
    if not picked:
        return {"ok": False, "msg": "当前阈值下没有命中的素材，可调低阈值再试"}
    # 机械盘友好：大文件先拷（顺序流吃满带宽），小文件攒到最后集中寻道。
    # 按分数序拷大小时小穿插，磁头来回跳，实测是导出变慢的主因之一。
    picked.sort(key=lambda t: -(float(t[0].get("size") or 0)))

    tag = datetime.now().strftime("%Y%m%d_%H%M")
    dest_root = os.path.join(OUT_DIR, f"导出_{tag}")
    n, fail, dedup, reuse = 0, 0, 0, 0
    # 同类别内去重：拿"上次的导出目录"当筛查对象时，同一份内容在输入里就有
    # 好几份（命中几类存几份），再导一次会翻倍。指纹一致就只留第一份。
    # 跨类别不去重：一个文件同时命中 女性+裸露，两个类别下各存一份是设计如此。
    seen_cat = {}
    # 跨类别复用：同一份内容第一个类别拷完，后面类别直接从导出盘本地复制，
    # 素材盘（机械盘）只读一遍，省掉重复读。
    seen_any = {}
    # 同名不同目录的文件，平铺时会互相覆盖：保留一份来源清单
    clash = {}
    # 删除原文件按"文件"结算：同一个文件可能同时命中好几类、导出到几个目录，
    # 只有它每一份都复制成功了才删，否则留着原件重新导
    per_file = {}
    manifest = []       # 平铺导出后靠这份清单追溯"这个文件原来在哪"
    for r, c in picked:
        d = os.path.join(dest_root, _safe(c))
        ow = owner_root(r["path"], roots, r.get("root") or "")
        # 只有勾了「保留目录结构」才分文件夹；否则整类平铺，
        # 同名文件在下面按"_原目录名"区分，而不是硬塞一层 015/016 的壳
        if keep_tree:
            if multi:
                d = os.path.join(d, root_tag(ow))   # 两个都叫"031"的目录才不会混在一起
            if ow:
                try:
                    sub = os.path.dirname(os.path.relpath(r["path"], ow))
                    if sub and not sub.startswith(".."):
                        d = os.path.join(d, sub)
                except Exception:
                    pass
        os.makedirs(d, exist_ok=True)
        name = os.path.basename(r["path"])
        sig = _fsig(r["path"], r.get("size") or 0)
        cat_seen = seen_cat.setdefault(c, {}) if sig else None
        if cat_seen is not None and sig in cat_seen:
            # 同类别下已有同样的内容：不再复制第二份。删除口径不受影响——
            # 这份重复的原件照样结算（它的内容已经保住了一份）
            dedup += 1
            per_file.setdefault(r["path"], {"ok": True, "dest": [cat_seen[sig]]})
            continue
        dst = os.path.join(d, name)
        src = r["path"]
        if sig and seen_any.get(sig):
            # 同内容其他类别已拷过：从导出盘本地复制，不再读素材盘一遍
            src = seen_any[sig]
            reuse += 1
        if os.path.exists(dst):
            # 平铺时同名：优先带上原目录名，一眼能看出它从哪来；还撞就再加序号
            stem, ext = os.path.splitext(name)
            src_tag = root_tag(ow)
            cand = os.path.join(d, f"{stem}_{src_tag}{ext}")
            if os.path.exists(cand):
                k = cand
                clash[k] = clash.get(k, 1) + 1
                cand = os.path.join(d, f"{stem}_{src_tag}_{clash[k]}{ext}")
            dst = cand
        ok = True
        try:
            shutil.copy2(src, dst)
            n += 1
            if cat_seen is not None:
                cat_seen[sig] = dst
            seen_any.setdefault(sig, dst)
        except Exception:
            fail += 1
            ok = False
        st = per_file.setdefault(r["path"], {"ok": True, "dest": []})
        st["ok"] = st["ok"] and ok
        if ok:
            st["dest"].append(dst)
            manifest.append((c, os.path.relpath(dst, dest_root), r["path"],
                             round(float(r.get("size") or 0) / 1048576.0, 2),
                             r.get("dur") or ""))

    removed, rfail = 0, 0
    if wipe:
        gone = [p for p, st in per_file.items() if st["ok"]]
        # 先进回收站（可还原），再收空目录
        removed, rfail = _recycle(gone)
        for p in gone:
            if not os.path.exists(p):
                d = os.path.dirname(p)
                ow = os.path.normcase(owner_root(p, roots, "").rstrip("\\/"))
                while d and os.path.normcase(d.rstrip("\\/")) != ow:
                    try:
                        if os.listdir(d):
                            break
                        os.rmdir(d)
                    except Exception:
                        break
                    d = os.path.dirname(d)
    if manifest:
        # 平铺导出的必备说明书：文件名 → 它原来在哪个盘哪个目录
        try:
            import csv
            mp = os.path.join(dest_root, "_导出清单.csv")
            with open(mp, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(["类别", "导出后的相对路径", "原文件路径", "大小(MB)", "时长(秒)"])
                for row in manifest:
                    w.writerow(row)
        except Exception:
            pass
    if n:
        os.startfile(dest_root)
    out = {"ok": True, "dir": dest_root, "copied": n, "fail": fail,
           "files": len(per_file), "dedup": dedup, "local": reuse}
    if wipe:
        out.update({"removed": removed, "remove_fail": rfail})
    return out


def _safe(name):
    bad = '\\/:*?"<>|'
    for ch in bad:
        name = name.replace(ch, "_")
    return name.strip() or "未命名"


def _recycle(paths):
    """把文件送进 Windows 回收站（可右键还原），而不是 os.remove 直接抹掉。
    返回 (成功数, 失败数)。回收站被禁用或跨盘失败时回退到直接删除。
    """
    paths = [p for p in paths if os.path.exists(p)]
    if not paths:
        return 0, 0
    ok_n = 0
    try:
        import ctypes
        from ctypes import wintypes

        class SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [("hwnd", wintypes.HWND),
                        ("wFunc", wintypes.UINT),
                        ("pFrom", wintypes.LPCWSTR),
                        ("pTo", wintypes.LPCWSTR),
                        ("fFlags", ctypes.c_uint16),
                        ("fAnyOperationsAborted", wintypes.BOOL),
                        ("hNameMappings", ctypes.c_void_p),
                        ("lpszProgressTitle", wintypes.LPCWSTR)]

        FO_DELETE = 3
        FOF_SILENT = 0x0004
        FOF_NOCONFIRMATION = 0x0010
        FOF_ALLOWUNDO = 0x0040
        FOF_NOERRORUI = 0x0400

        op = SHFILEOPSTRUCTW()
        op.hwnd = None
        op.wFunc = FO_DELETE
        op.pFrom = "\0".join(paths) + "\0\0"
        op.pTo = None
        op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
        rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        if rc == 0 and not op.fAnyOperationsAborted:
            return len(paths), 0
    except Exception:
        pass
    # 回收站走不通（大容量移动盘常被系统关掉），退回直接删除
    for p in paths:
        try:
            os.remove(p)
            ok_n += 1
        except Exception:
            pass
    return ok_n, len(paths) - ok_n


class LocalServer(ThreadingHTTPServer):
    """Windows 上 allow_reuse_address=True 会让两个进程抢同一端口
    （谁先 listen 谁收连接，后绑的那个看起来"启动成功"却收不到请求），
    所以这里关掉地址复用，并在选端口时先探测是否已有人监听。"""
    allow_reuse_address = False
    daemon_threads = True


def _port_busy(p):
    with socket.socket() as s:
        s.settimeout(0.2)
        try:
            return s.connect_ex(("127.0.0.1", p)) == 0
        except Exception:
            return False


def free_port(start=8765):
    for p in range(start, start + 40):
        if _port_busy(p):
            continue
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    return start


def already_running(port=8765):
    """确认对方确实是 MediaScout，而不是占着端口的别的程序"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/meta", timeout=1.5) as r:
            if r.status != 200:
                return False
            d = json.loads(r.read().decode("utf-8", "ignore"))
            return isinstance(d.get("rules"), dict) and "presets" in d["rules"]
    except Exception:
        return False


def main():
    # MEDIACSCOUT_MULTI=1 时允许多开（回归测试、临时对比版本用），默认仍单实例
    if os.environ.get("MEDIACSCOUT_MULTI") != "1" and already_running(8765):
        webbrowser.open("http://127.0.0.1:8765/")
        print("检测到程序已在运行，已为你打开页面（本窗口可关闭）。")
        time.sleep(2)
        return

    port = int(os.environ.get("MEDIACSCOUT_PORT") or 0) or free_port()
    if _port_busy(port):
        raise SystemExit(f"端口 {port} 已被其它程序占用，请换一个（设置 MEDIACSCOUT_PORT）")
    srv = LocalServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/"
    print("=" * 62)
    print(f"  MediaScout 本地媒体筛查台 v{VERSION}")
    print(f"  地址：{url}")
    print("  全部识别在本机 CPU 完成，素材不会离开这台电脑")
    print("  关闭本窗口即退出（或在此按 Ctrl+C）")
    print("=" * 62, flush=True)
    if not os.environ.get("MEDIACSCOUT_NO_BROWSER"):
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
