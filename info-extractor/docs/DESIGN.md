# MediaHub 媒体归集台 — 系统设计（架构）

| 项 | 值 |
|---|---|
| 版本 | v1.0 |
| 作者 | 高见远（架构） |
| 上游 | `docs/PRD.md` v1.0（36 条，P0 23 条）、`docs/LEAD-CONSTRAINTS.md` |
| 原则 | 主理人约束 **优先于 PRD 的技术栈建议**（PRD 写的 FastAPI 作废） |
| 运行时 | `<运行时目录>\python\python.exe`（3.13，可整目录复制） |
| 依赖白名单 | stdlib + Pillow + numpy + PyYAML。**禁止** flask/fastapi/onnxruntime/cv2/openpyxl/cryptography |

## 0. 已拍板的五项悬置结论（本设计自此为最终口径）

| # | 结论 | 设计落点 |
|---|---|---|
| Q1 | 微信 key **只支持手工输入**（V2 账号级 16 字节 ASCII / hex / key 文件）；不提取内存、不派生 | `core/wechat.py::load_key()` 两个来源；V0/V1 不用 key 自动解，**V2 无 key → `加密待解/`** |
| Q2 | 浏览器密码库只覆盖 **DPAPI + v10**（Chrome/Edge/Brave/360/QQ 旧版）；`v20` App-Bound **不解密** | `core/creds.py`：`v20` → `E_CRED_V20`，原库只复制归档，标注「不支持」，不尝试绕过 |
| Q3 | **不内置 OCR**；证件 = 关键词/路径 + 长宽比启发式 + 预留 `ocr_hook` | `core/classify.py::IdCardJudge`；无 hook 时报告写「降级模式」 |
| Q4 | 格式化前统计取 **最严格口径**：权限拒绝/被占用/读取失败全计入「未处理」 | `core/report.py::close_equations()`，等式不闭合 **禁止**输出「可以格式化」 |
| Q5 | 分卷以**数量上限为主**，单卷体积上限**可选、默认关闭** | `config.yaml: limits.volume_size_gb: 0` |

### 0.1 已实测事实（工程师**直接复用**，不要再当待验证项）

| 事实 | 证据 | 设计落点 |
|---|---|---|
| AES 走 `bcrypt.dll` 完全可行 | `_tmp/probe_bcrypt.py` 输出 **GCM PASS / ECB PASS** | `core/win_crypto.py` **直接复用该 ctypes 封装**（`BCryptEncrypt/Decrypt` + `BCRYPT_AUTHENTICATE_MODE_INFO`）；**ECB 解密后自行做 PKCS7 去填充** |
| 7z 用 `<工具库目录>\bin\7z\7z.exe`（25.01） | 已实测在位 | 列目录必须 `7z l -slt -sccUTF-8`（缺 `-sccUTF-8` 中文名乱码）。`-slt` 输出是**空行分隔的键值块**，字段 `Path/Folder/Size/Encrypted/CRC/Method`；条目 `Path` 用**反斜杠** |
| 微信 `.dat` 三种格式已逐字节查证 | 见下表 | `core/wechat.py` **硬分流三分支**，不做猜测式回溯 |
| `adb devices` 当前无设备 | 用户尚未插机 | ADB 必须无设备时优雅提示；**纯文件夹模式能跑通全流程**（ADB 是可选增强，不是前置依赖） |

**微信 `.dat` 三分支（写进代码的明确分支，不靠探测猜）：**

| 版本 | 特征 | 处理 |
|---|---|---|
| **V0**（老版） | **无头**，整文件单字节 XOR | 用首字节与 JPEG/PNG/GIF/WEBP 魔数反推 key，再用后续 2–3 字节验证；通过即解，否则 `E_DECRYPT` |
| **V1** | 头 `07 08 56 31 08 07` | AES-128-ECB，**固定 key** `cfcd208495d565ef`（ASCII，`md5("0")` 前 16 位）；解出后去 PKCS7 |
| **V2** | 头 `07 08 56 32 08 07` + `u32LE aes_len` + `u32LE xor_len` + 1 字节标志 `0x01` | 等式校验 `15 + aes_len + 16 + xor_len == filesize`；AES 段（key = 账号级 16 字节 ASCII，**用户手填**）→ 16 字节常量分隔尾 `56fbf486095aa2eed54a41405dffe35d` → XOR 段（key 可用 `_t.dat` 缩略图尾部 `FF D9` 统计反推）；**无 key → 原样归档 `加密待解/`** |

