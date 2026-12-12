r"""完整项目包自检（离线、只读源码与运行时，不解压、不删除）。

用法：双击运行，或在包根目录执行  python\python.exe 自检_20261112.py
产出：自检报告.txt（GBK，便于任何 Windows 记事本直接打开）
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
REPORT = BASE / "自检报告.txt"
NEED_FILES = [
    "python/python.exe", "bin/7z/7z.exe", "config.json",
    "webui.py", "core/runner.py", "core/passwords.py", "core/pending.py",
    "passwords/高命中密码本_20261112.txt", "passwords/00_文件名线索.txt",
    "dict_tiers/文件名派生_20261112.txt", "dict_tiers/定向变体_站点域名.txt",
    "dict_tiers/大字典_仅增量.txt",
    "进度面板_20261112.html", "进度服务.py", "查看进度.py",
    "打开进度窗口.cmd", "停止进度窗口.cmd", "查看进度.cmd",
    "项目说明.txt", "自检_20261112.py",
]
NEED_SCRIPTS = [
    "batch_extract_20261112.py", "batch_enum_20261112.py", "chain_20261112.py",
    "sweep_clues_20261112.py", "sweep_targeted_20261112.py",
    "extract_extra_20261112.py", "lz4_unwrap_20261112.py",
    "zip64_recover_20261112.py",
]


def run(args: list[str], timeout: float = 20) -> tuple[int, str]:
    try:
        p = subprocess.run(args, capture_output=True, timeout=timeout,
                           creationflags=0x08000000)
        return p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")[:160]
    except Exception as e:
        return -1, f"{type(e).__name__}: {e}"


def main() -> None:
    out: list[str] = ["批量解压器完整项目包 · 自检报告",
                      time.strftime("%Y-%m-%d %H:%M:%S"),
                      "包根目录: " + str(BASE), "=" * 60]
    fails = 0

    out.append("\n[1] 必需文件")
    for rel in NEED_FILES + NEED_SCRIPTS:
        p = BASE / rel
        ok = p.is_file() and p.stat().st_size > 0
        out.append(f"  {'OK  ' if ok else 'FAIL'} {rel}")
        if not ok:
            fails += 1

    out.append("\n[2] 自带运行时与引擎")
    py = BASE / "python" / "python.exe"
    if py.is_file():
        rc, txt = run([str(py), "-V"])
        out.append(f"  {'OK  ' if rc == 0 else 'FAIL'} Python: {txt.strip() or rc}")
        fails += 0 if rc == 0 else 1
    s7 = BASE / "bin" / "7z" / "7z.exe"
    if s7.is_file():
        rc, txt = run([str(s7), "i"])
        out.append(f"  {'OK  ' if rc == 0 and '7-Zip' in txt else 'FAIL'} 7-Zip 引擎可调用")
        fails += 0 if rc == 0 else 1

    out.append("\n[3] Python 源码语法")
    for p in sorted(BASE.rglob("*.py")):
        rel = p.relative_to(BASE)
        # 自带标准库里有 lib2to3 故意存放的 Python 2 语法测试样本，不属于项目代码
        if rel.parts[0] == "python" or "__pycache__" in rel.parts:
            continue
        try:
            # 纯内存编译检查，不在发布包里留下 .pyc
            compile(p.read_text("utf-8", "replace"), str(p.relative_to(BASE)), "exec")
            out.append(f"  OK   {p.relative_to(BASE)}")
        except Exception as e:
            out.append(f"  FAIL {p.relative_to(BASE)}: {str(e)[:100]}")
            fails += 1

    out.append("\n[4] 一键入口编码（GBK 无 BOM、不含 chcp 65001）")
    for name in ("打开进度窗口.cmd", "停止进度窗口.cmd", "查看进度.cmd"):
        p = BASE / name
        if not p.is_file():
            out.append(f"  FAIL {name} 缺失")
            fails += 1
            continue
        b = p.read_bytes()
        ok = (b[:3] != b"\xef\xbb\xbf" and b"chcp 65001" not in b)
        try:
            b.decode("gbk")
        except UnicodeDecodeError:
            ok = False
        out.append(f"  {'OK  ' if ok else 'FAIL'} {name} ({len(b)} 字节)")
        fails += 0 if ok else 1

    out.append("\n[5] 密码本与分级候选")
    for rel in ("passwords/高命中密码本_20261112.txt", "passwords/00_文件名线索.txt",
                "dict_tiers/文件名派生_20261112.txt", "dict_tiers/定向变体_站点域名.txt",
                "dict_tiers/大字典_仅增量.txt"):
        p = BASE / rel
        n = len([x for x in p.read_text("utf-8", "replace").splitlines()
                 if x.strip() and not x.startswith("#")]) if p.is_file() else 0
        out.append(f"  {'OK  ' if n else 'FAIL'} {rel}: {n} 条")
        fails += 0 if n else 1

    out.append("\n[6] 目录与数据边界")
    for d in ("logs", "cache"):
        out.append(f"  OK   {d}/ {'存在' if (BASE / d).is_dir() else '缺失（运行时自动创建）'}")
    out.append("  OK   不含 backup_残缺源文件（1.68GB 备份不进发布包）"
               if not (BASE / "backup_残缺源文件_20261112").exists()
               else "  FAIL 误带备份目录")

    out.append("\n" + "=" * 60)
    out.append("结论: " + ("全部通过，可整目录复制使用" if fails == 0
                          else f"有 {fails} 项未通过，按上面 FAIL 项处理"))
    text = "\n".join(out) + "\n"
    REPORT.write_bytes(text.encode("gbk", "replace"))
    print(text)
    sys.exit(0 if fails == 0 else 1)


if __name__ == "__main__":
    main()
