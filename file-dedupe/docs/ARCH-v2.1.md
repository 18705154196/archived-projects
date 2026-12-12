# ARCH v2.1 — 视频归集层 系统设计与任务分解

> 本文是 `docs/PRD-v2.1.md` 的架构实现方案，**不新增需求、不放宽判定口径**。
> 所有阈值（10% / 50% / 95% / 1 MB / 8 MB / 5% / 0.85 / 8 份）一律照 PRD 原文实现。
> **两项性能阈值经团队裁定上调**（PRD P0-14③ 的 2 GB / 30 秒 → **8 GiB / 90 秒**，全局读盘预算 24 GiB），
> 原因与影响见 §11 Q-A1 与 **§12（as-built 差异）**；其余判定口径未变。
> 与 PRD 存在文字冲突的地方**只在第 ⑪ 节列出并给出建议默认值**，代码按本文 §11 的"落地口径"先实现，等 PM 裁定后再改。

| 项 | 内容 |
|---|---|
| 版本 | v2.1（增量，基于 v2.0 已上线工程） |
| 技术栈 | 沿用：Python 3 纯标准库 + `http.server` + 单文件 `ui.html` + PyInstaller `--onefile`。**零新增第三方依赖** |
| 新增模块 | `src/dedupe2/videos.py`（唯一新文件） |
| 修改模块 | `scanner.py` / `hashing.py` / `library.py` / `util.py` / `executor.py` / `server.py` / `ui.html` / `__main__.py` |
| 任务数 | 5 个（T01 ~ T05），最大依赖深度 4 |

---

## ① 设计目标与不变量

### 1.1 四个设计目标

| # | 目标 | 达成手段 |
|---|---|---|
| D1 | **让"未完整"可见**：v2.0 按 size 分桶，未完整件的 size 与哈希必然不同，永远进不了任何结果 | 新建独立分析通道，**不复用** `_file_funnel` 的 size 分桶；候选由"与 size 无关的头部指纹"生成 |
| D2 | **成本受控**：几千个视频、TB 级数据，禁止 O(n²) 两两比对，禁止全盘全量哈希 | 分层漏斗（夹级分类 → 探针 → 候选分桶 → 分层比对 → 状态判定）+ 单组/全局 I/O 预算 + SQLite 指纹缓存（增量） |
| D3 | **安全前置**：`!!!` / 盘根 / 系统目录 / 扫描根的优先级高于"主视频 / 广告"分类 | 新增 `VideoFolder.protected`，在**角色分类第一步**判定，早于一切体积/关键词规则 |
| D4 | **用户不被代劳**：默认零勾选、必出预览、正片永不默认选中 | 服务端 `VideoPlan` 两段式（preview → token → execute），前端 `selectable` 由服务端计算 |

### 1.2 五条硬不变量（Invariants）

| ID | 不变量 | 强制位置（哪一层校验） |
|---|---|---|
| **I1** | 任何一次处置后，每组**至少剩 1 份主视频** | ①`videos.build_plan()` 生成计划时校验 → 违反则返回 `error` 且 `actions.*.enabled=false`；②`executor.execute_video_plan()` 执行前**重新**校验（状态可能已变）；③每个删除单元执行后复查该组主视频计数；④`ui.html` 按钮置灰（仅体验，不作为安全依赖） |
| **I2** | `!!!` 前缀文件永不出现在任何可处置清单、永不计入可回收空间 | `videos` 层：`role=protected` 直接剔除，不进 `parts` 的 `selectable`；`executor.guard()` 二次拦截；含 `!!!` 的**整个文件夹**所有文件 `selectable=false`（PRD S-2） |
| **I3** | 盘根 / 系统目录 / 扫描根本身不可处置，且其占用不计入任何"可回收" | 分类阶段 `protected`；统计阶段 `reclaim` 公式显式扣除；`executor.guard()` 三次拦截 |
| **I4** | 删除 100% 走回收站（`SHFileOperationW + FOF_ALLOWUNDO`），无直接 `unlink` | 复用 `executor.send_to_recycle()`，视频层**不新增**任何删除原语 |
| **I5** | 同一处空间不被重复统计（跨 Tab 去重、组内去重、受保护扣除） | `videos._space_stats()` 单点计算，顶部汇总用 `reclaim_unique`，组内用 `reclaim_raw` 并标注重叠 |

### 1.3 I1 的"结构性"保证（为什么不可能误删最后一份）

删除单元只有两种，且都做**路径级互斥**校验：

```
delete_units = { file_path... }  ∪  { dir_path... }
keeper = 该组被推荐保留的那一份

不变量检查（纯函数，可单测）：
def assert_keep_invariant(group, delete_units) -> (ok, reason):
    1) if keeper.path in delete_units                      -> 拒绝 "会删除唯一保留的正片"
    2) if keeper.dir  in delete_units                      -> 拒绝 "会删除保留正片所在文件夹"
    3) 设 remaining = [p for p in group.parts if not covered(p, delete_units)]
       if not any(p.is_main and p.exists for p in remaining) -> 拒绝 "该组将不剩任何主视频"
    4) if len(group.parts) == 1                            -> 拒绝 "组内只有一份"
    covered(p) = p.path in units  或  p.dir in units（目录级删除覆盖整夹）
```

`keeper` 在 `build_plan()` 与 `execute_video_plan()` 两处用**同一个纯函数** `pick_keeper(group)` 计算，禁止前端传入 keeper（防篡改）。

### 1.4 与 v2.0 的行为边界（不回归）

- `_file_funnel` 的 size → sample → full 三级漏斗**逻辑不变**；唯一改动是"视频不进第 2 级全量"（见 §2.2 第 (4) 项），否则违反 PRD P0-14①。
- 三个旧 Tab 的 `render*` / `pick*` / `exportCsv` / `callExec` 语义不变；`S.tab` 新增 `videos` 时必须**双端拦截**，禁止落到 `/api/execute`（见 §2.2 第 (6)(8) 项与 §5.1）。
- `executor.execute_file_group()` / `execute_dir_group()` **一行不改**，视频处置是新增方法。

---

## ② 模块划分与改动点清单

### 2.1 文件列表

| 相对路径 | 动作 | 职责 |
|---|---|---|
| `src/dedupe2/videos.py` | **新增** | 视频归集层全部业务：分类、探针、候选、分层比对、状态机、归组、空间统计、计划构建、纯函数集 |
| `src/dedupe2/hashing.py` | 修改 | 追加 `head_fp` / `tail_probe` / `aligned_block` / `cmp_prefix`（与 size 无关的指纹与受控逐字节比对） |
| `src/dedupe2/library.py` | 修改 | `SCHEMA_VERSION=2` + 新增 `video_fp` 表 + 3 个方法（增量缓存、二次扫描 ≤30% 时长） |
| `src/dedupe2/util.py` | 修改 | `is_remote_path()` / `drive_type()` / `split_name_ext()` |
| `src/dedupe2/scanner.py` | 修改 | `ScanResult` 加字段、`scan()` 挂接阶段 4.7、stats 扩展、视频排除全量哈希、根不可用采集 |
| `src/dedupe2/executor.py` | 修改 | 追加 `execute_video_plan()` + `video_guard()`（复用 `send_to_recycle` / `guard`，旧方法不动） |
| `src/dedupe2/server.py` | 修改 | `AppState.result["video"]`（★ 单数）容器、`run_scan` 输出、5 条视频路由、**`_execute` 显式拒绝 videos** |
| `src/dedupe2/__main__.py` | 修改 | `--no-video` / `--video-cmp-cap` / `--video-io-budget` 参数、`_brief` 增加视频行 |
| `src/dedupe2/ui.html` | 修改 | 第四个 Tab、`renderVideos`、详情/广告二级展开、4 个动作、2 个预设、预览弹层、CSV 扩展 |
| `tests/test_videos.py` | **新增** | 纯函数 + 端到端断言（构造已知答案） |
| `tests/make_video_fixtures.py` | **新增** | 生成"已知答案"视频样本（前缀/尾部零/同尺寸同内容/诱饵夹/多正片夹/超上限） |
| `tests/test_core.py` | 修改 | 追加"视频层不污染三层结果"的回归断言 |
| `docs/ARCH-v2.1.md` | **新增** | 本文 |
| `docs/class-diagram.mermaid` | **新增** | 类图（§3 同步导出） |
| `docs/sequence-diagram.mermaid` | **新增** | 时序图（§4 同步导出） |

### 2.2 逐文件改动点（文件 : 行号 : 改什么）

#### (1) `src/dedupe2/hashing.py` — 追加（第 91 行之后，`tree_hash` 与其之间不插）

```python
HEAD_FP_LEN   = 256 * 1024      # 候选指纹长度；必须 < PREFIX_MIN(1MB)，见 §4.2 不变式 F1
TAIL_FP_LEN   = 128 * 1024      # 对齐尾部块长度（PRD 5.3②的"尾 128KB"）
ZERO_SCAN_MAX = 8 * 1024 * 1024 # PRD S1: 末尾 min(8MB, 5%)
ZERO_MIN_RUN  = 1024 * 1024     # PRD S1: 连续 0 区 ≥ 1MB

def head_fp(path, size) -> str|None
    """前 min(size, HEAD_FP_LEN) 字节的 blake2b(digest_size=16)。
       ★ 与 size 无关（不混入 size 前缀），未完整件与完整件可比较。失败返回 None。"""

def tail_probe(path, size, scan_max=ZERO_SCAN_MAX, pct=0.05) -> dict|None
    """一次打开完成两件事：① 末 min(size,128KB) 的 tail_fp；② 末尾 min(8MB, size*5%)
       区间内最长连续 0x00 字节数 zero_run。
       实现要点：先读末 1MB；若末 1MB 全 0 才向前按 1MB 步长扩展（用于证据文案的精确 MB 数），
       否则最长 0 区必然 < 1MB，无需扩展 —— 把单文件读量钉死在 ≤1MB（可疑文件 ≤8MB）。
       返回 {"tail_fp","zero_run","read_bytes"}"""

def aligned_block(path, offset, length) -> bytes|None
    """读取 [offset, offset+length) 的原始字节（长路径安全）。用于 L2/L3 对齐抽样。"""

def cmp_prefix(small_path, big_path, nbytes,
               cap_bytes, deadline_ts, chunk=4*1024*1024) -> dict
    """逐字节比较 small[0:nbytes] 与 big[0:nbytes]。
       返回 {"verdict":"same"|"diff"|"cap", "compared":int, "at":int|None, "reason":str}
       verdict=cap：触及 cap_bytes 或 deadline_ts 提前返回（保守降级，见 §4.4）。
       失败（OSError）→ {"verdict":"error", ...}"""
```

> **不改** `sample_hash` / `full_hash` / `hash_key` / `tree_hash`：v2.0 目录签名与文件漏斗依赖它们，任何改动都会波及既有回归。

#### (2) `src/dedupe2/library.py`

| 行号 | 改动 |
|---|---|
| L16 | `SCHEMA_VERSION = 1` → **`2`** |
| L27~L94 `SCHEMA` 末尾（L93 `idx_actions_ts` 之后、L94 `"""` 之前） | 追加以下 DDL（`CREATE TABLE IF NOT EXISTS` → 旧库原地自动升级，不丢历史结果，满足 PRD 8.3） |

```sql
CREATE TABLE IF NOT EXISTS video_fp (
    serial    TEXT NOT NULL,
    path      TEXT NOT NULL,
    size      INTEGER NOT NULL,
    mtime     REAL,
    head_fp   TEXT,          -- 与 size 无关的头部指纹
    tail_fp   TEXT,          -- 末 128KB 指纹
    zero_run  INTEGER DEFAULT 0,
    evidence  TEXT,          -- JSON: {"zero_span":[start,end],"tail_off":int}
    last_seen REAL,
    PRIMARY KEY(serial, path)
);
CREATE INDEX IF NOT EXISTS idx_video_fp_head ON video_fp(head_fp);
```

| 位置 | 新增方法 |
|---|---|
| L245 `clear_actions` 之后 | `get_video_fp(serial, path, size, mtime)` → dict 或 None（四元组命中才复用，语义同 `find_reusable` L140） |
| 同上 | `put_video_fp(serial, path, size, mtime, head_fp, tail_fp, zero_run, evidence)`（`ON CONFLICT` upsert） |
| 同上 | `video_fp_stats() -> {"rows":int}` |
| 同上（P1，PRD P1-5） | `set_meta(key, value)` / `get_meta(key)`：存 `last_scan_ts`、`last_video_result`（大 JSON，仅 P1 需要） |

#### (3) `src/dedupe2/util.py`

| 行号 | 改动 |
|---|---|
| L63 `is_drive_root` 之后 | `def drive_type(path) -> int`（`GetDriveTypeW`，2=可移动 3=固定 4=网络 5=光驱 6=RAM） |
| 同上 | `def is_remote_path(path) -> bool`：`path.startswith("\\\\")` 或 `drive_type(path)==4` → PRD P1-4 只读判定 |
| L77 `path_depth` 之后 | `def split_name_ext(name) -> (stem, ext)`：只切最后一个点，`stem` 保留原大小写（`ext_of` 在 scanner 里已存在且语义不同，不要复用） |

#### (4) `src/dedupe2/scanner.py`

| 行号 | 动作 | 内容 |
|---|---|---|
| L135 `ScanResult.__init__` | 修改 | 追加 `self.video = {"groups": [], "stats": {}}`、`self.reclaim_video = 0`、`self.root_errors = {}` |
| L182 `walk()` | 修改 | 新增 `self._root_ok` 标记；`scandir` 抛 `OSError` 时若 `dpath == root_abs` 则记录 `self._root_errors[root] = str(e)`（PRD P0-1④） |
| L282~L286 遍历循环 | 修改 | 循环体末尾 `if root in self._root_errors: res.root_errors[root] = ...`（不在 `walk` 内部改返回结构，零侵入） |
| L264 `scan()` 签名 | 修改 | 追加 `video_opts=None`（dict：`{"enable","group_limit","cmp_cap","io_budget","tail_scope","workers"}`） |
| L323 `_mark_in_program(res)` 之后、L325 `_persist` 之前 | **插入** | 阶段 4.7：`self._video_stage(res, recs, roots, video_opts)` |
| L349 `_file_funnel` 的 **L382~L394**（`by_size` 构建处） | 修改（**已纠正**） | 新增 `exclude_video` 形参，在 `by_size` 入桶前 `continue` 掉 `r.kind == "video"`：**视频整体不进 v2.0 漏斗**。★ 原稿写的是"只在 L408~L415 的第 2 级全量哈希处排除视频"——那是错的：视频仍会带 `sample` 进 `by_size`/`by_sample` 分组，而漏斗按 size 分桶、以 `hash_key(size,sample)` 定组，于是两个恰好同尺寸、采样摘要又相同的视频会产出一个"基于采样的假重复组"，同时让视频白读 320KB。必须在入桶处排除，才是 P0-14①（快扫禁止对全盘视频做内容比对）的落地方式 |
| L330 `res.stats` | 修改 | 追加 `video_groups` / `reclaim_video` / `video_incomplete` / `video_suspect` / `video_protected_skip` / `video_multi_main` / `video_overlap` / `video_io_bytes` / `root_errors` |
| L575 `_group_programs` 之后 | **新增方法** | `_video_stage(self, res, recs, roots, opts)`：构造 `VideoAnalyzer(self.lib, log, cfg, self._stop, self._set)` → 传 `recs`、`self.index`（复用目录树，零额外遍历）、`res.dir_groups`（跨 Tab 去重）、`res.file_groups`（单文件重叠）→ 写 `res.video` |
| L621 `_persist` | **不改** | 视频指纹由 `VideoAnalyzer` 自己按批写库（每 200 个文件 commit 一次），**中断即已落盘**（PRD P0-14④），且不触碰 v2.0 落库路径 |

#### (5) `src/dedupe2/executor.py`

| 行号 | 动作 | 内容 |
|---|---|---|
| L143~L161 `guard()` | **不改** | 视频层调用它，不复制、不重写（I3 单点） |
| L358 文件末尾 | **追加** | `def video_guard(unit, ctx) -> (ok, reason)`：在 `guard()` 之上再加 ① 网络路径只读 ② 目录级单元含 `!!!` 时拒绝 ③ 单元路径属于 `ctx.protected_dirs` ④ 单元等于扫描根 ⑤ 单元为该组 keeper 的目录 |
| L358 末尾 | **追加** | `Executor.execute_video_plan(self, plan, dry_run=True, roots=(), verify=None) -> dict`：遍历 `plan["units"]`，每个单元 `video_guard` → `send_to_recycle([unit])`（目录单元一次调用即可整夹进回收站）→ 结果结构与 `execute_file_group` **同名同义**（`{"action","src","size","result","detail"}`，`result ∈ ok/dry/blocked/error/skip`），便于 UI 复用 `showResult()` |
| 同方法内 | 硬校验 | 进入循环**之前**重算 `pick_keeper`，并跑 `assert_keep_invariant(group, units)`；不通过 → 直接返回 `{"ok":False,"error":"会删除该组最后一份主视频","actions":[]}`，**一个文件都不动** |
| 同方法内 | 审计 | 每个单元成功后 `self.lib.log_action(action, src, "回收站", size, group_id, "ok")`（PRD S-6：条数 == 预览条数） |

