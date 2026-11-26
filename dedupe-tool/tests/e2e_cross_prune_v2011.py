# -*- coding: utf-8 -*-
"""v2.0.11 端到端：跨盘组删除后，结果集必须当场消失且库里同步标记。

复现用户现场：
  * 库里有 keep.mp4 / dup1.mp4 / dup2.mp4 三份同内容文件；
  * 界面上同时存在同盘组（key=哈希）和跨盘组（key=x:哈希）；
  * 勾选跨盘组执行去重（保留 keep）；
  * 期望：dup1/dup2 被删 → 两个组都从 /api/results 消失、
    库记录 missing=1、点「位置」不会再指向已删文件。

    python tests/e2e_cross_prune_v2011.py
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from dedupe import executor as EX          # noqa: E402
from dedupe import server as S             # noqa: E402

ok = 0
fail = 0


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print("  PASS", name)
    else:
        fail += 1
        print("  FAIL", name, (":: " + str(detail)) if detail else "")


d = tempfile.mkdtemp(prefix="_dedupe_e2e_")
data = os.path.join(d, "data")
work = os.path.join(d, "media")
os.makedirs(work, exist_ok=True)


def mk(name, mt):
    p = os.path.join(work, name)
    with open(p, "wb") as f:
        f.write(b"SAME" * 256)
    os.utime(p, (mt, mt))
    return p


keep = mk("keep.mp4", 300)
dup1 = mk("dup1.mp4", 200)
dup2 = mk("dup2.mp4", 100)

# 只"假删"（真删会把临时文件堆进回收站），但库里的标记流程照走
deleted = []


def fake_recycle(paths, log=None):
    for p in paths:
        try:
            os.remove(p)
            deleted.append(p)
        except OSError:
            pass
    return len(paths), []


EX.send_to_recycle = fake_recycle

S.STATE = S.AppState(data)
st = S.STATE
st.scan_cfg = {"roots": [work]}
size = os.path.getsize(keep)
st.groups = [{
    "key": "h1", "size": size, "kind": "video",
    "files": [
        {"path": keep, "size": size, "mtime": 300, "drive": keep[:2], "kind": "video"},
        {"path": dup1, "size": size, "mtime": 200, "drive": dup1[:2], "kind": "video"},
    ],
}]
st.cross_groups = [{
    "key": "x:h1", "size": size, "kind": "video", "cross_volume": True,
    "files": [
        {"path": keep, "size": size, "mtime": 300, "drive": keep[:2], "kind": "video"},
        {"path": dup1, "size": size, "mtime": 200, "drive": dup1[:2], "kind": "video"},
        {"path": dup2, "size": size, "mtime": 100, "drive": dup2[:2], "kind": "video"},
    ],
}]
# 库里先登记这三份（模拟历史指纹）
st.lib.upsert_many([
    ("S1", keep, "keep.mp4", ".mp4", size, 300, 1, 1, "s", "H", "video"),
    ("S1", dup1, "dup1.mp4", ".mp4", size, 200, 2, 1, "s", "H", "video"),
    ("S1", dup2, "dup2.mp4", ".mp4", size, 100, 3, 1, "s", "H", "video"),
])

httpd = S.ThreadingHTTPServer(("127.0.0.1", 0), S.Handler)
port = httpd.server_address[1]
threading.Thread(target=httpd.serve_forever, daemon=True).start()
B = "http://127.0.0.1:%d" % port
HDR = {"Content-Type": "application/json", "X-Requested-With": "dedupe"}


def post(path, obj):
    req = urllib.request.Request(B + path, data=json.dumps(obj).encode(),
                                 headers=HDR, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def get(path):
    with urllib.request.urlopen(B + path, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


print("=== 1. 删除前：结果里有同盘组 + 跨盘组 ===")
r0 = get("/api/results")
check("跨盘组在（key 带 x: 前缀）",
      [g["key"] for g in r0["cross"]] == ["x:h1"], r0["cross"])
check("同盘组在（key 带 s: 前缀）",
      [g["key"] for g in r0["groups"]] == ["s:h1"], r0["groups"])

print("=== 2. 勾选跨盘组执行去重（保留 keep.mp4）===")
r = post("/api/execute", {"keys": ["x:h1"], "mode": "keep_newest",
                          "keepers": {"x:h1": keep}, "dry_run": False,
                          "clean_empty": False})
res = (r.get("results") or [{}])[0]
check("执行成功", res.get("ok") is True, r.get("results"))
check("保留方是界面上点的那份", res.get("keeper") == keep, res.get("keeper"))
check("两份副本都被删", sorted(deleted) == sorted([dup1, dup2]), deleted)
check("keep 仍在", os.path.isfile(keep))

print("=== 3. 结果集必须当场收敛（这就是用户看到的「点了没变化」）===")
r1 = get("/api/results")
check("跨盘组已从结果里消失", r1["cross"] == [], r1["cross"])
check("同盘组也一并消失（同一批文件不能再出现一次）", r1["groups"] == [], r1["groups"])

print("=== 4. 指纹库同步（否则下次扫描又冒出来）===")
rows = {}
for p in (keep, dup1, dup2):
    row = st.lib.con.execute("SELECT missing FROM files WHERE path=?", (p,)).fetchone()
    rows[p] = row[0] if row else None
check("被删的两条已标 missing", rows[dup1] == 1 and rows[dup2] == 1, rows)
check("保留的那条仍是 missing=0", rows[keep] == 0, rows)

print("=== 5. /api/resync：外部删了文件也能对齐 ===")
ghost = mk("ghost.mp4", 150)
st.groups = [{"key": "h2", "size": size, "files": [
    {"path": keep, "size": size}, {"path": ghost, "size": size}]}]
st.cross_groups = []
os.remove(ghost)                      # 模拟用别的软件删掉
rs = post("/api/resync", {})
check("同步接口返回统计", rs.get("ok") is True and rs.get("files_missing") == 1, rs)
after = get("/api/results")
check("只剩 1 份的组被剔掉", after["groups"] == [], after["groups"])

httpd.shutdown()
shutil.rmtree(d, ignore_errors=True)
print()
print("结果: %d PASS / %d FAIL" % (ok, fail))
sys.exit(1 if fail else 0)
