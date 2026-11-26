# -*- coding: utf-8 -*-
"""压测 llama-cpp-python（Q4_K_M）在长 prompt 上的首字延迟，对比几种参数组合。"""
import sys, time
sys.path.insert(0, r"C:\本地模型区\llamacpp\pylib")
import llama_cpp

GGUF = r"C:\本地模型区\models\gguf\qwen2.5-1.5b-instruct-q4_k_m.gguf"
BODY = "以下是项目背景。" + "".join(
    "第%d段：本地推理服务需要在纯 CPU 环境下稳定运行，尽量降低首字延迟。" % i for i in range(450))
PROMPT = "背景资料：" + BODY + "\n\n问题：这套服务跑在哪类硬件上？"

CASES = [
    ("默认", dict()),
    ("flash_attn", dict(flash_attn=True)),
    ("FA+q8KV", dict(flash_attn=True, type_k=8, type_v=8)),
]

for name, extra in CASES:
    try:
        llm = llama_cpp.Llama(model_path=GGUF, n_ctx=20480, n_threads=8, verbose=False, **extra)
        t = time.time(); first = None; n = 0; out = ""
        for ch in llm(PROMPT, max_tokens=32, stream=True):
            d = ch.get("choices", [{}])[0].get("delta", {})
            if "content" in d:
                if first is None:
                    first = time.time() - t
                n += 1; out += d["content"]
        dt = time.time() - t
        print(f"{name:10s} 首字 {first or 0:5.1f}s  总 {dt:5.1f}s  片段 {n:3d}  {out[:26]!r}",
              flush=True)
        del llm
    except Exception as e:
        print(f"{name:10s} 失败 {type(e).__name__}: {str(e)[:100]}", flush=True)
