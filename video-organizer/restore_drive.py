# -*- coding: utf-8 -*-
"""
还原脚本: 把 <盘>\\视频整理\\<类别>\\* 里的内容搬回原始位置, 并清空视频整理目录。

用途: 归档粒度从"逐文件"改回"整文件夹"前, 需要先撤销上一版归档结果。
原理: 目标路径是 <dest>/<类别>/<原相对结构>, 逐层剥掉 视频整理/<类别> 前缀,
      剩下的相对路径拼回盘根, 即原始位置。
"""
import os, shutil, sys


def restore(drive):
    drive = drive.rstrip(":").upper() + ":"
    dest = os.path.join(drive + "\\", "视频整理")
    if not os.path.isdir(dest):
        print(f"[跳过] {dest} 不存在")
        return 0, 0

    ok = 0; fail = 0
    # 自底向上, 逐个还原叶子, 再删空目录
    for cat in sorted(os.listdir(dest)):
        cat_dir = os.path.join(dest, cat)
        if not os.path.isdir(cat_dir):
            continue
        for dp, _, fns in os.walk(cat_dir):
            for fn in fns:
                src = os.path.join(dp, fn)
                rel = os.path.relpath(src, cat_dir)      # 相对 <类别> 目录的路径
                dst = os.path.join(drive + "\\", rel)
                try:
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    if os.path.exists(dst):
                        stem, ext = os.path.splitext(dst)
                        i = 2
                        while os.path.exists(f"{stem}_{i}{ext}"):
                            i += 1
                        dst = f"{stem}_{i}{ext}"
                    shutil.move(src, dst)
                    ok += 1
                except Exception as e:
                    print(f"  [失败] {src} -> {e}")
                    fail += 1
    # 自底向上删除空目录, 最后删 视频整理 及类别目录
    for cat in sorted(os.listdir(dest)):
        cat_dir = os.path.join(dest, cat)
        if os.path.isdir(cat_dir):
            for dp, dns, fns in os.walk(cat_dir, topdown=False):
                try:
                    if not dns and not fns:
                        os.rmdir(dp)
                except Exception:
                    pass
            try:
                if not os.listdir(cat_dir):
                    os.rmdir(cat_dir)
            except Exception:
                pass
    try:
        if os.path.isdir(dest) and not os.listdir(dest):
            os.rmdir(dest)
    except Exception as e:
        print(f"  视频整理目录未能删除: {e}")
    print(f"[还原] 成功 {ok}, 失败 {fail}")
    return ok, fail


if __name__ == "__main__":
    for d in sys.argv[1:]:
        print(f"===== 还原 {d} 盘 =====")
        restore(d)