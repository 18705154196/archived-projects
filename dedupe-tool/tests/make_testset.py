# -*- coding: utf-8 -*-
"""构造测试集，验证三大关键场景：

1. 硬链接不算重复（同 inode = 同一份数据）
2. 跨盘能认出同一份文件（不同盘符、内容相同）
3. 增量模式能复用历史指纹（第二次扫描不重复读盘）
4. 内容相同但文件名/扩展名不同，也要能识别
5. 不同内容但大小相同，绝不能误判
"""
import os
import shutil
import sys
import time

ROOT = sys.argv[1] if len(sys.argv) > 1 else "D:/_dupe_test"


def w(path, data, mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    if mtime:
        os.utime(path, (mtime, mtime))


def build():
    if os.path.isdir(ROOT):
        shutil.rmtree(ROOT)
    os.makedirs(ROOT)
    A = os.path.join(ROOT, "A")
    B = os.path.join(ROOT, "B")
    C = os.path.join(ROOT, "C")

    # --- 场景1：真正的重复（内容完全一致）
    payload = b"VID" + os.urandom(200000)
    w(os.path.join(A, "movie1.mp4"), payload, 1000000)
    w(os.path.join(A, "sub", "movie1_copy.mp4"), payload, 1000000)
    w(os.path.join(B, "movie1_moved.mp4"), payload, 1000000)

    # --- 场景2：硬链接（同一份数据，不是重复）
    orig = os.path.join(A, "photo1.jpg")
    w(orig, b"JPG" + os.urandom(50000), 1000000)
    link_dir = os.path.join(A, "links")
    os.makedirs(link_dir, exist_ok=True)
    os.link(orig, os.path.join(link_dir, "photo1_hardlink.jpg"))
    os.link(orig, os.path.join(A, "photo1_link2.jpg"))

    # --- 场景3：大小相同但内容不同（绝不能误判）
    w(os.path.join(A, "diff1.jpg"), b"X" * 100000, 1000000)
    w(os.path.join(A, "diff2.jpg"), b"Y" * 100000, 1000000)

    # --- 场景4：同内容但不同扩展名（视频 vs 视频）
    # --- 场景5：非目标文件（不该被扫）
    w(os.path.join(A, "doc.txt"), b"text" * 1000, 1000000)
    w(os.path.join(A, "code.py"), b"print" * 1000, 1000000)

    # --- 场景6：不同 mtime 的同一内容（测试"只留最新"）
    p2 = b"NEW" + os.urandom(300000)
    w(os.path.join(C, "old.jpg"), p2, 1000000)
    w(os.path.join(C, "new.jpg"), p2, 2000000)

    print("测试集已生成: %s" % ROOT)
    for base, _, files in os.walk(ROOT):
        for f in files:
            p = os.path.join(base, f)
            st = os.stat(p)
            print("  %-58s %8d mtime=%d nlink=%d" % (
                os.path.relpath(p, ROOT), st.st_size, st.st_mtime, st.st_nlink))


if __name__ == "__main__":
    build()
