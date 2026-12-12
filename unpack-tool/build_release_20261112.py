r"""构建「批量解压器完整项目包」双版本（D 盘定稿候选，不写 F 盘归档）。

背景：F:\文件整理\批量解压器绿化版 与其 zip 已不在盘上，只剩
批量解压器绿化版-win7.zip。因此以该 zip 解压出的通用骨架为底座，
现代版把 python\ 换成完整 CPython 3.13.12，Win7 版保留 3.8.10，
再统一覆盖本轮全部修复、脚本、字典、说明与自检，最后各打一个 zip。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
import zipfile
from pathlib import Path

DEV = Path(__file__).resolve().parent
TAG = "20261113"
REL = DEV / f"发布包_{TAG}"
BASE_ZIP = Path(r"F:\文件整理\批量解压器绿化版-win7.zip")
BASE_DIR = REL / "_底座" / "批量解压器绿化版-win7"
PY313 = Path(r"C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12")

MODERN = REL / f"批量解压器完整版_{TAG}"
WIN7 = REL / f"批量解压器完整版-win7_{TAG}"

COMMON_FILES = [
    "_auto_retry.py", "_empty_bin.py", "_mop_bin.py", "check.py", "config.json",
    "launch_helper.py", "monitor.py", "unpack.py", "webui.py", "使用说明.txt",
    "绿化版说明.txt", "启动界面.bat", "启动面板.bat", "命令行解压.bat",
    "环境自检.bat", "继续后台解密.bat", "成果展示_批量解压器.html",
    "core", "web", "bin",
]
NEW_FILES = [
    "core/runner.py",
    "passwords/高命中密码本_20261112.txt", "passwords/00_文件名线索.txt",
    "查看进度.py", "进度服务.py", "进度面板_20261112.html",
    "打开进度窗口.cmd", "停止进度窗口.cmd", "查看进度.cmd",
    "自检_20261112.py", "chain_20261112.py",
    "batch_extract_20261112.py", "batch_enum_20261112.py",
    "sweep_clues_20261112.py", "sweep_targeted_20261112.py",
    "extract_extra_20261112.py", "lz4_unwrap_20261112.py",
    "zip64_recover_20261112.py",
    # --- 11-13 新增：枚举收尾、分类、密码快扫、PDF、并发标定、报告 ---
    "继续挂机枚举.cmd", "并发标定.py", "并发标定.cmd",
    "bench_conc_20261112.py",
    "classify_unsolved_20261113.py",
    "_probe_pw_20261113.py", "_rebuild_decrypted_20261113.py",
    "_big_split_20261113.py",
    "_t0_gap_20261113.py", "_quick_cand_20261113.py",
    "_wl28_scan_20261113.py",
    "make_report_20261113.py",
    "normalize_out_20261112.py", "prune_dup_20261112.py",
    "repair_empty_20261112.py", "cross_seed_20261112.py",
    "pdf_pw_20261112.py", "pdf_r4_fast.py", "pdf_r4_brute.py",
    "pdf_num_parallel_20261112.py", "pdf_target_dict.py",
    "merge_pdf_hits_20261112.py",
]
NEW_DIRS = ["dict_tiers"]

EMPTY_SNAPSHOT = ('var SNAPSHOT={ok:0,wait:0,bad:0,removed:0,total:0,'
                  'size:0,ndir:0,nfile:0,sum:0,per:64529,reps:[],pws:[],'
                  'alive:false,stamp:"新环境：尚未运行作业"};')


def ig(_dir: str, names: list[str]) -> list[str]:
    return [n for n in names
            if n in ("__pycache__", ".venv") or n.endswith(".pyc")]


def ensure_base() -> Path:
    if BASE_DIR.is_dir():
        return BASE_DIR
    if not BASE_ZIP.is_file():
        raise SystemExit(f"底座 zip 不存在: {BASE_ZIP}")
    BASE_DIR.parent.mkdir(parents=True, exist_ok=True)
    print("解压 Win7 绿化包作为通用骨架 ...")
    with zipfile.ZipFile(BASE_ZIP) as z:
        z.extractall(BASE_DIR.parent)
    if not BASE_DIR.is_dir():
        raise SystemExit("解压后未找到骨架目录 " + str(BASE_DIR))
    return BASE_DIR


def install_py313(dest: Path) -> None:
    if not (PY313 / "python.exe").is_file():
        raise SystemExit("未找到 CPython 3.13.12：" + str(PY313))
    old = dest / "python"
    if old.is_dir():
        os.replace(old, REL / f"_旧python_{time.strftime('%H%M%S')}_{dest.name[-4:]}")
    (dest / "python").mkdir(parents=True, exist_ok=True)
    for n in ("python.exe", "pythonw.exe", "python313.dll", "python3.dll",
              "vcruntime140.dll", "vcruntime140_1.dll"):
        p = PY313 / n
        if p.is_file():
            shutil.copy2(p, dest / "python" / n)
    for d in ("DLLs", "Lib"):
        if (PY313 / d).is_dir():
            shutil.copytree(PY313 / d, dest / "python" / d,
                            ignore=lambda _d, ns: [x for x in ns
                                                   if x == "site-packages" or x == "__pycache__"],
                            dirs_exist_ok=True)


def clean_runtime(dest: Path) -> int:
    n = 0
    for sub, exts in (("logs", (".log", ".jsonl", ".txt", ".url", ".pid")),
                      ("cache", (".json", ".txt"))):
        d = dest / sub
        d.mkdir(parents=True, exist_ok=True)
        for f in d.iterdir():
            if f.is_file() and f.suffix.lower() in exts:
                os.remove(f)
                n += 1
    return n


def build(dest: Path, base: Path, pyver: str) -> tuple[Path, int, int]:
    stamp = time.strftime("%H%M%S")
    if dest.exists():
        os.replace(dest, REL / f"_旧版_{dest.name}_{stamp}")
    shutil.copytree(base, dest, ignore=ig)
    if pyver.startswith("3.13"):
        install_py313(dest)
    n_clean = clean_runtime(dest)

    # 通用源码与脚本统一以 D 盘开发目录为准
    for rel in COMMON_FILES:
        src = base / rel if not (DEV / rel).exists() else DEV / rel
        dst = dest / rel
        if src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True, ignore=ig)
        elif src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    for rel in NEW_FILES:
        src, dst = DEV / rel, dest / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    for d in NEW_DIRS:
        shutil.copytree(DEV / d, dest / d, dirs_exist_ok=True, ignore=ig)

    # 旧格式密码本会让 _load_lines 误判为 TSV，改名后不再被扫描
    old_pw = dest / "passwords" / "密码本文件（示例）"
    if old_pw.is_file():
        os.replace(old_pw, dest / "passwords" / "密码本文件（示例）.旧格式备份")

    note = (DEV / "项目说明_20261112.txt").read_text("utf-8")
    (dest / "项目说明.txt").write_bytes(note.encode("gbk", "replace"))
    html = (DEV / "进度面板_20261112.html").read_text("utf-8")
    html, cnt = re.subn(r"var SNAPSHOT=\{.*?\};", EMPTY_SNAPSHOT,
                        html, count=1, flags=re.S)
    (dest / "进度面板_20261112.html").write_text(html, encoding="utf-8")

    files = [f for f in dest.rglob("*") if f.is_file()]
    size = sum(f.stat().st_size for f in files)
    (dest / "版本信息.json").write_text(json.dumps({
        "built": time.strftime("%F %T"), "python": pyver,
        "base": str(BASE_ZIP), "files": len(files),
        "size_mb": round(size / 2**20, 2),
        "panel_snapshot_reset": bool(cnt),
        "note": "D 盘定稿候选；F:\\文件整理 未改动，等任务结束再归档",
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    zpath = REL / (dest.name + ".zip")
    if zpath.exists():
        os.remove(zpath)
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for f in sorted(dest.rglob("*")):
            if f.is_file():
                z.write(f, f.relative_to(REL))
    with zipfile.ZipFile(zpath) as z:
        bad = z.testzip()
    if bad is not None:
        raise SystemExit(f"zip 损坏: {bad}")
    return zpath, len(files), round(size / 2**20, 2)


def main() -> None:
    REL.mkdir(parents=True, exist_ok=True)
    base = ensure_base()
    for dest, ver in ((MODERN, "3.13.12"), (WIN7, "3.8.10")):
        z, n, mb = build(dest, base, ver)
        print(f"{dest.name}: {n} 文件 / {mb} MB / Python {ver}")
        print("   zip:", z.name, round(z.stat().st_size / 2**20, 2), "MB  完整性 OK")


if __name__ == "__main__":
    main()