> `加密待解/`、`文档/` 均由主理人实测事实授权新增（PRD 原表未含）。QA 请勿当作越权目录。

---

## 1. 模块划分（13 个）

| # | 模块 | 源文件 | 职责边界 | **明确不做** |
|---|---|---|---|---|
| M1 | 来源接入·目录 | `core/scanner.py` | 多根递归、`scandir` 不跟随符号链接、跳系统目录/回收站/自身输出、`!!!` 诱饵跳过、`\\?\` 长路径 | 不判类型、不做业务决策、不打开文件内容（除 `stat`） |
| M2 | 来源接入·ADB | `core/adb.py` | 列设备/授权态、按相对路径 pull 到 temp、失败重试、pull 后 `stat` 校验；**无设备/未授权时输出引导并允许跳过 ADB** | 绝不 `adb shell rm/mv/format`；不写设备任何路径；不解压手机侧；**不把 ADB 设为前置条件** |
| M3 | 类型嗅探 | `core/typer.py` | 读前 512B 魔数 → `kind`；扩展名仅兜底；冲突标 `ext_mismatch`；torrent bencode / apk 结构校验 | 不解密、不判断类别归属、不读全文件（校验读上限 2MB） |
| M4 | 微信解密 | `core/wechat.py` | `.dat` **三分支硬分流**：V0 无头单字节 XOR 反推、V1 `0708 5631 0807` 固定 key AES-ECB、V2 `0708 5632 0807` 分段（AES 段+XOR 段，需手填 key） | 不提取/派生 key；不碰聊天文本库；失败不改源；V2 无 key 不做暴力猜 |
| M5 | 压缩包引擎 | `core/archiver.py` | `7z l -slt -sccUTF-8` 解析空行分隔键值块、`7z x` 解到 temp、防 Zip Slip、防炸弹、密码本试解、内层递归 | 不原地解压、不修改/删除原包、不递归超过 `max_depth`、不修包；缺 `-sccUTF-8` 的解析一律视为工具异常 |
| M6 | 分类·分卷 | `core/classify.py` | Category 判定 + 优先级；分卷号一次性预分配（确定性、可续跑） | 不碰磁盘、不建目录、不读内容 |
| M7 | 证件判定 | `core/classify.py::IdCardJudge` | 文件名/路径关键词 + 图片长宽比 + 可选 `ocr_hook` | 不内置模型、不联网、不读 EXIF GPS 做判定 |
| M8 | 加密底座 | `core/win_crypto.py` | `bcrypt.dll`：AES-ECB/CBC/GCM；`crypt32.dll`：DPAPI Unprotect | 不实现 RSA、不做密钥派生（PBKDF2 用 stdlib）、不落任何明文 |
| M9 | 凭证整合 | `core/creds.py` | 浏览器 Login Data 副本解析、文本/CSV/JSON 凭证抽取、手机侧仅归档 | 不打开原库、不绕过 v20、不写日志明文、不导出明文 CSV 除非二次确认 |
| M10 | 去重·落盘 | `core/placer.py` | 三级去重（size→头尾 64K→sha256）、硬链/复制/剪切三闸、重名 ` (2)`、非法字符清洗 | 不删源（除 move 且校验通过）、不解密、不改文件内容 |
| M11 | 任务库·断点 | `core/store.py` | 5 表 DDL、WAL、幂等 upsert、状态机、审计、分卷窗口函数分配 | **不做业务判定**、不碰磁盘文件、不做报告排版 |
| M12 | 报告·预检 | `core/report.py` | `report.html` / CSV / xlsx、四清单、等式闭合、敏感置顶 | 不写敏感明文（只给数量/文件名/脱敏账号）、不重新判定 |
| M13 | Web / CLI | `webui.py`、`cli.py` | `http.server` 绑 `127.0.0.1` + 启动随机 token；`scan/dry-run/run/verify/decrypt/creds/report` | Web 不实现业务逻辑（全调 `pipeline`）、不监听 0.0.0.0、无任何出站请求 |

---

## 2. 文件清单（20 个源文件，单文件 ≤500 行）

| # | 相对路径 | 行数预估 | 依赖关系（被谁调用 / 调用谁） |
|---|---|---|---|
| 1 | `core/__init__.py` | 6 | 打包占位（导出 `__version__`） |
| 2 | `core/common.py` | 330 | 被**全部**模块调用；提供 `Category`、`errcode`、`lp()`、`logx`、`redact()`、`load_config()` |
| 3 | `core/store.py` | 430 | `pipeline`/`report`/`webui`/`cli` → `store` → `common` |
| 4 | `core/typer.py` | 330 | `scanner`（不判类）、`pipeline`、`archiver`（内层） → `common` |
| 5 | `core/scanner.py` | 280 | `pipeline` → 本文件 → `common` |
| 6 | `core/adb.py` | 260 | `pipeline` → 本文件 → `common` |
| 7 | `core/win_crypto.py` | 300 | `wechat`、`creds` → 本文件（纯 ctypes；**源于 `_tmp/probe_bcrypt.py` 已验证封装**，另加 `crypt32` DPAPI） |
| 8 | `core/wechat.py` | 300 | `pipeline` → `typer`、`win_crypto`（V0/V1/V2 三分支） |
| 9 | `core/archiver.py` | 470 | `pipeline` → `common`、`typer`、`vendor/passwords.py`、外部 `7z.exe`（**`<工具库目录>\bin\7z\7z.exe`，强制 `-sccUTF-8`**） |
| 10 | `core/classify.py` | 430 | `pipeline` → `common`、`typer` |
| 11 | `core/creds.py` | 380 | `pipeline` → `common`、`win_crypto` |
| 12 | `core/placer.py` | 320 | `pipeline` → `common`、`store`、`vendor/delutil.py` |
| 13 | `core/pipeline.py` | 460 | `webui`、`cli` → 本文件 → 全部 core |
| 14 | `core/report.py` | 420 | `webui`、`cli` → `store`、`vendor/xlsxwriter_lite.py` |
| 15 | `webui.py` | 390 | `启动.cmd` → 本文件 → `pipeline`、`report` |
| 16 | `cli.py` | 300 | 用户/脚本 → 本文件 → `pipeline`、`report` |
| 17 | `selftest.py` | 360 | 全部（一键单测，退出码 0 才过） |
| 18 | `vendor/delutil.py` | 80 | `placer`、`archiver`、`pipeline`（仅 temp 与授权删除） |
| 19 | `vendor/passwords.py` | 320 | `archiver`（源码：`<工具库目录>\core\passwords.py`，已含 `yield from seq` 修复） |
| 20 | `vendor/xlsxwriter_lite.py` | 330 | `report`（源码：`<运行时目录>\tools\xlsxwriter_lite.py`） |

非源文件：`config.yaml`、`categories.yaml`、`启动.cmd`（GBK/CRLF）、`使用说明.txt`。
全部 import 走**包内相对路径**（`from . import common`），**禁止** `import <运行时目录>...` 跨目录引用；`vendor/` 头部保留 `# 出处: <原路径> @ <日期>`。