#### (6) `src/dedupe2/server.py`

| 行号 | 动作 | 内容 |
|---|---|---|
| `self.result` 初始化 | 修改 | 容器键是**单数 `"video"`**（★ 已纠正，不是 `"videos"`） |
| `run_scan` 的 `out` | 修改 | `out["video"] = {"groups", "multi_main", "_groups", "_analyzer", "_dir_groups", "_file_groups", "stats"}`；其中 `"stats"` **直接指向 `out["stats"]` 同一个 dict**，所以 `/api/state` 与 `/api/result` 天然是同一份统计（避免两处各算一遍出现不一致） |
| `/api/state` 的 `counts` | 修改 | `n["videos"] = len(result["video"]["groups"])`（单独赋值，不是塞进原来的三元组） |
| `/api/result` | 修改 | `kind=="videos"` 时取 `result["video"]["groups"]`，并额外回 `multi_main`（≤50 条）与 `noref_groups`（= `stats.video_groups_noref`）；`_groups`/`_analyzer` 留在进程内 |
| `/api/scan` | 修改 | `cfg` 透传 `video` 子项（`cfg.get("video") or {}`） |
| 4 条新路由 | **新增** | `POST /api/video/preview`、`POST /api/video/execute`、`POST /api/video/deep_verify`、`POST /api/video/export`（契约见 §5） |
| `_execute` 开头 | **修改（安全关键）** | 入口先判 `if kind == "videos": return 400 "视频归集需走 /api/video/execute"`。**`_execute` 的 `else` 分支会把任何未知 kind 当文件组处理 —— 前端一旦把新 Tab 的 `S.tab` 直接当 kind 传过来，主视频会被 v2.0 的"留一份删其余"流程吃掉。必须在服务端先堵死**（实现在 L412） |
| `AppState` | 修改 | 增 `self.video_plans = {}`、`self.plan_seq`（内存态预览计划，带 TTL 与数量上限裁剪） |

#### (7) `src/dedupe2/__main__.py`

| 行号 | 改动 |
|---|---|
| 参数区 | 追加 5 个：`--no-video`、`--video-min-size`（默认 1 MiB，★ 有 `max(PREFIX_MIN, …)` 下限）、`--video-max-parts`（默认 8，夹到 4~16）、`--video-cmp-cap`（GB，**默认 8**）、`--video-io-budget`（GB，**默认 24**） |
| `sc.scan(...)` | `--no-video` 时 `video_opts=None`（行为与 v2.0 完全一致）；否则传 `{enable, group_limit, cmp_cap, io_budget, min_size, workers:1}`（GB 常量在此换算成字节） |
| `out` | 追加 `"video": {...}`（组数/可回收/状态计数），与 `stats` 同源 |
| `_brief` | 追加一行"视频归集 N 组，可回收 X，未完整 M 份" |

#### (8) `src/dedupe2/ui.html`

| 行号 | 改动 |
|---|---|
| L144 `<span class="tag">v2.0</span>` | → `v2.1` |
| L217 `tab-progs` 之后 | 追加 `<div class="tab" id="tab-videos" onclick="switchTab('videos')">视频归集 <span class="n" id="n-videos">0</span></div>` |
| L226 `#notice` | 保留；视频 Tab 的提示由 `renderVideos()` 自己插入 `#notice`（复用 `.hint` 样式） |
| L252 `S` | 追加 `videos:[]`、`vsel:new Set()`、`vopen:new Set()`、`vfilter:''`、`vorder:'reclaim'` |
| L280 `['files','dirs','progs'].includes(h)` | 追加 `'videos'` |
| L314 `S.data={files:[],dirs:[],progs:[]}` | 追加 `videos:[]`；并 `S.vsel.clear()` |
| L302~L312 `cfg` | 追加 `video:{enable:true, group_limit:+$('vigroup').value||8, cmp_cap:2<<30}`（侧栏加"单组上限"输入） |
| L349 `loadAll` 的循环 | 追加 `'videos'`；`if(k==='files')S.stats=...` 保持 |
| L361 `switchTab` | 追加 `videos`；**清理 `S.sel` 不要清 `S.vsel`**（切 Tab 不清其它 Tab 的结果，PRD P0-15②） |
| L365 `summary()` | 追加 3 个数字：`视频可回收` / `未完整视频数` / `受保护跳过数`；`n-videos` = 组数 |
| L385 `render()` | 追加 `else if(t==='videos') renderVideos();` |
| L531 `updateDock()` | 追加分支：`videos` Tab 下信息栏显示"已勾选 X 个文件 / Y 个文件夹，预计释放 Z"，按钮改调 `videoPreview()` / `videoExec()` |
| L541 `selAll()` | 追加分支：`videos` Tab **不做全选**（PRD P0-11①/⑦.1.1 默认零勾选 + 全选会碰正片）→ 直接 `alert('视频归集请使用上方两个预设按钮')` |
| L553 `exportCsv()` | 追加分支：按 `VideoGroupDict` 导出（列：组号/主文件名/路径/盘符/完整度/证据/体积/广告数/广告体积/建议动作） |
| L599 `callExec()` | **修改（安全关键）**：`if(S.tab==='videos') return videoExecNow(dry);` —— 否则 kind=videos 会打到 `/api/execute` |
| L585 之后 | **新增**：`renderVideos()`、`toggleV()`、`pickV()`、`presetIncomplete()`、`presetAds()`、`videoPreview()`、`videoExecNow()`、`toggleAds()`、`deepVerify()`、`renderRisk()` |
| L697 `boot()` | 不变 |

> `ui.html` 是单文件前端，无法再拆文件。T04 任务内按"Tab 骨架 → 列表 → 详情 → 动作与预设 → 预览弹层"5 个改动块推进，每块自成一个可运行状态。

---

## ③ 数据结构与接口

### 3.1 类图

```mermaid
classDiagram
    direction LR

    class FileRec {
        +str path
        +str name
        +str ext
        +int size
        +float mtime
        +int inode
        +str serial
        +str vol
        +str kind
        +bool bait
        +bool danger
        +to_dict() dict
    }

    class VideoFolder {
        +str path
        +str key
        +str drive
        +int n_video
        +int video_bytes
        +bool multi_main
        +bool protected
        +str protect_reason
        +bool remote
        +list related_dirs
        +note() str
    }

    class VideoFile {
        +str path
        +str name
        +str stem
        +str ext
        +int size
        +float mtime
        +str serial
        +str vol
        +str drive
        +str role
        +str folder
        +str head_fp
        +str tail_fp
        +int zero_run
        +bool read_err
        +str read_why
        +bool remote
        +str ad_reason
        +probe(ctx) void
    }

    class VideoPart {
        +str id
        +VideoFile main
        +VideoFolder folder
        +str status
        +str status_text
        +list evidence
        +str evidence_level
        +list ads
        +list subtitles
        +list residue
        +bool selectable
        +bool protected
        +int occupied
        +to_dict() dict
    }

    class VideoGroup {
        +str id
        +str key
        +str title
        +list parts
        +list overflow
        +str keeper_id
        +int total_bytes
        +int reclaim_raw
        +int reclaim_unique
        +dict status_count
        +list warnings
        +bool overlap_dir
        +str evidence_level
        +to_dict() dict
        +status_summary() dict
    }

    class VideoPlan {
        +str plan_id
        +str token
        +str group_id
        +str action
        +list units
        +int bytes
        +list skipped
        +bool dry_run
        +to_dict() dict
    }

    class VideoAnalyzer {
        -Library lib
        -dict cfg
        -Event stop
        -callable progress
        -dict fp_cache
        -int io_used
        +run(recs, index, dir_groups, file_groups) dict
        -_folders(recs) list
        -_classify(folders) void
        -_probe(parts) void
        -_candidates(parts) list
        -_verify(cands) void
        -_decide(groups) void
        -_space(groups) void
        -_overlap(groups, dir_groups, file_groups) void
    }

    class PureFns {
        +norm_title(name) str
        +name_similarity(a, b) float
        +is_subtitle(ext) bool
        +ad_reason(f, main, total) str
        +classify_folder(files, ctx) tuple
        +zero_run_of(buf) int
        +decide_status(part, group) tuple
        +pick_keeper(group) str
        +assert_keep_invariant(group, units) tuple
        +build_plan(group, action, sel, roots) VideoPlan
    }

    class Executor {
        +execute_video_plan(plan, dry_run, roots) dict
        +video_guard(unit, ctx) tuple
        +send_to_recycle(paths, log) tuple
        +guard(path, roots) tuple
    }

    class Library {
        +get_video_fp(serial, path, size, mtime) dict
        +put_video_fp(...) void
        +video_fp_stats() dict
        +log_action(...) void
    }

    VideoAnalyzer --> VideoFolder : builds
    VideoAnalyzer --> VideoPart : builds
    VideoAnalyzer --> VideoGroup : builds
    VideoAnalyzer --> PureFns : uses
    VideoAnalyzer --> Library : cache R/W
    VideoAnalyzer --> FileRec : reads (kind==video)
    VideoPart --> VideoFile : main 1
    VideoPart --> VideoFolder : belongs 1
    VideoPart --> VideoFile : ads / subtitles / residue
    VideoGroup --> VideoPart : parts 1..8 (+overflow)
    VideoPlan --> VideoGroup : refs by id
    Executor --> VideoPlan : executes
    Executor --> Library : audit
```

### 3.2 `VideoFile` / `VideoPart` / `VideoGroup` / `VideoPlan` 字段语义

**`VideoFile`（`__slots__`，与 `FileRec` 同风格省内存；十万级不适用，但 5 千~5 万级仍值得）**

| 字段 | 类型 | 语义 / 约束 |
|---|---|---|
| `path` | str | 去 `\\?\` 前缀的展示路径（由 `FileRec.path` 得来，已是 `strip_long` 过的） |
| `name` / `stem` / `ext` | str | `stem` 保留原大小写；`ext` 已小写含点 |
| `size` / `mtime` | int / float | 来自 `FileRec`，不重新 stat |
| `serial` / `vol` / `drive` | str | 卷序列号（缓存键）/ 卷标 / `D:` |
| `role` | str | `main` / `ad` / `sub` / `other` / `protected`，**只有 `main` 会进 `VideoPart`** |
| `head_fp` / `tail_fp` | str\|None | 与 size 无关的指纹；`None` = 未探针或读失败 |
| `zero_run` | int | 末尾 0 区最长连续字节数（0 表示未命中） |
| `read_err` / `read_why` | bool / str | 探针失败；`read_why ∈ {"locked","denied","gone","io"}` |
| `remote` | bool | `util.is_remote_path()` → P1-4 只读 |
| `ad_reason` | str | 仅 `role=ad` 时有值：`video_small` / `image` / `text` / `link` / `keyword:<词>` |

**`VideoPart`（一份主视频 + 它的夹上下文；`__slots__`）**

| 字段 | 类型 | 语义 |
|---|---|---|
| `id` | str | 组内稳定 id：`"p" + 序号`（序号 = 组内按 size 降序），前端只传 id，不传路径 |
| `main` | VideoFile | 主视频本体 |
| `folder` | VideoFolder | 所在夹（含 `protected` / `multi_main` / `remote`） |
| `status` | str | `complete` / `incomplete` / `suspect` / `noref` / `unknown` / `protected` |
| `status_text` | str | 口语文案："已完整" / "没下完" / "可能没下完" / "只有这一份" / "读不了" |
| `evidence` | list[dict] | `[{"code":"U1","text":"同目录有下载残留 沙丘2.mkv.td"}]`，**`incomplete`/`suspect` 至少 1 条（P0-4②）** |
| `evidence_level` | str | `full`（全量 SHA256 同）/ `prefix`（逐字节前缀已证）/ `sample`（头+尾+抽样命中）/ `blocked`（超上限）/ `name_only`（读失败，仅按名归组） |
| `ads` / `subtitles` / `residue` | list[dict] | `{"path","name","size","reason"}`；`residue` 只作证据，**永不进删除单元**（P0-5②） |
| `selectable` | bool | 服务端算好：`false` 时前端复选框不渲染（只显示标签） |
| `protected` | bool | `!!!` 前缀 / 系统目录 / 盘根 / 扫描根 / 夹内含 `!!!`，任一命中 |
| `occupied` | int | `main.size + Σ ads.size`（PRD 5.4 单份占用） |

**`VideoGroup`**

| 字段 | 语义 |
|---|---|
| `id` | `"vg" + 递增`（本次扫描内唯一，用于 `plan.group_id` 与前端 `data-vg`） |
| `key` | `"hp:" + head_fp`（本地内存/日志用，不上传、不展示给用户，界面禁止出现"哈希"字样） |
| `title` | 展示名：组内 `norm_title` 的最长公共前缀；全不同则取最大份的 `stem` |
| `parts` | 已比对份（≤ `group_limit`，按 size 降序） |
| `overflow` | 超出上限的份（**展示但不比对**，P0-3③），`status=unknown`，`selectable=false`，**不计入 reclaim** |
| `keeper_id` | `pick_keeper()` 结果，`null` 表示不可判定（此时所有动作禁用） |
| `total_bytes` / `reclaim_raw` / `reclaim_unique` | 见 §4.7 公式 |
| `status_count` | `{"complete":1,"incomplete":2,"suspect":1,"noref":0,"unknown":0}` |
| `warnings` | `[{"code","text"}]`，PRD 7.4 五条规则 + 本文补充，**文案与 PRD 示例逐字一致** |
| `overlap_dir` | 与「重复文件夹」结果重叠（P0-15③） |
| `evidence_level` | 组级 = 各份 `evidence_level` 的最弱值 |

**`VideoPlan`**

| 字段 | 语义 |
|---|---|
| `plan_id` / `token` | 服务端生成（token 用"plan_id + 进程启动随机数"即可，不必上 HMAC），**execute 必须带 token**（P0-11②：不预览不能执行） |
| `action` | `clean_incomplete` / `clean_ads` / `clean_folder` / `export_only` |
| `units` | `[{kind: "file" 或 "dir", path, size, reason, part_id, group_id}]`，**已去重、已过 `video_guard`、已过 I1** |
| `bytes` | `Σ units.size`（目录单元的 size 取该夹 `occupied`） |
| `skipped` | `[{"path","reason"}]`：被拒的单元（受保护/网络盘/超上限/唯一份），**必须回显给用户**，不能静默丢弃 |
| `dry_run` | `true` 时 `units` 照算、文件不动 |

### 3.3 前后端 JSON 契约（逐字段）

#### `GET /api/result?kind=videos`

```jsonc
{
  "kind": "videos",
  "stats": { /* 见 §7.4，与 /api/state.stats 同一份对象 */ },
  "items": [ VideoGroupDict, ... ]
}
```

#### `VideoGroupDict`

| 字段 | 类型 | 必有 | 说明 |
|---|---|---|---|
| `id` | string | ✔ | `"vg3"` |
| `title` | string | ✔ | 展示名（已归一化，可能为空 → 前端回退 `name`） |
| `count` | int | ✔ | 已比对份数 |
| `overflow` | int | ✔ | 未比对份数（0 表示无） |
| `overflow_bytes` | int | ✔ | 未比对份占用合计 |
| `total_bytes` / `total_h` | int / string | ✔ | 全组占用 |
| `reclaim` / `reclaim_h` | int / string | ✔ | `reclaim_raw` |
| `reclaim_unique` / `reclaim_unique_h` | int / string | ✔ | 扣跨 Tab 重叠后的值，**顶部汇总只用这个** |
| `keeper_id` | string\|null | ✔ | null → 所有动作 `enabled=false` |
| `status_count` | object | ✔ | 5 个键固定存在（缺省 0） |
| `evidence_level` | string | ✔ | `full/prefix/sample/blocked/name_only` |
| `deep_verified` | bool | ✔ | 是否跑过 P2-1 深度校验 |
| `overlap_dir` | bool | ✔ | 与重复文件夹重叠 |
| `protected` | bool | ✔ | 整组不可处置 |
| `warnings` | array of {code,text} | ✔ | 风险提示，可直接渲染 |
| `actions` | object | ✔ | 4 个键：`clean_incomplete` / `clean_ads` / `clean_folder` / `export_only`，每项 `{enabled:bool, reason:string, units:int, bytes:int}` |
| `parts` | array\<VideoPartDict\> | ✔ | |
| `overflow_parts` | array\<VideoPartDict\> | ✔ | 折叠区展示 |

> **`multi_main` 已从 `VideoGroupDict` 移除**（★ 已按实现纠正）：多正片文件夹根本不会产生 `VideoGroup`，
> 这个字段在实现里恒为 `False`，属于死字段（留着会诱导前端去读一个永远为假的值）。
> 该信息改为两处承载：① `stats.video_multi_main_folders`（计数）+ `stats.video_multi_main`
> （同值别名，兼容旧调用）；② 顶层结果容器的 `multi_main` 列表（最多 50 条 `{dir, n_video, bytes}`，
> 供汇总页提示"有 N 个文件夹含多个正片，未纳入归集"）。
> `VideoPartDict.multi_main` 保留但同样恒为 `False`（进 `parts` 的前提就是该夹已判出主视频），
> 仅为 schema 稳定不删。

#### `VideoPartDict`

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | string | `"p1"` |
| `path` / `name` / `dir` | string | 完整路径 / 文件名 / 所在夹 |
| `drive` / `vol` | string | `"E:"` / 卷标 |
| `size` / `size_h` | int / string | 主视频体积 |
| `status` | string | `complete/incomplete/suspect/noref/unknown/protected` |
| `status_text` | string | 口语标签 |
| `status_color` | string | `green/red/amber/gray`（前端直接用，不在 JS 里写判定表） |
| `evidence` | array of {code,text} | `code ∈ U1,U2,S1,S2,R1(读失败),C1(超上限),L1(超出单组上限),P1(受保护),M1(仅采样)` |
| `evidence_level` | string | 同上 |
| `selectable` | bool | 前端复选框是否渲染 |
| `protected` / `readonly` | bool | 受保护 / 网络盘只读（P1-4） |
| `occupied` / `occupied_h` | int / string | 主视频 + 广告 |
| `ads` | array of {path,name,size,reason} | 广告明细（对应 PRD 6.4 的二级展开） |
| `ads_count` / `ads_bytes` | int | 便捷字段 |
| `subtitles` | array of {path,name,size} | 字幕（置灰、永不被预设选中） |
| `residue` | array of {path,name} | 下载残留（仅证据） |
| `folder_id` / `multi_main` | string / bool | |

#### 其余 3 条 POST 契约见 §5。

---

## ④ 算法流程

### 4.1 总流程（阶段 V0 ~ V7）

```mermaid
flowchart TD
    A["Scanner.scan 阶段4 完成<br/>recs 已含全部 FileRec"] --> V0["V0 夹级分类（零 I/O）<br/>按 dirname 分组 → 受保护判定 → 主视频/广告/字幕/其他"]
    V0 -->|"多正片夹 / 无视频夹"| X0["不产生组，仅计数<br/>video_multi_main"]
    V0 --> V1["V1 探针（受控 I/O）<br/>head_fp 256KB + tail_probe ≤1MB<br/>先查 SQLite 缓存"]
    V1 --> V2["V2 候选生成（零 I/O）<br/>按 head_fp 分桶<br/>O(n) 哈希分桶，非 O(n²)"]
    V2 --> V3["V3 分层比对 L1→L4<br/>L1 头指纹（缓存）<br/>L2 尾部对齐块 128KB<br/>L3 4×1MB 对齐抽样<br/>L4 逐字节全量（受预算）"]
    V3 --> V4["V4 状态判定<br/>decide_status 优先级链"]
    V4 --> V5["V5 归组定型<br/>keeper 选取 + 组内排序 + 单组上限"]
    V5 --> V6["V6 空间统计<br/>受保护扣除 + 跨 Tab 去重"]
    V6 --> V7["V7 计划能力预计算<br/>actions.enabled / units / bytes"]
    V7 --> OUT["res.video = {groups, stats}"]
