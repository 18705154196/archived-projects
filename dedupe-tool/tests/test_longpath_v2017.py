# -*- coding: utf-8 -*-
"""v2.0.17 回归：长路径（>260 字符）+ HTTP Range 后缀请求。

两块都是"深层目录/大视频"才会踩到，但踩到就是硬故障：

1) 长路径：以前 os.path.isfile / open / os.walk 全用原始路径，超过 260 字符
   一律返回 False/抛 OSError。表现是深层目录的文件被判成"已不存在"从结果里
   摘掉、预览永远 404、整目录删除报"目录不存在"。
   现在统一走 util.long_path()（加 \\\\?\\ 前缀）。
   ★ 但 os.walk 带前缀后返回的路径也带前缀，必须还原，否则和库里的原始路径
     对不上，整目录删除会把所有文件误判成"夹带的其它文件"。

2) Range: bytes=-N（最后 N 字节）：以前把 start 置 0、end 留成 total-1，
   等于整个文件从头返回却顶着 206，浏览器 <video> 拖进度条会错乱。
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))

from dedupe import folders, server                          # noqa: E402
from dedupe.util import long_path                            # noqa: E402

FAIL = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAIL.append(msg)


def test_unlong():
    p = os.path.abspath(r"E:\media\deep\a.mp4")
    check(folders._unlong(long_path(p)) == p, "long_path 前缀能原样剥掉")
    check(folders._unlong(r"\\?\UNC\srv\share\x") == r"\\srv\share\x",
          "UNC 前缀还原成 \\\\srv\\share")
    check(folders._unlong(p) == p, "没有前缀时原样返回")


def test_scan_dir_files_no_prefix():
    d = tempfile.mkdtemp(prefix="sf_")
    try:
        p1 = os.path.join(d, "a.mp4")
        p2 = os.path.join(d, "b.srt")
        open(p1, "wb").write(b"x" * 10)
        open(p2, "wb").write(b"y" * 10)
        files, _trunc = folders.scan_dir_files(d)
        check(not any(f.startswith("\\\\?\\") for f in files),
              "scan_dir_files 返回的路径不带 \\\\?\\ 前缀")
        check(set(files) == {p1, p2}, "两个文件都列到了")
        others = folders.classify_extra(files, [p1])
        check(others == [p2],
              "夹带判定只认出 b.srt（否则整目录删除会被误拒）：%r" % others)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_range_requests():
    data_dir = tempfile.mkdtemp(prefix="srv_")
    work = tempfile.mkdtemp(prefix="range_")
    httpd = None
    try:
        payload = bytes(range(256)) * 16          # 4096 字节，内容可校验
        p = os.path.join(work, "clip.mp4")
        open(p, "wb").write(payload)

        httpd, url = server.serve(0, data_dir=data_dir, idle_exit=0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

        class Rec(object):
            def __init__(self, path):
                self.path = path

        server.STATE.groups = [{"files": [Rec(p)]}]
        server.STATE.cross_groups = []
        server.STATE.results_ver = getattr(server.STATE, "results_ver", 0) + 1

        def get(rng):
            req = urllib.request.Request(
                url + "api/file?path=" + urllib.parse.quote(p),
                headers={"Range": rng} if rng else {})
            op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with op.open(req, timeout=10) as r:
                return r.status, dict(r.headers), r.read()

        # 1) 后缀段：最后 500 字节
        st, hd, body = get("bytes=-500")
        check(st == 206, "bytes=-500 返回 206（实际 %s）" % st)
        check(body == payload[-500:],
              "bytes=-500 返回的是文件末尾 500 字节（实际长度 %d）" % len(body))
        check(hd.get("Content-Range") ==
              "bytes %d-%d/%d" % (len(payload) - 500, len(payload) - 1,
                                  len(payload)),
              "Content-Range 正确：%s" % hd.get("Content-Range"))

        # 2) 起点段：从 100 到末尾
        st, hd, body = get("bytes=100-")
        check(st == 206, "bytes=100- 返回 206")
        check(body == payload[100:],
              "bytes=100- 返回 100..末尾（实际长度 %d）" % len(body))

        # 3) 闭区间
        st, hd, body = get("bytes=10-19")
        check(st == 206 and body == payload[10:20], "bytes=10-19 精确 10 字节")

        # 4) 越界起点要 416
        try:
            st, hd, body = get("bytes=999999-")
            check(st == 416, "起点越界返回 416（实际 %s）" % st)
        except urllib.error.HTTPError as e:
            check(e.code == 416, "起点越界返回 416")
    finally:
        if httpd:
            httpd.shutdown()
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(data_dir, ignore_errors=True)


def main():
    test_unlong()
    test_scan_dir_files_no_prefix()
    test_range_requests()
    print("\nRESULT:", "PASS" if not FAIL else "FAIL(%d)" % len(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
