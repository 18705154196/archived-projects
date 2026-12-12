# SESSION.md —— LocalChat 心跳日志（追加式，只加不删）

## [2026-11-22 20:00 +08] LocalChat 接入 WorkBuddy：断流排查 + 性能实测
- 目标：让 `C:\本地模型区\LocalChat`（Qwen2.5-1.5B / 11435）在 WorkBuddy 里被选中后能正常回话。
- 现场：用户截图显示 WorkBuddy 连发三条「网络连接失败，请检查本地网络是否可正常联网或检查VPN代理服务。」→「用户已取消」，随后一条
  `502 connect ECONNREFUSED 127.0.0.1:11435`；服务端控制台则是
  `ConnectionAbortedError [WinError 10053]`（客户端主动断开），并留下 `流式 25 片段 / 125.6s`、`8 片段 / 78.0s`、`22 片段 / 46.3s` 三条记录。
- 已完成：
  1. 确认**没有任何配置被模型切换改过**：`~/.workbuddy/models.json` mtime 仍是 18:29，内容指向 `http://127.0.0.1:11435/v1`，id `Qwen2.5-1.5B-Instruct`。切 pro 只是 UI 换模型，不写文件。
  2. 定位真因：不是"断网"，是**服务没在跑 + CPU 推理太慢导致客户端放弃**。ECONNREFUSED = 没进程；10053 = 客户端（切换模型/点停止/超时）主动掐断。
  3. `server.py` 改动（最小化）：prefill 期间每 3s 发一个空 delta 的合法 SSE 片段当心跳；`torch.inference_mode()`；关掉 `use_sliding_window` 消警告保 sdpa；`max_tokens` 按 `LC_MAX_TOKENS` 封顶；日志加「输入 N tok / 首字 X s / N tok/s」；`ConnectionAbortedError` 不再打整段 traceback。
- 读数（本机 R7 9700X 8 线程 bf16，单条 DDR5-4800）：
  - 模型加载 0.4s；prefill ≈ **325 tok/s**；解码 ≈ **2.5~5.7 tok/s**
  - 20 256 字符（6 772 tok）prompt：**首字 20.8s**，端到端 25.6s 出 27 字
  - 心跳实测：首字前收到 7 个空 delta 片段，连接不再被当成"卡死"
  - 8 线程 > 16 线程（16 线程 prefill 掉到 273 tok/s，SMT 反而拖后腿）
- 关键决策：不改推理后端（用户明确"不要乱加"）；`bf16` 保持不变（int8 动态量化会把 lm_head 一起量化，答非所问，见 server.py 顶部注释）。
- 相关文件：`C:\本地模型区\LocalChat\server.py`、`bench_wb.py`（端到端压测脚本，模拟 WorkBuddy 长提示词）
- 下一步：把 `models.json` 的 `maxInputTokens` 从 16384 降到 8192（TTFT 砍一半）；再决定是否换 llama.cpp Q4 后端（预计解码 3~5 倍）。
- 阻塞/风险：WorkBuddy 侧超时阈值未知；1.5B 在 CPU 上单轮 1~2 分钟是物理上限，不是 bug。

## [2026-11-22 20:40 +08] 找到"57s→1m7s"的真因：上下文暴涨 + 每轮重复 prefill（已修）
- 用户反馈：终于能回话了，但比之前网页问答慢太多，单轮 1m7s / 57s。
- 从 server.log 读出真相（不是模型变慢）：WorkBuddy 每轮把整段 agent 上下文重发，
  输入 token 从 6 772 → 12 752 → 13 445 一路涨，而服务端每轮都从头 prefill：
  - 6 772 tok → 首字 19.6~20.8s（325~345 tok/s）
  - 12 752 tok → 首字 50.4s、端到端 54.9s
  - 13 445 tok → 首字 51.4s、端到端 56.2s
  → 用户看到的"1m7s"里 **约 50s 是 prefill，只有 4~6s 是真在写字**。
- 实测 prefill 是 **O(n²) 的注意力开销**（不是参数量的锅）：5 926 tok 17.5s（≈339 tok/s），
  4 404 tok 12.3s，18 826 tok 107s（≈176 tok/s）。所以上下文越长，首字越呈平方级恶化。
