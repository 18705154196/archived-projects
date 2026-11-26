# 代码审查报告 — 视频图片去重工具 v2.0

审查范围：`src/dedupe/*.py` + `ui.html`，共 5,056 行
审查方式：通读 + 对运行实例（127.0.0.1:49970）与真实指纹库（59,097 条）实测验证
审查日期：2026-11-21
结论：**架构清晰、删除走回收站的设计是对的，但有 5 处会真的导致数据丢失，4 处 HTTP 面可被本机浏览器里的任意网页利用，1 处性能随库增长线性劣化。**

---

## 一、结论速览

| 编号 | 级别 | 位置 | 问题 | 实测 |
|---|---|---|---|---|
| P0-1 | 数据丢失 | `executor.py:231` `_pick_keeper` | 保留方选在未插上的盘（路径不存在），仍把本地唯一副本删掉 | **已复现** |
| P0-2 | 数据丢失 | `server.py:597` | 双击「开始扫描」可并发起两轮扫描，共用同一个 Scanner 与 stop 事件，`mark_missing` 互踩 | 代码确认 |
| P0-3 | 数据丢失 | `library.py` 全文 | sqlite 连接跨线程共享，除 `upsert*`/`close` 外**全部方法未加锁** | **已复现异常** |
| P0-4 | 数据丢失 | `server.py:122` | 执行去重期间不置 `busy`，看门狗 3 分钟后 `os._exit` 强杀进程 | 代码确认 |
| P0-5 | 数据丢失 | `executor.py:143` | `clean_empty` 的 `stop_at` 为空时向上无限删空目录，可删到盘根 | 代码确认 |
| S-1 | 高 | `server.py:378` | 不校验 Host / Origin，JSON 与 Content-Type 解耦 → DNS rebinding + CSRF，可远程触发删除、退出 | **三项全部实测通过** |
| S-2 | 高 | `server.py:480` | `/api/file` 任意路径读，无白名单 | **实测读到 C:\Windows\win.ini** |
| S-3 | 中 | `server.py:673` | `/api/export` 任意路径写文件（覆盖任意可写文件） | 代码确认 |
| S-4 | 中 | `server.py:700` | `/api/open_folder` 接受 UNC 路径 → 触发 SMB 连接、泄露 NTLM 哈希 | 代码确认 |
| S-5 | 中 | `server.py:399` | `Content-Length` 无上限、`int()` 未保护 → 内存耗尽 / 500 | 代码确认 |
| S-6 | 低 | `server.py:742` | ThreadingHTTPServer 无连接数上限，慢速请求可堆线程 | 代码确认 |
| F-1 | 高 | `crossmatch.py:58` | 每次扫描把全库记录载入 Python 内存 | **实测 849 ms / 78.2 MB @ 5.9 万行** |
| F-2 | 中 | `executor.py:314` | 删除逐文件 `commit()`，且整批同步跑在 HTTP 线程里 | 代码确认 |
| F-3 | 中 | `server.py:457` | `/api/results` 每次全量重建 payload | 代码确认 |
| F-4 | 中 | `server.py:466` | `/api/integrity` 每 2 秒全量 `quote()` 重build | 代码确认 |
| F-5 | 低 | `server.py:238` | 坏文件校验完全单线程，`workers` 参数被忽略 | 代码确认 |
| F-6 | 低 | `library.py:208` | `upsert_many` 复制整批 list；长事务持锁阻塞所有 UI 写 | 代码确认 |
| F-7 | 低 | `ui.html:451` | 700 ms 轮询永久运行，每小时 5,143 次请求 | 代码确认 |
| B-1 | 功能失效 | `server.py:650` | `force` 被读取但从未传给 `delete_folder`，「强制删除」按钮无效 | 代码确认 |

---

## 二、会真的丢数据的问题（P0）

### P0-1 保留方不存在，仍然删除别的副本

`_pick_keeper` 只按 `-mtime` 排序取第一条，**不检查该文件此刻是否可读**。跨盘组里的"历史记录"来自库里，盘没插上时路径照样存在（`missing` 字段为 0 只代表"没被重扫过"，不代表"在"）。

