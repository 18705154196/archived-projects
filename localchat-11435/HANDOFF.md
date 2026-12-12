# Handoff Brief（交接简报）—— LocalChat 本地模型接入 WorkBuddy

- From agent：WorkBuddy（DeepSeek-V4.1-Flash，Expert「本地大模型知识库导师」）
- To agent：任意接手的 Agent（WorkBuddy / Codex / Claude Code 均可）
- Created：2026-11-22 20:15 +08
- Workspace：`C:\本地模型区\LocalChat`
- Branch / commit：**非 git 仓库**，无版本控制；改动以文件 mtime + 本文件为准
- Task：让本机 CPU 上的 Qwen2.5-1.5B（OpenAI 兼容服务，127.0.0.1:11435）在 WorkBuddy 里被选中后能稳定回话，并摸清性能上限

## 1. 目标（Goal）
用户在 WorkBuddy 模型列表里选「本地 Qwen2.5-1.5B」后，发消息能正常收到回复；断网也能用；启动/停止靠自己双击桌面 vbs 控制（**不要开机自启**）。
验收：WorkBuddy 里本地模型发出请求 → 服务端日志出现「收到请求 / 首字 / 流式结束」→ 界面出字，且不再出现「网络连接失败」或 `502 ECONNREFUSED`。

## 2. 当前状态（Status）
- [x] 桌面静默开关（`启动本地模型(静默).vbs` / `停止本地模型(静默).vbs`）已就位，无自启
- [x] `server.py` 已加心跳、`inference_mode`、请求级日志、`max_tokens` 封顶、断连不再刷 traceback
- [x] 性能基线测出（见第 4 节读数）
- [x] **KV 前缀缓存已上线**（`LC_CACHE=1` 默认开）：同一段上下文第二轮起不再重复 prefill
- [x] **快后端（llama.cpp Q4_K_M）已跑通**，在 11436 与 11435 并存，`models.json` 已加第二个模型条目
- [ ] `models.json` 的 `maxInputTokens`（16384 → 8192）未改（WorkBuddy 侧不会截断，改了也不影响服务端）
- [ ] 用户尚未在 WorkBuddy 里实测两个后端

## 3. 关键决策与理由（Decisions）
- **不改推理后端（暂）**：用户多次强调"不要乱加"，先做最小修复；换后端需另议。
- **保持 bf16，不用 int8 动态量化**：int8 会把 Qwen 的 `lm_head` 一起量化，输出答非所问（server.py 顶部注释有记录）。
- **线程数维持 8**：实测 16 线程（SMT）prefill 从 325 tok/s 掉到 273 tok/s，8 个物理核更快。
- **心跳用空 delta 的合法 SSE 片段，不用 `: ping` 注释行**：注释行虽合规，但个别客户端解析器认不出，空 delta 兼容性最好。
- **`max_tokens` 按 `LC_MAX_TOKENS`（1024）封顶**：CPU 只有 2.5~5 tok/s，客户端就算要 4096 也别真跑十几分钟。

## 4. 读数（实测，务必以这些数字为准，别重复测）
| 项 | 数值 |
|---|---|
| 模型加载 | 0.4s |
| prefill（短上下文） | **≈339~358 tok/s** @4.4k~5.9k tok |
| prefill（长上下文，O(n²)） | **≈176 tok/s** @18.8k tok（107s） |
| **KV 缓存命中后** | 5 926 tok 缓存 + 120 tok 新增 = **0.78s**（等价 7 625 tok/s） |
| 解码 @空上下文 | 0.14s/token（≈7 tok/s） |
| 解码 @13k 上下文 | ≈0.5s/token（≈2 tok/s） |
| 解码 @18k 上下文 | ≈0.9s/token（≈1.1 tok/s） |
| WorkBuddy 实测（改前） | 6 772 tok→首字 20.8s；12 752 tok→50.4s；13 445 tok→51.4s |
| WorkBuddy 实测（改后） | 4 422 tok 三连问：27.1s / 11.0s / 15.6s；18 826 tok：107s → 7.1s |
| 心跳 | 首字前每 3s 一个空 delta 片段 |

