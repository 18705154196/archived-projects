# 门禁与脱敏边界

## 敏感扫描（verify [1]）
- 硬命中必须为 0：带账号语义的 9~11 位数字串、令牌前缀长串、私钥头、真实值赋值、rpc-secret 值。
- 通用字段名（token/password/secret 等）仅统计、不判失败——变量名/注解/格式串/环境变量读取属正常。
- 疑似密码本启发式：500+ 行、80% 短行且每行 <=40 字符、无代码标记。

## 三方一致（verify [2]）
`git ls-files` / 磁盘（排除 .git）/ MANIFEST.csv 数据行，路径集合与数量严格相等，
逐行字节数与磁盘一致，自引用行字节数两遍收敛，UTF-8 BOM + 四列表头存在。

## 形态（verify [3]）
无二进制、无单文件 >2MB、仓库总体积 <20MB。

## 站点（verify [4]）
零外链、零 CDN/框架引用、卡片数 == index.count == 详情页数 == 注册表数、
每页含「可执行文件与运行时未公开」声明、所有链接站内相对、无 exe/zip 直链、about.html 存在。

## git（verify [5]）
工作区干净（commit 前可用 --allow-dirty）、HEAD 存在、无 remote。

## 工具快照（verify [6]）
仓库内 tools\ 的 registry.json / policy.json / project_ctl.py / push_via_api.py 与工作台主本 SHA256 一致。

## 凭据红线
PAT 只放 `_secrets\gh_pat.txt`，绝不回显、绝不打印、绝不写进任何仓库文件/文档/提交信息。
