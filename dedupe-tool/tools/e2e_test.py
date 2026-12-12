# -*- coding: utf-8 -*-
"""端到端冒烟测试：同时验证 去重模式(组头损坏标记) 与 坏文件清单模式。"""
import subprocess, os, sys, time, json, tempfile, shutil
import urllib.request

EXE = r"D:\dedupe-tool\dist\视频图片去重工具.exe"
PORT = 8931
BASE = "http://127.0.0.1:%d" % PORT


def post(path, payload):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        BASE + path, data=data,
        headers={"Content-Type": "application/json"}, method="POST")
    return json.loads(urllib.request.urlopen(req, timeout=30).read().decode("utf-8"))


def get(path):
    return json.loads(urllib.request.urlopen(BASE + path, timeout=30).read().decode("utf-8"))


def wait_idle(label, n=40):
    for _ in range(n):
        p = get("/api/progress")
        if not p.get("busy"):
            print("  [%s] 完成: %s" % (label, p.get("scan", {}).get("message")))
            return
        time.sleep(1)
    print("  [%s] 超时未结束" % label)


td = tempfile.mkdtemp()
try:
    os.makedirs(os.path.join(td, "sub1"))
    os.makedirs(os.path.join(td, "sub2"))
    good = b"\xff\xd8\xff\xee\x00\x0e\x41\x64\x6f\x62\x65" + b"\x00" * 300
    open(os.path.join(td, "sub1", "good.jpg"), "wb").write(good)
    open(os.path.join(td, "sub2", "good.jpg"), "wb").write(good)
    broken = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 2000
    open(os.path.join(td, "sub1", "broken.mp4"), "wb").write(broken)
    open(os.path.join(td, "sub2", "broken.mp4"), "wb").write(broken)
    open(os.path.join(td, "alone.mp4"), "wb").write(broken)
    print("测试目录:", td)

    proc = subprocess.Popen([EXE, "--port", str(PORT), "--no-browser"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(30):
            try:
                get("/api/state")
                break
            except Exception:
                time.sleep(0.5)

        print("=== 去重模式 ===")
        post("/api/scan", {"roots": [td], "min_size": 0, "workers": 1,
                           "use_cache": False, "cross": False, "mode": "dup"})
        wait_idle("dup")
        res = get("/api/results")
        print("  重复组数:", len(res["groups"]))
        integ = get("/api/integrity")
        flagged = [k for k, v in integ["results"].items()
                   if v["status"] in ("bad", "warn")]
        print("  损坏/疑似标记文件数:", len(flagged))
        print("  完整性接口样例:", {k: integ["results"][k] for k in flagged[:1]})

        print("=== 坏文件清单模式 ===")
        post("/api/scan", {"roots": [td], "min_size": 0, "workers": 1,
                           "use_cache": False, "cross": False, "mode": "bad"})
        wait_idle("bad")
        bf = get("/api/badfiles")
        print("  坏文件数:", bf["total"])
        for f in bf["files"]:
            print("   ", f["status"], f["ext"], os.path.basename(f["path"]))
        print("OK")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
finally:
    shutil.rmtree(td, ignore_errors=True)