实测（`dry_run` 模式，未真删）：

```
keeper = D:\旧盘\片子.mp4       keeper 存在? False
  将删除: ...\A.mp4
  将删除: ...\B.mp4
```

也就是说：用户插着 E 盘扫出重复，而 E 盘那份的 mtime 比 D 盘历史记录旧，工具就把 E 盘**唯一能读到**的副本送进回收站，"保留"了一个根本打不开的文件。用户再清一次回收站，数据就没了。这与工具"绝不永久删除"的承诺直接冲突。

修法（两处，缺一不可）：

```python
# executor.py  _pick_keeper
def _pick_keeper(self, group, mode="keep_newest", keeper_path=None):
    files = list(group["files"])
    if keeper_path:
        ...
    # ★ 优先在"当前读得到"的文件里挑；全组都读不到才退回原逻辑
    alive = [f for f in files if os.path.isfile(_path_of(f))]
    pool = alive or files
    pool.sort(key=lambda f: (-_mtime_of(f), len(_path_of(f)), _path_of(f)))
    return pool[0]

# executor.py  execute_group  开头加硬闸门
keeper = self._pick_keeper(group, mode, keeper_path)
keeper_path = _path_of(keeper)
if not dry_run and not os.path.isfile(keeper_path):
    return {"ok": False, "error": "要保留的那一份当前读不到（盘没插上？），本组已跳过：%s"
                                  % keeper_path, "actions": [], "reclaimed": 0}
```

### P0-2 双击「开始扫描」会跑起两轮扫描

```python
# server.py:597
t = threading.Thread(target=do_scan, ...)
t.start()                      # handler 立刻返回
```
`st.busy = True` 写在 `do_scan` 内部（第 184 行）。线程调度有个毫秒级窗口，第二次 POST 在 `busy` 置位前到达就通过了 409 检查。两轮扫描共用**同一个 Scanner 实例**：

- `reset()` 清掉 `_stop`，前一轮的停止指令失效；
- `last_records` / `progress` 被后来者覆盖；
- 两轮各自 `mark_missing(serial, present)`，A 轮的文件集合被 B 轮判定为"已消失"，库里 5 万条记录被误标 missing，跨盘比对从此认不出老文件。

修法：在 handler 里同步置位，并把清理放进 `finally`。

```python
if st.busy:
    return self._send(409, {"error": "正在扫描中"})
st.busy = True                      # ★ 同步置位，别留给线程
def _run():
    try:
        do_scan(...)
    finally:
        st.busy = False             # do_scan 内部的置位/清位删掉
threading.Thread(target=_run, daemon=True).start()
```

### P0-3 sqlite 连接被多线程无锁共用

`Library.__init__` 用 `check_same_thread=False` 建了一个连接，但 `_locked` 装饰器**只加在 `close()` 上**；`upsert` / `upsert_many` 用裸 `with self._lock`，其余 `log_action` / `mark_missing` / `files_for_serial` / `stats` / `touch_volume` / `find_reusable` 全部裸奔。

实测（写线程 + 审计线程 + 读线程并发 2 秒）：

```
错误数: 1
   ('log_action', 'OperationalError', 'cannot start a transaction within a transaction')
```

后果不是"日志少一条"这么轻：`log_action` 抛异常会冒泡到 `execute()` 的 `except`，把该组剩余待删文件全部中断，用户看到"本组处理失败"却不知道已经删了一半。把扫描和清理同时开（很正常）就能撞上。

修法：给**所有**公开方法加 `@_locked`，并把 `upsert` 里的裸 `with self._lock` 统一掉。

```python
@_locked
def log_action(self, ...):
@_locked
def mark_missing(self, ...):
# ... 逐个补齐；注释里那句"给 Library 的所有方法加锁"要名副其实
```

### P0-4 执行去重期间进程可能被杀

`/api/execute`、`/api/execute-folders`、`/api/cleanup-empty` 都不置 `st.busy`。看门狗判据是 `if st.busy or st.integ_busy: continue`，于是"用户关掉页面 → 3 分钟 → `os._exit(0)`"这条路径会在批量删除跑到一半时开火，`/api/quit` 的 409 保护也一并失效。

