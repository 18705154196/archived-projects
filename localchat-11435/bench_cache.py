# -*- coding: utf-8 -*-
"""验证 KV 前缀复用能否消掉长 prompt 的重复 prefill 开销。"""
import os, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import torch
from transformers import AutoModelForCausalLM, AutoTokenizer

MODEL_DIR = r"C:\本地模型区\models\Qwen2.5-1.5B-Instruct"
THREADS = 8
torch.set_num_threads(THREADS)

tok = AutoTokenizer.from_pretrained(MODEL_DIR)
model = AutoModelForCausalLM.from_pretrained(MODEL_DIR, torch_dtype=torch.bfloat16,
                                             low_cpu_mem_usage=True)
model.eval()
model.config.use_sliding_window = False
model.config.sliding_window = None

# 造一个 ~13k token 的"系统提示词 + 对话"
filler = "这是一个用于压测的长文档段落，内容重复但 token 各不相同：" + \
         "".join(f"第{i}条：本地模型需要快速处理长提示词。" for i in range(400))
msgs = [{"role": "system", "content": filler}]
msgs.append({"role": "user", "content": "现在几点了？"})
prompt = tok.apply_chat_template(msgs, add_generation_prompt=True, tokenize=False)
ids = tok(prompt, return_tensors="pt").input_ids
print(f"prompt tokens = {ids.shape[-1]}", flush=True)

def prefill(ids, past=None):
    t0 = time.time()
    with torch.inference_mode():
        out = model(input_ids=ids, past_key_values=past, use_cache=True)
    return time.time() - t0, out

dt, out = prefill(ids)
n = ids.shape[-1]
print(f"[冷] prefill {n} tok  {dt:.1f}s  {n/dt:.0f} tok/s", flush=True)

pkv = out.past_key_values
# 模拟第二轮：上下文多了 ~120 token
ids2 = torch.cat([ids, torch.tensor([[100, 200, 300] * 40])], dim=-1)
new = ids2[:, n:]
dt2, out2 = prefill(new, pkv)
print(f"[热] 复用 {n} tok 缓存, 只算 {new.shape[-1]} tok  {dt2:.2f}s  "
      f"{new.shape[-1]/max(dt2,1e-6):.0f} tok/s  (相当于整段 {n/dt2:.0f} tok/s)", flush=True)

# 解码速度（含 KV 复用）
t0 = time.time()
with torch.inference_mode():
    o = model(input_ids=torch.tensor([[100]]), past_key_values=out2.past_key_values,
              use_cache=True)
print(f"单 token 前向 {(time.time()-t0)*1000:.0f} ms  ≈ {1/max(time.time()-t0,1e-6):.1f} tok/s", flush=True)
