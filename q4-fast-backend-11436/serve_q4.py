# -*- coding: utf-8 -*-
r"""11436 —— llama.cpp Q4_K_M 快后端（OpenAI 兼容 + 网页聊天界面）

对外表现跟 11435（LocalChat / PyTorch bf16）完全一样：
  · 同样的网页聊天界面   http://127.0.0.1:11436/
  · 同样的中文 banner 与 [Q4] 前缀日志（同时写 q4.log）
  · 就绪后自动打开网页，可以直接对话
区别只在推理后端：llama.cpp Q4_K_M，纯解码比 bf16 快 6~7 倍。

三个必须注意的坑：
1. 便携 python 是 isolated 模式，不认 PYTHONPATH，所以手动把 pylib 塞进 sys.path。
2. 必须把工作目录切到 C:\，否则会误加载本目录里那套坏 exe 包的 ggml.dll（WinError 127）。
3. llama.cpp 的 C 层日志直接写 fd 2，会把控制台刷成一片英文。这里把 fd 2 整体
   重定向到 q4_native.log，控制台只留下我们自己的中文日志。
"""

import os
import sys
import json
import time
import ctypes
import threading
import webbrowser
import collections

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(BASE, "pylib"))
# 语音模块放在 11435 的目录里（两边共用一套 sherpa-onnx 模型与代码）
sys.path.insert(0, os.path.join(os.path.dirname(BASE), "LocalChat"))
os.chdir("C:\\")                      # 见顶部第 2 条，别删

try:
    import voice as VOICE             # 离线语音：SenseVoice 识别 + MeloTTS 合成
except Exception as _e:
    VOICE = None
    _VOICE_ERR = "%s: %s" % (type(_e).__name__, _e)

GGUF = r"C:\本地模型区\models\gguf\qwen2.5-1.5b-instruct-q4_k_m.gguf"
ALIAS = "Qwen2.5-1.5B-Q4"
QUANT = "Q4_K_M"

HOST = os.environ.get("Q4_HOST", "127.0.0.1")
PORT = int(os.environ.get("Q4_PORT", "11436"))
NCTX = int(os.environ.get("Q4_CTX", "24576"))
NTHREADS = int(os.environ.get("Q4_THREADS", "8"))
NBATCH = int(os.environ.get("Q4_BATCH", "2048"))
NUBATCH = int(os.environ.get("Q4_UBATCH", "1024"))
FA = os.environ.get("Q4_FA", "1") == "1"
OPEN_UI = os.environ.get("Q4_OPEN", "1") == "1"

LOG_FILE = os.path.join(BASE, "q4.log")
NATIVE_LOG = os.path.join(BASE, "q4_native.log")
UI_FILE = os.path.join(BASE, "ui.html")

RING = collections.deque(maxlen=400)      # 给网页「日志」面板用（最近 400 行）
_NATIVE_FH = None


# --------------------------- 日志 ---------------------------

def _console_utf8():
    """cmd 默认 GBK，先把控制台代码页切到 UTF-8，中文才不会乱码。"""
    try:
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except Exception:
        pass
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def log(*a):
    line = " ".join(str(x) for x in a)
    try:
        print(line, flush=True)
    except Exception:
        pass
    RING.append(line)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def mute_native():
    """把 llama.cpp / uvicorn 的 stderr 全部收进 q4_native.log。"""
    global _NATIVE_FH
    try:
        _NATIVE_FH = open(NATIVE_LOG, "ab", buffering=0)
        os.dup2(_NATIVE_FH.fileno(), 2)
    except Exception:
        _NATIVE_FH = None


def _banner():
    bar = "=" * 62
    log(bar)
    log(f"  Qwen2.5-1.5B {QUANT} · llama.cpp 快后端（11436）")
    log("  和 11435 的 LocalChat 并存，两个互不冲突")
    log(bar)
    log("")
    log(bar)
    log("  LocalChat 本地模型服务 · 快后端（OpenAI 兼容）")
    log(f"  网页界面：http://{HOST}:{PORT}/")
    log(f"  接口地址：http://{HOST}:{PORT}/v1")
    log(f"  模型：{GGUF}")
    log("  全部推理在本机 CPU 完成，不联网")
    log(bar)


# --------------------------- 应用 ---------------------------