修法：给写操作加一把显式锁并计入 busy（顺带解决"点两次执行去重"的并发问题）：

```python
# AppState
self.exec_lock = threading.Lock()

# handle_execute
if not st.exec_lock.acquire(blocking=False):
    return self._send(409, {"error": "已有删除任务在执行中"})
st.busy = True
try:
    res = st.executor.execute(...)
finally:
    st.busy = False
    st.exec_lock.release()
```

### P0-5 空目录清理的上界可能失效

```python
empty_removed = cleanup_empty_dirs(touched_dirs, stop_at=roots, ...)   # roots 可能为 None
```
`roots` 取自 `st.scan_cfg`，进程重启后 `scan_cfg = {}` → `stop_at=None` → `_at_stop()` 恒假，`cleanup_empty_dirs` 会从被删文件所在目录一路向上删空目录，直到撞见第一个非空目录或盘根。

"本来就应该空"的目录（挂载点、软件的待用目录）会被顺手清掉——这正是函数 docstring 里说要避免的情况。`/api/cleanup-empty` 更直接：`dirs` 完全由客户端给。

修法：`stop_at` 为空时拒绝执行，或兜底用"扫描根 + 盘根"一起当上界。

```python
if not roots:
    self.log("未记录扫描根，跳过空目录清理（避免误删无关空目录）")
else:
    empty_removed = cleanup_empty_dirs(touched_dirs, stop_at=roots, log=self.log)
```

---

## 三、HTTP 面（S 系列）

服务只监听 `127.0.0.1`，所以**没有公网攻击者**；真正的威胁模型是：用户浏览器里同时开着的任意一个网页。以下三项均已对运行实例实测。

### S-1 无 Host / Origin 校验 → DNS rebinding + CSRF（高）

```
1) Host 伪造 -> 200 返回字节 1435                    # Host: evil.example.com 照收
2) 跨源 text/plain JSON -> 200 {"ok": true, ...}     # Origin: https://evil.example.com 照执行
```

两个独立缺陷叠加成完整攻击链：

- **`_body()` 不看 Content-Type**，直接 `json.loads` 原始字节。于是攻击页可以用 `fetch(url, {mode:'no-cors', headers:{'Content-Type':'text/plain'}, body:'{"keys":[...]}'})` 发**不触发预检**的请求，服务端照样解析。
- **不校验 Host**，攻击者把域名 rebind 到 127.0.0.1 后即为同源，连响应都能读，`/api/execute-folders`、`/api/cleanup-empty` 全可用。

端口是随机分配的（`port=0`），这是当前唯一的实际屏障；一旦用户按文档写了 `--port 8899`，屏障归零。

修法（三条一起上）：

```python
# Handler
def _same_origin_ok(self):
    port = self.server.server_address[1]
    ok_hosts = {"127.0.0.1:%d" % port, "localhost:%d" % port}
    if (self.headers.get("Host") or "").lower() not in ok_hosts:
        return False                                  # 挡住 DNS rebinding
    org = self.headers.get("Origin")
    if org and org not in ("http://127.0.0.1:%d" % port, "http://localhost:%d" % port):
        return False                                  # 挡住 CSRF
    return True

# do_GET / do_POST 开头
if not self._same_origin_ok():
    return self._send(403, {"error": "forbidden"})

# 状态变更接口额外要求自定义头（no-cors 请求带不了）
if path.startswith("/api/") and path not in ("/api/progress", "/api/state", ...):
    if self.headers.get("X-Requested-With") != "dedupe":
        return self._send(403, {"error": "forbidden"})
```

前端所有 `fetch` 加 `headers:{"X-Requested-With":"dedupe"}`；`sendBeacon` 那处改成 fetch+keepalive。

### S-2 任意文件读（高）

```
3) 读 C:\Windows\win.ini -> 200 application/octet-stream 92 字节
```

`/api/file` 只判 `os.path.isfile(p)`。配合 S-1 就是"任意网页读任意本地文件"。修法：限制在本次扫描根之内 + 扩展名白名单。

