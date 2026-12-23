# 主理人下发的技术硬约束（架构师必读）

> 这些是已核实的环境事实与不可协商的约束，架构设计必须遵守；不要再去“评估是否可行”。

## 1. 运行环境（已实测）
- 目标：Windows 10/11 x64，离线便携。运行时复用 `D:\media-extract\python\python.exe`（3.13.14，可整目录复制）。
- 可用三方库：`Pillow 13.0.0`、`numpy 2.5.4`、`PyYAML 6.0.3`。
- **不可用**：`onnxruntime`（导入即段错误/退出码 139）、`cv2`、`flask`、`openpyxl`。
  → Web 服务用标准库 `http.server`；xlsx 输出复用 `D:\media-extract\tools\xlsxwriter_lite.py`（纯手写 OOXML，无依赖）。
- 二进制：`ffmpeg.exe` 在 `D:\media-extract\bin\`；`7z.exe` 在 `D:\qq-video-collector\napcat\7z.exe`；`adb.exe` 在 `D:\adb-tools\platform-tools\`（1.0.41）。
- 加密算法一律走 Windows CNG `bcrypt.dll` 的 ctypes 封装（AES-ECB / AES-GCM / DPAPI 走 `crypt32.dll`），**不引入 cryptography/pycryptodome**。

## 2. 可直接复用（不要重写）
- `D:\media-extract\core\`：`scanner.py`（遍历、EDR 诱饵 `!!!` 跳过、系统目录跳过）、`dedupe.py`（三级哈希）、`extract.py`（硬链接/复制/剪切三闸）、`paths.py`、`store.py`（SQLite 断点）。
- `D:\media-extract\core\delutil.py`：原生删除（kernel32，不进回收站）。
- `D:\unpack-tool\core\passwords.py`：密码本与变体（注意其已修 bug：展开前 `yield from seq`）。
- `D:\organizer\organize.py`：账号/密码/链接提取正则（只借正则与归一化逻辑，不引它的数据模型）。
- 复用方式：**复制进新项目 `vendor/` 并保留出处注释**，不跨目录 import（便携包要能整体拷走）。

## 3. 安全红线（写进代码，不可配置关闭）
- 只读采集：对源目录/手机**绝不删除、不重命名、不移动**；`move` 仅限用户显式选择且校验通过后删“已成功落盘的源文件”。
- 绝不实现手机格式化/清空/`adb shell rm`；工具只输出《格式化前检查报告》。
- 跳过盘根 `!!!` 开头文件（EDR 勒索诱饵，读写会被判为加密行为并杀进程）。
- 全程无网络：不启动任何外连请求；Web UI 仅绑定 `127.0.0.1` + 随机 token。
- 证件目录与凭证总表默认 `local-only`：不写入日志、不出现在可分享 HTML 的明文里（报告只给数量与文件名，敏感值脱敏）。

## 4. 关键实现约束
- 类型判定以**文件头魔数**为准，扩展名仅兜底；微信 `.dat`、无扩展名、伪装后缀都必须能认。
- 压缩包：**原包只读**（先复制/硬链到输出，绝不解压到原目录）；列表用 `7z l -slt`；解压到 `工作区/temp/<任务id>`，收录后清理；必须防 Zip Slip（路径规范化 + 拒绝 `..`）、防炸弹（条目数、总解压体积、单文件上限、压缩比阈值）。
- 分卷：目录名 `001`、`002`…，每卷文件数固定；跨卷分配必须在扫描阶段一次算好，保证可续跑（续跑按 manifest 计数）。
- 去重键：`(size, head64k+tail64k hash)` 预筛 → `sha256` 确认；SQLite 存 `(size, sha256, path, category, volume, state)`。
- 断点：任何中断后重跑不得产生重复副本，不得重解已成功的压缩包（以包 sha256 为键）。
- 文件名：保留原名；重名 `name (2).ext`；文件名非法字符清洗；超长路径用 `\\?\` 前缀。
- 日志：`logs/` 下按天滚动，单文件 5MB；控制台输出中文不乱码（源文件 UTF-8，cmd 用 GBK 壳）。

## 5. 交付形态
- `启动.cmd`（GBK 无 BOM、CRLF）→ 启动 Web UI 并开浏览器；`cli.py` 提供 `scan/dry-run/run/verify/decrypt/creds/report` 子命令。
- `使用说明.txt` 必须完全离线可读，含：手机开 USB 调试步骤、微信 key 怎么填、格式化前必须核对哪三项。
- 自检：`selftest.py` 一键跑全部单元测试，退出码 0 才算过。