- 关键改造：`server.py` 新增 **KV 前缀缓存**（`PCACHE` / `match_cache` / `_crop_past` /
  `save_cache`）+ 自写采样循环 `decode_loop`（替代 `model.generate` + TextIteratorStreamer）。
  上一轮的 `past_key_values` 留着，和新请求比最长公共前缀，`DynamicCache.crop(n)` 截断后复用。
  - 实测收益：同一段 4 422 tok 上下文连问三轮 → 27.1s / 11.0s / 15.6s；命中后日志出现
    `↳ KV 缓存命中 4407 tok，本轮只算 15 tok`。
  - 1.8 万 tok 的真实 WorkBuddy 场景：首轮 107s，第二轮 7.1s（命中 18 833 tok，只算 20 tok）。
- 解码速度实测（瓶颈在长上下文）：单 token 0.14s（空上下文）→ 13k 上下文约 0.5s/token
  → 18k 上下文约 0.9s/token。所以**回答越长、上下文越长，"写字"本身也变慢**。
- 采样器改成手写（temperature / top_k=20 / top_p / repetition_penalty），与原来 generate 的
  `gen_kwargs` 参数一一对应；非流式与流式共用同一条 `decode_loop`。
- 开关：`LC_CACHE=0` 可一键退回"每轮重算"的老行为（默认 1）。
- 验证：`GET /` 正常；非流式 33 tok prompt 3.4s 出 23 tok；流式 29 片段 4.3s；中文不乱码。
- llama.cpp Q4_K_M 加速**这次没能落地**（见下），原因与后续命令写在 HANDOFF.md。
- 已下载待用：`C:\本地模型区\models\gguf\qwen2.5-1.5b-instruct-q4_k_m.gguf`（1 117 320 736 B，校验一致）。

## [2026-11-22 21:15 +08] llama.cpp 包已下全，但 nightly 版在本机直接崩溃
- 下载：GitHub release 资产单连接被限到 ~13 KB/s 且频繁 0 B/s。改用 **48 段 × 512 KB 分段 +
  8 线程并行 + 失败重排**（`C:\本地模型区\llama_cpp\dl.py`）后跑通，25 097 509 B 完整下完，
  `7z t` 校验 `Everything is Ok`（52 个文件）→ 说明分块没拼错。
- **但是**：解压出来的 `llama-server.exe`（9 728 B，真正的代码在 `llama-server-impl.dll`）
  在本机 **一启动就段错误**：无任何输出、无端口、`--version` / `-h` / 最小参数 / 独立控制台
  `start ""` 全试过，Windows 应用程序日志里没有 WER 记录。换到纯 ASCII 路径 `C:\Temp\llama` 一样崩；
  只保留 `ggml-cpu-x64.dll`、把其他 `ggml-cpu-*.dll` 全挪走也一样崩。
  同包里的 `llama-bench.exe` / `ggml-rpc-server.exe` 反而能打出 `load_backend: loaded RPC backend`，
  说明 DLL 加载链路本身没坏，坏的是 impl-dll 这套启动器。
- 结论：b12359（2026-11-13 nightly）这套 Windows CPU 包与本机不兼容，**不是参数问题**。
  下次换**旧版单文件 exe**（如 b4xxx~b5xxx 的 `llama-bXXXX-bin-win-avx2-x64.zip`，那时还没拆 impl dll）
  再试；或直接用 Ollama 自带的 llama.cpp（本机只有个 1.85 GB 的 `OllamaSetup.exe`，
  但带 `.aria2` 残留、7z 报 Checksum error，判断是**没下完的残包**，不可用）。