```

### 4.2 候选生成：为什么不能 O(n²)，以及复杂度上界

**核心事实（PRD 未写、但决定性能）**：未完整件是完整件的**前缀**。所以

> 若 A ⊆ B（A 是 B 的前缀，|A| ≥ 1 MB），则 `A[0:256KB] == B[0:256KB]`。

因此"与 size 无关的头部指纹"是**前缀关系的必要条件**，用它分桶既不会漏掉真正的前缀对，也不会漏掉全等对，比 PRD 的"文件名归一化 + 相似度"更便宜也更准确：

| 生成器 | 召回 | 成本 | 结论 |
|---|---|---|---|
| 文件名归一化相同 + `difflib≥0.85` | 漏"异名同片"（`The.Wandering.Earth.3` vs `流浪地球3`） | 朴素 O(n²) 次 `SequenceMatcher`，5000 个视频 ≈ 1250 万次，**> 200 秒**，不可接受 | 只保留为**辅助** |
| **头部指纹分桶**（本文采用） | 全等 / 前缀 / 异名同片 全覆盖（因为它是内容证据） | `O(n)` 读 + `O(n)` 哈希分桶；`n × 256KB` 一次性 I/O | **主生成器** |
| 尺寸相同分桶 | 只覆盖全等 | 零 I/O | 作为 L1 的快路径（同尺寸 + `tail_fp` 相同 → 归组，对应 PRD 5.3②③） |

**三条不变式（工程师必须守住）**

- **F1**：`HEAD_FP_LEN (256KB) < PREFIX_MIN (1MB)`。这样所有"够格做前缀判定"的文件（`size ≥ 1MB`）都恰好读满 256KB，指纹可比。若把 `HEAD_FP_LEN` 设成 ≥1MB，`size` 介于两者之间的文件会读不满 → 指纹不可比。
- **F2**：`head_fp` 的输入**只能是文件字节**，绝不能混入 `size`（`hashing.sample_hash` 第 30 行 `h.update(b"%d|" % size)` 就是反例）。这是本层最容易踩的坑：直接复用 `sample_hash` 会让未完整件 100% 落空。
- **F3**：`size < 1MB` 的主视频不参与候选（PRD U2 本就要求 `≥1MB`），单独成组、状态 `noref`、证据 `"体积过小，不参与内容比对"`。

**复杂度**

| 阶段 | 时间 | I/O |
|---|---|---|
| V1 探针 | `O(n)` | `n × (256KB + ≤1MB)` |
| V2 分桶 | `O(n)` 期望 | 0 |
| V3 比对 | `O(n + P)`，`P = Σ(bucket_k − 1)`，正常 `P ≪ n²`（真实数据里同指纹桶几乎都 ≤ 8） | `P × 8.25MB` 上界 |
| V4~V7 | `O(n log n)`（排序） | 0 |

最坏情况保护：单桶若出现 `> group_limit` 份（例如同一部片下了 20 遍），只比对 size 最大的 8 份，其余进 `overflow`，成本被钉死在 `8 × 8.25MB`。

### 4.3 分层比对 L1 → L4：可判定的充分条件

对每一对 `(A, B)`，`|A| < |B|`（同尺寸走 §4.5 特例）：

| 层 | 动作 | 成本 | 命中 → | 未命中 → |
|---|---|---|---|---|
| **L1** | 比 `head_fp`（V1 已算好，缓存命中时 0 I/O） | 0 | 进 L2 | **确定性拒绝**：不可能是前缀，也不可能是同内容（前缀与全等都以头 256KB 相同为必要条件的逆否）。直接丢弃，不做任何后续读盘 |
| **L2** | 比"尾部对齐块"：`len(A)-128KB` 起取 128KB，在 A 与 B 的**同一绝对偏移**各读一次（`aligned_block`） | 2 次随机读 | 进 L3 | **确定性拒绝**：A 不是 B 的前缀。这是最强的廉价证据（PRD 5.3②的思路），单块命中概率对"同片头不同正片"极低 |
| **L3** | 对齐抽样：在 `[0, len(A))` 内取 4 个 1MB 块（相对位置 15%/40%/65%/90%，`len(A) < 8MB` 时跳过）与 B 同偏移比较 | 8 × 1MB | 进 L4（或降级，见下） | **确定性拒绝**（说明中段有差异）。同时记 `conflict_count` 便于排查 |
| **L4** | `cmp_prefix(A, B, len(A))` 逐字节全量 | `2 × len(A)`，受 `cap` 与 `deadline` 约束 | `evidence_level=prefix` → A 判 **未完整(U2)** | `diff` → 确定性拒绝；`cap` → **保守降级**（见下） |

**L4 超预算时的保守降级（PRD P0-14③ / 5.2 无法判定）**

```
若 cmp_prefix 返回 cap：
    · 仍然归组（L1+L2+L3 全过，且 L3 若执行过也全过）—— 保住 G2 召回
    · evidence_level = "sample"
    · A.status 最多到 疑似未完整（S2 或 S1），绝不判 未完整
    · A.selectable = false（PRD："超限不进入可处置清单"）
    · 该组 warnings 追加 {"code":"CAP","text":"这组内容比对超出上限，未逐字节核对，建议点『深度校验』"}
    · 该组 actions.clean_incomplete.enabled = false（若组内没有任何 prefix/full 级证据）
```

**为什么不把 L2/L3 的命中直接当"确定性"**：PRD 5.2 U2 要求"逐字节完全一致"。L2/L3 是**高概率证据**，只能把状态推到 疑似；只有 L4 通过才叫 未完整。这条边界就是"可判定的充分条件"与"保守降级"的分界线，代码里用 `evidence_level` 单字段承载，禁止在别处再写 if。

### 4.4 预算与提前终止

```
cap_bytes  = cfg.cmp_cap   （★ 裁定后默认 8 GiB，见 §12；可配）
deadline   = now + 90s     （★ 裁定后默认 90 秒，per group）
global_budget = cfg.io_budget（★ 默认 24 GiB = 3 × cmp_cap，整次扫描的 L3+L4 总读量）
不变量 F4：global_budget >= 2 × cap_bytes（否则自动抬到 2×cap 并记日志）
每读 chunk(4MB) 后检查：used + len(chunk) > cap_bytes  或  now > deadline  → 返回 cap
global_budget 用尽后：所有新 L4 直接按 cap 处理（不再读盘），组标 CAP 提示，
                      并计 stats.video_io_budget_hit
组处理顺序：按"预计可省体积"降序（预算优先花在省得最多的组）
```

**F4 为什么必须存在**：单组上限是 8 GiB，如果全局预算只有 6 GiB，那么"单组 8 GiB"就是一句空话 ——
全局预算会先被前几组吃光，主场景（3.1 GB 未完整件要读 2×3.1=6.2 GiB）仍然证不出来。
所以把 `io_budget >= 2 × cmp_cap` 做成**代码级不变量**：配置违反时自动抬到 `2×cap_bytes` 并写日志，
让"单组上限被全局预算架空"这种配置在构造上不成立。

**裁定结果（覆盖 §11 Q-A1 的建议值）**：单组上限 **8 GiB / 90 秒**、全局预算 **24 GiB**。
理由：3.1 GB 的未完整件需要 6.2 GiB 读盘才能拿到"逐字节已证"，2 GiB 的实现等于把 PRD 场景 1
判成"疑似"，功能等于没做。代价是最坏情况单组 8 GiB（机械盘约 70~90 秒），由 `deadline` 与
`video_io_budget_hit` 兜底。

### 4.5 同尺寸特例（PRD 5.3 ② ③）

```
若 |A| == |B|：
    L1 head_fp 命中 且 tail_fp 命中（同尺寸下 tail_fp 可比）
        → 归组，evidence_level = "sample"
        → A、B 互为"对方全等"，两者都判 complete（互为 witness）
        → 该组 deep_verified=false，warnings 不追加（sample 已符合 PRD 5.3②③）
        → 但 actions.clean_incomplete 不会选中它们（它们不是 incomplete）
    L1 命中 且 tail_fp 不命中 → 确定性拒绝（中段或尾部不同）
```

**同内容多份的 reclaim**：`keeper` 取"路径最短优先"，其余同内容份可被 **动作 A** 选中吗？—— 不能，它们状态是 `complete`。它们只能通过 **C（清整个多余文件夹）** 或用户逐条手动勾选。这是 PRD 状态表的直接推论，如实实现。

### 4.6 状态机（`decide_status`，纯函数，优先级严格按 PRD 5.2）

```
输入：part, group（含 group.parts / group.relations / group.max_size）
输出：(status, evidence:list)

按序判定，命中即返回：

 1. part.protected 为真                        → protected（不参与 5 状态统计）
 2. part.read_err 为真                         → unknown  [R1: "读不了：被占用/无权限"]
    part.evidence_level == "blocked"            → unknown  [C1: "超出比对上限"]
    part in group.overflow                      → unknown  [L1: "超出单组比对上限"]
 3. 命中 U1（同目录同主名残留）                 → incomplete [U1: 残留文件名]
    存在 C 使 assert proven_prefix(part, C)     → incomplete [U2: "是 X 那份的前 N GB"]
 4. zero_run ≥ 1MB（S1）                        → suspect   [S1: "尾部 N MB 为空白，常见于预分配未下完"]
    part.size < group.max_size * 0.95（S2）     → suspect   [S2: "比组内最大份小 M%，但没找到逐字节证据"]
 5. len(group.parts) ≥ 2 且
       （存在 D 使 proven_prefix(D, part)     → complete  [C: "内容最完整的一份"]
        或 part 是组内最大且其余份均为其前缀）
                                                → complete
 6. len(group.parts) == 1 且 无 U1 无 S1        → noref     [N: "只有这一份，无法判断是否下完"]
 7. 其余（组内多份但无任何包含关系，仅采样相似）→ unknown   [M1: "与其他份只有采样相似，未逐字节核对"]
```

**三个必须写进测试的坑**

1. **第 5 条的空真陷阱**：`len(parts)==1` 时"其余份均为其前缀"**恒真**，会把单份组判成 `complete` → 直接违反 P0-4③。代码里 `len(parts) >= 2` 必须写在 `and` 的最前面（短路）。
2. **第 3 条与 5.2 的文字冲突**：PRD 5.2 说"未完整须组内存在一份比它更大的候选"，但 P0-5 说"有残留就判未完整"。本文按 **P0-5 优先**（可测、且场景 3 需要），此时该份 `selectable=false`（它是组内唯一主视频，被 I1 挡住），界面文案 = "没下完：同目录有 X.td"，动作区显示"组内只有这一份，不建议删"。
3. **`unknown` 高于 `complete`**：文件被下载器占用时即使头部指纹已命中，也必须是 `unknown`，不能被 L1/L2 的命中"顺推"成 complete。

### 4.7 归组定型、排序与空间统计

```
(1) keeper 选取 pick_keeper(group)：
    rank = {complete:4, noref:3, suspect:2, unknown:1, incomplete:0}
    sort key = (-rank, -size, len(path), path)   → 第一个即 keeper
    若 group.parts 全部 protected / 全部 unknown → keeper = None（全组动作禁用）

(2) 组内排序（PRD 5.3④：已完整 > 疑似 > 无参照 > 无法判定 > 未完整，同状态按体积降序）
    status_rank = {complete:0, suspect:1, noref:2, unknown:3, incomplete:4}
    sort key = (status_rank, -size)

(3) 组间排序（默认）：reclaim 降序 → count 降序 → title

(4) 空间统计（单点计算，I5）
    part.occupied      = main.size + Σ ads.size                  （字幕/其他/受保护不计）
    group.total        = Σ part.occupied + Σ overflow.occupied
    protected_cut      = Σ part.occupied where part.protected
    keeper_cut         = part_occupied(keeper) if keeper else 0
    group.reclaim_raw  = max(0, Σ(已比对 part.occupied) - keeper_cut - protected_cut)
    group.overflow_bytes = Σ overflow.occupied                   （不进 reclaim）
    overlap_cut        = Σ part.occupied where 该夹已计入「重复文件夹」可回收
                         或 该主视频已计入「重复文件」可回收
    group.reclaim_unique = max(0, reclaim_raw - overlap_cut)
    stats.video_reclaim  = Σ group.reclaim_unique                （顶部汇总只用它）
