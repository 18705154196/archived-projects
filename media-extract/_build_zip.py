# -*- coding: utf-8 -*-
"""打包成离线整合包（zip）。

要点：
  · 模型、ffmpeg、Python 二进制本身不可压缩，用 STORED 直接存，
    打包和解包都快一个数量级；只有源码/网页走 deflate。
  · 剔除 Python 运行时里用不到的部分（测试套件、IDLE、tkinter 等），
    能省几十 MB，且不影响任何功能。

用法：python _build_zip.py [--out 目标zip]
"""
import os
import sys
import time
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
PKG_NAME = "\u5a92\u4f53\u63d0\u53d6\u5668"          # 媒体提取器

EXCLUDE_DIRS = {"_tmp", "_pcqq", "__pycache__", "logs", "out", "_test_src", "_test_out",
                "data", ".git"}

# 相对路径前缀，命中即整棵跳过（Python 运行时里用不到的东西）
EXCLUDE_PREFIXES = (
    "python/Lib/test",
    "python/Lib/idlelib",
    "python/Lib/lib2to3",
    "python/Lib/turtledemo",
    "python/Lib/tkinter",
    "python/Lib/ensurepip/_bundled",
    "python/Doc",
    "python/include",
    "python/libs",
    "python/Scripts",
    "python/tcl",
    "python/Lib/site-packages/pip/_vendor/distlib/t32",
)

#: 按文件名精确排除（不论在哪个目录）。
#:
#: ``_local_config.json`` 是本机私有配置，**含真实 QQ 号**，绝不能进包；
#: 同目录的 ``_local_config.example.json`` 是纯模板，属于交付物，保留。
EXCLUDE_FILES = {".DS_Store", "Thumbs.db", "_local_config.json"}
EXCLUDE_EXT = {".pyc", ".pyo", ".log", ".db", ".db-wal", ".db-shm", ".pdb"}

# 根目录下的「命中清单-YYYYMMDD.csv」是用户本机扫出来的真实文件路径清单，
# 属于私人产物而非程序本体（要发给别人，包里绝不能带）。这里按同级的
# data/、out/、_* 一样整份排除；包名里出现「命中清单」即视为打包失败。
PRIVATE_NAME_PREFIX = "命中清单"

#: 包内**绝对不允许**出现的路径片段（出现在任意层级都算泄漏）。
#:
#: ``_pcqq/`` 是 11-05 之后才出现的 QQ 辅助工作目录，里面有：
#: 真实密钥表（accounts_keys.json）、密钥 hex 流（keys*.jsonl）、
#: 账号-好友分组关系（ncrel.json）、密钥抓取脚本、以及 143 个
#: **文件名带真实 QQ 号的聊天正文 txt**。11-01 的旧包不含它（那时还没建），
#: 现在重新打包若不加排除，就是相对旧包的严重回归。
FORBIDDEN_PATH_PARTS = ("_pcqq",)

#: 包内**绝对不允许**出现的文件名（按 basename 匹配）。
FORBIDDEN_BASENAMES = (
    "accounts_keys.json",     # 真实密钥表
    "keys.jsonl",             # 密钥
    "keys_v2.jsonl",          # 密钥
    "ncrel.json",             # 账号 / 好友分组关系
    "_local_config.json",     # 本机私有配置（真实 QQ 号）
)

# tools/ 下的实用脚本是交付物的一部分（用户会在命令行直接跑），必须进包。
# 单独的调试/探测脚本不进包：体积不大，但留在包内容易被误当功能入口。
EXCLUDE_TOOLS = {"mem_probe.py"}

REQUIRED_REL = (
    "tools/extract_hits.py",
    "tools/merge_archive.py",
    "tools/retry_forever.py",
    "tools/rmfast.py",
)

# 实测结论：这个包里几乎没有「压不动」的文件 —— onnx 权重、ffmpeg.exe、
# python 的 dll/pyd 全都能被 deflate 再挤掉一截（合计约 120MB）。
# 所以统一走 deflate，别为了快几十秒把成品撑大。
STORE_EXT = set()


def should_skip(rel, name):
    r = rel.replace("\\", "/")
    parts = r.split("/")
    # 必需交付物优先级最高：先于任何排除规则放行，
    # 免得以后有人把 tools/ 加进 EXCLUDE_DIRS 或改了前缀规则把它们漏掉。
    if r in REQUIRED_REL:
        return False
    if r.startswith("tools/") and name in EXCLUDE_TOOLS:
        return True
    # 根目录（或任意层）的命中清单 CSV：私人文件路径，绝不进包
    if name.startswith(PRIVATE_NAME_PREFIX) and name.lower().endswith(".csv"):
        return True
    if any(p in EXCLUDE_DIRS for p in parts[:-1]):
        return True
    if any(r.startswith(p + "/") or r == p for p in EXCLUDE_PREFIXES):
        return True
    if name in EXCLUDE_FILES:
        return True
    if os.path.splitext(name)[1].lower() in EXCLUDE_EXT:
        return True
    if name.startswith("_test"):
        return True
    # 只排除根目录下以 _ 开头的辅助脚本；子目录里的 __init__.py 必须保留
    if (name.startswith("_") and name.endswith(".py") and "/" not in r):
        return True
    # 根目录下的图片一律不进包（截图、临时封面之类，不属于程序本体）
    if "/" not in r and os.path.splitext(name)[1].lower() in {
            ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}:
        return True
    return False