---

## 3. 数据结构

### 3.1 SQLite（`data/taskhub.db`，WAL，5 张表）

```sql
CREATE TABLE tasks(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at REAL, started_at REAL, finished_at REAL,
  mode TEXT,          -- scan|dry-run|run|verify
  roots TEXT,         -- JSON [{"kind":"dir|adb","root":"D:\\x","serial":"..."}]
  out_root TEXT, config_json TEXT,
  state TEXT CHECK(state IN ('pending','scanning','executing','paused','cancelled','done','failed')),
  counters TEXT, pid INTEGER
);
CREATE TABLE files(
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL,
  src_kind TEXT,          -- dir|adb|archive_inner
  src_root TEXT, src_path TEXT, rel_path TEXT,
  size INTEGER, mtime REAL,
  magic TEXT, typer_kind TEXT,
  category TEXT, volume TEXT, dst_path TEXT,
  sha256 TEXT, sig TEXT,  -- sig = sha1(size | head64k | tail64k)
  from_archive INTEGER DEFAULT 0, archive_sha256 TEXT, inner_path TEXT, depth INTEGER DEFAULT 0,
  ext_mismatch INTEGER DEFAULT 0,
  state TEXT CHECK(state IN ('pending','placed','dup_merged','pulled','skipped','failed','enc_pending')),
  reason TEXT, errcode TEXT, attempts INTEGER DEFAULT 0, updated_at REAL,
  UNIQUE(task_id, src_path, archive_sha256, inner_path)
);
CREATE INDEX ix_files_sha ON files(sha256);
CREATE INDEX ix_files_state ON files(task_id, state);
CREATE INDEX ix_files_cat ON files(task_id, category);
CREATE TABLE archives(
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER,
  src_path TEXT, sha256 TEXT, size INTEGER, fmt TEXT, dst_path TEXT,
  entries INTEGER, unpacked_bytes INTEGER,
  pw_tried INTEGER DEFAULT 0, pw_hit_sha8 TEXT,   -- 只存命中密码的 sha1 前 8 位，绝不留明文
  status TEXT,        -- listed|extracted|encrypted|bomb|depth_exceeded|tampered|tool_missing|broken
  depth INTEGER DEFAULT 0, parent_sha256 TEXT, reason TEXT,
  UNIQUE(task_id, sha256, depth)
);
CREATE TABLE creds(
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER,
  source TEXT, kind TEXT,      -- browser|file|phone
  url TEXT, user TEXT, secret TEXT, secret_state TEXT,  -- secret_state: ok|v20_unsupported|dpapi_failed
  file_path TEXT, line INTEGER, note TEXT, created_at REAL
);
CREATE TABLE audit(
  id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL, task_id INTEGER,
  action TEXT,   -- delete_src|decrypt|cred_parse|extract|move|purge_temp|skip_edr
  target TEXT, result TEXT, detail TEXT
);
```

