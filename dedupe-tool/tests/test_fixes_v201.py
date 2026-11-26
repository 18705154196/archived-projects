# -*- coding: utf-8 -*-
"""v2.0.1 修复项回归测试（对着 CODE_REVIEW.md 一条条验）。

  P0-1 保留方读不到就不删（以前会把本机唯一副本送进回收站）
  P0-3 Library 所有方法都上锁（并发不再 "cannot start a transaction ..."）
  P0-4/P0-2 busy 在 handler 里同步置位 + 写操作互斥
  S-1  Host / Origin / 自定义头校验（挡 DNS rebinding 与 CSRF）
  S-2  /api/file 只放行本次结果集里的媒体文件
  S-3  /api/export 只能写进数据目录
  B-1  force 真正传给 delete_folder（含字幕的目录能删了）
  F-1  跨盘匹配改 SQL 点查后结果与旧实现一致

    python tests/test_fixes_v201.py
"""
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "src"))

from dedupe import server as S                       # noqa: E402
from dedupe.crossmatch import CrossMatcher           # noqa: E402
from dedupe.executor import Executor                 # noqa: E402
from dedupe.library import Library                   # noqa: E402
from dedupe.scanner import FileRec                   # noqa: E402

ROOT = os.path.join(tempfile.gettempdir(), "_dedupe_v201")
ok = True


def check(name, cond, extra=""):
    global ok
    if not cond:
        ok = False
    print(("  [PASS] " if cond else "  [FAIL] ") + name
          + (" | " + str(extra) if extra else ""))


def fresh(name):
    p = os.path.join(ROOT, name)
    if os.path.isdir(p):
        shutil.rmtree(p, ignore_errors=True)
    os.makedirs(p, exist_ok=True)
    return p


def mkfile(path, data=b"x" * 100, mtime=1000):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    os.utime(path, (mtime, mtime))
    return path


os.makedirs(ROOT, exist_ok=True)


# ================================================================ P0-1
print()
print("[P0-1] 保留方读不到时，不许再删别的副本")
d = fresh("keeper")
lib = Library(os.path.join(d, "t.db"))
ex = Executor(lib, os.path.join(d, "_q"), log=lambda m: None)
a = mkfile(os.path.join(d, "a.mp4"), b"A" * 100, 1000)
b = mkfile(os.path.join(d, "b.mp4"), b"B" * 100, 2000)

# 场景 1：自动挑 —— 组里混着"未插盘的 D 盘历史记录"（mtime 最新）
group = {"key": "x:deadbeef", "size": 100, "files": [
    {"path": "D:\\旧盘\\片子.mp4", "size": 100, "mtime": 9e9},
    {"path": a, "size": 100, "mtime": 1000},
    {"path": b, "size": 100, "mtime": 2000},
]}
r = ex.execute_group(group, mode="keep_newest")
check("读不到的历史记录不会被选成保留方",
      r.get("keeper") != "D:\\旧盘\\片子.mp4", r.get("keeper"))
check("保留方真的在磁盘上", os.path.isfile(r.get("keeper") or ""), r.get("keeper"))
# 正确行为：保留 b（最新的真实副本），删掉 a —— 但绝不能一组全删光
check("至少留了一份真实副本", os.path.isfile(b), os.listdir(d))
check("只删了 1 个真实文件",
      len([x for x in r["actions"] if x["result"] == "ok"]) == 1,
      r.get("actions"))

# 场景 2：整组都在未插上的盘 → 一个都不许动
fresh("keeper2")
allgone = {"key": "x:gone", "size": 100, "files": [
    {"path": "D:\\旧盘\\x.mp4", "size": 100, "mtime": 9e9},
    {"path": "E:\\旧盘\\y.mp4", "size": 100, "mtime": 8e9},
]}
r = ex.execute_group(allgone, mode="keep_newest")
check("全组读不到 → 拒绝执行", r.get("ok") is False, r.get("error"))

# 场景 3：用户手工选的保留方不在 → 拒绝，而不是偷偷换成别的
d3a = fresh("keeper3")
a3 = mkfile(os.path.join(d3a, "a.mp4"), b"A" * 100, 1000)
b3 = mkfile(os.path.join(d3a, "b.mp4"), b"B" * 100, 2000)
g3 = {"key": "s:k3", "size": 100, "files": [
    {"path": a3, "size": 100, "mtime": 1000},
    {"path": b3, "size": 100, "mtime": 2000},
]}
r = ex.execute_group(g3, mode="keep_newest", keeper_path="Z:\\nope\\x.mp4")
check("手工选的保留方不在 → 拒绝", r.get("ok") is False, r.get("error"))
check("这种情况下两份都还在", os.path.isfile(a3) and os.path.isfile(b3))

