# 视频整理工具 v1.0 - 源码版运行说明

## 环境要求
- **Python 3.10+** (推荐 3.11/3.12)
- Windows (脚本使用 Windows 路径和回收站 API)

## 安装依赖
```bash
pip install -r requirements.txt
```

依赖列表：
- `opencv-python>=4.8.0` - 视频解码、帧分析
- `numpy>=1.24.0` - 数值计算
- `imageio-ffmpeg>=0.4.9` - ffmpeg 封装（用于 extract_frames.py 抽帧）

> 本项目**不需要 psutil**。psutil 属于「图片分类整理器」（那里有 `gui/runner.py`
> 的 `auto_config()` 用它探测物理核数与可用内存）。本目录没有 `runner.py`，
> 并发/线程策略是写死在 `video_organizer.py` 与 `classify_folders.py` 里的。

## 目录结构
```
视频整理工具_v1.0/
├── video_organizer.py      # 主程序：交互式菜单，支持整理、还原、抽帧、状态查看
├── classify_folders.py     # 文件夹级分类（按盘符运行，可单独调用）
├── extract_frames.py       # 抽帧工具（供人工看图判定用）
├── restore_drive.py        # 还原脚本（把 视频整理 目录下的文件搬回原位）
├── 一键视频整理.bat        # 双击启动（优先用 runtime/python，缺失则回退系统 python）
├── requirements.txt        # 依赖声明（本文件同级）
├── runtime/                # 打包版专用：内嵌 Python 环境（源码版不需要）
│   └── python/
│       └── python.exe
├── 一键整理使用说明.md
├── 视频整理说明.md
├── README_源码运行说明.md  # 本文件
└── README_归档说明.md
```

## 运行方式

### 1. 交互式主菜单（推荐新手）
```bash
python video_organizer.py
```
菜单选项（以下为 `video_organizer.py` 中 `MENU` 常量的原样输出，注意 `5`/`6` 排在 `8`/`9` 之后）：

```
  === 单盘操作 ===
  [1] 扫描预览      —— 只看方案, 不移动任何文件 (安全, 建议先跑这个)
  [2] 执行归档      —— 按四类打码/初筛无码/无法判定/损坏 整理(需确认)
  [3] 处理损坏文件  —— 移到回收站或永久删除(需两次确认)
  [4] 还原归档      —— 撤销整理, 把文件移回原位(需确认)
  [7] 查看整理状态  —— 看某个盘整理成什么样了

  === 全盘/自动化 ===
  [8] 全盘扫描预览  —— 扫描所有盘, 只出方案不移动
  [9] 夜间自动整理  —— 全盘自动归档 + 损坏文件移回收站(挂机用)

  === 工具 ===
  [5] 人工看图      —— 抽帧后由我帮你判打码/无码
  [6] 查看规则      —— 查看当前所有生效的分类规则

  [0] 退出
```

要点：`1` 是**只出方案、不移动**；真正搬运文件的是 `2`（四类一起整理）；`5` 只做抽帧辅助人工判定，不参与自动分类。

### 2. 命令行直接跑分类（适合自动化/批处理）
```bash
# 仅预览方案（dry-run）
python classify_folders.py --drive F

# 实际执行移动
python classify_folders.py --drive F --apply

# 指定目标目录
python classify_folders.py --drive F --apply --dest "F:\我的视频整理"
```

### 3. 抽帧供人工判定
```bash
# 单个视频
python extract_frames.py --video "F:\xxx.mp4"

# 从分类方案 CSV 批量抽"无法判定"类
python extract_frames.py --from-plan folder_plan_F.csv

# 自定义列表
python extract_frames.py --list my_videos.txt
```

### 4. 还原已归档文件
```bash
python restore_drive.py F
# 或多盘一次还原
python restore_drive.py D E F
```

## 关键配置说明

### classify_folders.py 中的业务规则
文件顶部定义了三类规则，按优先级从高到低：

1. **EXCLUDES** - 排除目录（软件/系统/非影视），完全不处理
2. **OVERRIDES** - 强制分类（如"迅雷下载" → "打码"）
3. **MANUAL** - 人工复核结论（按路径子串匹配，优先级最高）

另有两条兜底清单：
- **MANUAL_BY_FILENAME** - 按文件名兜底匹配（用于路径已变动、无法按路径命中的历史结论）
- **BROKEN** - 结构性损坏视频清单（无需再抽帧判断，直接归入"损坏"）

