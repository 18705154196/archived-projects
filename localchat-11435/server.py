#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
LocalChat — 本机 CPU 大模型的 OpenAI 兼容服务
=================================================
给 DeepSeek Harness（DSH）等任何支持 OpenAI 协议的客户端用。
监听 127.0.0.1:11435，暴露：
    GET  /                         （网页版聊天界面 ui.html）
    GET  /v1/models
    POST /v1/chat/completions      （支持 stream=true 的 SSE）
    GET  /health
    GET  /api/net                  （联网开关状态）
    POST /api/net                  （改开关，需 X-LocalChat: ui）
    POST /api/search               （多引擎检索，需开关打开）
    POST /api/download             （aria2 下载，需开关打开）
    GET  /api/jobs                 （下载任务进度）
    POST /api/shutdown             （网页上点「停止服务」时调用）

默认完全离线：模型推理全部在本机 CPU 完成，不联网、不落盘对话内容。
只有网页上手动打开「联网」开关后，才会走 webtools.py 去检索或下载，
开关状态存在 net.json 里，重启后保持。

模型默认用 bf16：本机是单条 DDR5-4800（约 38GB/s 带宽），生成速度受内存带宽
限制。实测 1.5B 在 bf16 下约 11~16 tok/s；int8 动态量化虽然理论更快，但会把
Qwen 的输出层一起量化、答非所问，所以不用。
"""
import os
import sys
import json
import time
import uuid
import base64
import argparse
import threading
import traceback
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

# 这个便携版 python 是 isolated 模式（sys.path 里没有脚本目录），
# 自己把同目录加进去，否则 import webtools 会失败。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import webtools as WT               # 联网搜索 / aria2 下载 / 意图识别

# 离线语音（sherpa-onnx：SenseVoice 识别 + MeloTTS 合成）。
# 模型缺失/依赖没装时不影响文字对话，只是网页上的麦克风与朗读按钮会自报不可用。
try:
    import voice as VOICE
except Exception as _e:            # pragma: no cover
    VOICE = None
    _VOICE_ERR = "%s: %s" % (type(_e).__name__, _e)

MODEL_DIR = os.environ.get("LC_MODEL", r"C:\本地模型区\models\Qwen2.5-1.5B-Instruct")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
THREADS = int(os.environ.get("LC_THREADS", "8"))
DEFAULT_MAX_TOKENS = int(os.environ.get("LC_MAX_TOKENS", "1024"))
CTX_LIMIT = int(os.environ.get("LC_CTX", "32768"))
QUANT = os.environ.get("LC_QUANT", "bf16").lower()      # bf16 | int8
PORT = int(os.environ.get("LC_PORT", "11435"))
OPEN_UI = os.environ.get("LC_OPEN", "1") == "1"         # 就绪后自动打开网页界面

STATE = {"ready": False, "err": None, "model": None, "tok": None}
GEN_LOCK = threading.Lock()          # CPU 上串行生成，避免多请求互相拖慢
SRV = None                           # 全局服务实例，供 /api/shutdown 使用
PID_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "run.pid")


LOG_FILE = None
RING = []            # 最近 400 行日志，给网页右上角「日志」面板用


def log(*a):
    line = " ".join(str(x) for x in a)
    print(line, flush=True)
    RING.append(line)
    if len(RING) > 400:
        del RING[:len(RING) - 400]
    if LOG_FILE:
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


def log_tail(n=200):
    """优先读磁盘日志（跨重启连续），没开 --log 就退回内存环形缓冲。"""
    if LOG_FILE and os.path.exists(LOG_FILE):
        try:
            with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
                return [ln.rstrip("\n") for ln in f.readlines()[-n:]], LOG_FILE
        except Exception:
            pass
    return RING[-n:], (LOG_FILE or "")


def model_id():
    return os.path.basename(MODEL_DIR.rstrip("\\/"))


def load_model():
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    torch.set_num_threads(THREADS)
    log(f"[LocalChat] 加载模型：{MODEL_DIR}")
    log(f"[LocalChat] 线程数：{THREADS}  量化：{QUANT}")
    t0 = time.time()

    tok = AutoTokenizer.from_pretrained(MODEL_DIR, trust_remote_code=False)

    if QUANT == "int8":
        # int8 动态量化要求输入是 fp32
        model = AutoModelForCausalLM.from_pretrained(
            MODEL_DIR, torch_dtype=torch.float32, low_cpu_mem_usage=True,
            trust_remote_code=False)
        log(f"[LocalChat] fp32 载入完成 {time.time() - t0:.1f}s，开始 int8 量化…")
        model = torch.quantization.quantize_dynamic(
            model, {torch.nn.Linear}, dtype=torch.qint8)
    else:
        model = AutoModelForCausalLM.from_pretrained(
            MODEL_DIR, torch_dtype=torch.bfloat16, low_cpu_mem_usage=True,
            trust_remote_code=False)
    model.eval()
    # Qwen2.5 的 config 里 sliding_window 有值但 use_sliding_window=False，
    # 会让 transformers 打出 "Sliding Window Attention is enabled but not
    # implemented for sdpa" 的警告；清掉，确保走 sdpa 而不是退回 eager。
    try:
        model.config.use_sliding_window = False
        model.config.sliding_window = None
    except Exception:
        pass

    STATE.update({"ready": True, "model": model, "tok": tok})
    log(f"[LocalChat] 就绪，总耗时 {time.time() - t0:.1f}s")

    # 语音：模型在就先用后台线程装进内存，省得第一次点麦克风/朗读多等 2 秒
    if VOICE is not None:
        st = VOICE.status()
        if st.get("asr") or st.get("tts"):
            log("[LocalChat] 语音就绪：识别=%s 合成=%s 默认音色=%s（克隆可用 %d 个）"
                % ("SenseVoice" if st.get("asr") else "缺",
                   "MeloTTS+ZipVoice" if st.get("clone_loaded") or VOICE.clone_ready() else ("MeloTTS" if st.get("tts") else "缺"),
                   st.get("default_voice"), max(0, len(st.get("voices") or []) - 1)))
            VOICE.warmup_async()
            log("[LocalChat] 语音模型后台预热中（首次使用不卡）")
        else:
            log("[LocalChat] 语音不可用：%s" % (st.get("error") or "模型文件缺失"))


# --------------------------- 生成 ---------------------------

def build_inputs(tok, messages, tools=None):
    kwargs = {"add_generation_prompt": True, "return_tensors": "pt", "return_dict": True}
    # 1.5B 模型按 OpenAI 的 tool_calls 格式输出不可靠，默认不注入工具定义，
    # 让它老老实实当聊天模型答；要试工具调用就把 LC_TOOLS 设成 1。
    if tools and os.environ.get("LC_TOOLS", "0") == "1":
        kwargs["tools"] = tools
    try:
        return tok.apply_chat_template(messages, **kwargs)
    except TypeError:
        kwargs.pop("tools", None)
        return tok.apply_chat_template(messages, **kwargs)


def gen_kwargs(body, tok, inputs):
    in_len = int(inputs["input_ids"].shape[-1])
    max_new = int(body.get("max_tokens") or DEFAULT_MAX_TOKENS)
    # CPU 上只有 4~5 tok/s，客户端就算要 4096 也别真跑十几分钟，按 LC_MAX_TOKENS 封顶
    max_new = max(16, min(max_new, DEFAULT_MAX_TOKENS, max(64, CTX_LIMIT - in_len)))

    temp = body.get("temperature", 0.7)
    temp = 0.7 if temp is None else float(temp)
    top_p = body.get("top_p", 0.9) or 0.9
    kw = dict(
        max_new_tokens=max_new,
        repetition_penalty=float(body.get("repetition_penalty", 1.05) or 1.05),
        do_sample=temp > 0.01,
        pad_token_id=tok.eos_token_id,
    )
    if kw["do_sample"]:
        kw.update(temperature=temp, top_p=float(top_p), top_k=20)
    return kw


# --------------------------- 联网增强 ---------------------------

NET_SYS = (
    "你是运行在用户本机的离线中文助理，现在被允许联网检索。"
    "紧接着的一条用户消息里是【联网资料】，回答时必须只用那些资料，"
    "有数字/价格/时间就直接写出来并用 [编号] 标出处；资料里没有就说“资料里没有提到”。"
)

NET_BLOCK = (
    "【联网资料】\n%s\n\n"
    "只回答我上一个问题，不要逐条复述资料、不要自己换算或推测。"
    "能答就只用上面的资料，句末用 [编号] 标出处；资料里没有就说“资料里没有提到”。"
    "用中文，五句以内。"
)


# ---------------------- KV 前缀缓存 ----------------------
# WorkBuddy 这类客户端每轮都把整段上下文（实测 1.3 万 token）原样重发一遍。
# 如果每次都从头 prefill，本机 bf16 只有 250~340 tok/s，光首字就要 50 秒。
# 把上一次的 past_key_values 留着，和新请求比最长公共前缀，命中的部分直接复用，
# 本轮只算新增的那几十个 token（实测 5926 tok 从 17.5s → 0.78s）。
PCACHE = {"ids": None, "pkv": None}
USE_CACHE = os.environ.get("LC_CACHE", "1") == "1"


def _past_len(pkv):
    try:
        return int(pkv.get_seq_length())
    except Exception:
        pass
    try:
        return int(pkv[0][0].shape[-2])
    except Exception:
        return 0


def _crop_past(pkv, n):
    """把缓存截到前 n 个 token；成功返回 True。"""
    try:
        pkv.crop(n)
        return True
    except Exception:
        pass
    try:                                    # 老式 DynamicCache（层对象）
        for layer in pkv.layers:
            if getattr(layer, "keys", None) is not None:
                layer.keys = layer.keys[:, :, :n, :]
                layer.values = layer.values[:, :, :n, :]
        return True
    except Exception:
        return False


def match_cache(ids):
    """返回 (past, 复用长度)；公共前缀太短或长度对不上就当没命中。"""
    if not USE_CACHE:
        return None, 0
    old, pkv = PCACHE["ids"], PCACHE["pkv"]
    if old is None or pkv is None:
        return None, 0
    a, b = old, ids[0].tolist()
    lim = min(len(a), len(b)) - 1           # 至少留 1 个 token 给本轮
    n = 0
    while n < lim and a[n] == b[n]:
        n += 1
    if n < 256 or _past_len(pkv) < n:
        return None, 0
    if not _crop_past(pkv, n):
        return None, 0
    PCACHE["ids"] = a[:n]                   # 裁剪后同步 ids，失败时也不会错位
    return pkv, n


def save_cache(ids_list, pkv):
    if not USE_CACHE or pkv is None:
        return
    if len(ids_list) > CTX_LIMIT - 256:     # 太长就别占着内存
        PCACHE.update({"ids": None, "pkv": None})
        return
    PCACHE["ids"] = list(ids_list)
    PCACHE["pkv"] = pkv


def _pick(logits, seen, kw):
    """按 temperature / top_k / top_p / repetition_penalty 采样。"""
    import torch
    lg = logits[0].float()
    rp = float(kw.get("repetition_penalty") or 1.0)
    if rp != 1.0 and seen:
        idx = torch.tensor(sorted(set(seen)), dtype=torch.long)
        vals = lg.index_select(0, idx)
        lg = lg.index_copy(0, idx, torch.where(vals > 0, vals / rp, vals * rp))
    if not kw.get("do_sample", True):
        return int(torch.argmax(lg))
    lg = lg / max(float(kw.get("temperature") or 0.7), 1e-4)
    tk = int(kw.get("top_k") or 0)
    if tk > 0:
        kth = torch.topk(lg, min(tk, lg.shape[-1])).values[-1]
        lg = torch.where(lg < kth, torch.full_like(lg, float("-inf")), lg)
    tp = float(kw.get("top_p") or 1.0)
    if 0 < tp < 1:
        srt, order = torch.sort(lg, descending=True)
        probs = torch.softmax(srt, dim=-1)
        cum = torch.cumsum(probs, dim=-1)
        keep = (cum - probs) <= tp
        keep[0] = True
        srt = torch.where(keep, srt, torch.full_like(srt, float("-inf")))
        lg = torch.full_like(lg, float("-inf")).index_copy(0, order, srt)
    return int(torch.multinomial(torch.softmax(lg, dim=-1), 1))


def decode_loop(ids, max_new, kw, on_piece=None):
    """带 KV 前缀复用的生成循环。返回 (新 token 列表, 首字耗时)。"""
    import torch
    tok, model = STATE["tok"], STATE["model"]
    past, reused = match_cache(ids)
    n_in = int(ids.shape[-1])
    cur = ids if reused == 0 else ids[:, reused:]
    out_ids = []
    prev = ""
    eos = tok.eos_token_id
    t_first = None
    t0 = time.time()
    if reused:
        log(f"  ↳ KV 缓存命中 {reused} tok，本轮只算 {n_in - reused} tok")
    with torch.inference_mode():
        o = model(input_ids=cur, past_key_values=past, use_cache=True)
        past = o.past_key_values
        logits = o.logits[:, -1, :]
        del o
        for _ in range(max_new):
            tid = _pick(logits, out_ids, kw)
            if tid == eos:
                break
            out_ids.append(tid)
            text = tok.decode(out_ids, skip_special_tokens=True)
            if text.startswith(prev):
                if text != prev and on_piece is not None:
                    if t_first is None:
                        t_first = time.time() - t0
                    on_piece(text[len(prev):])
                prev = text
            o = model(input_ids=torch.tensor([[tid]]), past_key_values=past,
                      use_cache=True)
            past = o.past_key_values
            logits = o.logits[:, -1, :]
            del o
    final = tok.decode(out_ids, skip_special_tokens=True)
    if on_piece is not None and final != prev and final.startswith(prev):
        if t_first is None:
            t_first = time.time() - t0
        on_piece(final[len(prev):])
    save_cache(ids[0].tolist() + out_ids, past)
    return out_ids, t_first, final


def _last_user_text(msgs):
    for m in reversed(msgs):
        if m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, str):
                return c
            if isinstance(c, list):
                return "".join(p.get("text", "") for p in c if isinstance(p, dict))
            return ""
    return ""


def _merge_system(msgs, extra):
    """把联网系统提示放到最前面；已有 system 就并进去，避免多条 system。"""
    msgs = [dict(m) for m in msgs]
    if msgs and msgs[0].get("role") == "system":
        msgs[0]["content"] = (msgs[0].get("content") or "") + "\n\n" + extra
    else:
        msgs.insert(0, {"role": "system", "content": extra})
    return msgs


def _trim(results):
    return [{"title": r.get("title", "")[:80], "url": r.get("url", ""),
             "site": r.get("site", ""), "engine": r.get("engine", ""),
             "snippet": (r.get("snippet") or "")[:140]} for r in results]


def prepare_net(msgs):
    """按开关 + 规则执行联网动作。

    返回 (新 messages, 工具痕迹 list, 直达回复 str|None)
    直达回复 = 不需要模型参与（比如下载已开始），直接当答案吐给用户。
    """
    if not (WT.NET["search"] or WT.NET["download"]):
        return msgs, [], None

    text = _last_user_text(msgs).strip()
    if not text:
        return msgs, [], None

    kind, arg = WT.detect(text)
    if not kind:
        return msgs, [], None

    if kind == "download":
        if not WT.NET["download"]:
            return msgs, [{"type": "blocked", "tool": "download"}], None
        job = WT.start_download(arg)
        quick = ("已交给 aria2 下载 👇\n"
                 "文件：%s\n保存到：%s\n\n"
                 "下载是独立后台任务，网页底部能看到进度；本机断网也能继续聊。"
                 % (job["file"], job["dir"]))
        return msgs, [{"type": "download", "job": job}], quick

    if kind in ("search", "fetch") and not WT.NET["search"]:
        return msgs, [{"type": "blocked", "tool": kind}], None

    if kind == "search":
        try:
            res = WT.search(arg, 5)
        except Exception as e:
            log(f"[LocalChat] 搜索失败：{e}")
            return msgs, [{"type": "search", "query": arg, "results": [],
                           "error": f"{type(e).__name__}"}], None
        if not res:
            return msgs, [{"type": "search", "query": arg, "results": [],
                           "error": "没有取到结果"}], None
        log(f"[LocalChat] 联网检索「{arg}」→ {len(res)} 条")
        ctx = NET_SYS
        # 资料放在最后一条 user 消息里：小模型对"最近出现的内容"依从性最好
        new = _merge_system(msgs, ctx)
        new = new + [{"role": "user",
                      "content": NET_BLOCK % WT.format_results(res, 5)}]
        return (new, [{"type": "search", "query": arg, "results": _trim(res)}], None)

    if kind == "fetch":
        try:
            page = WT.fetch_text(arg)
        except Exception as e:
            log(f"[LocalChat] 抓取失败：{e}")
            return msgs, [{"type": "fetch", "url": arg, "error": f"{type(e).__name__}"}], None
        block = ("【网页正文】（%s，约 %d 字）\n%s\n\n"
                 "【回答要求】只根据上面的正文回答，用中文，5 句以内；正文里没有就说没有。"
                 % (page["url"], page["len"], page["text"]))
        new = _merge_system(msgs, NET_SYS) + [{"role": "user", "content": block}]
        return (new, [{"type": "fetch", "url": page["url"], "chars": page["len"]}], None)

    return msgs, [], None


def tools_header(report):
    """把工具痕迹塞进响应头（base64，避免中文 header 非法），网页端解码显示。"""
    if not report:
        return ""
    try:
        raw = json.dumps(report, ensure_ascii=False).encode("utf-8")
        return base64.b64encode(raw).decode("ascii")
    except Exception:
        return ""


# --------------------------- HTTP ---------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, obj=None):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def _json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8", "ignore") or "{}")

    def _raw_body(self, cap=8 << 20):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return b""
        if n > cap:
            raise ValueError("body 太大（%d 字节）" % n)
        return self.rfile.read(n)

    def _send_bytes(self, code, data, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_file(self, path, ctype):
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError as e:
            return self._send(404, {"error": {"message": f"file missing: {e}"}})
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        p = self.path.split("?")[0].rstrip("/") or "/"
        if p in ("/", "/ui", "/ui.html"):
            return self._send_file(os.path.join(BASE_DIR, "ui.html"),
                                   "text/html; charset=utf-8")
        if p == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if p == "/health":
            if not STATE["ready"]:
                return self._send(503, {"status": "loading", "error": STATE["err"]})
            return self._send(200, {"status": "ok", "model": model_id(),
                                    "dir": MODEL_DIR, "threads": THREADS,
                                    "quant": QUANT, "ctx": CTX_LIMIT,
                                    "net": dict(WT.NET)})
        if p == "/api/net":
            return self._send(200, dict(WT.NET))
        if p == "/api/jobs":
            return self._send(200, {"jobs": WT.jobs_snapshot()})
        if p == "/api/voice":
            if VOICE is None:
                return self._send(200, {"asr": False, "tts": False,
                                        "error": {"import": _VOICE_ERR}})
            return self._send(200, VOICE.status())
        if p == "/api/voices":
            if VOICE is None:
                return self._send(200, {"voices": [], "default": "melo"})
            try:
                return self._send(200, {"voices": VOICE.voices(),
                                        "default": VOICE.default_voice()})
            except Exception as e:
                return self._send(500, {"error": {"message": str(e)}})
        if p == "/api/log":
            lines, f = log_tail(200)
            return self._send(200, {"lines": lines, "file": f})
        if p == "/v1/models":
            return self._send(200, {"object": "list", "data": [{
                "id": model_id(), "object": "model", "created": int(time.time()),
                "owned_by": "local", "context_length": CTX_LIMIT}]})
        return self._send(404, {"error": {"message": f"not found: {self.path}"}})

    def do_POST(self):
        p = self.path.split("?")[0].rstrip("/")
        if p == "/api/shutdown":
            # 只接受本页脚本的请求：普通表单/跨站请求带不了自定义头
            if self.headers.get("X-LocalChat") != "stop":
                return self._send(403, {"error": {"message": "forbidden"}})
            self._send(200, {"ok": True, "message": "服务正在停止"})
            threading.Thread(target=_die, daemon=True).start()
            return

        if p == "/api/net":
            # 改开关＝改权限，必须带上只有本页脚本能加的头，防跨站页面偷偷开
            if self.headers.get("X-LocalChat") != "ui":
                return self._send(403, {"error": {"message": "forbidden"}})
            try:
                body = self._json_body()
            except Exception as e:
                return self._send(400, {"error": {"message": f"bad json: {e}"}})
            return self._send(200, WT.set_net(body))

        if p == "/api/search":
            if self.headers.get("X-LocalChat") != "ui":
                return self._send(403, {"error": {"message": "forbidden"}})
            if not WT.NET["search"]:
                return self._send(403, {"error": {"message": "联网搜索开关没打开"}})
            try:
                q = (self._json_body().get("q") or "").strip()
            except Exception as e:
                return self._send(400, {"error": {"message": f"bad json: {e}"}})
            if not q:
                return self._send(400, {"error": {"message": "q required"}})
            try:
                res = WT.search(q, 6)
            except Exception as e:
                return self._send(502, {"error": {"message": f"{type(e).__name__}: {e}"}})
            return self._send(200, {"query": q, "results": _trim(res)})

        if p == "/api/download":
            if self.headers.get("X-LocalChat") != "ui":
                return self._send(403, {"error": {"message": "forbidden"}})
            if not WT.NET["download"]:
                return self._send(403, {"error": {"message": "下载开关没打开"}})
            try:
                url = (self._json_body().get("url") or "").strip()
            except Exception as e:
                return self._send(400, {"error": {"message": f"bad json: {e}"}})
            if not url.lower().startswith(("http://", "https://")):
                return self._send(400, {"error": {"message": "只接受 http/https 链接"}})
            return self._send(200, {"job": WT.start_download(url)})

        if p == "/api/asr":
            # 语音识别：body 直接是 16k/16bit/单声道 WAV（浏览器端已编码好）
            if self.headers.get("X-LocalChat") != "ui":
                return self._send(403, {"error": {"message": "forbidden"}})
            if VOICE is None:
                return self._send(503, {"error": {"message": "语音模块没加载：%s" % _VOICE_ERR}})
            try:
                data = self._raw_body()
            except Exception as e:
                return self._send(413, {"error": {"message": str(e)}})
            t0 = time.time()
            try:
                text = VOICE.asr_wav(data)
            except Exception as e:
                log("[LocalChat] 识别失败：%s: %s" % (type(e).__name__, e))
                return self._send(500, {"error": {"message": "识别失败：%s" % e}})
            dt = time.time() - t0
            log("[LocalChat] 语音识别 %.1fs · %d 字节音频 → %r" % (dt, len(data), text[:40]))
            return self._send(200, {"text": text, "ms": int(dt * 1000)})

        if p == "/api/tts":
            # 语音合成：JSON {text, speed} -> audio/wav
            if self.headers.get("X-LocalChat") != "ui":
                return self._send(403, {"error": {"message": "forbidden"}})
            if VOICE is None:
                return self._send(503, {"error": {"message": "语音模块没加载：%s" % _VOICE_ERR}})
            try:
                body = self._json_body()
            except Exception as e:
                return self._send(400, {"error": {"message": f"bad json: {e}"}})
            text = (body.get("text") or "").strip()
            voice = (body.get("voice") or "").strip() or None
            if not text:
                return self._send(400, {"error": {"message": "text required"}})
            t0 = time.time()
            try:
                wav = VOICE.tts_wav(text, body.get("speed") or 1.0, voice)
            except Exception as e:
                log("[LocalChat] 合成失败：%s: %s" % (type(e).__name__, e))
                return self._send(500, {"error": {"message": "合成失败：%s" % e}})
            if not wav:
                return self._send(400, {"error": {"message": "文本清洗后为空"}})
            log("[LocalChat] 语音合成 %.2fs · %d 字 · 音色 %s → %.1fKB"
                % (time.time() - t0, len(text), voice or "melo", len(wav) / 1024.0))
            return self._send_bytes(200, wav, "audio/wav")

        if p not in ("/v1/chat/completions", "/chat/completions"):
            return self._send(404, {"error": {"message": f"not found: {self.path}"}})
        if not STATE["ready"]:
            return self._send(503, {"error": {"message": f"model loading/failed: {STATE['err']}"}})
        try:
            body = self._json_body()
        except Exception as e:
            return self._send(400, {"error": {"message": f"bad json: {e}"}})

        msgs = body.get("messages") or []
        if not msgs:
            return self._send(400, {"error": {"message": "messages required"}})

        # 联网开关开着时，先按规则把"查/下/读"做掉，再把结果塞给模型
        report, quick, msgs = [], None, msgs
        try:
            msgs, report, quick = prepare_net(msgs)
        except Exception as e:
            log(f"[LocalChat] 联网预处理失败：{type(e).__name__}: {e}")
            traceback.print_exc()

        try:
            if body.get("stream"):
                self._stream(msgs, body, report, quick)
            else:
                self._nonstream(msgs, body, report, quick)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            log("[LocalChat] 客户端主动断开了连接（多为切换模型/点停止/超时）")
        except Exception as e:
            traceback.print_exc()
            try:
                self._send(500, {"error": {"message": f"{type(e).__name__}: {e}"}})
            except Exception:
                pass

    def _nonstream(self, msgs, body, report=None, quick=None):
        if quick:
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers", "X-LocalChat-Tools")
            th = tools_header(report)
            if th:
                self.send_header("X-LocalChat-Tools", th)
            data = json.dumps({
                "id": "chatcmpl-" + uuid.uuid4().hex[:16], "object": "chat.completion",
                "created": int(time.time()), "model": model_id(),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": quick},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                "localchat_tools": report or [],
            }, ensure_ascii=False).encode("utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        tok, model = STATE["tok"], STATE["model"]
        inputs = build_inputs(tok, msgs, body.get("tools"))
        kw = gen_kwargs(body, tok, inputs)
        t0 = time.time()
        with GEN_LOCK:
            out_ids, _first, text = decode_loop(inputs["input_ids"],
                                                kw["max_new_tokens"], kw)
        n_in = int(inputs["input_ids"].shape[-1])
        n_new = len(out_ids)
        dt = max(0.1, time.time() - t0)
        log(f"[LocalChat] 非流式 {n_new} tok / {dt:.1f}s ({n_new/dt:.1f} tok/s)")
        payload = {
            "id": "chatcmpl-" + uuid.uuid4().hex[:16], "object": "chat.completion",
            "created": int(time.time()), "model": model_id(),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": n_in,
                      "completion_tokens": n_new,
                      "total_tokens": n_in + n_new},
        }
        th = tools_header(report)
        if not th:
            return self._send(200, payload)
        payload["localchat_tools"] = report
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Expose-Headers", "X-LocalChat-Tools")
        self.send_header("X-LocalChat-Tools", th)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _stream(self, msgs, body, report=None, quick=None):
        cid = "chatcmpl-" + uuid.uuid4().hex[:16]
        mid = model_id()
        created = int(time.time())
        t0 = time.time()
        n_piece = 0

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Expose-Headers", "X-LocalChat-Tools")
        th = tools_header(report)
        if th:
            self.send_header("X-LocalChat-Tools", th)
        self.end_headers()

        wlock = threading.Lock()          # wfile 不是线程安全的：心跳线程与生成线程共用一把写锁
        stop_hb = threading.Event()

        def raw(b):
            with wlock:
                self.wfile.write(b)
                self.wfile.flush()

        def emit(delta, finish=None):
            payload = {"id": cid, "object": "chat.completion.chunk", "created": created,
                       "model": mid,
                       "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            raw(("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n")
                .encode("utf-8"))

        # CPU 上 1 万 token 的 prompt 光 prefill 就要半分钟，这段空窗期客户端收不到
        # 任何字节，容易被判成"网络连接失败"；每 3 秒发一个空 delta 的合法片段当心跳
        # （不写 SSE 注释行，免得个别客户端解析器认不出）。
        def heartbeat():
            while not stop_hb.wait(3):
                try:
                    emit({})
                except Exception:
                    return
        threading.Thread(target=heartbeat, daemon=True).start()

        n_in = 0
        first = None
        try:
            emit({"role": "assistant", "content": ""})

            # 下载这类"动作型"请求不需要模型参与，直接把结果吐出来
            if quick:
                emit({"content": quick})
                emit({}, "stop")
                raw(b"data: [DONE]\n\n")
                return

            tok, model = STATE["tok"], STATE["model"]
            inputs = build_inputs(tok, msgs, body.get("tools"))
            n_in = int(inputs["input_ids"].shape[-1])
            kw = gen_kwargs(body, tok, inputs)
            log(f"[LocalChat] 收到请求 {len(msgs)} 条消息 / 输入 {n_in} tok / "
                f"最多生成 {kw['max_new_tokens']} tok")

            err = {}

            def on_piece(piece):
                nonlocal first, n_piece
                if first is None:
                    first = time.time() - t0
                    log(f"[LocalChat] 首字 {first:.1f}s")
                n_piece += 1
                emit({"content": piece})

            def run():
                try:
                    with GEN_LOCK:
                        decode_loop(inputs["input_ids"], kw["max_new_tokens"], kw,
                                    on_piece=on_piece)
                except Exception as e:
                    err["e"] = f"{type(e).__name__}: {e}"
                    traceback.print_exc()

            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            # on_piece 在生成线程里直接把片段写回客户端，这里只需等它做完
            while worker.is_alive():
                worker.join(timeout=1.0)
            if err:
                emit({"content": f"\n[本地模型报错] {err['e']}"})
            emit({}, "stop")
            raw(b"data: [DONE]\n\n")
        finally:
            stop_hb.set()
            dt = time.time() - t0
            speed = n_piece / max(dt - (first or 0), 0.01)
            log(f"[LocalChat] 流式结束 {n_piece} 片段 / {dt:.1f}s "
                f"（首字 {first or 0:.1f}s，{speed:.1f} tok/s）")
            self.close_connection = True       # 发完主动断开，客户端不会干等


def _die():
    """网页上按了「停止服务」：先回包，再干净退出。"""
    log("[LocalChat] 收到停止请求，正在退出…")
    time.sleep(0.35)
    try:
        if SRV is not None:
            SRV.shutdown()
    except Exception:
        pass
    try:
        if os.path.exists(PID_FILE):
            os.remove(PID_FILE)
    except Exception:
        pass
    for s in (sys.stdout, sys.stderr):
        try:
            s.flush()
        except Exception:
            pass
    os._exit(0)          # 不等待 daemon 线程，避免卡在 torch 清理上


def main():
    global PORT, SRV, LOG_FILE
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--no-ui", action="store_true", help="不自动打开浏览器界面")
    ap.add_argument("--log", default=None, help="把运行日志写到指定文件")
    args = ap.parse_args()
    PORT = args.port
    if args.no_ui:
        globals()["OPEN_UI"] = False
    if args.log:
        LOG_FILE = args.log

    threading.Thread(target=_safe_load, daemon=True).start()

    try:
        srv = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as e:
        log("=" * 62)
        log(f"  端口 {args.port} 已经被占用 —— 说明已经有一份在跑了。")
        log(f"  这就帮你把网页打开：http://127.0.0.1:{args.port}/")
        log("")
        log("  要停掉正在跑的那一份：双击「停止本地模型服务」，")
        log("  或者在网页上点右上角「停止服务」。")
        log("=" * 62)
        log(f"  系统信息：{e}")
        try:
            import webbrowser
            webbrowser.open(f"http://127.0.0.1:{args.port}/")
        except Exception:
            pass
        sys.exit(2)
    SRV = srv
    srv.daemon_threads = True
    try:
        with open(PID_FILE, "w", encoding="ascii") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass
    log("=" * 62)
    log("  LocalChat 本地模型服务（OpenAI 兼容）")
    log(f"  网页界面：http://{args.host}:{args.port}/")
    log(f"  接口地址：http://{args.host}:{args.port}/v1")
    log(f"  模型：{MODEL_DIR}")
    log("  全部推理在本机 CPU 完成，不联网")
    log("=" * 62)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            if os.path.exists(PID_FILE):
                os.remove(PID_FILE)
        except Exception:
            pass


def _safe_load():
    try:
        load_model()
        if OPEN_UI:
            try:
                import webbrowser
                webbrowser.open(f"http://127.0.0.1:{PORT}/")
                log(f"[LocalChat] 已自动打开网页界面 http://127.0.0.1:{PORT}/")
            except Exception:
                pass
    except Exception as e:
        STATE["err"] = f"{type(e).__name__}: {e}"
        traceback.print_exc()


if __name__ == "__main__":
    main()