```

> ★ **上面 (4) 的 `reclaim_raw` 公式已在实现中被推翻**：现在 `reclaim_raw = max(build_plan(g,act).bytes)`，
> 即"三个删除动作里能真正落地的最多能省多少"，而不是"理论上少占了多少"。原因（旧式会把四个动作全灰的
> 组也算成可回收，汇总虚高）见 **§12.4**。`overlap_cut` 与新公式的关系仍是"落地体积 − 重叠"。读到这里请以 §12.4 为准。

`overlap_cut` 判定：`norm_key(part.dir)` ∈ 任一 `res.dir_groups[*].dirs[*].path` 的目录集合 → 整份计为重叠；否则若 `part.main.path` 出现在 `res.file_groups[*].files[*].path` → 只计 `main.size` 重叠。

### 4.8 探针 I/O 的组织（机械盘关键优化）

- **排序后顺序探测**：`parts.sort(key=(serial, norm_key(dir), norm_key(name)))`，让同一卷同一目录的文件连续被读 → HDD 平均寻道从 ~12ms 降到 ~3~4ms，5000 个文件从 ~120 秒降到 ~40 秒。这是本层最重要的性能设计，**不要按 `os.scandir` 的自然顺序或线程随意切分**。
- **一次打开两次定位**：`open` → `read(256KB)` → `seek(-1MB, 2)` → `read(1MB)`，单文件 2 次定位、1 次打开。
- **并发度**：`probe_workers = 1 if 无法判定介质 else cfg.workers`（默认跟随全局 `workers`，机械盘建议 1~2，SSD 4~6）。**同一卷的探测任务放在同一线程**（按 serial 分片），避免多线程在同一盘上互抢磁头。
- **中断**：每 200 个文件检查 `self.stop`（复用 `Scanner._stop`），已探针结果已入 SQLite，`/api/stop` 后已出的组可正常展示（P0-14④）。

### 4.9 时序图（三条主链：扫描 / 预览 / 执行）

```mermaid
sequenceDiagram
    autonumber
    actor U as 用户
    participant UI as ui.html
    participant SV as server.Handler
    participant SC as Scanner
    participant VA as VideoAnalyzer
    participant HF as hashing
    participant LB as Library(SQLite)
    participant EX as Executor

    rect rgb(240,244,255)
    Note over U,LB: ① 扫描 + 视频归集（阶段 V0~V7）
    U->>UI: 勾选 N 个盘/目录 → 开始扫描
    UI->>SV: POST /api/scan {roots, cfg.video}
    SV->>SC: scan(roots, video_opts)（后台线程）
    SC->>SC: walk() → FileRec[] + DirIndex
    SC->>SC: _file_funnel()（视频跳过 full 级）
    SC->>SC: find_duplicate_dirs() / _group_programs()
    SC->>VA: _video_stage(res, recs, roots, opts)
    VA->>VA: V0 夹级分类（零 I/O：受保护→字幕→主视频→广告→其他）
    loop 每个主视频（按 serial+dir+name 排序）
        VA->>LB: get_video_fp(serial,path,size,mtime)
        alt 命中缓存
            LB-->>VA: head_fp / tail_fp / zero_run
        else 未命中
            VA->>HF: head_fp() 读前 256KB
            VA->>HF: tail_probe() 读末 ≤1MB
            VA->>LB: put_video_fp()（每 200 个 commit）
        end
    end
    VA->>VA: V2 按 head_fp 分桶（O(n)，非 O(n²)）
    loop 每个候选对 A⊂B
        VA->>VA: L1 比 head_fp（未命中→确定性拒绝，0 I/O）
        VA->>HF: L2 尾部对齐块 128KB
        VA->>HF: L3 4×1MiB 对齐抽样
        VA->>HF: L4 cmp_prefix(len(A), cap=8GiB / 90s)
        HF-->>VA: same / diff / cap
    end
    VA->>VA: V4 decide_status → V5 pick_keeper → V6 空间统计 → V7 actions
    VA-->>SC: {groups, stats}
    SC-->>SV: ScanResult（result_seq++）
    UI->>SV: GET /api/state（轮询）
    UI->>SV: GET /api/result?kind=videos
    SV-->>UI: {items:[VideoGroupDict], stats}
    UI->>U: 渲染第 4 个 Tab（零勾选，动作默认「仅导出清单」）
    end

    rect rgb(236,253,245)
    Note over U,EX: ② 预览（干跑，零改动）
    U->>UI: 点预设 或 逐条勾选
    UI->>SV: POST /api/video/preview {groups, action, selections}
    SV->>VA: build_plan(group, action, selections)
    VA->>VA: video_guard 逐单元 → assert_keep_invariant
    VA-->>SV: VideoPlan{units, bytes, skipped, token}
    SV-->>UI: {plan_id, token, items, skipped, checks[KEEP/BAIT/CAP]}
    UI->>U: 预览弹层（文件数 / 总体积 / 逐条路径 / 3 项检查）
    end

    rect rgb(254,242,242)
    Note over U,EX: ③ 执行（带 token，二次校验）
    U->>UI: 确认执行（移入回收站）
    UI->>SV: POST /api/video/execute {plan_id, token}
    SV->>SV: token 校验（失败→403，不执行）
    SV->>EX: execute_video_plan(plan, dry_run=false, roots)
    EX->>VA: pick_keeper 重算 + assert_keep_invariant 二次校验
    alt 违反保留不变量
        EX-->>UI: {ok:false, error:"会删除该组最后一份主视频"}（零改动）
    else 通过
        loop 每个删除单元
            EX->>EX: video_guard（盘根/系统目录/扫描根/含!!!夹/网络盘）
            EX->>EX: send_to_recycle（SHFileOperationW + FOF_ALLOWUNDO）
            EX->>LB: log_action(...)
            EX->>EX: 复查该组剩余主视频数 ≥ 1
        end
        EX-->>UI: {results, reclaimed, invariant}
        UI->>SV: GET /api/result?kind=videos（刷新）
    end
    end
```

> 同图已导出为 `docs/sequence-diagram.mermaid`，类图导出为 `docs/class-diagram.mermaid`，便于工具直接渲染。

---

## ⑤ 接口契约

### 5.1 为什么不能复用 `/api/execute`

| 维度 | `/api/execute`（v2.0） | 视频归集需要 |
|---|---|---|
| 选择粒度 | **整组**（`indexes` + `mode`），引擎自己算 keeper | **逐文件/逐夹**（用户勾选），keeper 由服务端推 |
| 语义 | "留一份，删其余" | 4 种动作，其中 B 只删广告（主视频全留） |
| keeper 来源 | `_pick_keeper(mode)`（路径/时间），不看内容 | `pick_keeper()` 按完整度，**前端不可指定** |
| 安全 | `guard()` | `guard()` + I1 不变量 + token 两段式 |
| 现状风险 | `_execute` 的 `else` 分支**默认把任何 kind 当文件组** | 若前端把 `S.tab='videos'` 直接传给 `/api/execute`，会走 `_pick_keeper` → **可能删掉完整版留下未完整版** |

结论：新增独立路由，并在 `/api/execute` **入口处显式拒绝 `kind=='videos'`**（双端防御）。

### 5.2 `POST /api/video/preview`（干跑，P0-11）

```jsonc
// 请求
{
  "groups": ["vg3", "vg7"],          // 必填，组 id 列表
  "action": "clean_incomplete",      // 必填，4 选 1
  "selections": ["p3", "p5"],        // 可选：用户逐条勾选的 part id；缺省 = 由 action 规则推导
  "ad_selections": ["E:\\..\\a.url"],// 可选：动作 B 的逐条广告选择
  "folders": ["D:\\迅雷下载\\流浪地球3"] // 可选：动作 C 的夹列表
}
// 响应 200
{
  "ok": true,
  "plan_id": "vp12",
[本行含凭据，已按脱敏要求移除]
  "groups": 2,
  "units": 5,
  "bytes": 55520505856,
  "bytes_h": "51.7 GB",
  "items": [
    { "group_id":"vg3", "title":"流浪地球3", "kind":"file",
      "path":"G:\\临时\\earth.part\\wandering3.mkv", "size":18897856102,
      "size_h":"17.6 GB", "reason":"未完整：同目录有 .td 残留", "part_id":"p3" }
  ],
  "skipped": [
    { "path":"D:\\..\\se.mp4", "reason":"位于网络位置，不支持回收站（仅可导出）" }
  ],
  "checks": { "keep_ok": true, "floor_ok": true, "over_cap": false },
  "checks_detail": [
    { "code":"KEEP","ok":true,  "text":"保留检查：每组处置后仍保留至少 1 份主视频" },
    { "code":"BAIT","ok":true,  "text":"保底检查：无 !!! 诱饵 / 无系统目录 / 无盘根 / 无网络位置" },
    { "code":"CAP", "ok":true,  "text":"比对上限检查：本批没有超出上限的份" }
  ],
  "dry_run": true
}
// 失败 400
{ "ok": false, "error": "动作 C 前置条件不满足：该夹内主视频不是唯一份" }
```

- **不改动任何文件**（P0-11③），`bytes` 只用于展示。
- `plan` 存入 `AppState.video_plans[plan_id]`，TTL 由响应里的 `expires_in` 给出（防内存泄漏，超量自动裁剪最旧）。
- `selections` 里若含 `selectable=false` 的 part → 返回 400 + 明确原因（**前端不可绕过服务端可处置判定**）。
- **`checks` 与 `checks_detail` 是两个字段**（★ 已按实现纠正）：`checks` 是给程序判断用的三键字典
  `{keep_ok, floor_ok, over_cap}`；`checks_detail` 是给前端直接渲染的三项文案
  `[{code: KEEP|BAIT|CAP, ok, text}]`。**不要只发其中一个** —— 只发 list 会让调用方自己去解析文案，
  只发 dict 会让前端多写一套中文字符串。
- 动作前置条件不满足时（如动作 C 缺条件、该组 `actions[action].enabled=false`）→ **返回 400 + reason，
  而不是返回一个空计划**；空计划会让用户以为"这组没事可做"，掩盖真实原因。

### 5.3 `POST /api/video/execute`

```jsonc
// 请求（必须带 preview 拿到的 token）
[本行含凭据，已按脱敏要求移除]
// 响应 200（结构与 executor 现有返回同名同义，UI 直接复用 showResult）
{
  "ok": true, "groups": 2, "dry_run": false, "reclaimed": 55520505856,
  "results": [ { "keeper":"p1",
                 "actions":[ {"action":"delete","src":"...","size":0,
                              "result":"ok","detail":"已移入回收站"} ],
                 "reclaimed": 18897856102 } ],
  "blocked": [ {"src":"...","reason":"目录内含终端防护诱饵文件"} ],
  "invariant": {"checked":2, "violated":0}
}
```

- `token` 不匹配/过期 → 403，**不执行**。
- 执行前重跑 `pick_keeper` + `assert_keep_invariant`；不通过 → 400 且 `results` 为空数组（一个文件也不动）。
- 真实执行与 dry_run 的差异：`result` 字段由 `dry` 变 `ok/blocked/error`，且写 `lib.log_action`（P0-13 审计）。其余字段结构完全一致 —— 前端不需要写两套渲染。

### 5.4 `POST /api/video/deep_verify`（原 P2-1，本版提前，见 §11 Q-A1）

```jsonc
// 请求
{ "groups":["vg3"], "full_hash": false }
// 响应
{ "ok":true, "groups":[{"group_id":"vg3","evidence_level":"full","changed":["p3"],
                        "moved":[{"part_id":"p4","path":"...","reason":"..."}],
                        "seconds":38.2,"bytes_read":62277025792}],
  "stats":{ /* 刷新后的统计 */ } }
```

- **同尺寸对无条件整份逐字节**（★ 已按实现纠正）：`full_hash` 开关**不控制**同尺寸对的整份比对。
  原因：同尺寸时 `cmp_prefix(n=size)` 本身就是全量比对，而"3 块中段抽样"只覆盖 33%/50%/75%
  三个窗口，差在 300KB 处照样漏（QA 实测 5MB 同尺寸样本）。所以同尺寸对必须走整份比对；
  `full_hash=true` 只是额外再算一次全量摘要，属冗余校验。
  同尺寸且真一致时 `evidence_level="full"`（新语义），不一致则**拆组**并把被拆出的份转成独立 `noref` 组。
- 不同尺寸对：只补中段 3 块抽样 + 走已有 L4 前缀核对，通过后 `evidence_level="prefix"`。
- 全程只读；`cap/deadline` 仍然生效，超限只记 `capped`，不误判。
- 同步阻塞（数十秒级），前端显示进度并禁用按钮；`/api/stop` 可中断。
- 完成后就地更新 `AppState.result["video"]["_groups"]`（**注意键名是单数 `video`**），
  重算派生字段并 `st.result_seq += 1` 触发前端重载。
- ⚠ **组 id 会重排**（`vg1..N` / `p1..pn` 重新分配）：深度校验后前端持有的旧 id 一律失效，
  再用旧 id 调 preview/execute 会返回 400「视频组 xxx 已失效（可能已重新扫描），请刷新后重试」。

### 5.5 `POST /api/video/export`（P1-2）

```jsonc
{ "format":"csv"|"txt", "groups":["vg3"], "all": false }
→ { "ok":true, "path":"D:\\file-dedupe\\data\\exports\\视频归集_20261027_1045.csv", "rows":12 }
```

CSV 必须 `UTF-8 with BOM`（`\ufeff`）否则 Excel 乱码（P1-2）。列：`组号,主文件名,路径,盘符,完整度,证据,体积(字节),广告数,广告体积(字节),建议动作`。
前端 `exportCsv()` 也可纯前端生成（优先，减少 IO），服务端导出用于动作 D 的"留档"路径。

---

## ⑥ 处置动作设计

### 6.1 四个动作的统一契约

```jsonc
{ "action":"A"|"B"|"C"|"D", "inputs":{...}, "filters":[...], "refuse_if":[...],
  "units":[{kind,path,size,reason,part_id}], "skipped":[{path,reason}],
  "bytes":int, "risk":"low"|"mid"|"high"|"none", "default_checked":false }
```

### 6.2 动作 A —「只清理未完整的副本」🟡 中

| 项 | 内容 |
|---|---|
| 输入 | `groups[]`（用户勾选的组）或 `selections[]`（逐条 part） |
| 候选 | `status == incomplete` 的 part 的**主视频文件** + 该夹内的**下载残留文件**（`.td/.part/...`） |
| 过滤（逐条） | ① `part.protected` / `folder.protected` → skip；② `part.readonly`（网络盘）→ skip；③ `part.evidence_level ∉ {full, prefix}` → skip（**只有确定性证据才可删**）；④ `part.id == keeper` → skip；⑤ `part` 位于扫描根/系统目录/盘根 → skip；⑥ `folder` 含 `!!!` → skip（整夹） |
| 拒绝条件（整组） | 组内**无** `complete` 且**无** `noref` 的份（即删完没有可保留的正片）→ 按钮 `enabled=false`，`reason` = "这一组没有下完的完整版本，删掉未完整的那份就没得看了，建议先留着。"（PRD 7.4 首条文案逐字） |
| 绝不删 | 已完整 / 无参照 / 疑似未完整 / 字幕 / 其他无关 / 组内唯一一份 / `!!!` |
| 返回 | 标准契约；`units.kind` 恒为 `"file"` |

### 6.3 动作 B —「只清理广告/附带垃圾」🟢 低-中

| 项 | 内容 |
|---|---|
| 输入 | `groups[]` 或 `ad_selections[]`（`part.ads[*].path`） |
| 候选 | `role == ad` 的文件（**该夹内**，见 §6.6 广告判定） |
| 过滤 | ① 该夹的主视频被保留（本夹或外夹均可）② 该夹不 protected ③ 文件 `role != sub/main/other/protected` ④ 不 remote |
| 拒绝条件 | 若某夹的主视频**本身将被动作 A/C 删除**，则该夹的广告不由 B 处理（避免"正片没了广告也删了"双重副作用），`skipped` 里注明 `"该夹正片将被删除，广告随整夹一并处置"` |
| 绝不删 | 主视频、字幕、其他无关、受保护 |
| 要点 | **字幕在这一步之前的角色分类里已经被标成 `sub`，不可能进入 `ads` 列表**（P0-2③ 断言点） |

### 6.4 动作 C —「清理整个多余文件夹」🔴 高

PRD 7.2 的 4 条前置条件，逐条落成代码里的 4 个 if：

```python
def check_action_c(group, folder):
    1) folder.path != os.path.dirname(keeper.main.path)      # 不是保留者所在夹
    2) any(p.status == "complete" for p in group.parts)      # 组内另有 ≥1 份已完整
    3) folder 的主视频 不是组内唯一份，也不是"全组最完整那份"
       （即：存在另一份 complete 且 size >= 本夹主视频）
    4) not folder.protected  且  not has_bait(folder)  且  not is_drive_root/is_system/is_scan_root
    全部为真 → enabled，否则 enabled=false + 具体 reason