> ⚠️ 注意：MANUAL / MANUAL_BY_FILENAME 包含上百条具体文件记录，属于个人历史数据。
> 如需复用代码，请清空 MANUAL / MANUAL_BY_FILENAME / BROKEN 列表，
> 或迁移到外部配置文件（CSV/JSON）。

### 路径基准
`classify_folders.py` 的 `BASE` 取脚本所在目录（第 31 行）：

```python
BASE = os.path.dirname(os.path.abspath(__file__))
```

因此可在任意目录运行，无硬编码路径，也不依赖安装位置。

## 常见问题

| 现象 | 排查 |
|------|------|
| `ModuleNotFoundError: cv2` | `pip install opencv-python` |
| `ModuleNotFoundError: imageio_ffmpeg` | `pip install imageio-ffmpeg` |
| 抽帧失败 / ffmpeg 不可用 | 确认 `imageio-ffmpeg` 已安装，它会自动下载 ffmpeg 二进制 |
| 权限错误（无法移动/删除） | 以管理员身份运行 PowerShell/命令提示符 |
| 中文乱码 | **不要**给 `.bat` 加 `chcp 65001`。`.bat` 按归档约定保持 GBK 无 BOM 且不写 `chcp`；控制台代码页由 `video_organizer.py` 启动时自设。乱码请查 Python 侧输出编码，不要在批处理里改代码页 |

### 编码与中文显示

- **`.bat` 侧**：按归档约定为 GBK 无 BOM、CRLF，且**不含 `chcp`**（见提交 `de19a80` 修的就是这个）。给 `.bat` 加 `chcp 65001` 会把批处理里按 GBK 存放的中文改成按 UTF-8 解释，反而乱码；不要再加回去。
- **Python 侧**：`video_organizer.py` 在 Windows 下启动时会自设代码页，源码第 31–36 行：

  ```python
  # Windows 控制台中文输出
  if os.name == "nt":
      try:
          os.system("chcp 65001 >nul")
      except Exception:
          pass
  ```

  所以「控制台用 UTF-8」是由 Python 进程自己保证的，不依赖 `.bat`。
- 真出现乱码时，排查方向是 Python 的输出编码（重定向到文件时用的是 `open(..., encoding="utf-8")`，脚本内 CSV 一律 `utf-8-sig`），而不是去改批处理的代码页。

## 打包版 vs 源码版

| 特性 | 打包版 (dist/一键视频整理.bat) | 源码版 (本目录) |
|------|--------------------------------|-----------------|
| Python 环境 | 内嵌 `runtime/python/` | 需系统安装 Python |
| 依赖管理 | 打包时冻结 | `pip install -r requirements.txt` |
| 启动方式 | 双击 `.bat` | `python video_organizer.py` |
| 适用场景 | 分发给无 Python 环境的机器 | 开发、调试、二次开发 |

> `.bat` 会优先使用 `runtime\python\python.exe`；若该目录缺失，会自动回退到系统 `python`。

## 输出产物

分类产物默认落在 `<盘符>:\视频整理\`（`classify_folders.py --dest` 可改根目录），目录名取自源码常量 `CATS = ("打码", "初筛无码", "无法判定", "损坏")`：

- `<盘符>:\视频整理\打码\` - 判定为打码的视频/文件夹
- `<盘符>:\视频整理\初筛无码\` - 判定为无码的视频/文件夹
- `<盘符>:\视频整理\无法判定\` - 无法自动判定，需人工看图
- `<盘符>:\视频整理\损坏\` - 结构性损坏的视频

脚本另在**脚本所在目录**（`BASE`）写出三类中间/记录文件，可用于核对与回滚：

- `scan_<盘符>.csv` - 全盘扫描缓存（`video_organizer.py` / `classify_folders.py` 均用），下次运行复用，大幅提速
- `folder_plan_<盘符>.csv` - 分类方案明细表（`folder_plan_F.csv` 这种命名），列含 `Src` / `Category` / `DestPath` 等，可直接喂给 `extract_frames.py --from-plan`
- `plan_<盘符>.txt` - 夜间自动整理（菜单 `9`）时写出的方案摘要，每项两行：`[类别] 类型 源路径` 和 `  -> 目标路径`

## 安全设计
- **Dry-run 优先**：默认只出方案不移动，需显式 `--apply` 或菜单确认
- **双重确认删除**：清理损坏文件需「菜单选择 + 键入确认词」
- **回收站支持**：默认移到回收站（可恢复），非 Shift+Delete
- **同盘移动可逆**：移动是 `shutil.move`，同分区下可瞬间还原
- **幂等性**：已整理目录会被跳过，可反复运行
