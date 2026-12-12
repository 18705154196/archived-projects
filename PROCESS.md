# 归档工作台重建版 · 维护手册

## 三条独立线路
1. 本地私有快照仓库 `archived-projects\`（本目录内 git，无 remote）。
2. GitHub 私有仓库 `archived-projects-backup`（main 分支）——由主理人用 `push_to_github.ps1 -Execute` 同步。
3. 公开纯静态说明站 `skills-library\`——由 `registry.json` 渲染，不含源码/二进制/下载入口。

## 唯一数据源
`registry.json` 是 SSOT。所有页面、索引、清单由它生成，不手工改站点 HTML。
`policy.json` 是可改规则（白名单/黑名单/脱敏/门禁），改完重跑门禁。

## 常用命令（入口一律 Python，禁止建 .bat）
```
python D:\github-backup\_tools\project_ctl.py list
python D:\github-backup\_tools\project_ctl.py add --slug <标识> --source <目录或zip> --name "<名称>" --category <分类> --purpose "<中性用途>" --tech "Python 3" --dry-run
python D:\github-backup\_tools\project_ctl.py add ...（去掉 --dry-run）
python D:\github-backup\_tools\project_ctl.py manifest
python D:\github-backup\_tools\project_ctl.py render
python D:\github-backup\_tools\project_ctl.py verify
python D:\github-backup\_tools\project_ctl.py publish
```

## 发布流程（主理人）
1. `verify` 必须 IS_PASS: YES。
2. `git -C archived-projects add -A && commit`（本地，不 push）。
3. `python _tools\project_ctl.py render` 重建站点。
4. 主理人执行 `push_to_github.ps1 -Execute` 同步私有仓库（需 PAT）。
5. 主理人用 WorkBuddy sites 能力重发 `skills-library\`。

## 红线
- 凭据不入库：PAT/账号/口令/令牌/cookie/私钥不写任何仓库文件、文档、提交信息。
- 公开站不托管文件：无源码/二进制/压缩包/下载入口/外链。
- 不创建 .bat；不用 rm -rf / shutil.rmtree；不做全量 build --clean。
- 不做网络推送（除主理人显式执行）。
- slug 已存在时 add 拒绝覆盖（refresh 未实现）。
