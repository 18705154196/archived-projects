# -*- coding: utf-8 -*-
"""对比 sdpa 后端：CPU 上长 prompt 的 prefill 谁更快。"""
import os, sys, time
import torch
from transformers import AutoModelForCausalLM, AutoTokenizer

MODEL_DIR = r"C:\本地模型区\models\Qwen2.5-1.5B-Instruct"
torch.set_num_threads(8)
tok = AutoTokenizer.from_pretrained(MODEL_DIR)
model = AutoModelForCausalLM.from_pretrained(MODEL_DIR, torch_dtype=torch.bfloat16,
                                             low_cpu_mem_usage=True)
model.eval()
model.config.use_sliding_window = False
model.config.sliding_window = None

filler = "".join(f"第{i}条：本地模型需要快速处理长提示词。" for i in range(300))
msgs = [{"role": "system", "content": filler}, {"role": "user", "content": "你好"}]
ids = tok(tok.apply_chat_template(msgs, add_generation_prompt=True, tokenize=False),
          return_tensors="pt").input_ids
n = ids.shape[-1]
print("tokens", n, flush=True)

from torch.nn.attention import sdpa_kernel, SDPBackend
for name, be in [("默认(math)", None), ("FLASH", SDPBackend.FLASH_ATTENTION),
                 ("EFFICIENT", SDPBackend.EFFICIENT_ATTENTION)]:
    try:
        t0 = time.time()
        if be is None:
            with torch.inference_mode():
                model(input_ids=ids, use_cache=False)
        else:
            with torch.inference_mode(), sdpa_kernel(be):
                model(input_ids=ids, use_cache=False)
        dt = time.time() - t0
        print(f"{name:12s} {dt:6.2f}s  {n/dt:6.0f} tok/s", flush=True)
    except Exception as e:
        print(f"{name:12s} 不可用: {type(e).__name__}: {str(e)[:120]}", flush=True)

# 单 token 解码速度
for label, dt_, kw in [("bf16", torch.bfloat16, {})]:
    t0 = time.time()
    with torch.inference_mode():
        model(input_ids=torch.tensor([[100]]))
    print(f"单 token {label}: {(time.time()-t0)*1000:.0f} ms", flush=True)