```python
roots = [os.path.normcase(os.path.normpath(r)) for r in (st.scan_cfg.get("roots") or [])]
np = os.path.normcase(os.path.normpath(p))
if not any(np.startswith(r.rstrip("\\") + "\\") for r in roots):
    return self._send(403, {"error": "路径不在扫描范围内"})
if os.path.splitext(p)[1].lower() not in _MIME:
    return self._send(403, {"error": "只允许预览媒体文件"})
```

### S-3 任意路径写（中）

`/api/export` 的 `path_out` 直接 `open(..., "w")`。可以覆盖用户的任意文档（内容受限，但"把某个文件清空/改写"本身就是破坏）。修法：只允许写进 `st.data_dir`，或强制 `os.path.join(dir, os.path.basename(name))` + 后缀限 `.txt/.csv`。

### S-4 UNC 路径 → SMB 认证外泄（中）

`/api/open_folder` 里 `os.path.isfile(p)` 对 `\\attacker\share\x` 会真的发起 SMB 连接，Windows 自动附上 NTLM 哈希——典型的哈希外泄向量。修法：拒绝以 `\\` 开头的路径，路径必须落在扫描根内。

### S-5 Content-Length 无上限（中）

```python
n = int(self.headers.get("Content-Length") or 0)   # "abc" → ValueError → 500 堆栈
return json.loads(self.rfile.read(n)...)           # n=2GB → 分配 2GB
```

```python
try:
    n = int(self.headers.get("Content-Length") or 0)
except ValueError:
    n = -1
if n < 0 or n > 1 << 20:          # 1 MB 足够所有接口用
    return {}
```

### S-6 无连接数上限（低）

`ThreadingHTTPServer` 每个连接一个线程。本机可利用性低，但配合 S-5 能堆出几千个线程。可换 `socketserver.ThreadingMixIn` + 信号量，或至少设 `request_queue_size`、给 handler 加读超时（`self.timeout = 15`）。

---

## 四、性能（F 系列）

### F-1 跨盘匹配每次把全库读进内存（高，随库线性劣化）

`crossmatch.match()` 的三个列表 `hist` / `with_hash` / `by_size_hist` 把所有卷的所有记录 `dict()` 化一遍，只为做三件事：按 `full_hash` 分组、按 `size` 分组、剔除本次扫描的路径。这些 SQL 都能做，而且有索引（`idx_files_full`、`idx_files_size`）。

实测（真实库 59,097 条）：

```
files_for_serial 全量载入: 849 ms, 78.2 MB / 59097 行
stats() 全表扫描:          11.7 ms
```

按线性外推：30 万条 ≈ 4.3 s / 400 MB，100 万条 ≈ 14 s / 1.3 GB。用户"12TB 媒体库"很容易到这个量级，届时每扫一次都要付出一次这个代价，且与本次扫描的实际文件数无关。

修法（保持语义不变，把两条大查询换成小查询）：

```python
# 1) 只取尺寸集合（几万个 int，几 MB）
sizes = set(r[0] for r in self.lib.con.execute(
    "SELECT DISTINCT size FROM files WHERE missing=0"))

# 2) 只对"本次真算出了 full_hash"的哈希做 IN 查询，分块 500
new_by_hash = {}
for r in new_recs:
    if r.full:
        new_by_hash.setdefault(r.full, []).append(r)
hits = {}
keys = list(new_by_hash)
for i in range(0, len(keys), 500):
    part = keys[i:i+500]
    q = ("SELECT * FROM files WHERE missing=0 AND full_hash IN (%s)"
         % ",".join("?" * len(part)))
    for row in self.lib.con.execute(q, part):
        hits.setdefault(row["full_hash"], []).append(dict(row))
```

`scan_paths` 的剔除逻辑可以保留（只对命中的少量记录做），内存从 78 MB 降到几 MB，耗时从 849 ms 降到索引点查。附带修掉 `by_size_hist` 里那句 `if not f.get("missing")` —— 上游已经 `include_missing=False`，这个判断永远为真，是死代码。

### F-2 删除路径逐文件 commit（中）

`execute_group` 每删一个文件调一次 `log_action`，而 `log_action` 每次都 `commit()`。1 万个文件 = 1 万次事务提交。同时整批删除同步跑在 HTTP 处理线程里，前端 `await fetch` 一直挂着，浏览器可能先超时。