`creds.secret` 仅存本地库（PRD 允许）；日志与 HTML 一律脱敏。

### 3.2 `manifest.jsonl`（append-only，每文件一行，含被跳过者）

```json
{"task_id":1,"src_kind":"dir","src_root":"<来源目录>","src_path":"<来源目录>\\a\\1.dat",
 "rel_path":"a\\1.dat","category":"图片","volume":"图片/001","dst_path":"D:\\out\\图片\\001\\1.jpg",
 "size":248331,"sha256":"…","from_archive":false,"archive_sha256":null,"inner_path":null,"depth":0,
 "state":"placed","reason":null,"errcode":null,"ext_mismatch":false,"ts":"2026-12-06T10:00:00Z"}
```

### 3.3 `config.yaml`（节选；用户可改，代码只读）

```yaml
app:      { out_dir: out, work_dir: work, max_depth: 3, retry: {count: 3, delay_ms: 300}, workers: 2 }
limits:   { video: 300, image: 1000, idcard: 1000, audio: 1000, torrent: 1000,
            apk: 1000, cred: 1000, archive: 1000, enc_archive: 1000, enc_pending: 1000,
            doc: 1000, volume_size_gb: 0 }   # Q5：0 = 关闭单卷体积上限
archive:  { extract: true, password_book: passwords, max_entries: 5000,
            max_total_bytes: 21474836480, max_file_bytes: 4294967296,
            max_ratio: 200, exe: "<工具库目录>\\bin\\7z\\7z.exe",
            list_args: ["l", "-slt", "-sccUTF-8"], extract_args: ["x", "-y", "-sccUTF-8"] }
wechat:   { xor_auto: true, v1_key_ascii: "cfcd208495d565ef",
            v2_key_ascii: "", v2_key_hex: "", aes_key_file: "" }
creds:    { enabled: false, allow_v20: false, copy_only: true }
idcard:   { keywords: [身份证, 证件, idcard, 护照, 驾照, 银行卡, 户口, 社保],
            aspect_ratio: [1.25, 1.62], ocr_hook: { enabled: false, cmd: "" } }
cut:      { enabled: false }
adb:      { exe: "<ADB目录>\\platform-tools\\adb.exe", optional: true }
```
`categories.yaml`：`ext → category` 映射（FR-30），运行期与 `typer` 共同决定归属。

---

## 4. 关键时序

### 4.1 主流水线（两阶段：A 预扫描判定 → B 执行落盘）