# ================================================================ B-1 + 盘根
print()
print("[B-1] force 要真的传下去；盘根永远不能删")
d3 = fresh("folders")
drop = os.path.join(d3, "drop")
keep = os.path.join(d3, "keep")
mkfile(os.path.join(drop, "v.mp4"), b"V" * 100)
mkfile(os.path.join(drop, "v.srt"), b"S" * 10)      # 夹带字幕
mkfile(os.path.join(keep, "v.mp4"), b"V" * 100)

fg = {"key": "d:" + drop, "drop": drop, "keep": keep}
r0 = ex.execute_folders([fg], dry_run=True, force=False)
check("夹带非媒体文件 → 默认拦下", r0["results"][0].get("ok") is False,
      r0["results"][0].get("error"))
r1 = ex.execute_folders([fg], dry_run=True, force=True)
check("用户确认后 force 生效", r1["results"][0].get("ok") is True,
      r1["results"][0])

rk = ex.delete_folder({"drop": "C:", "keep": ""})
check("盘根被拒绝", rk.get("ok") is False and "盘根" in (rk.get("error") or ""),
      rk.get("error"))

# ================================================================ P0-3
print()
print("[P0-3] Library 跨线程并发不再报错")
errs = []


def _stress():
    d4 = fresh("concurrent")
    lb = Library(os.path.join(d4, "t.db"))
    rows = [("S1", r"C:\a\%d.jpg" % i, "n%d.jpg" % i, ".jpg", 100, 1.0,
             1, 1, "s", "f", "image") for i in range(8000)]

    def writer():
        for _ in range(3):
            try:
                lb.upsert_many(rows, chunk=500)
            except Exception as e:
                errs.append("upsert_many: %r" % e)

    def logger():
        for _ in range(800):
            try:
                lb.log_action("delete", "C:\\x", "", 1, "k", "ok")
            except Exception as e:
                errs.append("log_action: %r" % e)
                return

    def reader():
        for _ in range(300):
            try:
                lb.files_for_serial("S1")
            except Exception as e:
                errs.append("files_for_serial: %r" % e)
                return

    ts = [threading.Thread(target=writer), threading.Thread(target=logger),
          threading.Thread(target=reader)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    return lb


lb = _stress()
check("并发写读 0 异常", not errs, errs[:3])
check("数据完整（审计日志条数对得上）",
      len(lb.recent_actions(2000)) == 800, len(lb.recent_actions(2000)))

# ================================================================ F-1
print()
print("[F-1] 跨盘匹配改 SQL 点查，结果要与旧实现一致")
d5 = fresh("cross")
lb2 = Library(os.path.join(d5, "t.db"))
# ★ v2.0.11：历史记录必须指向真实存在的文件（盘插着却不存在的记录会被
#   当成"幽灵"剔掉并标记 missing，见下面 F-1b），所以这里落在临时目录里。
old = os.path.join(d5, "老盘")
same_old = mkfile(os.path.join(old, "same.mp4"), b"O" * 500)
gone_old = mkfile(os.path.join(old, "gone.mp4"), b"G" * 700)
hist_rows = [
    ("S1", same_old, "same.mp4", ".mp4", 500, 5.0, 1, 1, "s1",
     "HASH-A", "video"),
    ("S1", gone_old, "gone.mp4", ".mp4", 700, 5.0, 2, 1, "s2",
     "HASH-B", "video"),          # 这条下面会被标 missing
]
lb2.upsert_many(hist_rows)
lb2.con.execute("UPDATE files SET missing=1 WHERE path=?", (gone_old,))
lb2.con.commit()

newp = mkfile(os.path.join(d5, "new.mp4"), b"N" * 500)
r1 = FileRec(newp, "new.mp4", ".mp4", 500, 9.0, 10, 1, "Z:", "S2", "NEW")
r1.sample, r1.full = "s1", "HASH-A"
r2 = FileRec(mkfile(os.path.join(d5, "new2.mp4"), b"M" * 700),
             "new2.mp4", ".mp4", 700, 9.0, 11, 1, "Z:", "S2", "NEW")
r2.sample, r2.full = "s2", "HASH-B"

cm = CrossMatcher(lb2, log=lambda *a: None)
groups = cm.match([r1, r2], hash_workers=1)
check("命中 1 组（missing 的那条被排除）", len(groups) == 1, len(groups))
if groups:
    paths = [f["path"] for f in groups[0]["files"]]
    check("组里是新文件 + 老盘记录", any("new.mp4" in p for p in paths)
          and any("老盘" in p for p in paths), paths)
check("没有历史库时不炸",
      CrossMatcher(Library(os.path.join(fresh("empty"), "e.db"))).match([], 1) == [])

# ================================================================ F-1b
print()
print("[F-1b] 幽灵记录：盘插着但文件已被删，不能再当成副本列出来")
ghost_path = os.path.join(old, "ghost.mp4")      # 只写进库，磁盘上没有
lb2.upsert_many([("S1", ghost_path, "ghost.mp4", ".mp4", 900, 6.0, 3, 1,
                  "s3", "HASH-G", "video")])
r3 = FileRec(mkfile(os.path.join(d5, "new3.mp4"), b"X" * 900),
             "new3.mp4", ".mp4", 900, 9.0, 12, 1, "Z:", "S2", "NEW")
r3.sample, r3.full = "s3", "HASH-G"
cm2 = CrossMatcher(lb2, log=lambda *a: None)
g2 = cm2.match([r3], hash_workers=1)
check("幽灵记录不产生跨盘组", len(g2) == 0, [(g["key"], len(g["files"])) for g in g2])
row = lb2.con.execute("SELECT missing FROM files WHERE path=?",
                      (ghost_path,)).fetchone()
check("幽灵记录已被标记 missing（下次不再反复核对）", row and row[0] == 1,
      row[0] if row else None)

# ================================================================ S-1 / S-2
print()
print("[S-1] Host / Origin / 自定义头")
data_dir = fresh("http")
S.STATE = S.AppState(data_dir)
S.STATE.idle_exit_min = 3
quits = []
S._graceful_exit = lambda st, delay=0.35: quits.append(1)

httpd = S.ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
port = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()
B = "http://127.0.0.1:%d" % port
HDR = {"Content-Type": "application/json", "X-Requested-With": "dedupe"}


def call(path, obj=None, headers=None, host=None):
    h = dict(headers or {})
    if obj is not None:
        h.setdefault("Content-Type", "application/json")
        data = json.dumps(obj).encode()
        method = "POST"
    else:
        data, method = None, "GET"
    req = urllib.request.Request(B + path, data=data, headers=h, method=method)
    if host:
        req.add_header("Host", host)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            raw = r.read()
            try:
                return r.status, json.loads(raw.decode() or "{}")
            except Exception:
                return r.status, {"_bytes": len(raw)}   # 图片/视频是二进制
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode() or "{}")