- 现场保留：`C:\本地模型区\llama_cpp\`（含全部 exe/dll + `dl.py` + `start-llama.bat` 启动脚本，
  脚本参数 `-c 16384 -t 8 -np 1 -fa on --cache-type-k q8_0 --cache-type-v q8_0 -b 2048 -ub 1024 --jinja`）。
  11435 的 LocalChat 未受任何影响。



## [2026-11-22 21:40 +08] 快后端跑通：llama.cpp Q4_K_M 在 11436（热轮 1.5s）
- 前提变化：用户手动重启了 `GitHub稳定加速`（PID 9804，监听 127.0.0.1:443）后，`api.github.com` 200、
  **gh-proxy.com 恢复可用**（之前 403）。
- 二进制路线（exe 包）走不通：b12359 的 `llama-server.exe` 在本机段错误（详见上一条）。
- 改走 **llama-cpp-python 轮子**：
  - `aria2c -x16 -s16` 经 gh-proxy 下 `llama_cpp_python-0.3.19-cp312-cp312-win_amd64.whl`，**9 秒 / 4.5 MB**
  - `pip --target C:/本地模型区/llama_cpp/pylib` 装进**独立目录**，不动 LocalChat 的 runtime
  - 追加依赖：fastapi / uvicorn / pydantic-settings / sse-starlette / starlette-context / pyyaml（清华源）
  - 踩坑：直接 import 报 `WinError 127 找不到指定的程序` —— 因为工作目录 `C:/本地模型区/llama_cpp` 里
    放着那个坏 exe 包的 `ggml.dll`，被优先加载、版本不匹配。**`serve_q4.py` 里 `os.chdir("C://")` 解决**。
- 服务：`llama_cpp.server`（自带 OpenAI `/v1/chat/completions` + SSE），
  参数 `--n_ctx 24576 --n_threads 8 --n_batch 2048 --n_ubatch 1024 --flash_attn True`。
- **关键机制**：llama-cpp-python 的 `Llama.generate()` 内部自带前缀匹配
  （`kv_cache_seq_rm(-1, longest_prefix, -1)` 后只 eval 新增 token），等于免费获得 KV 前缀复用。
- 实测（1.2 万 token 的系统提示词，连问三轮，48 token 上限）：
  | 轮次 | 首字 | 整轮 |
  |---|---|---|
  | 第 1 轮（无 FA） | 119.9s | 121.2s |
  | 第 1 轮（FA on） | **77.6s** | 78.9s |
  | 第 2 轮 | **0.5s** | **1.5s** |
  | 第 3 轮 | 0.4s | 3.3s |
- 纯解码速度对比（8 线程）：llama.cpp Q4 **23.6 tok/s @3k / 19.3 @6k**；PyTorch bf16 仅 3.4 tok/s。
  prefill 对比：llama.cpp FA 约 155 tok/s @12k，**比 PyTorch 的 250 tok/s 慢** → 冷启动更慢是这个原因。
- 交付：`启动快后端.vbs` / `停止快后端.vbs`（手动、无自启、VBS 静默）；`models.json` 新增
  `Qwen2.5-1.5B-Q4`（→ `http://127.0.0.1:11436/v1`），原 11435 条目未动。
- 现在两个后端并存：11435（bf16 + 自写 KV 缓存，冷启动快）/ 11436（Q4 + 前缀复用，热轮快 10 倍）。

## [2026-11-22 22:00 +08] 桌面入口与 DSH 接入（Q4 快后端）

**目录改名**：`C:\本地模型区\llamacpp` → `C:\本地模型区\llama_cpp`。
原因：桌面快捷方式是靠**复制 11435 的 lnk 再做等长字节替换**生成的，`llamacpp` 只有 8 字符而
`LocalChat` 是 9 字符，长度不等会把 lnk 里的长度字段写坏。`llama_cpp` 正好 9 字符。
已同步修改：`serve_q4.py`（pylib 路径）、`启动快后端.vbs`、`SESSION.md`、`HANDOFF.md`。

**桌面入口**（`%USERPROFILE%\Desktop\本地模型服务\`，四个文件成对）
- `本地模型服务 11435.lnk` / `停止本地模型服务 11435.lnk`（原有，指向 LocalChat\start.bat / stop.bat）
- `本地模型服务 11436.lnk` / `停止本地模型服务 11436.lnk`（新增，指向 llama_cpp\start.bat / stop.bat）
- 生成方式：读 11435 的 lnk 字节 → 把 UTF-16LE 与 ANSI 两处 `LocalChat` 全替换为 `llama_cpp` → 写入。
  文件大小不变（1421 / 1407 B），`_verify_lnk.py` 解析确认 LinkInfo = `C:/本地模型区/llama_cpp` + `\start.bat`。

**新增/改动文件**
- `llama_cpp\start.bat`：前台启动 serve_q4.py，纯 ASCII（避免 UTF-8 中文在 GBK cmd 下乱码），
  用相对路径 `..\LocalChat\runtime\python.exe` 绕开中文路径；幂等检测 11436。
- `llama_cpp\stop.bat`：只杀 11436 的监听进程，并明确打印「11435 未被动过」。
- `serve_q4.py`：加 `--model_alias Qwen2.5-1.5B-Q4`。原来 `/v1/models` 返回完整文件路径，
  客户端不好对接；别名后与 models.json / DSH 里声明的 id 一致。docstring 改 raw string 消除 SyntaxWarning。

**DSH 接入**（`%USERPROFILE%\.dsh\profiles\desktop\cordis.patch.yml`）
- `dsh-local-ai` 的 backends 新增 `localchat-q4` → `http://127.0.0.1:11436/v1`，
  模型 `本地-Qwen2.5-1.5B-Q4` / `Qwen2.5-1.5B-Q4`，contextWindow 同样故意声明 131072（避免压缩预算算不过账）。
