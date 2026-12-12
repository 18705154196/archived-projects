# -*- coding: utf-8 -*-
r"""离线语音能力（纯 CPU）—— 11435 / 11436 共用。

ASR：sherpa-onnx + SenseVoice（中/英/日/韩/粤，自带标点与逆文本规整）
TTS：两个引擎，按"音色"选择
     - melo   ：MeloTTS zh_en，固定女声，最快（RTF≈0.9）
     - zipvoice：ZipVoice 零样本克隆，给一段参考音就有那个音色（RTF≈0.4）

模型实体在 C:\本地模型区\models\，脚本走 ASCII 路径 C:\modelzone\（junction）。
克隆音色来源：
    内置   models\sherpa-onnx-zipvoice-...\test_wavs\*.wav（隨模型发布，可商用）
    自定义 C:\本地模型区\voices\<名字>.wav + <名字>.txt（文本须与音频一致）

对外接口：
    status()                     -> dict   模型/音色是否就绪
    asr_wav(bytes)               -> str
    asr_lang(bytes)              -> (text, lang)   lang: zh/en/ja/ko/yue/...
    tts_wav(text, speed, voice)  -> bytes
    voices()                     -> list   可选音色
    warmup_async()               -> None
"""

import io
import os
import re
import wave
import array
import threading
import collections

HOME = os.environ.get("LOCAL_VOICE_HOME") or r"C:\modelzone"
_ALT = r"C:\本地模型区\models"
# 自定义音色目录（用户的 wav + 同名 txt），中文路径无所谓，这里只用 Python 读文件
VOICES_DIR = os.path.join(r"C:\本地模型区", "voices")

ASR_SR = 16000
TTS_THREADS = int(os.environ.get("LOCAL_TTS_THREADS", "8"))
ASR_THREADS = int(os.environ.get("LOCAL_ASR_THREADS", "4"))
CLONE_STEPS = int(os.environ.get("LOCAL_CLONE_STEPS", "4"))

_L = threading.Lock()
_asr = None
_melo = None
_clone = None
_err = {"asr": "", "tts": "", "clone": ""}
_cache = collections.OrderedDict()
_CACHE_MAX = 64


# ---------------- 路径 ----------------
def _dir(name):
    """优先 ASCII 路径：kaldifst 读 .fst 用窄字符 fopen，中文路径直接打不开。"""
    p = os.path.join(HOME, name)
    if os.path.isdir(p):
        return p
    alt = os.path.join(_ALT, name)
    return alt if os.path.isdir(alt) else p


ASR_DIR = _dir("sherpa-sensevoice")
MELO_DIR = _dir("sherpa-melo-tts")
ZIP_DIR = _dir("zipvoice")


def _pick(*paths):
    for p in paths:
        if p and os.path.exists(p):
            return p
    return ""


# ---------------- 音色表 ----------------
# 内置克隆音色：参考音 + 与音频逐字对应的文本（ZipVoice 必须有 reference-text）
_BUILTIN = [
    ("news-f", "女声·播报", "news-female.wav",
     "各位村民, 大家新年好! 近期, 湖北省武汉市等多个地区"),
    ("news-f2", "女声·新闻", "news-female-2.wav",
     "本台消息, 中共中央国务院, 近日印发关于构建数据基础制度, 更好发挥数据要素作用的意见."),
    ("male-1", "男声·讲述", "leijun-1.wav",
     "那还是36年前, 1987年. 我呢考上了武汉大学的计算机系."),
]
MELO_VOICE = ("melo", "女声·轻快（MeloTTS）")
# 默认音色：克隆女声比 MeloTTS 又快又清楚（实测 RTF 0.34 vs 1.00），
# 没有克隆模型时自动退回 MeloTTS。
PREFERRED_VOICE = "news-f"

_voice_meta = {}      # id -> dict(label, engine, wav, text, lang, ok, note)
_voice_lock = threading.Lock()


def _register(meta):
    _voice_meta[meta["id"]] = meta


def _scan_voices():
    """扫一遍内置 + 自定义音色（只登记，不做识别校验）。"""
    with _voice_lock:
        if _voice_meta:
            return
        _register({"id": MELO_VOICE[0], "label": MELO_VOICE[1], "engine": "melo",
                   "wav": "", "text": "", "lang": "zh", "ok": True, "note": ""})
        tw = os.path.join(ZIP_DIR, "test_wavs")
        for vid, label, fname, txt in _BUILTIN:
            p = os.path.join(tw, fname)
            _register({"id": vid, "label": label, "engine": "zipvoice",
                       "wav": p, "text": txt, "lang": "zh",
                       "ok": os.path.exists(p), "note": ""})
        if os.path.isdir(VOICES_DIR):
            for f in sorted(os.listdir(VOICES_DIR)):
                if not f.lower().endswith(".wav"):
                    continue
                wav = os.path.join(VOICES_DIR, f)
                stem = os.path.splitext(f)[0]
                vid = "user-" + re.sub(r"[^\w\-]+", "_", stem)
                side = os.path.splitext(wav)[0] + ".txt"
                text = ""
                if os.path.exists(side):
                    try:
                        text = io.open(side, encoding="utf-8").read().strip()
                    except Exception:
                        text = ""
                _register({"id": vid, "label": stem + "（自定义）", "engine": "zipvoice",
                           "wav": wav, "text": text, "lang": "", "ok": True, "note": ""})