```mermaid
sequenceDiagram
  autonumber
  actor U as 用户(Web/CLI)
  participant P as pipeline
  participant S as scanner/adb
  participant T as typer
  participant C as classify
  participant ST as store(DB)
  participant W as wechat
  participant A as archiver
  participant PL as placer
  participant R as report
  U->>P: run(task_id)
  P->>ST: task.state=executing, pid
  Note over P,S: 阶段A：枚举 → 嗅探 → 判类 → 分卷预分配（dry-run 到此为止）
  P->>S: enumerate(roots | adb serial)  无设备则只走目录模式
  loop 每个源条目
    S-->>P: RawItem(path,size,mtime)
    P->>T: sniff(path) → kind,magic,ext_mismatch
    P->>C: decide(kind,name,path,magic) → Category
    P->>ST: upsert files(state='pending', category, volume='')
  end
  P->>ST: allocate_volumes() 用 ROW_NUMBER() 窗口函数，按(category,src_path)确定性排序
  Note over P,PL: 阶段B：逐条执行，一条一记账（崩溃可续）
  loop 每个 state='pending'
    alt Category == 压缩包
      P->>PL: place(源包 → 压缩包/) 并回报 sha256
      P->>A: verify_sha256(源 vs 落盘)  不一致 → status='tampered' 终止
      A->>A: 7z l -slt -sccUTF-8 → 解析空行分隔键值块 → 条目数/总体积预检（炸弹阈值）
      A->>A: 7z x -y -sccUTF-8 解到 work/temp/{task}/{sha8}
      A-->>P: inner entries(depth+1, inner_path)
      P->>P: 递归 depth ≤ max_depth(3)
      P->>A: purge_temp()（原生删除），回读落盘包 sha256 必须仍等于原值
    else 微信 .dat（V0/V1/V2 硬分流）
      P->>W: decrypt(copy)
      alt V1 头 07085631 0807 → AES-ECB(固定 key cfcd208495d565ef)
        W-->>P: 去 PKCS7 后重新 sniff → 归入图片/视频
      else V0 无头 → 首字节与魔数反推 XOR key（后续 2-3 字节验证）
        W-->>P: bytes → 归类；验证失败 E_DECRYPT → _failed/
      else V2 头 07085632 0807 → 校验 15+aes_len+16+xor_len == filesize
        W-->>P: 有 key → AES 段+XOR 段解码；无 key → E_NO_KEY 原样归档 加密待解/
      end
    else 普通文件
      P->>PL: place(src, category, volume, mode)
      PL->>ST: 查 sha256/sig 命中 → dup_merged（硬链或跳过）
      PL-->>P: PlaceResult(dst, action, sha256)
    end
    P->>ST: files.state 终态 + manifest.jsonl 追加一行
  end
  P->>R: build_report(task_id)
  R->>ST: close_equations() 不等即「不可格式化」
  R-->>U: report.html + CSV + 四清单 + 结论
  P->>ST: task.state=done
```

### 4.2 内层递归与防炸弹阈值

| 约束 | 默认 | 越界行为 |
|---|---|---|
| 压缩包层级 `depth` | **3**（外层=0） | 第 4 层不再解，按 `压缩包/` 收录，`state='skipped'`, `reason='depth_exceeded'` |
| 条目数 `max_entries` | 5000 / 包 | 不解压，`archives.status='bomb'`，原包已落盘 |
| 总解压体积 | `max(包大小×ratio, 2GB)` 且 ≤ 20GB | 同上 |
| 单文件体积 | 4GB | 仅跳过该条目，`state='failed'`, `E_BOMB` |
| 压缩比 | 200:1 | 同「总解压体积」 |
| Zip Slip | 条目 `normpath` 后必须 `startswith(temp)`；拒绝 `..`/盘符/绝对路径/NUL | 该条目 `E_SLIP`，整包标 `broken` |
| 密码本 | 最多试 `len(book)` 次，命中即回填 `recent` 优先 | 全失败 → `加密压缩包/`, `pw_tried=N` |
| 7z 列目录解析 | `l -slt -sccUTF-8`，条目 `Path` 反斜杠 | 输出无法解析/中文乱码残留 → `status='tool_missing'`，原样归档不阻塞 |
| V2 总长等式 | `15 + aes_len + 16 + xor_len == filesize` | 不等 → `E_CORRUPT`，原样归档 `加密待解/` |
| ADB 可用性 | `optional: true` | 无设备/未授权 → 提示 `E_NO_DEVICE`/`E_ADB_UNAUTH`，**目录模式继续跑通** |

---

## 5. 跨文件共享约定（写进 `core/common.py`，任何模块不得另立一套）