```

- `units.kind = "dir"`，`size` 取该夹 `occupied`（主视频 + 广告）。
- 执行走 `send_to_recycle([dir_path])`（`SHFileOperationW` 支持目录，v2.0 `execute_dir_group` 已验证）。
- 受保护整夹（含 `!!!`）在分类阶段已 `protected=true`，此处天然不可能通过条件 4。

### 6.5 动作 D —「仅导出清单」⚪ 无风险（默认动作）

- `units` 恒为空，`bytes=0`，**不调用任何 executor 方法**。
- 默认选中（PRD 7.1.1：动作单选默认 = 仅导出清单）。
- 保证"零改动路径始终可用"（P0-9/P1-2）。

### 6.6 角色分类算法（`classify_folder`，零 I/O）

```
输入：该夹全部 FileRec（来自 Scanner.walk，已含 size/name/ext/bait/danger）、roots、vol 序列
输出：(roles: {path: role}, main: FileRec|None, multi_main: bool, protect_reason: str)

P0 受保护判定（最高优先级，早于一切）：
   P0-a 夹路径 == 任一扫描根                     → 整夹 protected
   P0-b 夹路径是盘根（len<=3 且 s[1:3]==":\\")   → 整夹 protected
   P0-c 夹路径命中 DANGER_HINTS（沿用 scanner）  → 整夹 protected
   P0-d 夹内任一文件名以 "!!!" 开头              → 整夹 protected（S-2：一个诱饵保护整夹）
   → 整夹 protected 时：所有文件 role=protected，不产生 VideoPart

P1 字幕判定（必须早于广告关键词，否则 P0-2③ 必挂）：
   ext ∈ {.srt,.ass,.ssa,.sub,.idx,.vtt,.sup} → role=sub

P2 主视频判定：
   videos = [f for f in files if kind=="video"]       # scanner.kind_of 的 "video"
   if not videos: 不产生组
   total = Σ videos.size ; vmax = max(videos, key=size)
   if vmax.size >= total * 0.50 → main = vmax，其余视频按 P3 归类
   else → multi_main = True，整夹不产生 VideoPart（PRD Q2 默认：不猜），
          只记 stats.video_multi_main += 1

P3 广告判定（对非 main 文件，按 PRD 5.1 顺序，命中即止）：
   ① 视频 且 size < main.size * 0.10                       → ad "video_small"
   ② 图片且 size < 20MB                                    → ad "image"
   ③ (txt|url|htm|html) 且 size < 1MB                      → ad "text"
   ④ ext ∈ {.lnk,.url}                                     → ad "link"
   ⑤ 名称命中推广特征                                      → ad "keyword:<命中词>"
      关键词表（常量，可被 P2-3 可视化编辑）：
      ["更多","最新地址","扫码","下载必看","解压密码","关注","公众号","www.","推广",
       "最新电影","获取","资源","站长","加群"]
      域名式：re.search(r"[a-z0-9][a-z0-9-]{1,30}\.(com|net|org|cc|tv|me|xyz|top|vip|cn|la|info|io|co)\b", name_lower)
      连续 4 位以上数字 + "." + 字母 的域名样式（PRD 原文"含 4 位以上连续数字的域名样式"）
   else 图片 ≥ 20MB / 其他 → role=other（不处置）
```

**主视频"评分"说明**：PRD 5.1 是**规则**不是打分，必须保证"含唯一视频文件的文件夹 → 主视频准确率 100%"。因此本文实现**纯规则**，不做阈值加权；另输出一个仅供展示/调试的分数 `main_confidence = (main.size/total, n_video, keyword_hits)`，**不参与任何判定**（避免"打分决定一切"导致 P0-2② 不可测）。关键词只用于广告，永不影响主视频归属（主视频在 P2 就已经定下来了，且 `main` 不会被 P3 覆盖）。

### 6.7 文件名归一化 `norm_title`

```
输入 name（含扩展名）
1. 去扩展名：stem = name[:name.rfind('.')] if '.' in name[1:] else name
2. 全小写
3. 去复制标记（循环到不变）：
   r"\(\d{1,2}\)$" / r"（\d{1,2}）$"        # 沙丘2 (1)
   r"[ _-]*(副本|复件|copy|复制)$"           # 含 " - 副本"、"_final copy"
   r"[ _-]*final[ _-]*copy$"
   r"[ _-]*new$"（仅当剩余长度 ≥ 6，避免把 "new" 当片名删掉）
4. 去分辨率/编码/音轨标签（词边界）：
   {1080p,2160p,4k,8k,720p,480p,hd,uhd,fhd,bluray,blu-ray,bdrip,brrip,web-dl,webrip,
    hdtv,dvdrip,remux,x264,x265,h264,h265,hevc,avc,aac,ac3,dts,ddp,atmos,hdr,dv,
    10bit,8bit,60fps,50fps,25fps,ch,5.1,7.1,hq}
5. 去 URL / 站名 / 域名：
   r"[a-z0-9][a-z0-9-]*\.(com|net|org|cc|tv|me|xyz|top|vip|cn|la|info|io|co)\S*"
   r"www\.[^\s]+"   r"@[\w.-]+"
6. 去括号内容：r"\[[^\]]*\]" r"\([^)]*\)" r"【[^】]*】" r"〔[^〕]*〕"
7. 只保留 [0-9a-z\u4e00-\u9fff]（去空格、标点、下划线、连字符）
8. 结果为空 → 回退到 "步骤1的 stem 小写去空格"
```

**相似度**：`difflib.SequenceMatcher(None, a, b).ratio() >= 0.85`

- **廉价前置剪枝**：`if 2*min(la,lb)/(la+lb) < 0.85: return 0.0`（`ratio()` 的理论上界就是这个值，剪掉后仍严格等价）。
- **使用位置**：只用于 ① `title` 的展示名归并 ② `name_only` 组（探针全失败时按名归组）③ 同桶内"是否同名异写"的标注。**不用于主归组**（主归组靠内容证据，见 §4.2）。
- **O(n²) 控制**：只在 `head_fp` 桶内（`≤ group_limit` 个）与"探针失败的孤立份"之间算；后者数量级通常 < 20，且先按 `len(norm)//2` 分桶再两两算，最坏 `20 × 20 / 4` 次，可忽略。

### 6.8 "保留不变量"的校验层级（I1 展开）

| 层 | 位置 | 校验内容 | 失败表现 |
|---|---|---|---|
| L1 计划期 | `videos.build_plan()` | `assert_keep_invariant` | `actions.*.enabled=false` + `reason`；按钮置灰（P0-10） |
| L2 提交期 | `server._video_execute()` | token + plan 存在 + 重新 `assert_keep_invariant` | 403/400，`results=[]` |
| L3 执行期 | `executor.execute_video_plan()` | 逐个单元 `video_guard`；**单元执行前**再算一次该组剩余主视频数 | `result="blocked"`，该单元跳过，其余继续 |
| L4 事后期 | 同上，每个单元后 | 统计该组 `os.path.exists(main)` 的份数 == 0 → 记 `log_action(..., "INVARIANT_BREACH")` 并停止该组后续单元 | 剩余单元全部 `skip`，响应里 `invariant.violated += 1` |

---

## ⑦ 性能预算

### 7.1 每阶段读盘量（500 个视频 / 2 TB，机械盘 ~120 MB/s）

| 阶段 | 读量公式 | 估算 | 定位次数 | 估算耗时 |
|---|---|---|---|---|
| V0 分类 | 0（复用 `FileRec` + `DirIndex`） | 0 B | 0 | < 0.2 s |
| V1 探针（head 256KB） | `n × 256KB` | 125 MiB | n | 2~4 s（排序后近似顺序） |
| V1 探针（tail ≤1MB） | `n × 1MB`（全零可疑文件才扩展） | 500 MiB | n | 4~8 s |
| V2 候选 | 0 | 0 B | 0 | < 0.05 s |
| V3 L2 尾块 | `P × 256KB` | 60 对 → 15 MiB | 2P | < 1 s |
| V3 L3 抽样 | `P × 8MB` | 60 对 → 480 MiB | 8P | 4~6 s |
| V4 L4 逐字节 | `Σ min(2 × len(A), cap)`，受全局 24 GiB 预算（★ 裁定后） | ≤ 24 GiB | 2 × 已证对数 | 40~55 s（单组 ≤ 90 s） |
| V5~V7 | 0 | 0 B | 0 | < 0.3 s |
| **合计** | | **≈ 1.1 ~ 7.2 GiB** | `≈ 1200 + 2P` | **50 ~ 75 s** |

### 7.2 5000 个视频 / 1 TB（PRD P0-14②：≤ 3 分钟）

| 项 | 全探针模式 | 省 IO 模式（`tail_scope="candidates"`） |
|---|---|---|
| V1 head | 5000 × 256KB = 1.2 GiB | 同左 |
| V1 tail | 5000 × 1MB = 4.9 GiB | 仅候选组 + 有残留份 ≈ 600 × 1MB = 0.6 GiB |
| V3 | `P` 更大（~300 对）→ 2.4 GiB | 同左 |
| V4 | 全局 24 GiB 预算（★ 裁定后） | 24 GiB 上限 |
| **合计** | **≈ 14 GiB / 110~150 s** | **≈ 10 GiB / 70~100 s** |
| 定位次数 | 1 万次（排序后 ~4ms）≈ 40 s | 6000 次 ≈ 24 s |

**自动切换**：`n > 2000` 时默认进省 IO 模式（`tail_scope="candidates"`），并在界面"判定说明"里注明"大量文件时不做尾部空白检查，未完整主要靠下载残留与内容前缀识别"（诚实降级，不静默）。

### 7.3 线程与增量

| 项 | 建议值 | 理由 |
|---|---|---|
| `probe_workers` | 机械盘 1~2，SSD 4~6；**同一卷的任务固定在同一线程** | 避免同盘抢磁头；`Scanner._pool` 已有的分片模式可复用 |
| L4 比对线程 | 1（默认串行）+ 按组并发不超过 workers | 大顺序读，多线程无收益且加剧碎片 |
| 二次扫描 | **≈ 0 字节**（`video_fp` 四元组全命中） | 满足 PRD 8.1 增量 ≤ 30% 时长；首次后 `head_fp`/`tail_fp`/`zero_run` 全部命中缓存 |
| 内存 | +`n × ~400B`（VideoFile/VideoPart `__slots__`） | 5 万视频 ≈ 20 MB，远低于 1.5 GB 预算 |
| 超时 | 单组 90 s / 单组 8 GiB / 全局 24 GiB（★ 裁定后，F4 保证 `预算 ≥ 2×单组`）/ `/api/stop` 随时中断 | 三者先到为准；撞全局预算的组数记 `video_io_budget_hit` |

### 7.4 `stats` 新增字段（同时进 `/api/state` 与 `/api/result`）

```jsonc
"video_groups": 7,
"video_parts": 23,
"video_incomplete": 9,          // status=incomplete 的份数
"video_suspect": 4,
"video_noref": 3,
"video_unknown": 2,
"video_protected_skip": 23,     // !!! 文件数 + 受保护主视频份数
"video_multi_main": 5,          // 多正片文件夹数（未纳入归集）
"video_too_small": 2,           // <1MB 未参与比对的主视频数
"reclaim_video": 73452000000,   // Σ reclaim_unique
"video_overlap": 12582912000,   // 跨 Tab 重叠扣除量
"video_io_bytes": 7730941132,   // 本层实际读盘量（可观测性，也便于 QA 断言"没做全盘哈希"）
"video_seconds": 63.4,
"root_errors": {"H:\\": "设备未就绪"}   // P0-1④
```

---

## ⑧ 失败与降级

### 8.1 逐场景状态与提示（对齐 PRD 5.2 / P1-6）

| 场景 | 检测 | `status` | `evidence.code` | 用户可见文案 | 可处置 |
|---|---|---|---|---|---|
| 文件被下载器独占（共享冲突） | `open` 抛 `PermissionError/OSError(32)` | `unknown` | `R1` | "读不了，可能是被下载器占用了（关闭下载器后可再试）" | 否 |
| 无权限 | `OSError(13)` | `unknown` | `R1` | "没有读取权限，已跳过" | 否 |
| 分析中途文件消失 | `stat`/`open` → `FileNotFoundError` | 该 part 直接移除 | — | 组内计数自动减 1，日志记一行 | — |
| 路径过长 | 由 `util.long_path` 处理；仍失败 | `unknown` | `R1` | "路径过长，无法读取" | 否 |
| 跨盘同组 | `part.drive` 不同 | 正常 | — | 组内显示两个盘符 chip（P0-1③） | 是（各盘独立走回收站） |
| 网络盘 / UNC | `util.is_remote_path` | 正常（可分析） | `N1` | "网络位置不支持回收站，这份只能导出清单，不能删。" | **否**（复选框置灰，P1-4） |
| 超出单组比对上限 | `cmp_prefix` 返回 `cap` | `suspect`/`unknown` | `C1` | "未验证（超出比对上限）：3.1 GB 需要逐字节核对，建议点『深度校验』" | 否 |
| 超出单组份数上限（>8） | 分桶后 slice | `unknown` | `L1` | "还有 3 份超出比对上限，未做内容核对，不作建议。"（PRD 7.4 末条逐字） | 否 |
| R 命中但整组无更大份 | 状态机第 3 条 | `incomplete` | `U1` | "没下完：同目录有 X.td。组内只有这一份，不建议删。" | 否（I1 挡住） |
| 整夹含 `!!!` | 分类 P0-d | `protected` | `P1` | "受保护-不可处置（该文件夹含终端防护诱饵文件）" | 否 |
| 盘根/系统目录/扫描根 | 分类 P0-a/b/c | `protected` | `P1` | "系统位置，不参与处置，也不计入可回收空间" | 否 |
| 多正片文件夹 | 分类 P2 | 不产生组 | — | 汇总条："有 5 个文件夹含多个正片，未纳入归集" | — |
| 主视频 < 1 MB | 分类 P2 | `noref` | `V1` | "体积过小（<1MB），不参与内容比对" | 否 |
| 回主流程异常 | `try/except` 包住整个 V0~V7 | — | — | `stats.video_error`，其余三层结果照常返回 | — |

### 8.2 全局降级原则（写进代码注释，防后人"优化"掉）

```
1. 拿不准就降级成 疑似/无法判定，绝不为了给结论去读更多字节。
2. 任何 cap/deadline 命中 → selectable=false，且不进任何批量预设。
3. 探针二次扫描必须走缓存；缓存未命中比例异常高（>90%）时记日志（可能是 mtime 抖动）。
4. 视频层任何异常都不允许影响 v2.0 三层结果：_video_stage 整体 try/except，
   失败只写 stats.video_error。
```

---

## ⑨ 任务列表

> 分组原则：按**层**划分，每层一个可独立自测的里程碑；不按单文件拆。
> 依赖尽量压平：T02 只需 T01，T03 只需 T01+T02，T04 只需 T03 的契约（可并行启动）。

### T01　基础设施：指纹原语 + 缓存表 + 路径工具　`P0`

| 项 | 内容 |
|---|---|
| 改哪个文件 | `src/dedupe2/hashing.py`（追加 4 个函数，**不改已有 4 个**）、`src/dedupe2/library.py`（`SCHEMA_VERSION=2` + `video_fp` 表 + 3 方法）、`src/dedupe2/util.py`（`drive_type` / `is_remote_path` / `split_name_ext`） |
| 加什么 | `head_fp()` / `tail_probe()` / `aligned_block()` / `cmp_prefix()`；`get_video_fp()` / `put_video_fp()` / `video_fp_stats()`；3 个 util |
| 关键约束 | `head_fp` **不得混入 size**；`HEAD_FP_LEN=256KB < 1MB`；`tail_probe` 单文件读量 ≤1MB（全零才扩展至 8MB）；`cmp_prefix` 必须支持 `cap_bytes` + `deadline` |
| 依赖 | 无 |
| 自测 | ① 3 个文件构造前缀关系，`head_fp` 前 256KB 相同 → 指纹相同；② 差一个字节 → 指纹不同；③ `cmp_prefix` 在 cap=1MB 时对 4MB 对返回 `cap`；④ 旧库（schema=1）打开后自动建表且历史行数不变 |

### T02　视频分析引擎　`P0`

| 项 | 内容 |
|---|---|
| 改哪个文件 | `src/dedupe2/videos.py`（**新建**，约 900~1100 行）、`src/dedupe2/scanner.py`（L135 / L182 / L264 / L282 / L323 后插 4.7 / L330 / L349 的 L408 / L575 后新增方法）、`src/dedupe2/__main__.py`（3 个参数 + `_brief`） |
| 加什么 | 数据结构四件套（`VideoFile`/`VideoPart`/`VideoGroup`/`VideoPlan`）；纯函数集（`norm_title`/`name_similarity`/`is_subtitle`/`ad_reason`/`classify_folder`/`zero_run_of`/`decide_status`/`pick_keeper`/`assert_keep_invariant`）；`VideoAnalyzer` 的 V0~V7 八个阶段；`Scanner._video_stage()` |
| 关键约束 | 视频**不进** `_file_funnel` 全量哈希；`_persist` 不动；探针按 `(serial, dir, name)` 排序；`stop` 每 200 个文件查一次 |
| 依赖 | T01 |
| 自测 | 造 8 类样本：前缀对 / 同尺寸同内容 / 尾部 1.5MB 全零 / 同片头不同正片（第 300KB 差一字节）/ 单份+残留 / 单份无残留 / 含 `!!!` 夹 / 多正片夹 → 断言组数、每份 status、`video_io_bytes` 上界 |