def build_app():
    import llama_cpp                                     # noqa: F401  先 import 再建 app
    from llama_cpp.server.app import create_app
    from llama_cpp.server.settings import ServerSettings, ModelSettings

    srv = ServerSettings(host=HOST, port=PORT, interrupt_requests=True,
                         disable_ping_events=False)
    mdl = ModelSettings(
        model=GGUF,
        model_alias=ALIAS,
        n_ctx=NCTX,
        n_threads=NTHREADS,
        n_batch=NBATCH,
        n_ubatch=NUBATCH,
        flash_attn=FA,
        verbose=False,          # 必须传真 bool：命令行 --verbose False 会被当成 True
    )

    log(f"[Q4] 加载模型：{GGUF}")
    log(f"[Q4] 线程数：{NTHREADS}  量化：{QUANT}  上下文：{NCTX}  "
        f"FlashAttention：{'开' if FA else '关'}")
    t0 = time.time()
    app = create_app(server_settings=srv, model_settings=[mdl])
    log(f"[Q4] 就绪，总耗时 {time.time() - t0:.1f}s")
    if VOICE is not None:
        st = VOICE.status()
        if st.get("asr") or st.get("tts"):
            log("[Q4] 语音就绪：识别=%s 合成=%s 默认音色=%s（克隆可用 %d 个）"
                % ("SenseVoice" if st.get("asr") else "缺",
                   "MeloTTS+ZipVoice" if st.get("clone_loaded") or VOICE.clone_ready() else ("MeloTTS" if st.get("tts") else "缺"),
                   st.get("default_voice"), max(0, len(st.get("voices") or []) - 1)))
            VOICE.warmup_async()
        else:
            log("[Q4] 语音不可用：%s" % (st.get("error") or "模型文件缺失"))
    return app


def count_tokens(messages):
    """粗算输入 token（按 chat template 展开后会略多，记日志够用）。"""
    try:
        import llama_cpp.server.app as srvapp
        m = srvapp._llama_proxy._current_model
        n = 0
        for msg in messages:
            c = msg.get("content")
            if isinstance(c, str):
                n += len(m.tokenize(c.encode("utf-8"), add_bos=False))
            elif isinstance(c, list):
                for part in c:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        n += len(m.tokenize(part["text"].encode("utf-8"), add_bos=False))
        return n
    except Exception:
        return -1