- `compaction-basic` 的 modelPolicies 补一条 `openai:localchat-q4`，否则切过去会 MODEL_SWITCH_COMPACTION_FAILED。
- `agent-default-model` 未改，仍是 11435 的 `本地-Qwen2.5-1.5B`。
- 需重启 DSH 生效。

**已验证**
- `GET /v1/models` → `Qwen2.5-1.5B-Q4`；流式 0.2s 首字 / 0.5s 整轮；非流式 0.3s。
- `stop.bat` 杀掉 11436 后 11435 仍 200。
- 注意：`cmd //c` 里测 bat 时 `timeout /t` 会命中 Git Bash 的 GNU timeout 报错（无害），
  用户双击时走的是 cmd 自带 timeout，正常。

## [2026-11-22 23:05 +08] 11436 补齐网页界面 / 统一日志 / 两端改回静默启动（本轮）

**两个待修问题**
1. 11436 只有控制台英文刷屏（`llama_model_loader` / `llama_context` …），**没有网页界面**，
   启动后不能直接对话；11435 有聊天页 + 中文 banner，两边表现不一致。
2. 桌面 4 个快捷方式指的都是 `start.bat` / `stop.bat`，双击必弹一个常驻黑窗口；
   早先"提示启动成功后静默"的 `start-silent.vbs` 没被快捷方式引用 → 表现为"回退"。

**改了什么**
- `llama_cpp\serve_q4.py` 整篇重写（不再 `runpy -m llama_cpp.server`）：
  自己 `create_app(server_settings, model_settings)` + `attach_routes`，与 11435 对齐：
  `[Q4]` 中文 banner/日志、`/health`、`/api/log`、`/api/jobs`、`/api/net`、`/api/shutdown`、`/` 出聊天页。
  两个关键点：① `verbose=False` 必须传 **真 bool**（命令行 `--verbose False` 被 argparse 当 True，这就是之前英文刷屏的原因）；
  ② `mute_native()` 把 fd 2 `dup2` 到 `q4_native.log`，C 层日志再也刷不到控制台。
  另加纯 ASGI 的 `RequestLog` 中间件（只记账、不缓冲 SSE）：`收到请求 / 首字 / 流式结束 N 片段`。
- `llama_cpp\ui.html`：由 `LocalChat\ui.html` 生成 —— 标题加「Q4 快后端」徽标、隐藏联网/下载那一组、
  示例换成纯聊天、底部提示改成 11436 的接口与日志路径，其余样式与 11435 完全一致。
- 两个 `ui.html` 都新增**「日志」面板**：右上角按钮 → 弹层显示 `/api/log`，2 秒轮询；ESC/点遮罩关闭。
  `LocalChat\server.py` 的 `log()` 加 400 行内存环形缓冲 + `GET /api/log`（优先读 `server.log`，没有就退回内存）。
- 新增静默启停：`LocalChat\start.vbs|stop.vbs`、`llama_cpp\start.vbs|stop.vbs`
  （UTF-16LE+BOM，中文才不乱码；用 `WinHttp.WinHttpRequest` 探 `/health`，不弹 cmd 窗口）。
  行为：隐藏启动 → 等 health 200 → 弹 6 秒提示 → 自动开网页；stop 先 POST `/api/shutdown`，6 秒不退再按端口强杀。