**5.1 Category 枚举**（值即目录名，优先级自上而下）
`IDCARD 证件` > `IMAGE 图片` > `VIDEO 视频` > `AUDIO 音频` > `TORRENT 种子` > `APK 安装包` > `CRED 凭证` > `ARCHIVE 压缩包` > `ENC_ARCHIVE 加密压缩包` > `ENC_PENDING 加密待解` > `DOCUMENT 文档` > `DOC 文档其他` > `FAILED _failed`（**13 值**）。
`DOCUMENT 文档` 收电子书（epub/mobi/azw3/djvu）、办公文档（doc/docx/odt/rtf）、电子表格（xls/xlsx/csv/ods）、演示稿（ppt/pptx/odp）与 PDF；`DOC 文档其他` 收零散文本/配置/日志/数据库（txt/md/json/log/ini/db/sqlite）。二者的分卷上限均为 1000，以 `categories.yaml` 的扩展名映射为准（扩展名命中文档类时优先于魔数的压缩包判定，避免 epub/office 这类 zip 容器被误归压缩包）。
`ENC_PENDING` 与 `files.state='enc_pending'` 一一对应，是报告「加密待解」清单的唯一来源。
`ARCHIVE` 只用于**原件落盘**；包内文件按真实类型重新判定（`from_archive=1`）。`_failed/` 保持源相对路径。

**5.2 路径与命名**
输出 `out/<类别>/<NNN>/<原名>`（`NNN` 三位零起点 `001`）；重名 `name (2).ext`；非法字符 `\/:*?"<>|` 及控制符 → `_`；所有 fs 调用必须经 `lp()`（非 `\\?\` 前缀的绝对路径一律补前缀），单段 ≤255、全路径软上限 240 后启用长前缀；`work/temp/{task}/{sha8}` 为唯一临时区。

**5.3 错误码**（`errcode` 列 / 报告聚合键）
`E_OK` `E_PERM` `E_LOCK` `E_IO` `E_PATHLONG` `E_CORRUPT` `E_DECRYPT` `E_PWD_FAIL` `E_BOMB` `E_DEPTH` `E_SLIP` `E_TAMPERED` `E_TOOL_MISSING` `E_ADB_UNAUTH` `E_ADB_OFFLINE` `E_NO_DEVICE` `E_DISK_FULL` `E_CRED_V20` `E_OCR_OFF` `E_SKIP_EDR` `E_SKIP_SYSDIR` `E_SELF_OUT` `E_NO_KEY`。
`E_NO_KEY` → 「加密待解」清单（**同样阻断格式化**）；`E_NO_DEVICE`/`E_OCR_OFF`/`E_CRED_V20` 属**降级说明**，不阻断。
`E_PERM|E_LOCK|E_IO|E_PATHLONG|E_CORRUPT|E_BOMB|E_DEPTH|E_DECRYPT|E_PWD_FAIL` 一律计入「未处理」（Q4 严格口径）。

**5.4 日志脱敏**（唯一入口）
`common.logx` 的每条输出都过 `_mask()`：key 命中 `key|pwd|pass|token|secret|value|plain|derived` 且值长度 ≥4 → `redact(v)`（前2+`***`+后2；<6 全 `***`）；`redact_path()` 保留文件名、中段 `<*>`。禁止任何模块自行 `print(key)`；`archives.pw_hit_sha8` 只存哈希前 8 位。

**5.5 落盘签名**（`core/placer.py`，唯一定义）
```python
def place(src: str, *, out_root: str, category: Category, volume: str,
          mode: str = "copy",          # copy | link | move
          name_hint: str | None = None, # 压缩包内层用 inner basename
          task_id: int) -> PlaceResult:
    """PlaceResult(dst, action, sha256, sig, size, state, errcode, reason)
    action ∈ exists|hardlink|copy|moved|copy_keep_src|dup_merged|failed"""