建议：`log_action` 改成攒批（累积 200 条或 2 秒提交一次），删除动作本身保留逐条（失败要精确）；并把执行挪到后台线程 + 前端轮询进度。

### F-3 `/api/results` 全量重建（中）

每次调用都把所有组重新 `group_payload()` 一遍。已知真实场景 7,651 组 / 5.9 万文件，单次 JSON 几十 MB，`_as_file_dict` 里 `human_size` 还被算了两次（`setdefault` 一次、外面又覆盖一次）。

建议：加版本号缓存（扫描结束时算一次 payload 存 `st.results_json`，接口直接吐 bytes）；或加 `?offset/limit` 分页。顺手删掉重复的 `human_size` 调用。

### F-4 `/api/integrity` 每 2 秒全量 `quote()`（中）

每个缓存条目都 `urllib.parse.quote(raw)`，1.5 万文件 ≈ 每次 1.5 万次 quote + 1~3 MB JSON，2 秒一轮。修法：`integ_cache` 直接用编码后的 key 存储（`verify_groups` 写入时就 quote 好），或者加 `dirty_version` 只在变化时返回增量。

### F-5 坏文件校验单线程（低）

`scan_bad` 的 `workers` 参数收下了却没用，`integrity.check_file` 一个个串行跑。5.9 万个文件、每个读 64 KB 头 + 可能 256 KB 尾，机械盘上会非常慢。可以直接复用 `Scanner._hash_pool` 的共享队列模式。

### F-6 `upsert_many` 内存与持锁（低）

```python
self.con.executemany(UPSERT_FILE_SQL, [tuple for r in part])   # 每块再复制一份 list
```
改成生成器 `((r[0], r[1], ...) for r in part)` 可省一块内存。另外整个 `upsert_many` 持着 `self._lock`，32 万行期间 HTTP 线程的任何 `log_action` 都要等——这也是 P0-3 修复后需要留意的次生问题：锁要短，事务要小。

### F-7 前端 700 ms 轮询（低）

`POLL=setInterval(poll,700)` 永不停止，空闲时每小时 5,143 次请求。扫描结束后改成 3 s，空闲时 10 s，或用 SSE 推送。

---

## 五、其它

- **B-1 `force` 失效**：`server.py:650` 读了 `body["force"]`，但 `execute_folders(groups, dry_run=dry, progress=None)` 没接这个参数，`delete_folder` 的 `force` 永远是默认 `False`。结果：含字幕/文档的目录**永远删不掉**，界面上"强制删除"按钮点了没反应。
- **`esc()` 不转义单引号**：当前所有属性都用双引号包裹，暂不可利用；但 `esc` 换成 `'` 也转义（或统一用 `textContent`）更稳，也能防后续改动踩坑。
- **无 CSP 头**：`_send` 可顺手加 `Content-Security-Policy: default-src 'self'; img-src 'self' data:; media-src 'self'`，把 XSS 的收益压到最低。
- **`Quarantine.put` 漏用 `long_path`**：`os.makedirs(os.path.dirname(dest))` 没加长路径前缀，`safe_filename(rel, 200)` 又只截单段，深层路径仍可能超 260 而失败（`shutil.move` 那步倒是加了）。
- **`list_drives()` 重复系统调用**：第 108 行调了一次 `GetDiskFreeSpaceExW` 把结果丢掉，第 116 行又调一次。删掉前一次。
- **`_fill_full` 的进度记账不准**：快速校验只读 1.5 MB，却按 `r.size` 记 `_add_bytes`，进度条会跳。小问题，但会让人误判 ETA。

---

## 六、建议修复顺序

