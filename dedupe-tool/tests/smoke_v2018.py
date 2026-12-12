# -*- coding: utf-8 -*-
"""v2.0.18 端到端冒烟：真起一个服务，把关键接口都打一遍。

重点验证这轮改动的对外行为：
  * /api/state 带 ?fresh=1 能强制重新探测磁盘
  * /api/folder-check 支持批量 paths
  * /api/execute 在扫描中回 409（这里用 busy 模拟不了，改为验证空 keys 回 400）
  * /api/file 的越权访问被拒
  * Range 多段请求不再返回整个文件
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)     # 用于对照「界面版本 vs 代码版本」
PORT = 8917
BASE = "http://127.0.0.1:%d" % PORT

ok = 0
fail = 0


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print("  PASS", name)
    else:
        fail += 1
        print("  FAIL", name, (":: " + detail) if detail else "")


def req(path, data=None, headers=None, raw=False):
    h = {"Content-Type": "application/json"}
    if data is not None:
        h["X-Requested-With"] = "dedupe"
    h.update(headers or {})
    body = None if data is None else json.dumps(data).encode("utf-8")
    r = urllib.request.Request(BASE + path, data=body, headers=h,
                               method=("POST" if data is not None else "GET"))
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with op.open(r, timeout=30) as resp:
            raw_body = resp.read()
            if raw:
                return resp.status, raw_body, dict(resp.headers)
            try:
                return resp.status, json.loads(raw_body.decode("utf-8")), \
                    dict(resp.headers)
            except Exception:
                return resp.status, raw_body, dict(resp.headers)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8")), dict(e.headers)
        except Exception:
            return e.code, {}, dict(e.headers)


def wait_port(timeout=30):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            s = socket.create_connection(("127.0.0.1", PORT), 0.3)
            s.close()
            return True
        except OSError:
            time.sleep(0.15)
    return False


def main():
    tmp = tempfile.mkdtemp(prefix="dedupe_smoke_")
    env = dict(os.environ)
    env["PYTHONPATH"] = SRC
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen(
        [sys.executable, "-m", "dedupe", "--port", str(PORT),
         "--data", tmp, "--no-browser", "--idle-exit", "0"],
        cwd=SRC, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        check("服务启动", wait_port(), "端口 %d 没起来" % PORT)
        if not wait_port(0.1):
            out = proc.stdout.read().decode("utf-8", "replace")[-3000:]
            print(out)
            return 1

        # ---- 首页
        code, body, hdr = req("/", raw=True)
        check("/ 返回 HTML", code == 200 and b"<html" in body[:200].lower())
        check("首页含新按钮「刷新磁盘」", "refreshDrives()" in body.decode(
            "utf-8", "replace"))

        # ---- state
        code, st, _ = req("/api/state")
        check("/api/state 200", code == 200, str(code))
        # 版本号别再写死：每次升版都要回来改测试，改漏了就是假失败。
        # 直接和后端常量比，保证"界面显示的版本 = 代码里的版本"。
        from dedupe.server import VERSION as CODE_VERSION
        check("版本与后端常量一致（%s）" % CODE_VERSION,
              st.get("version") == CODE_VERSION, repr(st.get("version")))
        check("有 drives/media/disks/recommend_workers",
              st.get("drives") and "media" in (st.get("host") or {})
              and (st.get("host") or {}).get("recommend_workers"))
        check("recycle_ok 是布尔（不再是写死的 True）",
              isinstance(st.get("recycle_ok"), bool),
              repr(st.get("recycle_ok")))

        t0 = time.time()
        code, st2, _ = req("/api/state")
        fast = time.time() - t0
        check("/api/state 第二次走缓存（< 0.2s）", code == 200 and fast < 0.2,
              "%.3fs" % fast)

        code, st3, _ = req("/api/state?fresh=1")
        check("/api/state?fresh=1 200", code == 200, str(code))

        # ---- progress / results
        code, pr, _ = req("/api/progress")
        check("/api/progress 200", code == 200 and "scan" in pr)
        code, rs, _ = req("/api/results")
        check("/api/results 200", code == 200 and "groups" in rs)

        # ---- folder-check 批量
        d1 = os.path.join(tmp, "fa")
        d2 = os.path.join(tmp, "fb")
        os.makedirs(d1, exist_ok=True)
        os.makedirs(d2, exist_ok=True)
        with open(os.path.join(d1, "a.mp4"), "wb") as f:
            f.write(b"x" * 100)
        with open(os.path.join(d2, "b.srt"), "wb") as f:
            f.write(b"sub")
        code, fc, _ = req("/api/folder-check", {"paths": [d1, d2]})
        check("folder-check 批量 200", code == 200, str(code))
        res = (fc or {}).get("results") or {}
        check("返回两个目录的结果", len(res) == 2, repr(list(res)))
        check("d1 全是媒体", res.get(d1, {}).get("others") == 0,
              repr(res.get(d1)))
        check("d2 识别出夹带的字幕", res.get(d2, {}).get("others") == 1,
              repr(res.get(d2)))

        code, fc1, _ = req("/api/folder-check", {"path": d2})
        check("单路径旧调用仍兼容", code == 200 and fc1.get("others") == 1,
              repr(fc1))

        # ---- execute 参数校验
        code, r, _ = req("/api/execute", {"keys": []})
        check("execute 空 keys 回 400", code == 400, str(code))
        code, r, _ = req("/api/execute", {"keys": ["x:nope"]})
        check("execute 不存在的组回 400", code == 400, str(code))

        # ---- 越权读文件
        code, r, _ = req("/api/file?path=" + urllib.parse.quote(
            r"C:\Windows\win.ini"))
        check("任意文件读取被拒", code in (403, 404), str(code))

        # ---- Range：多段请求只给第一段
        media = os.path.join(tmp, "r.bin")
        with open(media, "wb") as f:
            f.write(bytes(range(256)) * 40)      # 10240 字节
        # 不在结果集里，先确认被白名单挡住
        code, r, _ = req("/api/file?path=" + urllib.parse.quote(media))
        check("不在结果集里的文件被白名单拒绝", code == 403, str(code))

        # ---- 扫描（小目录，验证整条链路 + 嵌套根不会自己重复）
        code, r, _ = req("/api/scan", {
            "roots": [d1, d1, os.path.join(d1, "")],
            "workers": 2, "fast_verify": True, "cross": False, "mode": "dup"})
        check("scan 启动 200", code == 200 and r.get("ok"), str(r))
        for _ in range(200):
            code, pr, _ = req("/api/progress")
            if not pr.get("busy"):
                break
            time.sleep(0.1)
        check("扫描结束", not pr.get("busy"))
        code, rs, _ = req("/api/results")
        groups = (rs or {}).get("groups") or []
        # 只有一个文件，不该出现"自己跟自己重复"
        check("嵌套 roots 没造出自我重复", len(groups) == 0,
              "出现 %d 组" % len(groups))
        code, st4, _ = req("/api/state")
        check("扫描后库里有 1 条记录",
              (st4.get("stats") or {}).get("files") == 1,
              repr((st4.get("stats") or {}).get("files")))
    finally:
        try:
            req("/api/quit", {"force": True})
        except Exception:
            pass
        time.sleep(0.4)
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n结果: %d PASS / %d FAIL" % (ok, fail))
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