```
`move` 三闸：目标存在且 size 相等 → 源 size 未变 → 仅 `vendor/delutil.rm_file()` 删除并写 `audit(action='delete_src')`。

---

## 6. 任务列表（14 个，按依赖顺序，工程师照做）

| ID | 任务 | 产出文件 | 依赖 | 验收点（可自测） |
|---|---|---|---|---|
| T01 | 骨架与配置底座 | `core/__init__.py`, `core/common.py`, `core/store.py`, `config.yaml`, `categories.yaml`, `vendor/delutil.py` | — | 5 表建立；`lp()` 对 300 字符路径可建可删；`Category` **13 值**完整（含 `ENC_PENDING` 与 `DOCUMENT`）；`redact()` 用例过；WAL 双进程不锁死 |
| T02 | 类型嗅探 + 目录接入 | `core/typer.py`, `core/scanner.py` | T01 | 伪装 `.jpg` 的 mp4 判 `ext_mismatch`；无扩展名 `.dat` 能认出；`!!!`/`System32`/自身 `out` 全跳过并记 `audit`；符号链接不成环 |
| T03 | ADB 接入（可选增强） | `core/adb.py` | T01 | **无设备时输出引导并允许跳过，纯文件夹模式照样跑通全流程**；未授权输出「开 USB 调试」引导；pull 单文件重试 3 次；pull 后 size 与 `stat -c %s` 一致；断线重跑不重复 |
| T04 | Windows 加密底座 | `core/win_crypto.py` | T01 | **直接复用 `_tmp/probe_bcrypt.py` 的 ctypes 封装**（已知 GCM PASS/ECB PASS）；AES-128-ECB 解密后 PKCS7 去填充正确；GCM tag 校验失败返回 `None` 不崩；`dpapi_unprotect` 能解 `DPAPI` 前缀 blob |
| T05 | 微信 .dat 解密 | `core/wechat.py` | T02, T04 | **三分支硬分流全部命中**：V0 无头 XOR 反推+验证、V1 固定 key 直解、V2 总长等式校验；V2 无 key → 原样归档 `加密待解/` 标 `E_NO_KEY`；V2 有 key 能拼出完整图像；日志无 key 片段 |
| T06 | 压缩包引擎 | `core/archiver.py`, `vendor/passwords.py` | T01, T02 | **中文名文件名经 `-sccUTF-8` 正确解析不代码页乱码**；`-slt` 空行键值块解析器对 `<工具库目录>\bin\7z\7z.exe`(25.01) 实测通过；原件 sha256 前后一致；密码包命中/失败两态正确；`..\` 条目被拒；条目数超限标 `bomb`；depth=4 标 `depth_exceeded`；temp 清空 |
| T07 | 分类·分卷·证件 | `core/classify.py` | T02 | 证件优先级最高；`视频/001` 恰 300 个；按 `(category,src_path)` 排序两次分配结果完全一致；无 OCR 时报告标「降级模式」 |
| T08 | 凭证整合 | `core/creds.py` | T01, T04 | 先复制副本再解析；`v20` → `E_CRED_V20` 且原库归档；手机侧仅归档标「未解析」；日志/HTML 无明文 |
| T09 | 去重落盘 | `core/placer.py` | T01 | 三级指纹命中即 `dup_merged`；同盘硬链、跨盘降复制；重名 `(2)`；`move` 校验失败不删源；删源必进 `audit` |
| T10 | 主流水线 | `core/pipeline.py` | T02–T09 | 两阶段可分离（`dry-run` 不落盘）；kill -9 后重跑不产生副本、不重解已成功包；`state` 只有 pipeline 能写 |
| T11 | 报告与等式闭合 | `core/report.py`, `vendor/xlsxwriter_lite.py` | T10 | 四清单齐备；构造 1 条 `E_PERM` 即输出「不可格式化」；`report.html` 无敏感明文；CSV/xlsx 可打开 |
| T12 | Web UI | `webui.py` | T10, T11 | 无 token 403；`0.0.0.0` 不可达；扫描→执行→报告全流程；暂停/取消后状态一致；无出站请求 |
| T13 | CLI + 交付外壳 | `cli.py`, `启动.cmd`, `使用说明.txt` | T10, T11 | 7 子命令齐全；退出码 0/1/2 语义正确；`启动.cmd` GBK 无 BOM；说明含 USB 调试、key 填法、格式化前 3 项 |
| T14 | 自检与便携打包 | `selftest.py` | 全部 | 一键跑全单测退出码 0；整目录拷到 U 盘换盘符可运行；不写注册表/系统目录 |

---

## 7. 风险与对策

| 风险 | 后果 | 对策（写进代码） |
|---|---|---|
| **包不可变校验失效** | 原件被改/被删，用户失去唯一证据 | 只对副本解压；三次 sha256：源包 = 落盘包 = **解压后回读**；不等则 `archives.status='tampered'`、整任务 `failed`、**不清理 temp** 供取证 |
| **等式不闭合** | 假「可以格式化」，用户真格式化后丢数据 | `files.state` 唯一写入口 `pipeline`；`state` 用 `CHECK` 约束；每 100 条 `verify_equations()`；结束前 `close_equations()`：扫描数 ≠ 各终态之和 → 结论强制「不可格式化」并列出 `pending` 明细 |
| **密钥/凭证明文外泄** | 隐私事故 | 日志单入口 `_mask()`；`pw_hit_sha8` 只存哈希；`creds.secret` 不出库、HTML 只给数量+脱敏账号；`selftest` 里 `grep logs/ report.html` 断言不含 key hex 前缀 |
| **长路径/中文名** | 建目录失败、复制截断 | 全部 fs 调用经 `lp()`；单段 255 上限校验 + 超限改名并标 `E_PATHLONG`；7z 输出统一走 `-sccUTF-8` 后按 utf-8 解（**不再靠 `mbcs` 猜编码**）；控制台走 GBK 壳 |
| **ADB 拉取中断** | 半截文件被当成完整文件归档 | 单文件 `pull` + 立即 `stat` 比对；已 pull 写 `state='pulled'` 幂等；`unauthorized/offline` 显式提示并中止而非静默跳过 |
| **bcrypt 封装被重写跑偏** | 崩溃或垃圾明文 | 已实测 PASS，**风险从「不可行」降为「复用错误」**：`win_crypto` 只暴露 4 个函数，结构体照抄 `_tmp/probe_bcrypt.py` 不许自创；ECB 去填充易漏（表现为 PNG 尾多 1~15 字节）→ 必须有 `去掉 PKCS7 后魔数再校验` 的断言 |
| **7z 中文名乱码 / 工具缺失** | 内层路径错、rar/7z 全失败 | 列目录与解压**强制带 `-sccUTF-8`**；`config.archive.exe` 可配（默认 `<工具库目录>\bin\7z\7z.exe` 25.01）；找不到时降级 stdlib `zipfile`/`tarfile`，其余标 `E_TOOL_MISSING` 并原样归档，不阻塞后续 |
| **`adb devices` 无设备（当前就是这状态）** | 工程师误把 ADB 做成硬前置，开发期无法自测 | `adb.optional: true`；无设备 → `E_NO_DEVICE` 提示 + 继续；**T03 验收要求「无设备也能跑通全流程」**，避免用真机才能验证 |
| **EDR 诱饵 `!!!`** | 进程被杀、任务中断 | `scanner` 在 `scandir` 第一层判名即跳过，**不 stat 不打开**；写 `audit(action='skip_edr')` 留痕 |

---

## 8. 工程师开工前必须知道的三件事

1. **`files.state` 只有一个写入口**。只有 `core/pipeline.py` 能改它；任何图省事的 `UPDATE files SET state=...` 都会让「等式闭合」变成自我安慰。`state` 有 `CHECK` 约束，乱写会直接抛错——这是故意的。
2. **加密照抄探针，别自己写结构体**。`bcrypt` 的 GCM/ECB 已在 `_tmp/probe_bcrypt.py` 跑出 PASS，`win_crypto.py` 就是那份封装的整理版——`BCRYPT_AUTHENTICATE_MODE_INFO` 字段顺序错一个就是段错误。ECB 解出来**必须自己去 PKCS7**，然后重新 sniff 魔数确认；GCM 失败返回 `None` 降级，不许 `try/except: pass`。
3. **「源只读」是代码事实，不是配置项**。`scanner/adb/placer/archiver` 里对源路径出现 `os.remove`/`os.rename`/`shutil.rmtree` 即为红线；删除只允许 `vendor/delutil.py`，且仅限 `work/temp` 与用户显式开启、逐文件校验通过的 `move`。

## 9. QA 必须重点打的三处

1. **压缩包原件不可变**：拿一个密码包 + 一个人为损坏包，跑完比对 sha256（源/落盘/回读三者）；再在解压中途 `taskkill /f`，重跑必须**不重解、不产生第二份副本**（键为包 sha256）。
2. **等式闭合与「可以格式化」**：构造 权限拒绝文件 + 被系统占用文件 + 超出 depth 的嵌套包 + 一个 V2 无 key 的 `.dat`，报告必须是「不可格式化」；且前三类落在「未处理」，**V2 无 key 必须落在 `加密待解/` 而不是 `_failed/`**（`E_NO_KEY`），四类都能追到 `reason`。
3. **密钥与凭证不泄漏**：`grep -ri` 整个 `logs/`、`report.html`、`manifest.jsonl`、`*.csv`，不得出现微信 key 的 hex、压缩包密码明文、DPAPI 明文；`report.html` 对证件只许给数量与文件名。