### T03　处置执行 + HTTP 契约　`P0`

| 项 | 内容 |
|---|---|
| 改哪个文件 | `src/dedupe2/executor.py`（末尾追加 `video_guard()` + `execute_video_plan()`，**旧方法一行不改**）、`src/dedupe2/server.py`（L44 / L48 / L105 / L219 / L293 / L305 后 4 条路由 / **L321 `_execute` 入口拒绝 videos**） |
| 加什么 | `build_plan()` 的 4 个 action 落地 + `preview`/`execute`/`deep_verify`/`export` 四条路由 + token 两段式 + `plan` TTL |
| 关键约束 | `execute_video_plan` 执行前重算 keeper 并跑 I1；`_execute` 必须显式拒绝 `kind=="videos"`；每个单元写 `log_action` |
| 依赖 | T01（`lib.log_action`）、T02（`VideoGroup`/`build_plan`/`assert_keep_invariant`） |
| 自测 | ① `dry_run` 后文件系统零变化（比对前/后 `os.stat` 快照）② 构造"只有一份未完整"的组 → 动作 A 返回 `enabled=false` 且 `reason` 非空 ③ 无 token 调 execute → 403 ④ `kind=videos` 打 `/api/execute` → 400 ⑤ 含 `!!!` 夹跑 A/B/C 三动作 → `!!!` 文件 mtime 与路径不变 |

### T04　第四个 Tab（前端）　`P0`

| 项 | 内容 |
|---|---|
| 改哪个文件 | `src/dedupe2/ui.html`（单文件前端，按 5 个改动块推进：Tab 骨架 → 列表行 → 组详情 → 动作/预设 → 预览弹层） |
| 加什么 | `renderVideos()` / `toggleV()` / `pickV()` / `presetIncomplete()` / `presetAds()` / `videoPreview()` / `videoExecNow()` / `toggleAds()` / `deepVerify()`；`updateDock`/`selAll`/`exportCsv`/`callExec` 的 videos 分支；`S.videos/vsel/vopen/vfilter/vorder` |
| 关键约束 | ① **`callExec` 必须拦住 `S.tab==='videos'`**；② 默认零勾选（`S.vsel` 空）；③ 动作单选默认 `export_only`；④ `status_color` 由服务端给，JS 不写判定表；⑤ 字幕行置灰不可批量选中；⑥ 切 Tab 不清 `S.vsel` 与其它 Tab 的 `S.data` |
| 依赖 | T03（契约）。可与 T03 后半并行：先用 §3.3 的 mock JSON 起页面 |
| 自测 | 4 个 Tab 全部能渲染；空态有文案；详情页 7 项信息不缺（P0-8）；预设按钮勾选结果与 PRD 7.3 一致；预览弹层显示 3 项检查（保留/保底/超限） |

### T05　测试与回归　`P0`

| 项 | 内容 |
|---|---|
| 改哪个文件 | `tests/test_videos.py`（**新建**）、`tests/make_video_fixtures.py`（**新建**）、`tests/test_core.py`（追加回归断言） |
| 加什么 | 纯函数单测（§10.1 全部）；端到端断言（构造已知答案）；`test_core.py` 追加"视频层不改变 v2.0 三层结果"的对照断言（同一样本跑 `--no-video` 与默认，`files/dirs/progs` 三组计数必须完全相等） |
| 关键约束 | 样本必须**构造已知答案**（SOP G4），不能"看起来对"；样本体积要小（用稀疏文件/`truncate` 造假大文件，避免测试集占 TB） |
| 依赖 | T02、T03 |
| 自测 | 全绿；且 `test_core.py` 原 12 条断言不变 |

### 9.1 依赖图

```mermaid
graph LR
    T01["T01 基础设施<br/>hashing / library / util"] --> T02["T02 分析引擎<br/>videos.py + scanner 挂接"]
    T01 --> T03["T03 处置与接口<br/>executor / server"]
    T02 --> T03
    T03 --> T04["T04 前端第四 Tab<br/>ui.html"]
    T02 --> T05["T05 测试与回归<br/>tests/*"]
    T03 --> T05
    T04 -.->|"契约联调"| T05
```

关键路径：T01 → T02 → T03 → T04（4 层）。T05 在 T02/T03 就绪后即可开始，与 T04 并行。

---

## ⑩ 给 QA 的测试锚点

### 10.1 必须能独立单测的纯函数（无文件系统依赖）

| 函数 | 断言点 |
|---|---|
| `norm_title(name)` | `"沙丘2 (1).mkv"` → `"沙丘2"`；`"沙丘2.mkv"` → `"沙丘2"`（两者相等）；`"The.Wandering.Earth.3.2027.2160p.BluRay.x265.mkv"` → 不含 `2160p/x265/bluray`；`"电影[www.abc.com].mkv"` → `"电影"`；空/纯符号 → 回退非空 |
| `name_similarity(a,b)` | **可达阈值的锚点**：`"流浪地球3"` vs `"流浪地球"` → **0.8889 ≥ 0.85**；`"duneparttwo2024"` vs `"dunepart22024"` → **0.8571 ≥ 0.85**；`"沙丘2"` vs `"流浪地球3"` → 0；**反例（必须写进测试防回归）**：`"流浪地球3"` vs `"流浪地球3-高清"` → **0.0**（归一化后长度 4 vs 6，`ratio` 上界只有 `2×4/(4+6)=0.80`，永远到不了 0.85，被前置剪枝直接返回 0）。★ 结论要写进注释：**阈值作用在归一化后的串上，给短名加后缀不构成高相似；长串子集不算相似** —— 想靠"名称相似"召回，只能靠归一化把后缀/标签先剥掉（`沙丘2.2160p.BluRay.x265` 与 `沙丘2.1080p.WEB-DL.x264` 归一化后都是 `沙丘2`，走的是**相等**而不是相似）。剪枝分支与 `ratio()` 严格等价（≥ 200 组随机串对照） |
| `is_subtitle(ext)` | 7 个扩展名全 True；`.mp4/.txt` False |
| `ad_reason(f, main, total)` | 视频 = 主视频 9.9% → ad；= 10.0% → **不判广告**（边界取等号规则必须固定，本文取 `<`，即 10.0% 不算广告）；图片 19MB → ad，20MB → other；txt 0.99MB → ad，1MB → other；`.url` 任意大小 → ad；名字含"扫码" → ad；**名字含 `关注` 的 `.srt` → 必须是 `sub` 不是 `ad`**（P0-2③） |
| `classify_folder(files, ctx)` | 唯一视频夹 → main 准确率 100%（≥50 夹人工样本）；10 集等大 → `multi_main=True`；含 `!!!` → 整夹 protected 且 roles 全 protected |
| `zero_run_of(buf)` | 全 0 → len；`b"\0"*1048576+b"\1"` → 0（不在末尾也算，按"区间内最长连续"）；恰好 1048575 → 不计；1048576 → 计 |
| `decide_status(part, group)` | 单份无证据 → `noref`（**不得 complete**，P0-4③）；单份有残留 → `incomplete`；有前缀证据 → `incomplete`；0.94×max 且无前缀 → `suspect`；0.95×max → 不进 S2；读失败 → `unknown`；**`blocked`（未比对/中断）→ `unknown`、`capped`（超上限但抽样一致）→ `suspect`（★ 实现口径，两者不同）**；U1+S1 同时命中 → `incomplete`（优先级）；受保护 → `protected`（不入 5 状态统计） |
| `pick_keeper(group)` | complete 优先于更大体积的 suspect；全 unknown → None |
| `assert_keep_invariant(group, units)` | 4 个拒绝分支各 1 例：删 keeper 文件 / 删 keeper 目录 / 删光全部 / 单份组 |
| `cmp_prefix(...)` | 完全相同 → `same`；第 1 字节不同 → `diff` 且 `at=0`；末字节不同 → `diff`；`待比字节数 > cap` → `cap` 且 `compared ≤ cap`；deadline 已过 → `cap` |

### 10.2 P0 需求 → 可断言点

| P0 | 断言点（测试怎么写） |
|---|---|
| P0-1 | ① 传 5 个 root，全部出现在结果 `part.drive` 集合里；② 每个 part `drive` 非空；③ 构造 D:/E: 各一份同片 → 同 `group.id`；④ 构造一个不存在的 root（如未插的盘符）→ 其余 root 结果正常且 `stats.root_errors` 有该 key |
| P0-2 | ① 每个夹的所有文件 `role ∈ {main,ad,sub,other,protected}`；② 50 个"唯一视频夹"样本 → main 命中 50/50；③ 7 类字幕样本放进"名字含 www./关注/扫码"的夹 → `role` 全为 `sub`，`ads` 列表长度 0（**误判数 = 0**）；④ 含 `!!!` 的夹 → 所有文件 role=protected，且 `stats` 里不含它们的体积 |
| P0-3 | ① 5 个"同片不同广告、文件夹名全不同"的样本 → 同一组，召回 ≥ 85%（≥40 组人工样本），误归组 = 0（构造 3 组"同片头不同正片"必须不在同组）；② `count` 与 `total_h` 有值；③ 造 10 份同片 → `count=8`、`overflow=2`，且 overflow 份 `selectable=false`、不计入 `reclaim` |
| P0-4 | 5 个状态每个至少 1 个构造样本；`incomplete`/`suspect` 的 `evidence` 长度 ≥ 1；单份无证据 → `noref`；`status_text` 与 `evidence[0].text` 出现在渲染结果的 HTML 字符串里（P0-8） |
| P0-5 | 8 种残留后缀各 1 例（`.tmp .part .!ut .crdownload .downloading .td .bc! .xltd`）→ `status=incomplete` 且 `evidence[0].text` 含残留文件名；该残留文件**不在**任何 `units` 中；大小写混写样本（`X.TD`）也命中 |
| P0-6 | ① 严格前缀对（10MB，前 4MB 完全一致）→ 小者 `incomplete`、`evidence_level=prefix`；② 差 1 字节（在第 4MB 内）→ 不判（`suspect` 或 `noref`）；③ 0.9MB 前缀 → 不判 U2；④ 同片头（前 300KB 相同）不同正片 → 不归组（关键反例）；⑤ 前缀对但名字完全不同（`a.mkv` vs `b.mkv`）→ 仍归组（头部采样一致） |
| P0-7 | ① 尾部 1.5MB 全零 → `suspect` + 证据含"空白"；② 0.99MB 全零 → 不判；③ 0.94×max 无前缀证据 → `suspect`；④ 两个预设按钮执行后 `S.vsel` 里**不含**任何 `suspect` 的 part id |
| P0-8 | 对每组渲染结果做字段存在性断言：`title/parts[i].path/parts[i].drive/parts[i].status_text/parts[i].ads_count/reclaim/reclaim_h/warnings`，缺失数必须 = 0 |
| P0-9 | 4 个 action 各有 1 个可执行样本；`default_checked` 全为 false；`export_only` 是默认单选；**回归**：对全部组跑 A/B/C 三动作的 preview，`units` 中不含任何 `keeper_id` 对应路径 |
| P0-10 | 构造"组内 1 份 incomplete + 1 份 protected"→ A 按钮 `enabled=false`；构造"组内仅 1 份 incomplete"→ A 按钮 `enabled=false`；直接构造违反 I1 的 plan 交给 executor → 返回 `ok=false` 且**零文件改动** |
| P0-11 | ① 扫描结束后 `S.vsel.size == 0` 且服务端 `actions` 全 `enabled` 但 `units` 为空；② 任何 execute 请求不带 token → 403；③ dry_run 前后 `os.stat` 快照完全一致（mtime/size 全同） |
| P0-12 | `!!!` 文件：跑 4 动作 + 2 预设，断言 `st_mtime_ns` 与路径不变；含 `!!!` 夹内其它文件也不变；`D:\`、`C:\Windows`、`C:\Windows\System32`、扫描根 → `protected=true` 且 `occupied` 不计入 `reclaim`；`stats.video_protected_skip ≥ 23`（构造 23 个诱饵） |
| P0-13 | 代码审查：`videos.py` 内禁止出现 `os.remove/os.unlink/shutil.rmtree`（grep 断言）；实操：删除后能在回收站找到 |
| P0-14 | ① 监控 `stats.video_io_bytes ≤ 7.5 GiB`（500 样本），且**不存在**对任一视频的 `full_hash` 调用（mock `hashing.full_hash` 断言未被调用）；② 5000 样本 ≤ 180 s（可用稀疏文件构造）；③ 造"待比字节数 > cap"的对 → `evidence_level ∈ {sample, blocked}` 且 `selectable=false`；④ 扫描中途 `/api/stop` → 已出组数 > 0 且服务不崩 |
| P0-15 | ① 第 4 个 Tab 徽标 = `len(items)`；② 切 Tab 后 `S.data.files.length` 不变；③ 构造"夹同时在重复文件夹结果里"→ `overlap_dir=true` 且 `stats.reclaim_video` 用的是 `reclaim_unique`（并断言 `reclaim_unique < reclaim_raw`） |

### 10.3 回归红线（防把 v2.0 改坏）

```
1. tests/test_core.py 原 12 条断言全部不变通过。
2. 同一样本 `--no-video` vs 默认：files/dirs/progs 的组数与 reclaim 完全相等。
3. `_file_funnel` 的 sample 级结果不变（只有视频的 full 被跳过）。
4. 旧 data\dedupe.db（schema=1）打开 → 自动建 video_fp 表，files 行数不变，actions 表内容不变。
5. ui.html 三个旧 Tab 的交互（全选/清空/导出/预览/执行）功能不变。
```

---

## ⑪ 待明确事项（与 PRD 的文字冲突，需 PM 裁定；本文已给出落地默认值）

| # | 冲突 / 空白 | PRD 原文 | 本文落地默认值 | 影响 | 建议 |
|---|---|---|---|---|---|
| **Q-A1** ✅**已裁定** | **2 GB 比对上限 vs 场景 1（3.1 GB 未完整件）** | P0-14③「单组比对默认 2 GB 或 30 秒」；P0-6① 要求"逐字节完全一致" | **裁定：上调为 8 GiB / 90 秒，全局预算 24 GiB**，并用代码级不变量 F4（`io_budget ≥ 2×cmp_cap`，违反则自动抬升）保证单组上限不被全局预算架空 | 场景 1 现在能拿到"未完整（逐字节已证）"，代价是最坏单组 8 GiB 读盘（机械盘 70~90 s），由 deadline 兜底 | 已落地，详见 §12 第 1、2 条。PRD 文本若要保持一致，建议同步改 P0-14③ 的默认值 |
| **Q-A2** | **"已完整"定义可命中多份** | 5.2「组内存在另一份，且本份包含了对方全部内容」→ 含 3.1G 的 17G 份也算"完整" | 按字面实现，允许多份 `complete`；`keeper` 取 `complete` 中体积最大者；`reclaim` 只扣 keeper 一份 | 组里可能出现 2 个绿标"已完整"，用户困惑；且第二个 complete 份无法被动作 A 清理 | 建议 PM 明确：`complete` 是否应改为"组内没有更大的份包含本份"（即只允许 1 份 complete，其余标 `suspect`/`unknown`） |
| **Q-A3** | **字幕 vs 广告关键词** | 5.1 表按顺序"主视频 → 广告 → 字幕"，广告规则⑤含"关注 / www. / 更多"等词 | **字幕优先于广告**（`role=sub` 在广告规则之前判定） | 若不这样，文件名带站名的 `.srt` 会被判广告 → 直接违反 P0-2③"误判数 = 0" | 建议在 PRD 5.1 表里把「字幕」行上移到「广告」之前，并注明"P0 断言优先于表格顺序" |
| **Q-A4** | **未完整是否必须有更大的 candidate** | 5.2「未完整：命中 U1 或 U2，**且组内存在一份比它更大的候选**」；P0-5①「有残留 → 状态 = 未完整」 | 按 P0-5（有残留即 `incomplete`，即使组内只有 1 份）；此时 `selectable=false`（I1 挡住），文案 "组内只有这一份，不建议删" | 与 5.2 文字不一致；但场景 3 的期望正是"标出没下完、但不建议删" | 建议 5.2 的"且组内存在更大候选"改为"且组内存在更大候选（无候选时仍标未完整但不可处置）" |
| **Q-A5** | **"仅采样相似"该给什么状态** | 5 个状态没有覆盖"组内多份、仅头+尾采样一致、中段未核" | 记 `unknown` + 证据 `M1 "与其他份只有采样相似，未逐字节核对"`，`selectable=false` | 语义上更像"未验证"而不是"读不了" | 建议新增第 6 状态「未验证」或在 5.2 的"无法判定"里补一条原因"仅采样相似" |
| **Q-A6** | **动作 C 的"全组最完整那份"如何判定** | 7.2 条件③「该夹内主视频不是全组唯一/最完整的一份」 | 实现为「存在另一份 `complete` 且 `size ≥` 本夹主视频」 | 若有 2 份 complete 且体积相同，则两份都可被 C 清（只要互为不同夹）—— 可能删到"同样完整"的那份 | 建议 C 额外加一条：`keeper` 必定保留，且删除后该组 complete 数 ≥ 1（本文已按此实现，需确认） |
| **Q-A7** | **网络盘识别口径** | P1-4「UNC / 映射网络盘」 | `GetDriveTypeW==4` 或路径以 `\\` 开头；两者任一 → 只读 | 少数 NAS 以 `\\?\UNC` 形式挂载可能漏判 | 建议接受；漏判时仍有 `guard()` 与回收站失败兜底 |
| **Q-A8** | **`/api/video/execute` 是否也要出"预览清单"才算合规** | P0-11②「每次处置前必须展示预览清单」 | 两段式：preview 返回 token → execute 必须带 token，否则 403 | 前端若不弹层直接调 execute 会失败 | 已由协议强制，无需 PM 决策，仅告知 |
| **Q-A9** | **P1-5 结果持久化未纳入 P0 任务** | P1-5「关闭程序重开，上次结果仍在」 | 仅在 `library.set_meta/get_meta` 留接口 + 存 `last_scan_ts`，**不实现整份结果回放** | P1-5 本版可能不达标 | 若必须交付，需在 T03 增 40 行：把 `res.video` JSON 写 `meta` 表、启动时读回。建议评估后再排 |

---

## 附录 A　常量表（唯一真源，实现时必须集中在 `videos.py` 顶部）

```python
# 与 PRD 一一对应的阈值，禁止散落在函数里
MAIN_SHARE        = 0.50          # 5.1 主视频占比
AD_VIDEO_RATIO    = 0.10          # 5.1 广告视频占比（严格小于）
AD_IMAGE_MAX      = 20 * 1024**2  # 5.1 广告图片上限（严格小于）
AD_TEXT_MAX       = 1024**2       # 5.1 广告文本上限（严格小于）
SUB_EXTS          = {".srt",".ass",".ssa",".sub",".idx",".vtt",".sup"}
VIDEO_EXTS        = {"mp4","mkv","avi","wmv","mov","flv","f4v","ts","m2ts","mts",
                     "rmvb","rm","webm","mpg","mpeg","m4v","3gp","vob","asf","divx","ogv"}