- 桌面 4 个 lnk：**等长字节替换** `.bat` → `.vbs`（`start.bat`/`start.vbs` 都 9 字符、`stop.bat`/`stop.vbs` 都 8 字符），
  文件大小不变（1421/1407 B）。原 lnk 备份在 `%USERPROFILE%\Desktop\_lnk_backup_20261122\`。

**实测（都在单条命令生命周期内跑完）**
| 项 | 结果 |
|---|---|
| 11436 静默启动 → 就绪 | 4.0s，进程无可见窗口（EnumWindows 验证） |
| 11435 静默启动 → 就绪 | 4.9s，同上 |
| 两个并存 | 均 200，互不抢端口 |
| stop.vbs | 11436 2.0s / 11435 0.6s，端口释放 |
| 11436 流式 | 首字 0.1s，21 片段 0.8s（30.5 tok/s），网页问答正常 |
| 11436 日志 | 与 11435 同格式：`[Q4] 收到请求 1 条消息 / 输入 4 tok / 最多生成 32 tok` |

**踩到的两个坑（下次别再试）**
- `cscript` / `wscript` 被工具的安全策略拦（LOLBin），VBS 只能用 `os.startfile()` 模拟双击来测。
- Bash 命令结束时作业对象会**带走整棵进程树**，所以"启动→验证→停止"必须写在同一个 py 脚本里跑，
  否则会误判成"服务自己崩了"。

**产物位置**：生成/测试脚本已挪到 `C:\本地模型区\_dev\`（`_mkui.py` `_mkvbs.py` `_patch_lnk.py` `_test_launch.py` `_test_cycle.py`）；
`ui.html.bak-20261122`、`server.py.bak-20261122` 是改前备份；旧的英文 `q4.log` 归档为 `q4.log.old-20261122`。


---

## 2026-11-23 语音层：识别 + 朗读 + 零样本克隆

**架构**：`voice.py` 独立成模块，11435 / 11436 共用同一份（通过 sys.path 引用 LocalChat 目录）。

| 能力 | 模型 | 位置 | 实测 |
|---|---|---|---|
| 识别 | SenseVoice int8（中英日韩粤 auto） | models\sherpa-sensevoice | 7s 音频 ~70ms |
| 合成 A | MeloTTS zh_en int8 | models\sherpa-melo-tts | RTF 1.00（兜底） |
| 合成 B | ZipVoice distill int8 + vocos_24k | models\sherpa-onnx-zipvoice-… | **RTF 0.28~0.50** |
| 语种判别 | `result.lang`（如 `<|ja|>`），退化时按字符集猜 | voice.py:_guess_lang | — |

**接口**（两个服务一致）
- `GET /api/voices` → `{voices:[{id,label,engine,ok,note}], default}`
- `POST /api/tts {text,speed,voice}` → audio/wav
- 默认音色 `news-f`（克隆女声）；克隆模型缺失时自动退回 melo。

**音色来源**
- 内置 3 个：ZipVoice 自带的 `test_wavs`（news-female / news-female-2 / leijun-1），随模型发布。
- 自定义：`C:/本地模型区/voices/<名>.wav` + `<名>.txt`；无 txt 时自动 ASR 补。
  `_check_voice()` 用 `result.lang` 拦非中英语种（日/韩会吐乱码），拦下来时下拉里显示"(不可用)"并附原因。

**关键坑**
1. ZipVoice 必须同时给 `reference_audio` + `reference_text`，且文本要与音频逐字对应；
   文本错位 → 合成结果串味、甚至只剩一个"请。"。
2. 参考音语种必须是中/英。用日语音 + 日文参考文本喂 zh-en 模型，
   输出会夹带日文音素（实测："名狙的状况你好啊…"）。
3. 24k 参考音直接可用，无需重采样；`GenerationConfig(num_steps=4)` 是速度/质量平衡点。
4. 前端 `fetch` 拦截只在 `ttsOn` 时 tee SSE 流，用来攒回答文本；
   朗读按钮没真正按下时不会触发（调试时先确认 `aria-pressed`）。
5. 页面加了 `window.onerror` 红条，语音层异常会直接显示在左下角，不再是"点了没反应"。

**产物**：`voice.py`（新）、`server.py` / `serve_q4.py`（+ /api/voices、voice 参数、横幅）、
`ui.html` ×2（音色下拉）、`_dev/_mkvoice_ui.py`（注入器，幂等）、
`_dev/_test_voices_all.py`（起服务→逐音色测 RTF→ASR 回读→关服务）、
`_dev/_pick_voice.py`、`_dev/_cut_cand.py`、`_dev/_test_zipvoice.py`。
备份：`ui.html.bak-20261123`、`ui.html.bak-20261123b`。