code, _ = call("/api/state", host="evil.example.com")
check("伪造 Host → 403（挡 DNS rebinding）", code == 403, code)

code, _ = call("/api/quit", {"force": True},
               {"Content-Type": "application/json",
                "X-Requested-With": "dedupe", "Origin": "https://evil.example.com"})
check("跨源 Origin → 403", code == 403 and not quits, code)

code, _ = call("/api/quit", {"force": True},
               {"Content-Type": "application/json"})
check("缺自定义头 → 403（挡 no-cors CSRF）", code == 403 and not quits, code)

code, d = call("/api/quit", {"force": True}, HDR)
check("同源 + 自定义头 → 200", code == 200 and d.get("ok") and quits, (code, d))

# 大 Content-Length 不能让服务卡住或吃内存
t0 = time.time()
conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
conn.putrequest("POST", "/api/hello")
conn.putheader("Content-Length", "999999999")
conn.putheader("Content-Type", "application/json")
conn.endheaders()
st_code = conn.getresponse().status
conn.close()
check("Content-Length 超限被忽略且不阻塞",
      st_code == 200 and time.time() - t0 < 2.0,
      "%.2fs %s" % (time.time() - t0, st_code))

print()
print("[S-2] /api/file 只放行结果集里的媒体文件")
outside = mkfile(os.path.join(fresh("secret"), "private.jpg"), b"P" * 64)
q = "/api/file?path=" + urllib.parse.quote(outside)
code, _ = call(q)
check("结果集之外的图片读不到", code == 403, code)

inside = mkfile(os.path.join(data_dir, "ok.jpg"), b"I" * 64)
S.STATE.groups = [{"key": "s:k", "size": 64, "files": [{"path": inside, "size": 64}]}]
S.STATE.results_ver += 1
code, _ = call("/api/file?path=" + urllib.parse.quote(inside))
check("结果集里的图片可以预览", code == 200, code)

code, _ = call("/api/file?path=" + urllib.parse.quote(
    r"C:\Windows\win.ini"))
check("系统文件读不到", code == 403, code)

print()
print("[S-3] 导出只允许落数据目录")
code, d = call("/api/export", {"path": r"C:\Windows\Temp\evil.txt"}, HDR)
check("数据目录外 → 400", code == 400, (code, d.get("error")))
code, d = call("/api/export", {}, HDR)
check("不带路径仍然返回清单文本", code == 200 and "text" in d, code)

print()
print("[P0-4] 无扫描根时不许清空目录")
code, d = call("/api/cleanup-empty", {"dirs": [os.path.join(data_dir, "x")]}, HDR)
check("没有扫描根 → 400", code == 400, (code, d.get("error")))

code, d = call("/api/scan", {}, HDR)
check("空 roots → 400", code == 400, (code, d.get("error")))

httpd.shutdown()

# ================================================================ 收尾
print()
print("=" * 66)
print("总体结果: %s" % ("全部通过 ✅" if ok else "存在失败 ❌"))
print("=" * 66)
try:
    shutil.rmtree(ROOT, ignore_errors=True)
except Exception:
    pass
sys.exit(0 if ok else 1)
