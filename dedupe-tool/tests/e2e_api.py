# -*- coding: utf-8 -*-
"""端到端：扫真目录 -> 看跨盘组 -> 按界面 keeper 真删 -> 核对留下的是哪份。"""
import json
import time
import urllib.request

BASE = "http://127.0.0.1:8901"
ROOT = r"C:\存储测试区\_e2e"


def get(p):
    with urllib.request.urlopen(BASE + p, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def post(p, obj):
    req = urllib.request.Request(
        BASE + p, data=json.dumps(obj).encode("utf-8"),
        # v2.0.1 起危险接口要求自定义头（挡跨站伪造请求），模拟界面行为
        headers={"Content-Type": "application/json",
                 "X-Requested-With": "dedupe"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return json.loads(e.read().decode("utf-8"))


ok = True


def check(name, cond, extra=""):
    global ok
    if not cond:
        ok = False
    print("  [%s] %s %s" % ("PASS" if cond else "FAIL", name, extra))


print("== 第 1 轮：扫描（跨盘比对开着）")
print(post("/api/scan", {"roots": [ROOT], "skip_dirs": [], "min_size": 0,
                        "workers": 2, "use_cache": True, "cross": True,
                        "mode": "dup"}))
for _ in range(60):
    p = get("/api/progress")
    if not p["busy"] and p["scan"].get("phase") == "done":
        break
    time.sleep(0.5)
res = get("/api/results")
print("  重复组 %d / 历史比对 %d" % (len(res["groups"]), len(res["cross"])))
check("同盘重复只出 1 组（不再翻倍）", len(res["groups"]) == 1,
      str(len(res["groups"])))
check("同盘重复不再被塞进「跨盘」结果", len(res["cross"]) == 0,
      str(len(res["cross"])))

g = res["groups"][0]
key = g["key"]
old = [f for f in g["files"] if f["path"].endswith(r"a\clip.mp4")][0]["path"]
new = [f for f in g["files"] if f["path"].endswith(r"b\clip.mp4")][0]["path"]

print("== 第 2 轮：dry-run，手工指定保留旧的那份")
d = post("/api/execute", {"keys": [key], "mode": "keep_newest",
                          "backup_dir": "", "dry_run": True,
                          "keepers": {key: old}})
check("dry-run 的 keeper 是手工指定的那份",
      d["results"][0]["keeper"] == old, d["results"][0]["keeper"])

print("== 第 3 轮：真执行（进回收站）")
r = post("/api/execute", {"keys": [key], "mode": "keep_newest",
                          "backup_dir": "", "dry_run": False,
                          "keepers": {key: old}})
check("keeper 仍是手工指定的那份", r["results"][0]["keeper"] == old,
      r["results"][0]["keeper"])
import os
check("旧的那份还在", os.path.isfile(old))
check("新的那份已进回收站", not os.path.isfile(new))

print("== 第 4 轮：再扫一次，确认跨盘结果依然是 0")
post("/api/scan", {"roots": [ROOT], "skip_dirs": [], "min_size": 0,
                   "workers": 2, "use_cache": True, "cross": True,
                   "mode": "dup"})
for _ in range(60):
    p = get("/api/progress")
    if not p["busy"] and p["scan"].get("phase") == "done":
        break
    time.sleep(0.5)
res2 = get("/api/results")
check("二次扫描后仍无假跨盘组", len(res2["cross"]) == 0, str(len(res2["cross"])))
check("二次扫描后不残留重复组", len(res2["groups"]) == 0, str(len(res2["groups"])))

print()
print("端到端结果: %s" % ("全部通过" if ok else "存在失败"))
raise SystemExit(0 if ok else 1)