结论：**慢的根源是上下文长度**（WorkBuddy agent 每轮重发 1.3 万+ token），
prefill 是 O(n²)，解码也随上下文线性变慢。缓存解决"重复 prefill"，但**首轮冷启动无法省**。

### 4b. 快后端（11436，llama.cpp Q4_K_M）实测
| 项 | 数值 |
|---|---|
| 冷启动 1.2 万 tok（FA off / on） | 119.9s / **77.6s** |
| 第 2、3 轮（前缀命中） | **1.5s / 3.3s** |
| 纯解码 | **23.6 tok/s @3k、19.3 @6k**（PyTorch bf16 只有 3.4） |
| prefill | 约 155 tok/s @12k（**比 PyTorch 的 250 慢**，所以冷启动更慢） |

**选型建议**：长会话连聊 → 11436（热轮快 10 倍）；一次性短问答 → 11435（冷启动更快）。
启动/停止：`C:\本地模型区\llama_cpp\启动快后端.vbs` / `停止快后端.vbs`（手动，无自启）。

## 5. 相关文件（绝对路径）
- `C:\本地模型区\LocalChat\server.py` —— 主服务（HTTP + SSE + 联网预处理），改这里
- `C:\本地模型区\LocalChat\bench_wb.py` —— 端到端压测：模拟 WorkBuddy 长 system prompt 的流式请求
- `C:\本地模型区\LocalChat\ui.html` —— 网页聊天界面（右上角「停止服务」）
- `C:\本地模型区\LocalChat\webtools.py` —— 联网搜索 / aria2 下载（默认关闭，开关存 `net.json`）
- `C:\本地模型区\LocalChat\start-silent.vbs` / `stop-silent.vbs` —— 桌面静默开关本体
- `C:\本地模型区\LocalChat\server.log` —— 运行日志（`--log` 写入，含每次请求的输入 tok / 首字 / tok/s）
- `%USERPROFILE%\.workbuddy\models.json` —— WorkBuddy 的本地模型声明（url / maxInputTokens / maxOutputTokens）
- `C:\本地模型区\models\Qwen2.5-1.5B-Instruct` —— 权重目录（config: 28 层 / hidden 1536 / GQA 12:2 / 32768 位置）

## 6. 环境与工具（Environment）
- 运行时：`C:\本地模型区\LocalChat\runtime\python.exe`（便携 isolated，`sys.path` 不含脚本目录，server.py 已自行 insert）
- 版本：Python 3.13 / torch 2.9.1+cpu / transformers 4.49.0
- 硬件：R7 9700X 8C16T / 单条 DDR5-4800 16GB / 核显
- 环境变量（只写名字）：`LC_MODEL` `LC_THREADS` `LC_MAX_TOKENS` `LC_CTX` `LC_QUANT` `LC_PORT` `LC_OPEN` `LC_TOOLS`
- 常用命令：
  - 启动（带日志）：`cd C:\本地模型区\LocalChat && .\runtime\python.exe -u server.py --no-ui --log server.log`
  - 健康检查：`curl http://127.0.0.1:11435/health`
  - 压测：`.\runtime\python.exe -u bench_wb.py`
  - 看日志：`tail -20 server.log`

## 7. 阻塞项与待解问题（Blockers）
- **[已解决] 下载**：用户手动重启 `GitHub稳定加速`（`1-启用加速.cmd`）后，gh-proxy.com 恢复可用；
  `aria2c -x16 -s16` 经 gh-proxy 下 GitHub release 稳定（4.5 MB / 9 秒）。**单线程 curl 仍会被限到 13 KB/s，别用。**