RESIDUE_SUFFIX    = (".tmp",".part",".!ut",".crdownload",".downloading",".td",".bc!",".xltd",".downloading!")
PREFIX_MIN        = 1024**2       # 5.2 U2 最小前缀长度
SIZE_RATIO_SUSPECT= 0.95          # 5.2 S2
ZERO_SCAN_MAX     = 8 * 1024**2   # S1 检查范围上限
ZERO_SCAN_PCT     = 0.05          # S1 检查范围比例
ZERO_MIN_RUN      = 1024**2       # S1 连续 0 区下限
GROUP_LIMIT       = 8             # 5.3③ 默认，可配 4~16
SIM_THRESHOLD     = 0.85          # 5.3① 名称相似度
HEAD_FP_LEN       = 256 * 1024    # ★ 必须 < PREFIX_MIN
TAIL_FP_LEN       = 128 * 1024
CMP_CAP_BYTES     = 8 * 1024**3   # ★ 裁定后（原定 2 GiB），见 §12 / Q-A1
CMP_CAP_SECONDS   = 90            # ★ 裁定后（原定 30）
VIDEO_IO_BUDGET   = 24 * 1024**3  # ★ 裁定后（原定 6 GiB）；F4: >= 2 × CMP_CAP_BYTES
STATUS_RANK_VIEW  = {"complete":0,"suspect":1,"noref":2,"unknown":3,"incomplete":4}
STATUS_RANK_KEEP  = {"complete":4,"noref":3,"suspect":2,"unknown":1,"incomplete":0}
AD_KEYWORDS       = ["更多","最新地址","扫码","下载必看","解压密码","关注","公众号",
                     "www.","推广","最新电影","获取","资源","站长","加群"]