1. **P0-1 保留方可读校验** —— 一行判断换回"绝不丢数据"的承诺，性价比最高。
2. **P0-3 给 Library 全部方法加锁** —— 已复现异常，改动机械、风险低。
3. **P0-2 + P0-4 busy/exec_lock 同步置位** —— 顺手解决并发扫描与强杀。
4. **S-1 + S-2 Host/Origin 校验 + 预览路径白名单** —— 同一处改动，堵掉整条利用链。
5. **B-1 把 force 传下去** —— 一行，恢复一个已宣传的功能。
6. **F-1 跨盘匹配改 SQL** —— 唯一会随库增长把工具拖垮的点。
7. **P0-5 / S-3 / S-4 / S-5** —— 边界与输入校验，逐个补。
8. **F-2~F-7** —— 体验优化，可排到下一版。

前 5 项都在 30 行以内，建议放在 v2.0.1 一起出；F-1 动的是匹配逻辑，需要跑一遍 `tests/test_fixes_v20.py` 与 `e2e_api.py` 回归。

---

## 七、修复记录（v2.0.1，2026-11-21）

代码审查后当天完成修复，提交 `d75c201`。验证方式：新增 `tests/test_fixes_v201.py`
（22 项）+ 原有 7 套回归 + 端到端 `e2e_api.py` 全部通过，交付版 exe 实测
（版本 2.0.1，加载 59,097 条指纹库，Host 伪造/CSRF/任意读取均返回 403）。

| 编号 | 状态 | 改动位置 | 说明 |
|---|---|---|---|
| P0-1 | 已修 | `executor.py` `_pick_keeper` / `execute_group` | 只在"此刻存在"的文件里挑保留方；手工 keeper 失效或整组读不到 → 整组跳过并报原因 |
| P0-2 | 已修 | `server.py` `start_scan_thread` | `busy` 移到 handler 线程同步置位，扫描体只管干活，`finally` 里清位 |
| P0-3 | 已修 | `library.py` | 12 个公开方法全部 `@_locked`；并发压测 0 异常（修复前必现事务嵌套报错） |
| P0-4 | 已修 | `server.py` `AppState.exec_lock` | 执行/整目录删除/清空目录串行化并计入 `busy`，删除期间看门狗不退出 |
| P0-5 | 已修 | `executor.py` `execute` / `server.py` `cleanup-empty` | 没有扫描根就不清空目录；接口层再校验一次目录在扫描根内 |
| S-1 | 已修 | `server.py` `_origin_ok` + `GUARDED` + `ui.html` | 校验 Host/Origin，危险接口要 `X-Requested-With: dedupe`；前端统一 `JSONH` |
| S-2 | 已修 | `server.py` `_known_media` | `/api/file`、`/api/open_folder`、`/api/badfiles_recycle` 只认本次结果集里的路径 |
| S-3 | 已修 | `server.py` `/api/export` | 只能写数据目录下的 `.txt/.csv/.tsv` |
| S-4 | 已修 | `server.py` `/api/open_folder` | 拒绝 `\\host\share` 形式的 UNC 路径（防 SMB 凭据外泄） |
| S-5 | 已修 | `server.py` `_body` | `Content-Length` 上限 1 MB、`int()` 容错；响应加 CSP + nosniff |
| B-1 | 已修 | `executor.py` `execute_folders(force=)` | `force` 真正传到 `delete_folder`，"仍然删除"按钮生效 |
| F-1 | 已修 | `crossmatch.py` + `library.py` 三个新方法 | `all_sizes` / `files_by_hashes` / `rows_without_hash`，不再全库 dict 化 |
| F-2 | 未做 | `executor.py` `log_action` | 逐文件 commit 仍在；影响的是大批量删除耗时，不影响正确性 |
| F-3 | 未做 | `server.py` `/api/results` | 全量重建 payload 仍在；建议下一版加版本缓存与分页 |
| F-4 | 未做 | `server.py` `/api/integrity` | 每 2 秒全量 quote 仍在；可改为存编码后的 key |
| F-5 | 未做 | `server.py` `scan_bad` | 坏文件校验仍是单线程 |
| F-6 | 未做 | `library.py` `upsert_many` | 整批 list 复制仍在（已加锁，持锁时间需在下版缩短） |
| F-7 | 未做 | `ui.html` | 700 ms 轮询仍在 |
| S-6 | 未做 | `server.py` | 已给 handler 加 30 s 读超时；连接数上限未加 |

未做的 8 项都是体验/吞吐层面，不涉及数据安全，可作为 v2.0.2 的内容。


