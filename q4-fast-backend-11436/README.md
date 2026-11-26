# 本地模型服务 11436（Q4 快后端）

- 分类：工具
- 用途：llama.cpp Q4 量化在 CPU 上提供高速 OpenAI 兼容对话接口，含网页界面、统一日志、离线语音与静默启停
- 技术栈：Python 3.12,llama-cpp-python,fastapi,uvicorn,sherpa-onnx

## 归档说明

可执行文件与运行时未公开，完整包仍在本机归档目录；本站只提供项目说明，不提供下载。

## 部署要点

- 端口 127.0.0.1:11436，OpenAI 兼容，模型别名 Qwen2.5-1.5B-Q4。
- 依赖 llama-cpp-python 0.3.19（cp312 win 轮子）装在 pylib/，运行时复用 11435 的 runtime。
- 依赖目录 pylib/、wheels/ 与模型 GGUF 均未随归档发布。
- 关键坑：cwd 里有坏 ggml.dll 会被优先加载，serve_q4.py 启动时 os.chdir 到 C:/ 规避。
- start.vbs / stop.vbs 为静默启停（WinHttp 探活），start.bat 为前台日志版（红线不入库）。
- 控制台英文刷屏已重定向到 q4_native.log；网页右上角有日志面板与停止服务。

## 语音层

- 与 11435 共用 `LocalChat\voice.py`（同一套识别 + MeloTTS + ZipVoice 克隆）。
- 本服务只多暴露三个路由：`/api/voice`、`/api/voices`、`/api/asr`、`/api/tts`。
- 实测：克隆音色 RTF 0.28~0.50，识别 7 秒音频约 70ms。

