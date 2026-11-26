# 本地模型服务 11435（LocalChat）

- 分类：工具
- 用途：纯 CPU 上跑 Qwen2.5 本地对话服务，OpenAI 兼容接口，带网页界面、联网开关与离线语音（识别/朗读/零样本克隆）
- 技术栈：Python 3.12,torch,transformers,http.server,sherpa-onnx

## 归档说明

可执行文件与运行时未公开，完整包仍在本机归档目录；本站只提供项目说明，不提供下载。

## 部署要点

- 端口 127.0.0.1:11435，OpenAI 兼容（`/v1/models`、`/v1/chat/completions`）。
- 模型：Qwen2.5-1.5B-Instruct（bf16，CPU 约 6~16 tok/s）。
- 独立运行时 runtime/ 与模型权重未随归档发布，需自备 Python 3.12 + torch/transformers。
- 依赖版本敏感：numpy==1.26.4 + torch 2.9.1+cpu；numpy 2.x 会触发 WinError 1114。
- 桌面开关指向 start.vbs / stop.vbs（静默）；start.bat 为前台日志版（红线不入库）。
- 网页右上角可看实时日志（GET /api/log）与停止服务（POST /api/shutdown）。

## 语音层（voice.py）

| 能力 | 模型 | 实测 |
|---|---|---|
| 识别 | SenseVoice int8（中英日韩粤 auto） | 7 秒音频约 70ms |
| 合成 A | MeloTTS zh_en int8 | RTF 1.00（兜底） |
| 合成 B | ZipVoice distill int8 + vocos_24k | RTF 0.28~0.50（默认） |

- 接口：`GET /api/voices`、`POST /api/tts {text,speed,voice}`、`POST /api/asr`（16k/16bit/mono WAV）。
- 默认音色 `news-f`（克隆女声）；克隆模型缺失时自动退回 melo。
- 自定义音色：`C:\本地模型区\voices\<名>.wav` + 同名 `.txt`（无 txt 时自动 ASR 补全）。
- 语种闸门：ZipVoice 只认中英音素，参考音是日/韩会被 `_check_voice()` 标为不可用，否则输出夹带外语音素。
- 模型实体在 `C:\本地模型区\models`，脚本走 ASCII 路径 `C:\modelzone`（junction）——
  kaldifst 读 .fst 用窄字符 fopen，中文路径直接打不开。