---

## 八、v2.0.2：修复审查修复本身引入的回归（2026-11-21）

**背景**：v2.0.1 把跨盘匹配改成 SQL 点查时，用 `SELECT DISTINCT size FROM files`
现查"历史尺寸"。但扫描是边扫边落库的——等跨盘匹配开始时，本轮 59,097 条记录
已经在库里，于是"这个尺寸历史上有吗"对每个新文件都成立，`need` 变成全部文件，
13.3 TB 要逐字节重读一遍 SHA256。原本 19 分钟的扫描会拖成十几个小时。
这是"修复引入的回归"，比原问题更严重，已在交付前拦下。

| 项 | 修法 |
|---|---|
| `library.all_sizes(exclude_prefixes=)` | 新增按扫描根排除的 LIKE 前缀查询；`_like_prefix` 精确处理分隔符边界、转义 `_%`、ESCAPE 下双反斜杠 |
| `server.do_scan` | 扫描**开始前**按 roots 取尺寸快照，传给 `matcher.match(hist_sizes=)`；异常时按空历史处理 |
| `crossmatch.match` | 接受 `hist_sizes` 参数；仅在显式传 None 时才现查 |

验证：`tests/test_fixes_v202.py` 4 组 17 项全过（含前缀边界、真实场景反证）；
全量 9 套回归通过；真实库（59,097 条）冒烟"本次需算全量哈希：1 个"
（修复前是 59,097 个）；交付版 exe 冒烟版本 2.0.2，CSP/nosniff 与三项 403 均正常。


---

## 九、v2.0.3：整目录删除后的界面一致性（2026-11-21）

用户反馈两点：删掉的文件夹卡片仍在列表里；文件夹视图缺少文件视图的折叠/筛选，
42 组全展开看不到底。

| 项 | 修法 |
|---|---|
| 删除后卡片"复活" | 服务端 `/api/execute-folders` 删除成功后按回传 key 同步从 `st.folder_groups` 摘除；前端用服务端原样回传的 `key` 精确过滤，不再现拼 `"d:"+r.drop`，并处理非 200 响应 |
| 文件夹卡片全展开 | 改为默认收起的一行摘要（▶ + 可回收大小 + 文件数 + 目录），点开才看删/留详情；新增「全部展开/收起」 |
| 看不到想要的组 | 新增「只看 ≥ N MB」+ 100M/1G 快捷键；筛选后渲染/勾选/展开均基于可见列表，避免索引错位 |

验证：`tests/test_folders_ui_v203.py` 13 项全过；真实端到端（造两个相同目录→扫描→
删除→复查 `/api/results`）确认组数 1→0 且回传 key 精确匹配；全量 9 套回归通过；
交付版 exe 冒烟版本 2.0.3、折叠/筛选标记齐全、三项安全校验 403 正常。


---

## 十、v2.0.4：修复「停止」点了没反应（2026-11-21）

用户反馈点「停止」后界面毫无变化。根因：停止只打断扫描循环，进度 phase 停在
walk/sample 等中间态，`poll()` 只在 `phase==="done"` 时恢复按钮和文案，于是按钮
一直灰着、进度文字不动，看起来像没点上。

| 项 | 修法 |
|---|---|
| 服务端状态 | `do_scan` 检测到 `scanner.stopped` 时用 `_set_progress(phase="stopped")` 明确标记，message 带上"已遍历 N 个文件，可点开始续扫" |
| 前端结束判断 | `poll()` 从只看 `phase==="done"` 放宽为 `!p.busy` 通用收尾；stopped 分支恢复按钮+显示停止文案，且不拉半成品结果覆盖上次完整结果 |
| 即时反馈 | `stopScan()` 点击立刻把按钮改成"正在停止…"、进度文字更新；5 秒兜底防 busy 未清导致永久卡住 |

验证：`test_folders_ui_v203.py` 扩到 18 项全过；真实端到端（4000 文件 walk 阶段
点停止）确认 `busy=False / phase=stopped / message=已停止…`；交付版 exe 冒烟版本
2.0.4、停止反馈标记齐全、三项安全校验 403 正常。