class RequestLog:
    """纯 ASGI 中间件：只对 /v1/chat/completions 记账，不缓冲响应（SSE 照常流）。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not scope.get("path", "").endswith("/chat/completions"):
            return await self.app(scope, receive, send)

        body = b""
        while True:
            msg = await receive()
            if msg.get("type") != "http.request":
                break
            body += msg.get("body", b"") or b""
            if not msg.get("more_body", False):
                break

        replayed = {"done": False}

        async def recv():
            if not replayed["done"]:
                replayed["done"] = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        data = {}
        try:
            data = json.loads(body.decode("utf-8") or "{}")
        except Exception:
            pass

        msgs = data.get("messages") or []
        want = int(data.get("max_tokens") or 0)
        ntok = count_tokens(msgs) if msgs else -1
        t0 = time.time()
        log(f"[Q4] 收到请求 {len(msgs)} 条消息 / 输入 "
            f"{ntok if ntok >= 0 else '?'} tok / 最多生成 {want or '默认'} tok")

        st = {"chunks": 0, "first": None, "done": False}

        async def sendx(message):
            if message.get("type") == "http.response.body":
                b = message.get("body", b"") or b""
                if b and (b'"delta"' in b or b'"content"' in b):
                    st["chunks"] += 1
                    if st["first"] is None:
                        st["first"] = time.time() - t0
                        log(f"[Q4] 首字 {st['first']:.1f}s")
                if not message.get("more_body", False) and not st["done"]:
                    _finish(st, t0)
            await send(message)

        try:
            await self.app(scope, recv, sendx)
        except Exception as e:
            log(f"[Q4] 连接中断（客户端取消或超时）：{type(e).__name__}")
            raise
        finally:
            if not st["done"]:
                _finish(st, t0, aborted=True)


def _finish(st, t0, aborted=False):
    st["done"] = True
    dt = time.time() - t0
    ft = st["first"] or 0.0
    n = st["chunks"]
    rate = (n / max(dt - ft, 1e-6)) if n else 0.0
    tail = "（客户端提前断开）" if aborted else ""
    if n:
        log(f"[Q4] 流式结束 {n} 片段 / {dt:.1f}s（首字 {ft:.1f}s，{rate:.1f} tok/s）{tail}")
    else:
        log(f"[Q4] 请求结束 / {dt:.1f}s{tail}")


def attach_routes(app):
    from fastapi import Request, HTTPException
    from fastapi.responses import FileResponse, Response

    app.add_middleware(RequestLog)

    @app.get("/")
    async def index():
        if not os.path.exists(UI_FILE):
            return {"error": "ui.html 不见了，看 q4.log"}
        return FileResponse(UI_FILE, media_type="text/html; charset=utf-8",
                            headers={"Cache-Control": "no-store"})

    @app.get("/health")
    async def health():
        return {"status": "ok", "model": ALIAS, "dir": GGUF, "threads": NTHREADS,
                "quant": QUANT, "ctx": NCTX, "net": {"search": False, "download": False}}

    @app.get("/api/net")
    async def net_get():
        return {"search": False, "download": False}

    @app.post("/api/net")
    async def net_post():
        raise HTTPException(400, "11436 是纯推理快后端，不提供联网工具")

    @app.get("/api/jobs")
    async def jobs():
        return {"jobs": []}

    @app.post("/api/download")
    async def download():
        raise HTTPException(400, "11436 是纯推理快后端，不提供下载功能")

    @app.get("/api/log")
    async def api_log():
        return {"lines": list(RING), "file": LOG_FILE}

    @app.get("/api/voice")
    async def voice_status():
        if VOICE is None:
            return {"asr": False, "tts": False, "error": {"import": _VOICE_ERR}}
        return VOICE.status()

    @app.get("/api/voices")
    async def voice_list():
        if VOICE is None:
            return {"voices": [], "default": "melo"}
        try:
            return {"voices": VOICE.voices(), "default": VOICE.default_voice()}
        except Exception as e:
            raise HTTPException(500, str(e))

    @app.post("/api/asr")
    async def asr(request: Request):
        if request.headers.get("x-localchat") != "ui":
            raise HTTPException(403, "forbidden")
        if VOICE is None:
            raise HTTPException(503, "语音模块没加载：%s" % _VOICE_ERR)
        data = await request.body()
        t = time.time()
        try:
            text = VOICE.asr_wav(data)
        except Exception as e:
            log(f"[Q4] 识别失败：{type(e).__name__}: {e}")
            raise HTTPException(500, "识别失败：%s" % e)
        dt = time.time() - t
        log("[Q4] 语音识别 %.1fs · %d 字节音频 → %r" % (dt, len(data), text[:40]))
        return {"text": text, "ms": int(dt * 1000)}

    @app.post("/api/tts")
    async def tts(request: Request):
        if request.headers.get("x-localchat") != "ui":
            raise HTTPException(403, "forbidden")
        if VOICE is None:
            raise HTTPException(503, "语音模块没加载：%s" % _VOICE_ERR)
        try:
            body = await request.json()
        except Exception as e:
            raise HTTPException(400, "bad json: %s" % e)
        text = (body.get("text") or "").strip()
        voice = (body.get("voice") or "").strip() or None
        if not text:
            raise HTTPException(400, "text required")
        t = time.time()
        try:
            wav = VOICE.tts_wav(text, body.get("speed") or 1.0, voice)
        except Exception as e:
            log(f"[Q4] 合成失败：{type(e).__name__}: {e}")
            raise HTTPException(500, "合成失败：%s" % e)
        if not wav:
            raise HTTPException(400, "文本清洗后为空")
        log("[Q4] 语音合成 %.2fs · %d 字 · 音色 %s → %.1fKB"
            % (time.time() - t, len(text), voice or "melo", len(wav) / 1024.0))
        return Response(content=wav, media_type="audio/wav",
                        headers={"Cache-Control": "no-store"})

    @app.post("/api/shutdown")
    async def shutdown(request: Request):
        if request.headers.get("x-localchat") != "stop":
            raise HTTPException(403, "forbidden")
        log("[Q4] 收到停止请求，正在退出")
        threading.Timer(0.4, lambda: os._exit(0)).start()
        return {"ok": True, "message": "服务正在停止"}


def open_ui_later():
    if not OPEN_UI:
        return

    def go():
        try:
            webbrowser.open(f"http://{HOST}:{PORT}/")
            log(f"[Q4] 已自动打开网页界面 http://{HOST}:{PORT}/")
        except Exception:
            pass

    threading.Timer(1.2, go).start()


def main():
    _console_utf8()
    _banner()
    mute_native()                     # 之后 llama.cpp 的英文刷屏只进 q4_native.log
    app = build_app()
    attach_routes(app)
    open_ui_later()

    import uvicorn
    try:
        uvicorn.run(app, host=HOST, port=PORT, log_level="warning", access_log=False)
    except KeyboardInterrupt:
        pass
    except OSError as e:
        log("=" * 62)
        log(f"  端口 {PORT} 起不来：{e}")
        log(f"  多半是已经有一份在跑了 —— 直接开 http://{HOST}:{PORT}/ 就行")
        log("=" * 62)
    finally:
        log("[Q4] 服务已退出")


if __name__ == "__main__":
    main()