def verify_zip(out_zip):
    """打包后自检：把成品 zip 重新打开逐条核对。

    检查项：
      1. 包里不得出现「命中清单*.csv」——这类文件含用户真实文件路径，
         属于私人数据，混进要分发出去的整合包就是隐私事故；
      2. tools/ 下的四个实用脚本必须齐全（用户会直接跑它们）；
      3. **硬性红线**：包里不得出现 ``_pcqq/`` 任何路径，也不得出现
         ``accounts_keys.json`` / ``keys.jsonl`` / ``keys_v2.jsonl`` /
         ``ncrel.json`` / ``_local_config.json`` 这些**真实密钥、账号关系、
         本机私有配置**。命中即中止 —— 宁可没有成品，也不能发出错包。
    任何一条不满足就 SystemExit。
    返回包内条目名前缀（"媒体提取器/..."）之后的相对路径集合。
    """
    with zipfile.ZipFile(out_zip) as z:
        names = z.namelist()

    leaks = [n for n in names
             if os.path.basename(n).startswith(PRIVATE_NAME_PREFIX)
             and os.path.basename(n).lower().endswith(".csv")]
    if leaks:
        raise SystemExit("包内混入了命中清单 CSV（含用户真实文件路径，不得分发），"
                         "已中止：" + "、".join(leaks[:5]))

    # ---- 硬性红线：私钥 / 账号关系 / 本机私有配置 ----
    bad_paths = []
    for n in names:
        rel = n.replace("\\", "/")
        parts = rel.split("/")
        if any(p in FORBIDDEN_PATH_PARTS for p in parts[:-1]):
            bad_paths.append(rel)
    if bad_paths:
        raise SystemExit("包内混入了私有工作目录（%s），已中止：%s"
                         % ("、".join(FORBIDDEN_PATH_PARTS), "、".join(bad_paths[:5])))

    bad_names = [n for n in names
                 if os.path.basename(n.replace("\\", "/")) in FORBIDDEN_BASENAMES]
    if bad_names:
        raise SystemExit("包内混入了密钥/账号/本机私有配置文件（%s），已中止：%s"
                         % ("、".join(FORBIDDEN_BASENAMES), "、".join(bad_names[:5])))

    rels = set()
    for n in names:
        parts = n.replace("\\", "/").split("/", 1)
        if len(parts) == 2 and parts[1]:
            rels.add(parts[1].rstrip("/"))
    missing = [p for p in REQUIRED_REL if p not in rels]
    if missing:
        raise SystemExit("成品包里缺少必需脚本，已中止：" + "、".join(missing))

    print(f"自检通过：包内 {len(names):,} 个条目，无「{PRIVATE_NAME_PREFIX}*.csv」，"
          f"无私有目录/密钥文件，实用脚本齐全")
    return rels


def main():
    out_zip = os.path.join(os.path.dirname(ROOT), "media-extract-\u6574\u5408\u5305.zip")
    if "--out" in sys.argv:
        out_zip = sys.argv[sys.argv.index("--out") + 1]
    os.makedirs(os.path.dirname(out_zip), exist_ok=True)

    files = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in EXCLUDE_DIRS]
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, ROOT)
            if should_skip(rel, fn):
                continue
            files.append((full, rel))

    total = sum(os.path.getsize(f) for f, _ in files)
    print(f"待打包 {len(files):,} 个文件，{total/2**20:.0f} MB")

    # 交付前的硬校验：实用脚本漏进不了包，用户拿到手就是缺功能，宁可打包失败
    rels = {rel.replace("\\", "/") for _f, rel in files}
    missing = [p for p in REQUIRED_REL if p not in rels]
    if missing:
        raise SystemExit("打包清单缺少必需脚本，已中止：" + "、".join(missing))
    print("已包含实用脚本：" + "、".join(REQUIRED_REL))

    # 交付前的**红线**校验：在真正写 500MB 之前就发现「要夹带敏感文件」，
    # 比等打包完再自检省时得多，也避免中途留下半成品。
    bad = [r for r in sorted(rels)
           if any(p in FORBIDDEN_PATH_PARTS for p in r.split("/")[:-1])
           or os.path.basename(r) in FORBIDDEN_BASENAMES]
    if bad:
        raise SystemExit("打包清单里出现了私钥/账号/本机私有文件，已中止（不会产出成品）："
                         + "、".join(bad[:8]))
    print(f"红线自检通过：无 {'、'.join(FORBIDDEN_PATH_PARTS)} 路径，"
          f"无 {'、'.join(FORBIDDEN_BASENAMES)}")

    t0 = time.time()
    stored = zipped = 0
    with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for d in ("data", "out"):
            z.writestr(f"{PKG_NAME}/{d}/.keep", "")
        for i, (full, rel) in enumerate(files, 1):
            arc = f"{PKG_NAME}/" + rel.replace("\\", "/")
            ext = os.path.splitext(full)[1].lower()
            if ext in STORE_EXT:
                z.write(full, arc, compress_type=zipfile.ZIP_STORED)
                stored += 1
            else:
                z.write(full, arc, compress_type=zipfile.ZIP_DEFLATED)
                zipped += 1
            if i % 400 == 0:
                print(f"  {i}/{len(files)}  {time.time()-t0:.0f}s", flush=True)

    sz = os.path.getsize(out_zip)
    print(f"\n完成：{out_zip}")
    print(f"直接存 {stored} 个，压缩 {zipped} 个")
    print(f"体积 {sz/2**20:.0f} MB，耗时 {time.time()-t0:.0f} 秒")
    verify_zip(out_zip)


if __name__ == "__main__":
    main()
