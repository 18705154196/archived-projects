# -*- coding: utf-8 -*-
r"""核心引擎自测：构造已知结构的测试集，验证三层识别是否准确。

预期结果（构造时就定好的答案）：
  单文件重复   —— A/x.bin 与 B/x.bin 应与 C/y_copy.bin 同组
  目录重复     —— A 与 B 整目录相同；A\sub 与 B\sub 应被父目录抑制
  部分重复     —— E 与 A 只差一个文件，因此 E 不构成目录重复，但 E\sub 与 A\sub 应报
  程序重复     —— P1、P2 是同一程序的两份完全拷贝；P3 是同名但内容不同（不同版本）
  非重复       —— F 与 A 差一个字节，不能算重复
"""
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))
sys.path.insert(0, HERE)

import fdpaths                               # noqa: E402  落盘根总闸
from dedupe2.library import Library          # noqa: E402
from dedupe2.scanner import Scanner          # noqa: E402
from dedupe2.util import human_size          # noqa: E402

ROOT = fdpaths.path(fdpaths.CORE_DATA)


def w(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def build():
    if os.path.isdir(ROOT):
        shutil.rmtree(ROOT)
    A = os.path.join(ROOT, "A")
    B = os.path.join(ROOT, "B")
    C = os.path.join(ROOT, "C")
    E = os.path.join(ROOT, "E")
    F = os.path.join(ROOT, "F")

    blob = b"x" * 300000 + b"middle" + b"y" * 300000
    # A / B：完全相同的整目录（含一层子目录）
    for d in (A, B):
        w(os.path.join(d, "one.bin"), blob)
        w(os.path.join(d, "two.txt"), b"hello duplicate\n" * 100)
        w(os.path.join(d, "sub", "three.dat"), b"z" * 120000)
        w(os.path.join(d, "sub", "four.cfg"), b"[cfg]\nk=v\n" * 50)
    # C：只有一个文件和 A 相同
    w(os.path.join(C, "unique.bin"), blob)
    w(os.path.join(C, "only_here.txt"), b"different" * 200)
    # E：和 A 像，但多一个文件 —— 目录不重复，子目录 sub 应重复
    w(os.path.join(E, "one.bin"), blob)
    w(os.path.join(E, "two.txt"), b"hello duplicate\n" * 100)
    w(os.path.join(E, "extra.txt"), b"extra file not in A" * 40)
    w(os.path.join(E, "sub", "three.dat"), b"z" * 120000)
    w(os.path.join(E, "sub", "four.cfg"), b"[cfg]\nk=v\n" * 50)
    # F：和 A 几乎一样，但 one.bin 差一个字节
    shutil.copytree(A, F)
    with open(os.path.join(F, "one.bin"), "r+b") as f:
        f.seek(1000)
        f.write(b"Q")

    # 程序：拿一个真实的带版本资源的 exe 复制两份
    src = None
    for cand in (r"C:\Windows\System32\notepad.exe",
                 r"C:\Windows\System32\calc.exe",
                 sys.executable):
        if os.path.exists(cand):
            src = cand
            break
    if src:
        for name in ("P1", "P2"):
            d = os.path.join(ROOT, name)
            os.makedirs(d, exist_ok=True)
            shutil.copy2(src, os.path.join(d, os.path.basename(src)))
            w(os.path.join(d, "app.cfg"), b"same config" * 100)
        # P3：同名 exe 但内容不同（模拟另一个版本）
        # 用末尾追加而不是改中间 —— 改中间会破坏 PE 头/资源段，导致读不到版本信息
        d = os.path.join(ROOT, "P3")
        os.makedirs(d, exist_ok=True)
        dst = os.path.join(d, os.path.basename(src))
        shutil.copy2(src, dst)
        with open(dst, "ab") as f:
            f.write(b"\x00" * 4096)
        w(os.path.join(d, "app.cfg"), b"different config v2" * 100)
    return src


def main():
    src = build()
    print("测试集：%s（程序样本 %s）\n" % (ROOT, src))
    lib = Library(os.path.join(ROOT, "_db", "t.db"))
    sc = Scanner(lib, log=lambda m: print("  " + m))
    res = sc.scan([ROOT], min_size=0, workers=4, dir_min_files=2,
                  dir_min_bytes=1)

    ok = True

    def check(cond, msg):
        nonlocal ok
        print(("  [OK]   " if cond else "  [FAIL] ") + msg)
        if not cond:
            ok = False

    print("\n=== 单文件重复 ===")
    for g in res.file_groups:
        names = [os.path.relpath(f.path, ROOT) for f in g["files"]]
        print("  %-10s x%d  %s" % (human_size(g["size"]), len(names),
                                   ", ".join(sorted(names))))
    grp_of = {}
    for i, g in enumerate(res.file_groups):
        for f in g["files"]:
            grp_of[os.path.relpath(f.path, ROOT)] = i
    check("A\\one.bin" in grp_of and "B\\one.bin" in grp_of
          and "C\\unique.bin" in grp_of
          and grp_of["A\\one.bin"] == grp_of["C\\unique.bin"],
          "A/B 的 one.bin 与 C\\unique.bin 应为同一组")
    check("F\\one.bin" not in grp_of or
          grp_of.get("F\\one.bin") != grp_of.get("A\\one.bin"),
          "F\\one.bin 差一个字节，不能与 A 同组")

    print("\n=== 重复文件夹 ===")
    for g in res.dir_groups:
        dirs = [os.path.relpath(d["path"], ROOT) for d in g["dirs"]]
        print("  %-10s %d个文件  %s  %s" % (
            human_size(g["size"]), g["files"], " = ".join(sorted(dirs)),
            ("[程序:%s]" % g["prog"]) if g["prog"] else ""))
    dirs_reported = set()
    for g in res.dir_groups:
        for d in g["dirs"]:
            dirs_reported.add(os.path.relpath(d["path"], ROOT))
    check("A" in dirs_reported and "B" in dirs_reported,
          "A 与 B 应被识别为重复目录")
    check("A\\sub" not in dirs_reported and "B\\sub" not in dirs_reported,
          "A\\sub 与 B\\sub 应被父目录抑制（不单独列出）")
    check("E\\sub" in dirs_reported,
          "E\\sub 与 A\\sub 应单独报告（E 与 A 并非整体重复）")
    check("E" not in dirs_reported, "E 与 A 差一个文件，不应算目录重复")
    check("F" not in dirs_reported, "F 与 A 差一个字节，不应算目录重复")

    print("\n=== 程序安装 ===")
    for g in res.prog_groups:
        print("  %s（%s）x%d  版本 %s  内容相同=%s" % (
            g["name"], g["company"] or "-", g["copies"],
            ",".join(g["versions"]) or "-", g["same_content"]))
        for it in g["items"]:
            print("      %s" % os.path.relpath(it["dir"], ROOT))
    prog_dirs = set()
    for g in res.prog_groups:
        for it in g["items"]:
            prog_dirs.add(os.path.relpath(it["dir"], ROOT))
    if src:
        check("P1" in prog_dirs and "P2" in prog_dirs and "P3" in prog_dirs,
              "P1/P2/P3 应聚为同一程序")
        pg = res.prog_groups[0] if res.prog_groups else None
        check(pg is not None and pg["same_content"],
              "P1 与 P2 内容完全相同，应标记 same_content")

    print("\n统计：%s" % res.stats)

    # ---- v2.1 追加：视频层开关不得影响 v2.0 三层结果（原有断言一条不动）----
    v21_regression(check)

    print("\n结果：%s" % ("全部通过" if ok else "有失败项"))
    return 0 if ok else 1


def v21_regression(check):
    """v2.1 回归对照：同一份样本，视频层关/开，三层结果必须互相一致。

    为什么这条断言在 test_core 里：v2.1 给 `_file_funnel` 加了"视频不进漏斗"的
    开关，还多了阶段 4.7。最容易踩的坑是"改视频层把目录签名/程序聚类也带歪"。
    这里用同一份不含视频的样本跑两遍，断言：

      1) 关视频层（video_opts=None，等价 v2.0）与开视频层，`dir_groups` 与
         `prog_groups` 的分组结果**完全一致**；
      2) 本样本集不含视频文件，因此 `file_groups` 也必须完全一致
         （视频退出「重复文件」只影响视频，本样本没有视频 → 差异必须为 0）；
      3) 开视频层时视频归集不产出任何组（没有视频文件）。
    """
    def signature(r):
        def rel(p):
            return os.path.relpath(p, ROOT)
        return {
            "files": sorted(sorted(rel(f.path) for f in g["files"])
                            for g in r.file_groups),
            "dirs": sorted(sorted(rel(d["path"]) for d in g["dirs"])
                           for g in r.dir_groups),
            "progs": sorted(sorted(rel(it["dir"]) for it in g["items"])
                            for g in r.prog_groups),
        }

    dbdir = fdpaths.mkdtemp(prefix="v21_reg_")
    try:
        base = Scanner(Library(os.path.join(dbdir, "off.db")))
        r_off = base.scan([ROOT], min_size=0, workers=4, dir_min_files=2,
                          dir_min_bytes=1)
        base = Scanner(Library(os.path.join(dbdir, "on.db")))
        r_on = base.scan([ROOT], min_size=0, workers=4, dir_min_files=2,
                         dir_min_bytes=1,
                         video_opts={"enable": True, "group_limit": 8,
                                     "cmp_cap": 8 * 1024 ** 3,
                                     "io_budget": 6 * 1024 ** 3})
    finally:
        shutil.rmtree(dbdir, ignore_errors=True)

    a, b = signature(r_off), signature(r_on)
    check(a["dirs"] == b["dirs"], "v2.1 回归：视频层开关不影响「重复文件夹」结果")
    check(a["progs"] == b["progs"], "v2.1 回归：视频层开关不影响「程序安装」结果")
    check(a["files"] == b["files"],
          "v2.1 回归：本样本不含视频，「重复文件」结果不受视频层开关影响")
    check(not (r_on.video.get("groups") or []),
          "v2.1 回归：无视频样本不产出视频归集组")
    check(int(r_on.stats.get("reclaim_video") or 0) == 0,
          "v2.1 回归：无视频样本的视频可回收 = 0")


if __name__ == "__main__":
    sys.exit(main())