def _check_voice(meta):
    """自定义音色要验两件事：参考文本是否为空、语种是否是中/英。
    ZipVoice 只认中英音素，喂日文/韩文会吐出乱码——宁可不给选。"""
    if meta["engine"] != "zipvoice" or meta["id"] in [b[0] for b in _BUILTIN]:
        return meta
    if not meta.get("wav") or not os.path.exists(meta["wav"]):
        meta["ok"], meta["note"] = False, "参考音频不存在"
        return meta
    text = meta.get("text") or ""
    if not text:
        try:
            data = open(meta["wav"], "rb").read()
            text, lang = asr_lang(data)
            meta["text"] = text
            meta["lang"] = lang
        except Exception as e:
            meta["ok"], meta["note"] = False, "自动识别参考文本失败：%s" % e
            return meta
    if not meta.get("lang"):
        try:
            _, meta["lang"] = asr_lang(open(meta["wav"], "rb").read())
        except Exception:
            meta["lang"] = ""
    lng = (meta.get("lang") or "").lower()
    if lng and lng not in ("zh", "en"):
        meta["ok"] = False
        meta["note"] = "参考音语种是 %s，克隆引擎只支持中文/英文，会产生乱码" % lng
    elif not meta.get("text"):
        meta["ok"], meta["note"] = False, "参考文本为空"
    return meta


def voices():
    _scan_voices()
    for m in _voice_meta.values():
        if m["engine"] == "zipvoice" and m.get("wav"):
            _check_voice(m)
    out = []
    for m in _voice_meta.values():
        out.append({"id": m["id"], "label": m["label"], "engine": m["engine"],
                    "ok": bool(m["ok"]), "note": m.get("note", "")})
    return out


def _pick_voice(vid):
    _scan_voices()
    for m in _voice_meta.values():
        if m["id"] == vid:
            return m
    return _voice_meta.get(MELO_VOICE[0])


def default_voice():
    """优先克隆女声；克隆模型缺失时退回 MeloTTS。"""
    _scan_voices()
    v = _voice_meta.get(PREFERRED_VOICE)
    if v and v.get("ok") and clone_ready():
        return PREFERRED_VOICE
    return MELO_VOICE[0]


# ---------------- 状态 ----------------
def asr_ready():
    return bool(_pick(os.path.join(ASR_DIR, "model.int8.onnx"),
                      os.path.join(ASR_DIR, "model.onnx")))


def melo_ready():
    return bool(_pick(os.path.join(MELO_DIR, "model.int8.onnx"),
                      os.path.join(MELO_DIR, "model.onnx")))


def clone_ready():
    return bool(os.path.exists(os.path.join(ZIP_DIR, "encoder.int8.onnx"))
                and os.path.exists(os.path.join(ZIP_DIR, "decoder.int8.onnx"))
                and os.path.exists(os.path.join(ZIP_DIR, "vocos_24khz.onnx")))


def tts_ready():
    return melo_ready() or clone_ready()


def status():
    vs = []
    try:
        vs = [v["id"] for v in voices() if v["ok"]]
    except Exception:
        pass
    return {
        "asr": asr_ready() and not _err["asr"],
        "tts": tts_ready() and not (_err["tts"] and _err["clone"]),
        "asr_loaded": _asr is not None,
        "tts_loaded": _melo is not None or _clone is not None,
        "clone_loaded": _clone is not None,
        "asr_dir": ASR_DIR,
        "melo_dir": MELO_DIR,
        "zip_dir": ZIP_DIR,
        "voices": vs,
        "default_voice": default_voice(),
        "sample_rate": 22050,
        "engine": "sherpa-onnx %s / SenseVoice + MeloTTS + ZipVoice" % _ver(),
        "error": {k: v for k, v in _err.items() if v},
    }


def _ver():
    try:
        import sherpa_onnx
        return sherpa_onnx.__version__
    except Exception:
        return "?"


