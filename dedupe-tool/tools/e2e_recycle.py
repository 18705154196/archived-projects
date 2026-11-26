# -*- coding: utf-8 -*-
"""端到端验证：坏文件清单 + 一键移到回收站。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import urllib.parse

EXE = r"D:\dedupe-tool\dist\视频图片去重工具.exe"


def req(method, path, body=None, port=8931):
    url = "http://127.0.0.1:%d%s" % (port, path)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    r = urllib.request.Request(url, data=data,
                               headers={"Content-Type": "application/json"},
                               method=method)
    with urllib.request.urlopen(r, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def wait_idle(port, timeout=60):
    t0 = time.time()
    while time.time() - t0 < timeout:
        p = req("GET", "/api/progress", port=port)
        if not p.get("busy"):
            return
        time.sleep(0.5)
    raise RuntimeError("扫描未在超时内结束")


def wait_ready(port, timeout=25):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            req("GET", "/api/state", port=port)
            return True
        except Exception:
            time.sleep(0.5)
    raise RuntimeError("服务未能在 %ds 内就绪" % timeout)


def main():
    td = tempfile.mkdtemp(prefix="dedupe_e2e_")
    # 坏文件 1：截断 MP4（有 ftyp 无 moov）
    p_broken = os.path.join(td, "broken.mp4")
    open(p_broken, "wb").write(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4000)
    # 坏文件 2：头错配（内容是 PNG 却叫 .jpg）
    p_mismatch = os.path.join(td, "weird.jpg")
    open(p_mismatch, "wb").write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 200)
    # 正常文件（不应出现在坏清单）
    p_ok = os.path.join(td, "ok.jpg")
    open(p_ok, "wb").write(b"\xff\xd8\xff\xee\x00\x0eAdobe" + b"\x00" * 300)

    proc = subprocess.Popen([EXE, "--port", "8931", "--no-browser"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_ready(8931)
        req("POST", "/api/scan", {"roots": [td], "min_size": 0,
                                  "workers": 1, "use_cache": False,
                                  "cross": False, "mode": "bad"}, port=8931)
        wait_idle(8931)
        bad = req("GET", "/api/badfiles", port=8931)
        files = bad.get("files", [])
        paths = [f["path"] for f in files]
        print("坏文件清单条数:", len(files))
        for f in files:
            print("  -", f["status"], os.path.basename(f["path"]), f["detail"])
        assert len(files) == 2, "应只列出 2 个坏文件，正常 jpg 不应出现"
        # 一键移到回收站
        r = req("POST", "/api/badfiles_recycle", {"paths": paths}, port=8931)
        print("回收站返回:", r)
        assert r.get("ok") == 2, "应成功回收 2 个"
        # 确认文件已移出（原路径不存在）
        still = [p for p in paths if os.path.isfile(p)]
        assert not still, "文件应已不在原位置: %s" % still
        # 确认服务端清单已更新
        bad2 = req("GET", "/api/badfiles", port=8931)
        assert bad2.get("total") == 0, "服务端清单应已清空"
        print("OK: 坏文件清单 + 一键移到回收站 全部验证通过")
    finally:
        proc.terminate()
        time.sleep(0.5)
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    main()
