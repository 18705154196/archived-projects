# tools\ —— 工作台脚本的快照

本目录是**工作台脚本的自包含副本**，目的是让后来人只 clone 这个私有仓库也能直接跑整套工具链（`list` / `render` / `verify` / `manifest` / `publish`）。

| 文件 | 来源 | 作用 |
|------|------|------|
| `project_ctl.py` | 工作台 `D:\github-backup\_tools\project_ctl.py` | 核心 CLI；注册表驱动的增量接入、站点渲染、发布门禁 |
| `policy.json` | 工作台 `D:\github-backup\policy.json` | 可改规则（白名单 / 脱敏 / 门禁 / 分类） |
| `registry.json` | 工作台 `D:\github-backup\registry.json` | 唯一数据源（SSOT）的快照，含全部条目完整字段 |
| `push_via_api.py` | 工作台 `D:\github-backup\_tools\push_via_api.py` | git 隧道不稳时的 Git Data API 兜底通道（由同步脚本调用） |

## 与工作台的关系

- **工作台在 `D:\github-backup\_tools\`**（本目录内容的原始位置）；工作台根还有 `registry.json` / `policy.json` / `push_to_github.ps1`。
- `project_ctl.py` 会按以下顺序定位配置：环境变量 `GH_WORKSPACE` 指定工作台 → 逐级向上探测同时含 `archived-projects\` 与 `skills-library\` 的目录 → 若脚本位于 `archived-projects\tools\` 下，则把工作台推断为仓库的父目录 → 最后回退到默认 `D:\github-backup`。
- 配置文件读取顺序：工作台根 → 脚本同目录（即本目录）→ 工作台 `archived-projects\tools\`。因此**只 clone 本仓库时，会直接使用本目录内的 `registry.json` / `policy.json` 快照**。
- 可用 `GH_WORKSPACE` 指向别处，例如把工作台换到另一块盘：
  `set GH_WORKSPACE=E:\my-archive` 后再运行 `python E:\my-archive\_tools\project_ctl.py list`。

## 常用命令（全部是 Python 命令，不创建任何 `.bat`）

```text
python tools\project_ctl.py list
python tools\project_ctl.py render --check
python tools\project_ctl.py render
python tools\project_ctl.py verify --allow-dirty
python tools\project_ctl.py verify
python tools\project_ctl.py manifest
python tools\project_ctl.py publish
```

## 注意

- 这些是**快照**：工作台里的版本才是主本。**真实 `add` 成功后会自动把 4 个主本同步到本目录**（输出 `TOOLS_SNAPSHOT_SYNCED=4/4`），无需人工复制；`verify` 的第 6 组会逐一比对 SHA256（输出 `TOOLS_MIRROR=4/4 一致`），任一不一致直接判 FAIL，防止后来人 clone 拿到旧注册表。
- `add`（增量接入）需要复用工作台 `_tools\build.py` 里的脱敏函数；若只 clone 了本仓库而没有工作台历史基线，请先放置工作台或用 `GH_WORKSPACE` 指向含 `_tools` 的工作台。其余子命令不依赖 `build.py`。
- 本目录内**不含任何真实凭据**：PAT 只放在工作台 `_secrets\gh_pat.txt`，从不入库。
- 完整机制说明见仓库根 `PROCESS.md`，门禁要求见 `SECURITY.md`，改动记录见 `CHANGELOG.md`。