# ---------------- ASR ----------------
def _get_asr():
    global _asr
    if _asr is not None:
        return _asr
    with _L:
        if _asr is not None:
            return _asr
        import sherpa_onnx
        model = _pick(os.path.join(ASR_DIR, "model.int8.onnx"),
                      os.path.join(ASR_DIR, "model.onnx"))
        tokens = os.path.join(ASR_DIR, "tokens.txt")
        if not model or not os.path.exists(tokens):
            raise RuntimeError("ASR 模型缺失：%s" % ASR_DIR)
        _asr = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=model, tokens=tokens, num_threads=ASR_THREADS,
            language="auto", use_itn=True, debug=False)
        return _asr


def _wav_to_float(data, target_sr=ASR_SR):
    """只接受 16bit PCM WAV；多声道取均值、任意采样率线性重采样。"""
    with wave.open(io.BytesIO(data), "rb") as w:
        nch, sw, sr, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        raw = w.readframes(n)
    if sw != 2:
        raise ValueError("只支持 16bit PCM（收到 %d byte/样本）" % sw)
    a = array.array("h")
    a.frombytes(raw)
    if nch > 1:
        a = array.array("h", [sum(a[i:i + nch]) // nch for i in range(0, len(a) - nch + 1, nch)])
    xs = [v / 32768.0 for v in a]
    if sr != target_sr and xs:
        ratio = target_sr / float(sr)
        out_n = int(len(xs) * ratio)
        xs = [xs[min(len(xs) - 1, int(i / ratio))] for i in range(out_n)]
    return xs


def _asr_parse(data):
    if not data:
        return "", ""
    xs = _wav_to_float(data)
    if len(xs) < ASR_SR // 8:      # < 0.125s 视为误触
        return "", ""
    rec = _get_asr()
    with _L:
        st = rec.create_stream()
        st.accept_waveform(ASR_SR, xs)
        rec.decode_stream(st)
        res = st.result
        raw = (res.text or "").strip()
        # SenseVoice 把语种放在 result.lang（如 '<|ja|>'），text 里已被剥掉
        lang = str(getattr(res, "lang", "") or "").strip()
    m = re.search(r"<?\|?(zh|en|ja|ko|yue)\|?>", lang)
    if m:
        lang = m.group(1).lower()
    elif not lang:
        m = re.search(r"<\|(zh|en|ja|ko|yue)\|>", raw)
        lang = m.group(1).lower() if m else ""
    text = re.sub(r"<\|[^|]*\|>", "", raw).strip()
    if not lang:
        lang = _guess_lang(text)
    return text, lang


def _guess_lang(t):
    """模型不给标签时，按字符集猜：假名=日语、谚文=韩语、汉字=中文、其余=英文。"""
    if re.search(r"[\u3040-\u30ff]", t):
        return "ja"
    if re.search(r"[\uac00-\ud7af]", t):
        return "ko"
    if re.search(r"[\u4e00-\u9fff]", t):
        return "zh"
    return "en" if t.strip() else ""


def asr_wav(data):
    return _asr_parse(data)[0]


def asr_lang(data):
    return _asr_parse(data)


# ---------------- TTS: MeloTTS ----------------
def _get_melo():
    global _melo
    if _melo is not None:
        return _melo
    with _L:
        if _melo is not None:
            return _melo
        import sherpa_onnx as so
        model = _pick(os.path.join(MELO_DIR, "model.int8.onnx"),
                      os.path.join(MELO_DIR, "model.onnx"))
        tokens = os.path.join(MELO_DIR, "tokens.txt")
        lexicon = os.path.join(MELO_DIR, "lexicon.txt")
        if not model or not os.path.exists(tokens):
            raise RuntimeError("MeloTTS 模型缺失：%s" % MELO_DIR)
        fsts = [os.path.join(MELO_DIR, f) for f in
                ("date.fst", "number.fst", "new_heteronym.fst", "phone.fst")]
        fsts = [f for f in fsts if os.path.exists(f)]
        vits = so.OfflineTtsVitsModelConfig(
            model=model, lexicon=lexicon, tokens=tokens,
            dict_dir=os.path.join(MELO_DIR, "dict"))
        cfg = so.OfflineTtsConfig(
            model=so.OfflineTtsModelConfig(vits=vits, num_threads=4, debug=False),
            rule_fsts=",".join(fsts), max_num_sentences=1)
        _melo = so.OfflineTts(cfg)
        return _melo


# ---------------- TTS: ZipVoice 克隆 ----------------
def _get_clone():
    global _clone
    if _clone is not None:
        return _clone
    with _L:
        if _clone is not None:
            return _clone
        import sherpa_onnx as so
        need = ("encoder.int8.onnx", "decoder.int8.onnx", "vocos_24khz.onnx")
        if not all(os.path.exists(os.path.join(ZIP_DIR, f)) for f in need):
            raise RuntimeError("ZipVoice 模型缺失：%s" % ZIP_DIR)
        z = so.OfflineTtsZipvoiceModelConfig(
            tokens=os.path.join(ZIP_DIR, "tokens.txt"),
            encoder=os.path.join(ZIP_DIR, "encoder.int8.onnx"),
            decoder=os.path.join(ZIP_DIR, "decoder.int8.onnx"),
            vocoder=os.path.join(ZIP_DIR, "vocos_24khz.onnx"),
            data_dir=os.path.join(ZIP_DIR, "espeak-ng-data"),
            lexicon=os.path.join(ZIP_DIR, "lexicon.txt"),
        )
        cfg = so.OfflineTtsConfig(
            model=so.OfflineTtsModelConfig(zipvoice=z, num_threads=TTS_THREADS,
                                           debug=False, provider="cpu"),
            max_num_sentences=1)
        _clone = so.OfflineTts(cfg)
        return _clone


_refcache = {}


def _load_ref(path):
    """参考音载入成 float32 单声道（缓存）。"""
    hit = _refcache.get(path)
    if hit is not None:
        return hit
    xs = _wav_to_float(open(path, "rb").read(), target_sr=24000)
    import numpy as np
    arr = np.asarray(xs, dtype=np.float32)
    _refcache[path] = (arr, 24000)
    return _refcache[path]


def clean_text(t):
    """把 Markdown / 代码 / 链接洗成适合朗读的纯文本。"""
    if not t:
        return ""
    t = re.sub(r"```.*?```", "，代码部分省略，", t, flags=re.S)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", t)
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"https?://\S+", "链接", t)
    t = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", t)
    t = re.sub(r"(?m)^\s{0,3}[-*+]\s+", "", t)
    t = re.sub(r"(?m)^\s{0,3}>\s?", "", t)
    t = t.replace("**", "").replace("__", "").replace("~~", "")
    t = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]", "", t)
    t = re.sub(r"[ \t\u3000]+", " ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def _to_wav(samples, sr):
    pcm = array.array("h", (max(-32768, min(32767, int(x * 32767))) for x in samples))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(sr))
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def tts_wav(text, speed=1.0, voice=None):
    """文本 -> 16bit 单声道 WAV 字节。voice 为音色 id，缺省用 MeloTTS。"""
    text = clean_text(text)
    if not text:
        return b""
    text = text[:1200]
    try:
        speed = max(0.6, min(1.6, float(speed)))
    except Exception:
        speed = 1.0
    meta = _pick_voice(voice or default_voice())
    key = (meta["id"], text, round(speed, 2))
    hit = _cache.get(key)
    if hit is not None:
        _cache.move_to_end(key)
        return hit

    if meta["engine"] == "zipvoice":
        if not meta.get("ok", True):
            raise RuntimeError(meta.get("note") or "音色不可用")
        tts = _get_clone()
        ref, sr = _load_ref(meta["wav"])
        import sherpa_onnx as so
        gen = so.GenerationConfig()
        gen.reference_audio = ref
        gen.reference_sample_rate = sr
        gen.reference_text = meta["text"]
        gen.num_steps = CLONE_STEPS
        gen.speed = speed
        with _L:
            audio = tts.generate(text, gen)
            out_sr = int(getattr(audio, "sample_rate", 24000) or 24000)
            out = _to_wav(list(audio.samples or []), out_sr)
    else:
        tts = _get_melo()
        with _L:
            audio = tts.generate(text, sid=0, speed=speed)
            sr = int(getattr(audio, "sample_rate", 22050) or 22050)
            samples = list(audio.samples or [])
        out = _to_wav(samples, sr)

    _cache[key] = out
    while len(_cache) > _CACHE_MAX:
        _cache.popitem(last=False)
    return out


# ---------------- 预热 ----------------
_warmed = threading.Event()


def warmup(timeout=90):
    """后台把模型 load 进内存，避免第一次点麦克风卡 2 秒。"""
    def go():
        for name, fn, ok in (("tts", _get_melo, melo_ready()),
                             ("clone", _get_clone, clone_ready()),
                             ("asr", _get_asr, asr_ready())):
            if not ok:
                continue
            try:
                fn()
            except Exception as e:
                _err[name] = "%s: %s" % (type(e).__name__, e)
        # 内置克隆音色的参考音先解一遍，省得第一次朗读等 0.2s
        try:
            for vid, _l, fname, _t in _BUILTIN:
                p = os.path.join(ZIP_DIR, "test_wavs", fname)
                if os.path.exists(p):
                    _load_ref(p)
        except Exception:
            pass
        _warmed.set()

    t = threading.Thread(target=go, daemon=True, name="voice-warmup")
    t.start()
    return t


def warmup_async():
    return warmup()