- **[绕过] llama.cpp b12359 的 exe 包在本机段错误**：`llama-server.exe`（9.7 KB 的 impl-dll 启动器）
  一启动就崩，无输出/无端口/无 WER；ASCII 路径、只留基础 CPU dll、独立控制台都试过。
  **改走 llama-cpp-python 轮子已成功**，不要再在 exe 上浪费时间，除非换更旧的单文件版本。
  那个坏包还留在 `C:\本地模型区\llama_cpp\`（`llama*.exe/dll`），**它的 `ggml.dll` 会污染 cwd**，
  所以 `serve_q4.py` 里强制 `os.chdir("C:\\")`，别删这一行。
- `OllamaSetup.exe`（`C:\软件安装包\Ollama\`，1.85 GB）带 `.aria2` 残留、7z 报 Checksum error，是**残包**，别拿来装。
- WorkBuddy 客户端的流式超时阈值未知。已用心跳覆盖 prefill 空窗期，但**单轮总时长超过 2 分钟仍可能被客户端放弃**（11436 冷启动 78s 尚在范围内）。
- 两个后端的 KV 缓存各自独立：在 11435/11436 之间来回切换会各退化成冷启动，别频繁切。
- 用户习惯"测完就清进程"，容易被误判成服务崩溃 —— 排查第一步永远先看对应端口是否在 LISTENING。
- 若用户切模型/点停止，服务端会打 `ConnectionAbortedError [WinError 10053]`，这是**正常现象**，不是服务挂了。

## 8. 下一步提示词（Next-step prompt，可直接粘给目标 Agent）
> 接手 `C:\本地模型区\LocalChat`。先读 `SESSION.md` 与 `HANDOFF.md`。
> 现状：`server.py` 已有 KV 前缀缓存（`PCACHE`/`match_cache`/`decode_loop`，`LC_CACHE=0` 可关）与 3 秒心跳；
> 同一段上下文第二轮起 prefill 几乎为 0（18.8k tok 从 107s → 7.1s），但**首轮冷启动仍是 50~107s**，
> 解码随上下文线性变慢（13k 约 0.5s/token）。
> 任务：①确认 11435 在监听（不在就双击桌面「启动本地模型」）；②让用户先在 WorkBuddy 里连问两轮，
> 读 `server.log` 里是否出现 `↳ KV 缓存命中`，报出真实 tok 数与耗时；③如果用户仍嫌慢，走"换量化后端"这条路：
> `C:\本地模型区\models\gguf\qwen2.5-1.5b-instruct-q4_k_m.gguf` 已下好，只差 llama.cpp 的 Windows CPU 包
> （`llama-b12359-bin-win-cpu-x64.zip`，约 30MB，GitHub CDN 当前不通，见第 7 节绕路方案），
> 拿到后起在 **11436** 与原服务并存、用 `-c 16384 --jinja -t 8` 压测，通过再改 `models.json` 的 url，**不要覆盖原服务**。
> 约束：不要开机自启；不要擅自改 bf16/int8 策略；改前先备份 `server.py`。

## 9. 完成定义（Definition of done）
- WorkBuddy 里选中本地模型 → 发一句话 → 60s 内开始出字、2 分钟内出完整回复，界面无「网络连接失败」。
- `server.log` 能完整记录该次请求的输入 token 数、首字时间、解码速度。
- 断网状态下仍能对话（联网开关关闭时 `prepare_net` 直接 return，不碰网络）。

## 9. 双后端现状（2026-11-22 22:00）

| | 11435 LocalChat | 11436 Q4 快后端 |
|---|---|---|
| 后端 | PyTorch bf16 + 自写 KV 前缀缓存 | llama.cpp Q4_K_M (llama-cpp-python 0.3.19) |
| 目录 | `C:\本地模型区\LocalChat` | `C:\本地模型区\llama_cpp` |
| 启动 | 桌面「本地模型服务 11435」/ `start.bat` | 桌面「本地模型服务 11436」/ `start.bat` |
| 停止 | 桌面「停止本地模型服务 11435」/ `stop.bat` | 桌面「停止本地模型服务 11436」/ `stop.bat` |
| 12k 冷启动 | ≈50s | ≈78s（FA on） |
| 热轮（前缀命中） | 11~15s | **1.5s** |
| 纯解码 | 3.4 tok/s | **23.6 tok/s** |
| 上下文 | LC_CTX=32768 | n_ctx=24576 |
| 模型 id | `Qwen2.5-1.5B-Instruct` | `Qwen2.5-1.5B-Q4` |

客户端接入
- WorkBuddy：`~/.workbuddy/models.json` 两条，id 与上面一致。
- DSH：`~/.dsh/profiles/desktop/cordis.patch.yml` 的 `dsh-local-ai` backends 两条（`localchat` / `localchat-q4`）。
- 两个后端可同时跑，互不抢占；Q4 更吃内存但解码快 7 倍，适合多轮；11435 冷启动更快，适合一次性提问。