```

## 附录 B　界面文案约束（PRD 8.3「不出现哈希/SHA/Merkle/签名」）

- 服务端字段名可以是 `head_fp`，但**所有面向用户的 `text` 字段不得出现**：`哈希 / hash / SHA / blake / 指纹 / Merkle / 签名 / 采样`。
- 统一替换词：`hash` → "内容核对"；`head_fp` → "内容开头部分"；`cmp_prefix` → "逐字节核对"。
- QA 断言：把 `/api/result?kind=videos` 的整个 JSON 序列化后，`re.search(r"(?i)hash|sha|blake|merkle|签名|指纹", json_text)` 必须为 `None`（字段名 `head_fp/tail_fp` 除外，用白名单剔除）。

---

## ⑫ 实现落地差异（as-built，2026-10-27）

> **本文此处起为"实现已成事实"的回归记录**，与前面 §1~§11 的"设计意图"分属两层。
> 依据：逐行实读 v2.1 源码（`videos.py` 1981 行 / `server.py` 966 行 / `scanner.py` 731 行 /
> `executor.py` 594 行 / `hashing.py` 317 行 / `library.py` 407 行 / `ui.html`），QA 262 条断言全绿。
> **行号说明：本节引用的是 v2.1 实现的真实行号；原 §2.2 的"文件:行号"清单已随实现整体漂移（`videos.py`
> 从估算 900~1100 行长到 1981 行），不再逐条重排，按函数名检索即可。**

---

### 12.1 正文已修正的 7 处错误（写错了，会误导后来人）

| # | 位置 | 原稿（错） | 实际实现（对） | 为什么要紧 |
|---|---|---|---|---|
| 1 | §2.2(4) `scanner.py` | "在 L408~L415 的全量哈希候选处排除 `kind=="video"`" | **L382~L394 的 `by_size` 入桶处 `continue`**（`_file_funnel(..., exclude_video=True)`） | 只排第 2 级是错的：视频仍带 `sample` 进 `by_size`/`by_sample`，而漏斗按 size 分桶 + `hash_key(size,sample)` 定组 → 两个恰好同尺寸、采样摘要又相同的视频会产出**基于采样的假重复组**，同时白读 320KB。必须在入桶处排除 |
| 2 | §3.3 `VideoGroupDict.multi_main` | 有一个 `multi_main` 字段 | **已删除**（恒为 `False`：多正片夹根本不产生 `VideoGroup`，是死字段） | 死字段会诱导前端去读一个永远为假的值。信息改由 `stats.video_multi_main_folders`（+ 同值别名 `video_multi_main`）与顶层 `multi_main` 列表（≤50 条 `{dir,n_video,bytes}`）承载 |
| 3 | §5.2 preview 响应 | `checks` 是一个 list | **两个字段**：`checks` = 三键字典 `{keep_ok, floor_ok, over_cap}`；`checks_detail` = 三项 list `[{code:KEEP\|BAIT\|CAP, ok, text}]` | 只发 list 会让调用方解析中文文案；只发 dict 会让前端再写一套中文串。两个都要发 |
| 4 | §10.1 `name_similarity` 锚点 | `"流浪地球3"` vs `"流浪地球3-高清"` ≥ 0.85 | **实测 0.0**。归一化后长度 4 vs 6，`ratio` 上界 `2×4/(4+6)=0.80`，**数学上到不了 0.85**，被前置剪枝直接返回 0 | 这个锚点永远不可能通过，写进测试就是一条坏断言。已换成可达锚点：`"流浪地球3"` vs `"流浪地球"` = **0.8889**；`"duneparttwo2024"` vs `"dunepart22024"` = **0.8571**。并补了口径：**阈值作用在归一化后的串上，给短名加后缀不构成高相似** |
| 5 | §5.4 结果容器键名 | `AppState.result["videos"]` | **`result["video"]`**（单数） | 键名写错会让后来人往一个不存在的容器里写数据 |
| 6 | §5.4 deep_verify 语义 | `full_hash=false` 只补前缀逐字节 | **同尺寸对无条件整份逐字节**，与 `full_hash` 开关无关；同尺寸真一致 → `evidence_level="full"` | 3 块中段抽样只覆盖 33%/50%/75% 三个窗口，差在 300KB 处照样漏（QA 实测 5MB 同尺寸样本）。同尺寸时 `cmp_prefix(n=size)` 本身就是全量比对 |
| 7 | §4.6 / §10.1 状态机 | `capped`（超上限）→ `unknown` | **`capped` → `suspect`**（证据 `C1`「已核对的内容完全一致，但文件太大没做整份核对」）；`blocked`（未比对/扫描中断）才 → `unknown` | 两者混为一谈会让"只是没核完"的份被当成"读不了"，用户看到的文案与后续可处置性都不同 |

---

### 12.2 常量与不变量（实现定稿，附录 A 已同步）

| 常量 | 原设计 | 实现 | 原因 |
|---|---|---|---|
| `CMP_CAP_BYTES` | 2 GiB（PRD 默认） | **8 GiB** | PRD 的 2 GB 与自家场景 1（3.1 GB 未完整件，需读 6.2 GiB）数学冲突，按字面实现等于该场景永远出不来"未完整"。见 Q-A1 裁定 |
| `CMP_CAP_SECONDS` | 30 | **90** | 同上：8 GiB 在机械盘约 70~90 秒，30 秒会把上限重新压回 2~3 GiB |
| `VIDEO_IO_BUDGET` | 6 GiB | **24 GiB**（= 3×单组上限） | 见下条 F4 |
| **F4（新增代码级不变量）** | 无 | **`io_budget ≥ 2 × cmp_cap`，违反则自动抬到 `2×cmp_cap` 并写日志** | 单组上限 8 GiB 若被 6 GiB 的全局预算架空，"8 GiB 上限"就是一句空话：读一份 X 字节要读 2X（两份各一遍），3.1 GB 的份要 6.2 GiB。**把这条做成构造上不成立，比写在文档里靠人记更可靠**（实现位置：`videos.py` `VideoAnalyzer.__init__`，抬高时必定 `log()` 说明，不静默改配置） |
| `L3_MIN_SIZE` / `L3_BLOCK` / `L3_POSITIONS` | 正文只写"4×1MB，15/40/65/90%" | `8 MiB` / `1 MiB` / `(0.15,0.40,0.65,0.90)` | 提为常量，避免散落 |
| `MID_SAMPLE_POS` | 未定义 | `(0.33, 0.50, 0.75)` | 深度校验同尺寸对的中段抽样位置（3×1MB） |
| `--video-min-size` | 无下限说明 | **`floor = max(PREFIX_MIN, min_size)`**（`videos.py` `_folders` 内） | 参与内容比对的最小体积**只可抬高、不可低于 1 MiB**，否则 U2 的 1 MB 下限会被命令行参数悄悄破掉 |

---

### 12.3 预算分配顺序与可观测性（实现补充）

- **组按"预计可省体积"降序处理**（`_verify` 内 `_est(b) = Σsizes − max(sizes)` 排序），不是按目录遍历顺序。
  理由：预算用完之后的组只能停在"疑似 + 深度校验"，那预算就该花在省空间最多的组上，而不是撞运气。
- 撞到全局预算的组数记 **`stats.video_io_budget_hit`**，界面在汇总条给提示（"还有 N 组没核完"），
  避免用户只看到一堆"疑似"却不知原因。
- 被预算拦下的份：`capped=True` → 状态 `suspect` + 证据 `C1` + `selectable=false` + 该组 `warnings` 追加 `CAP`。

---

### 12.4 `reclaim` 语义变更（**推翻** §4.7(4) 与 §5.4 的旧口径）

| | 旧口径（原设计 §4.7(4)） | 新口径（实现，裁定 **S1**） |
|---|---|---|
| 公式 | `Σ已比对占用 − keeper占用 − 受保护占用` | **`Σ p.occupied`（`p.selectable` 且 `p.id ≠ keeper_id`）`− overlap_cut`** |
| 含义 | "理论上少占了多少" | **"用户当前真能勾选删掉的体积"** |
| 扣减 | 受保护、keeper | 受保护 / capped / unknown / noref / overflow 的份 `selectable` 本来就是 `false`，天然出局；只再减 `overlap_cut` |

**推翻原因（QA 实测反例）**：旧公式会把"四个动作全灰"的体积也算成可回收 —— 超限组 `reclaim` 报 4 MB，
但三个删除动作 `enabled=false`、`export_only` 才可用，顶部"视频可回收"因此虚高。

**为什么最终不用"三个动作里最大的那个"**（F4 那一版，曾被采纳后又推翻）：
动作 C 被 §12.5 的证据闸门收紧后，**两个内容完全相同的文件**（`same_as` 关系不产生 `evidence_level=full`，
它天然是 `sample`）会让动作口径算出 `reclaim=0` —— 但用户明明可以逐份勾掉一份，顶部显示 0
比虚高更让人困惑。S1 口径两边都治：`selectable=false` 的份不给算（不虚高），
能勾的份一定给算（不虚低）。

**推论表（写测试时按这个断言）**

| 份的状态 | 是否计入 `reclaim` | 说明 |
|---|---|---|
| `incomplete` | **计入** | 动作 A 的单元。`incomplete` 不可能同时是 `capped`/`blocked`（那两种会落到 `suspect`/`unknown`），所以必然 `selectable=true` |
| `complete` | 不计入 | 非 keeper 的完整份只能靠动作 C 或手动 |
| `suspect` | **计入**（`selectable=true` 即计） | S1 口径：`_cannot_delete` **不再**按 `evidence_level` 一刀切，只拦 `capped` / `not _selectable`。「疑似」份按 PRD 6.3 线框图保留复选框（☐ 只能逐条手动勾），因此要计入 —— 否则顶部"可回收"会低于"用户真能删掉的体积"。**代价**：这部分体积进不了动作 A（只收 `incomplete`）、也进不了动作 C（被 §12.5 闸门禁用），只能逐条手动删。旧口径（`"只有抽样证据，未逐字节核对"` 拦下 suspect）**已废弃，勿再引用** |
| `capped` / `blocked` / `overflowed` | 不计入 | `selectable=false` |
| `protected` / `noref` / `unknown` | 不计入 | 不可处置 |
| 广告文件 | 计入 | 动作 B 的单元 |

`overlap_cut`（与「重复文件夹/重复文件」重叠）在新口径之后扣，`reclaim_unique = max(0, 落地体积 − overlap_cut)`；
顶部 `stats.reclaim_video = Σ reclaim_unique`。

---

### 12.5 动作 C 的"证据闸门"（✅ **已实现**，v2.1 安全收紧 S2）

**为什么只卡 C、不卡 A/B**（这是本条规则的立论，别删）：
- 快扫对**同尺寸**两份只比头 256KB + 尾 128KB（PRD 5.3③ 的既定口径），于是「压制版 / 原盘版」
  这类同尺寸不同源的两份会被并成一组、且都判 `complete`；
- 逐份删（A）与删广告（B）都由用户逐条勾选，且有 `incomplete` 或广告清单这类确定性证据托底；
- **整夹删（C）一次性带走整个文件夹** —— 一旦组是"同尺寸撞车"，用户点一下就把另一个版本删了。
  **这是本工具唯一有真·误删风险的路径**，所以标准必须更高。

**规则（实现口径，可据此写断言）**：

> 动作 C 仅当组内**每份**（`protected` 的份不参与判断）`evidence_level ∈ {full, prefix}` 时可用；
> 否则禁用，`enabled=false` + `reason = "本组有 N 份只做了片段核对，请先点「深度校验」确认后再整夹处置"`
> 且 **`units=0` / `bytes=0`（零删除单元）**。动作 A、B 不受此约束。

**实现位置**：`_folder_evidence_gate(group)`（`videos.py`），在 `_action_state()` 的 `clean_folder` 分支调用。
两个容易做错的细节，实现里已固化：
1. **闸门必须判在 `n <= 0` 之前**，否则用户只会看到"按当前判定没有可清理的对象"，
   而看不到"先去做深度校验"这个唯一出口；
2. 禁用时把 `units`/`bytes` 显式置 0，而不是让 `pack()` 带出 `build_plan` 算出的非零值 ——
   否则界面会显示"可清理 3 个文件夹"但按钮是灰的。

**与原设计的差异**：原 §6.4 只写了"组内另有 ≥1 份已完整"这类 PRD 前置，没有证据等级要求；
本条是 v2.1 新增的安全收紧，PRD 里没有对应条目，**属于架构层加严（可以更严，不能更松）**。

**与 `reclaim` 口径的关系（读这里，别单独读一边）**：`_reclaim` 用的是"能勾选的份"口径（见 §12.4），
它**不走**这道闸门。因此"同尺寸 sample 组"顶部会显示可回收体积，而 C 被禁用、A 又只收 `incomplete`
—— **这是 S1 的预期语义，不是 bug**：这个体积对应"用户逐条勾选后真能删掉的空间"，而 C 是引擎代理判断，
标准更高。只有当产品明确要求"顶部显示的可回收必须 100% 能一键落地"时，才需要把闸门也接进 `_reclaim`；
那时顶部数字会变小。已列为待确认口径，不在本版改。

---

### 12.6 `deep_verify` 的实现细节（补充 §5.4）

| 项 | 实现 |
|---|---|
| 同尺寸对 | **无条件整份逐字节**（`cmp_prefix(n=size)`），与 `full_hash` 无关；一致 → `evidence_level="full"`，不一致 → **拆组**，被拆出的一份转成独立 `noref` 组 |
| 不同尺寸对 | 中段 3 块抽样 + 走已有 L4 前缀核对；通过 → `prefix` |
| 失败/超限 | 只记 `capped`，**不误判、不拆组** |
| 只读 | 全程不写不删；落库只有 R1 的已证前缀结论 |
| id 重排 | 校验后 `vg1..N` / `p1..pn` 重新分配 → 前端旧 id 全失效，再用旧 id 调 preview/execute 返回 **400「视频组 xxx 已失效（可能已重新扫描），请刷新后重试」** |
| 前端 | 有独立「深度校验」按钮，禁用态 + 进度提示；完成后自动刷新结果 |

---

### 12.7 内部结果容器与**序列化边界**（新增约束）

```python
result["video"] = {
    "groups":     [...],   # ✅ 唯一对外序列化的成品字典列表
    "stats":      {...},   # ✅ 对外
    "multi_main": [...],   # ✅ 对外（≤50 条 {dir,n_video,bytes}）
    "_groups":    [...],   # ❌ 活对象（VideoGroup），给 T03 的 build_plan/pick_keeper/assert_keep_invariant
    "_analyzer":  <obj>,   # ❌ VideoAnalyzer 实例（recompute / deep_verify 要用）
    "_dir_groups": [...],  # ❌ 跨 Tab 去重用的原始目录组
    "_file_groups":[...],  # ❌ 跨 Tab 去重用的原始文件组
}
```

**下划线键一律不得进 JSON**：`/api/result?kind=videos` 只返回 `groups` + `stats`；
`_groups` 里的 `VideoGroup/VideoPart/VideoFile` 不是可 JSON 化的类型，泄漏出去会 500 或暴露内部对象。
`_groups` 是服务端三个入口（preview / execute / deep_verify）取活对象的唯一入口，
深度校验后必须用 `recompute()` 的**返回值**回写 `_groups`，否则 `keeper_id` 与 id 会错位。

---

### 12.8 `stats` 字段全集（实现）

```jsonc
{
  // 计数
  "video_groups": 7,              "video_parts": 23,
  "video_incomplete": 9,          "video_suspect": 4,
  "video_noref": 3,               "video_unknown": 2,
  "video_groups_noref": 3,        // 只有 1 份且无可回收的组数（前端"无参照"筛选口径）
  "video_multi_main_folders": 5,  // ★ 新增：含多个正片的文件夹数
  "video_multi_main": 5,          // 同值别名（兼容旧调用）
  "video_too_small": 2,           // <1MB 未参与比对
  "video_overflow": 3,            // 超出单组上限的份数
  "video_protected_skip": 23,
  "video_deep_verified": 2,       // 已深度校验的组数
  // 空间
  "reclaim_video": 73452000000,   "video_overlap": 12582912000,
  // 可观测性（QA 断言"没做全盘哈希"用）
  "video_io_bytes": 7730941132,   "video_seconds": 63.4,
  "video_probe_cached": 480,      // ★ 探针缓存命中数
  "video_l4_cached": 6,           // ★ R1 已证前缀复用数
  "video_io_budget_hit": 2,       // ★ 撞全局预算的组数
  "root_errors": { "H:\\": "设备未就绪" }
}
```

---

### 12.9 R1 —— 二次扫描跳过 L4（实现，性能关键）

已证前缀结论落在**小份那一行**的 `video_fp.evidence` 里：

```jsonc
{ "prefix_of": [ ["E:\\影视\\沙丘2\\沙丘2.mkv", 24051816857, 1690000000.0] ] }
```

- 复用条件：**六元组全一致** —— 小份 `(path,size,mtime)` 与记录里的 `(big_path,big_size,big_mtime)`；
  任一方被改写都重算（安全性由调用方比对三元组保证，不是"信缓存"）。
- 每行最多保留 **8 条**（LRU 截断）：一个未完整件通常只对应一个完整件，多余的多半是历史同名文件，
  留着只会让 `evidence` 膨胀。
- 命中即跳过 L4 逐字节，计 `stats.video_l4_cached`。
- 文件消失/被判不同源时用 `clear_prefix_proofs()` 清掉，避免"删了又出现"复用旧结论。

---

### 12.10 `evidence.code` 全集（原 §3.3 枚举不全）

| code | 含义 | 出现的状态 |
|---|---|---|
| `U1` | 同目录有下载残留（同主名 + 残留后缀） | `incomplete` |
| `U2` | 是「X」那份的前 N（已逐字节证前缀） | `incomplete` |
| `S1` | 尾部 N 为空白（预分配未下完） | `suspect` |
| `S2` | 比组内最大份小 M%，且无逐字节证据 | `suspect` |
| `C1` | 只做了片段核对、未做整份核对（超出比对上限；`blocked` 与 `capped` 两种成因**共用此码**） | `suspect`（`capped`）/ `unknown`（`blocked`） |
| `R1` | 读不了（占用 / 无权限 / 已消失 / IO 异常） | `unknown` |
| `L1` | 超出单组比对上限（未比对） | `unknown` |
| `P1` | 受保护（`!!!` / 系统目录 / 盘根 / 扫描根 / 整夹保护） | `protected` |
| `M1` | 与其他份只有采样相似 | `unknown` |
| **`C`** | 内容最完整的一份 | `complete` |
| **`N`** | 只有这一份，无法判断 | `noref` |
| **`V1`** | 体积过小（<1 MiB），不参与内容比对 | `noref` |

> **界面文案约束（附录 B）是无例外的硬约束**：`text` 里不得出现「哈希 / 指纹 / 采样 / 抽样」等实现词。
> 上表每个 `text` 都已按此改写（例如 `C1` 写"已核对的内容完全一致，但文件太大没做整份核对"，
> 而不是"抽样一致"）。**不要为任何一个 code 开白名单例外** —— 一旦开口子，后来的人会顺着例外
> 继续往里加词，禁词表就形同虚设。词不合适就改词，不要改规则。
>
> QA 可直接对 `/api/result?kind=videos`、`preview`、`execute` 的全量 JSON 做正则断言
> （`哈希|指纹|采样|抽样`），命中即失败。**当前唯一已知遗留命中**：`server.py` 的
> `checks_detail[CAP]` 文案仍写着"%d 份只有抽样证据（超出比对上限），建议先做深度校验"
> —— 改词即可（→"…份只做了片段核对…"），**不要**为了它恢复白名单。

---

### 12.11 受保护夹**仍然产出 `VideoPart`**（与原设计相反）

原设计写的是"整夹 `protected` → 所有文件 `role=protected`，**不产生 VideoPart**"。
实现改为 **仍然产出 part，但 `status="protected"`**：

| 字段 | 值 |
|---|---|
| `status` / `status_text` | `protected` / "受保护-不可处置" |
| `selectable` | `false`（无复选框） |
| 计入 `status_count` | **否**（`sc` 只统计 5 个状态，protected 不计） |
| 计入 `reclaim` | **否**（`_keeper_obj` 把 protected 排除；`_cannot_delete` 直接拒） |
| 三个删除动作 | 全禁用（`keeper_id` 可能为 `None` → 全组动作禁用） |
| `export_only` | **可用**（清单要能导出来给用户看） |

**为什么改**：PRD 6.2 的列表行里有一行"受保护-不可处置 🔒"。如果不产出 part，
这一行渲染不出来，用户只看到"这组莫名其妙消失了"，反而会怀疑工具漏扫。

---

### 12.12 探针分两趟（而非"一次打开两次定位"）

| | 原设计 | 实现 |
|---|---|---|
| 读法 | `open` 后 `read(256KB)` → `seek(-1MB,2)` → `read(1MB)`，单文件 2 次定位 | **分两趟**：先 `_probe_head` 全部跑完，再 `_probe_tail` |
| 为什么改 | — | ① 头部指纹是**候选生成的必要条件**，先拿到头就能先分桶 → 桶内只有 1 份的文件**根本不需要读尾**（省 IO 模式的前提）；② 两趟各自可以按"卷 → 目录 → 名"排序，两趟都是近似顺序读，寻道总数反而更少 |
| 省 IO 模式 | 未定义 | `tail_scope`：`""`=自动（`n>2000` 转 `candidates`）/ `all` / `candidates`；candidates 模式只探"候选组内 + 有下载残留"的份 |

---

### 12.13 其他实现细节（与设计一致，但值得记录）

1. **`VideoPartDict` 多两个字段**：`also_complete`（该份也完整但非 keeper —— 组内多份 complete 时的副标记）、
   `keeper`（是否为本组推荐保留者）。前端"保留建议"列直接读 `keeper`，不用自己比 `keeper_id`。
2. **`/api/video/execute` 响应比 §5.3 多 4 个字段**：`units`（总单元数）、`skipped`（被过滤的单元 + 原因）、
   `failed`（执行期异常，含 traceback）、`action` / `plan_id`（回显）。`results[]` 里每项多
   `group_id` / `title` / `reclaimed_h`。
3. **`/api/video/preview` 的动作前置不满足 → 400**（不是返回空计划），`skipped` 只用于"部分单元被过滤"。
4. **`kind=="videos"` 打 `/api/execute` → 400**（服务端 L412 显式拒绝），前端 `callExec` 也拦了一道（双端防御）。
5. **BAIT 预检**：preview 里 `_vcheck_units()` 会把即将删除的单元过一遍 `guard()` 类检查，
   命中数进 `checks.floor_ok` / `checks_detail[BAIT]`，文案是"执行时会被拒绝"而不是"已阻止"——
   预览是只读的，它只能**预告**，真正的拒绝发生在 executor。
6. **5 个视频入口**：`/api/result?kind=videos`、`/api/video/preview`、`/api/video/execute`、
   `/api/video/deep_verify`、`/api/video/export`。

---

### 12.14 已实现 / 未实现清单（供后续排期）

### 已实现

| 需求 | 状态 | 备注 |
|---|---|---|
| P0-1 ~ P0-15 | ✅ 全实现 | QA 262 条断言全绿 |
| P1-1 组内一键预设 | ✅ | 「勾选未完整」「勾选广告」两个按钮，跳过正片/字幕/疑似/受保护夹 |
| P1-2 导出 CSV/TXT | ✅ | 服务端写 `data/exports/视频归集_YYYYMMDD_HHMM.csv`，`utf-8-sig`（BOM）；前端另有纯前端导出（只导当前筛选/勾选） |
| P1-3 筛选与排序 | ✅ | 筛选器 `all / 有可回收 / 未完整 / 疑似 / 受保护`；默认按 `reclaim` 倒序 |
| P1-4 网络盘只读 | ✅ | `is_remote_path()`（`\\` 前缀或 `GetDriveTypeW==4`）→ `readonly` + 无复选框 + 动作禁用 + 提示文案 |
| P1-6 大文件不锁 | ✅ | 全只读打开，无独占锁；失败归 `R1` 四类人话 |
| P2-1 深度校验 | ✅（提前到本版） | 见 §12.6 |
| **动作 C 证据闸门（S2）** | ✅ | `_folder_evidence_gate`，见 §12.5；QA 6 条断言全绿。**PRD 无对应条目，属架构层加严** |

### 未实现（本版不做，如实记录）

| 需求 | 状态 | 说明 |
|---|---|---|
| **P1-5 结果持久化** | ❌ 未做 | `library.set_meta/get_meta` 接口已留，但**没有任何调用点**：关闭程序后视频结果不保留，重开需要重扫。若要做：把 `result["video"]["groups"]` JSON 写 `meta` 表 + 启动时读回，约 40 行 |
| P2-2 分段空洞检测 | ❌ 未做 | 只判"尾部连续 0 区"（S1），不查中段空洞。多线程下载的中断件仍只能靠 U1（残留后缀）兜底 —— 这条**已写在界面"判定说明"里**，不是静默缺失 |
| P2-3 广告词库可视化 | ❌ 未做 | `AD_KEYWORDS` 是模块常量，用户不可增删 |
| P2-4 盘级汇总面板 | ❌ 未做 | 只有全局汇总条，无按盘维度 |
| 动作 C 证据闸门 | ✅ **已落地**（§12.5） | 曾在本节记为"代码缺 3 行"的安全待办，**该判断已过期**：实现已补 |
| UNC 真机验证 | ⚠ 未验证 | `is_remote_path` 逻辑覆盖 `\\` 前缀与 `drive_type==4`，但**没有在真实 NAS/映射盘上跑过**；`\\?\UNC\` 形式挂载可能漏判（漏判时仍有 `guard()` 与回收站失败兜底） |
| `checks_detail[CAP]` 文案 | ⚠ 1 处待改词 | `server.py` 仍含"抽样"，是附录 B 的**唯一已知遗留命中**；改词即可，**不得**恢复白名单例外（§12.10） |

---

### 12.15 被推翻的原设计汇总（交付说明用）

| 原设计（§1~§11） | 现设计（as-built） | 推翻原因 | 影响面 |
|---|---|---|---|
| 单组比对上限 2 GB / 30 s，全局 6 GiB | **8 GiB / 90 s / 24 GiB**，+ 不变量 F4 | PRD 的 2 GB 与自家场景 1（3.1 GB 份需读 6.2 GiB）数学冲突；按字面实现等于场景 1 永远出不来"未完整" | 首轮时长上限从"≤30 s/组"放宽到"≤90 s/组"；PRD P0-14③ 需同步改默认值 |
| `reclaim = 总和 − keeper − 受保护` | **`reclaim = max(三个删除动作能落地的体积)`** | 旧式把"四个动作全灰"的体积也算成可回收 → 汇总虚高（QA 实测超限组报 4 MB 却一个都不能删） | 顶部"视频可回收"数字变小但**可信**；单组 `reclaim` 与动作可用性永远自洽 |
| 视频只在"第 2 级全量哈希"处排除 | **在 `by_size` 入桶处整体排除** | 只排全量会让视频以 `sample` 进分组，产出"基于采样的假重复组" | 「重复文件」Tab 里不再出现视频对；视频统一由第 4 个 Tab 承载 |
| 整夹受保护 → 不产出 part | **产出 part，`status=protected`** | 不产出则 PRD 6.2 的"受保护-不可处置 🔒"行渲染不出来，用户以为漏扫 | 受保护夹出现在列表里但全灰、不计 reclaim、只能导出 |
| 探针"一次打开两次定位" | **分两趟（head → tail）** | 先分桶才能"只探有候选的份"，是省 IO 模式的前提；两趟都能按目录排序，寻道更少 | 5000 文件量级自动切省 IO 模式 |
| `multi_main` 作为组字段 | **删除**，改 `stats.video_multi_main_folders` + 顶层 `multi_main` 列表 | 恒为 False 的死字段 | 前端改动 2 行 |
| `checks` 为 list | **`checks`(dict) + `checks_detail`(list)** | 程序判断与文案渲染分离 | 前端直接渲染 `checks_detail` |
| 相似度锚点用"加后缀"示例 | 换成"删后缀/长串单字符差异"锚点 | 加后缀在数学上到不了 0.85（上界 0.80），是坏断言 | 测试锚点必须可达 |
| `capped` → `unknown` | **`capped` → `suspect`** | "没核完" ≠ "读不了"，文案与可处置性都不同 | 统计口径：超限份进 `video_suspect` 而不是 `video_unknown` |
| 动作 C 只用 PRD 6.1 的"组内另有 ≥1 份已完整"前置 | **加证据闸门**：组内每份 `evidence_level ∈ {full, prefix}` 才可用 | 同尺寸撞车（压制版/原盘版）会被并组且都判 `complete`，整夹删是唯一有真·误删风险的路径 | 见 §12.5；`_reclaim` 未接闸门，残余口径已记录 |
