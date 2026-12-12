# -*- coding: utf-8 -*-
"""Windows 7 兼容包打包脚本（独立脚本，不动 build.py 的 v2.2 链路）。

为什么要单独一个脚本
    官方从 Python 3.9 起放弃 Windows 7：``python39+.dll`` 起静态依赖
    Win8+ 才有的 ``api-ms-win-core-path-l1-1-0.dll`` apiset。用 3.13 打出来的
    EXE 在 Win7 上必然报「丢失 api-ms-win-core-path-l1-1-0.dll」/
    「Failed to load Python DLL ... python313.dll」。唯一正解是改用
    **Python 3.8（最后一个支持 Win7 的版本）+ PyInstaller 5.13.2**
    （6.x 的 bootloader 已不支持 Win7）。

    所以本脚本与 build.py 的差别只在"用哪个解释器 / 产物叫什么 / 落在哪"，
    PyInstaller 参数与 build.py 保持一致（含 ``--add-data ui.html;dedupe2``
    这个经典坑）。

用法
    D:\\py38-x64\\venv\\Scripts\\python.exe build_win7.py            # 两个架构都打
    D:\\py38-x64\\venv\\Scripts\\python.exe build_win7.py --arch x64 # 只打 64 位
    D:\\py38-x86\\venv\\Scripts\\python.exe build_win7.py --arch x86

    **本脚本必须用 Python 3.8 的解释器运行**（不是 3.8 会直接拒绝，rc=2）；
    真要放行得显式加 --allow-host <版本号>|any。

可用环境变量覆盖默认值（也可以直接用命令行参数）：
    FD_PYTHON_X64 / FD_PYTHON_X86   解释器（必须是 3.8 + PyInstaller 5.13.2 的 venv）
    FD_DIST                         产物目录，默认 D:\\file-dedupe\\dist-win7
    FD_BUILD_DIR                    中间产物（workpath/specpath），默认 E:\\fd-build-win7
    FD_NAME_X64 / FD_NAME_X86       产物名（不含 .exe）
"""
import argparse
import hashlib
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(ROOT, "src")

# 只接受 3.8 + PyInstaller 5.x：任何其它组合都打不出能在 Win7 跑的包。
REQUIRED_PY = (3, 8)
REQUIRED_PYI_MAJOR = 5

DIST_DEFAULT = os.environ.get("FD_DIST") or os.path.join(ROOT, "dist-win7")
BUILD_DEFAULT = os.environ.get("FD_BUILD_DIR") or r"E:\fd-build-win7"

# arch -> 默认解释器 / 默认产物名
ARCH_DEFAULTS = {
    "x64": {
        "python": os.environ.get("FD_PYTHON_X64")
                  or r"D:\py38-x64\venv\Scripts\python.exe",
        "name": os.environ.get("FD_NAME_X64") or "文件去重工具-Win7-x64",
    },
    "x86": {
        "python": os.environ.get("FD_PYTHON_X86")
                  or r"D:\py38-x86\venv\Scripts\python.exe",
        "name": os.environ.get("FD_NAME_X86") or "文件去重工具-Win7-x86",
    },
}


def sha256_of(path):
    """文件 sha256（大写十六进制）。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().upper()


def probe(py):
    """检查解释器版本与 PyInstaller 版本，返回 (py_ver, pyi_ver) 字符串。"""
    if not os.path.exists(py):
        raise SystemExit("找不到解释器：%s" % py)
    code = ("import sys;"
            "print('%d.%d.%d' % sys.version_info[:3]);"
            "import PyInstaller;"
            "print(PyInstaller.__version__)")
    r = subprocess.run([py, "-c", code], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit("解释器自检失败：%s\n%s" % (py, r.stderr.strip()))
    lines = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    py_ver, pyi_ver = lines[0], lines[-1]
    major = tuple(int(x) for x in py_ver.split(".")[:2])
    if major != REQUIRED_PY:
        raise SystemExit(
            "解释器版本不合格：%s（%s）。Win7 包必须用 Python 3.8，"
            "3.9+ 的 python dll 依赖 Win8+ 的 api-ms-win-core-path apiset。"
            % (py_ver, py))
    if not pyi_ver.startswith("%d." % REQUIRED_PYI_MAJOR):
        raise SystemExit(
            "PyInstaller 版本不合格：%s（%s）。Win7 包必须锁 5.x（6.x bootloader "
            "已不支持 Win7）。" % (pyi_ver, py))
    return py_ver, pyi_ver


def build(arch, py, name, dist, build_dir):
    """用指定解释器打一个 onefile/windowed EXE，返回产物路径。"""
    sep = ";" if os.name == "nt" else ":"
    work = os.path.join(build_dir, "work-" + arch)
    spec = os.path.join(build_dir, "spec-" + arch)
    for d in (work, spec):
        if os.path.isdir(d):
            shutil.rmtree(d, ignore_errors=True)
    os.makedirs(dist, exist_ok=True)
    os.makedirs(work, exist_ok=True)
    os.makedirs(spec, exist_ok=True)

    cmd = [
        py, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", name,
        "--distpath", dist, "--workpath", work, "--specpath", spec,
        # ui.html 必须打进包内，否则界面空白（与 build.py 同款经典坑）
        "--add-data", os.path.join(SRC, "dedupe2", "ui.html") + sep + "dedupe2",
        "--hidden-import", "sqlite3",
        os.path.join(SRC, "launcher.py"),
    ]
    print("[%s] 打包中：%s" % (arch, " ".join(cmd)))
    r = subprocess.run(cmd, cwd=ROOT)
    if r.returncode != 0:
        raise SystemExit("[%s] 打包失败（rc=%d）" % (arch, r.returncode))
    exe = os.path.join(dist, name + ".exe")
    if not os.path.exists(exe):
        raise SystemExit("[%s] 未找到产物：%s" % (arch, exe))
    return exe


def check_python_dll(exe, arch):
    """确认打进包里的 python dll 是 python38.dll，且没有混进 3.9+ 的 dll。"""
    with open(exe, "rb") as f:
        blob = f.read()
    want = b"python38.dll"
    bad = [b"python39.dll", b"python310.dll", b"python311.dll",
           b"python312.dll", b"python313.dll"]
    hit_bad = [b.decode() for b in bad if b in blob]
    if want not in blob:
        raise SystemExit("[%s] 产物里没找到 python38.dll，打错解释器了：%s"
                         % (arch, exe))
    if hit_bad:
        raise SystemExit("[%s] 产物里混进了不该有的 dll：%s（%s）"
                         % (arch, ", ".join(hit_bad), exe))
    print("[%s] 自检通过：内含 python38.dll，无 python39+/313 dll" % arch)


def main(argv=None):
    ap = argparse.ArgumentParser(description="打 Windows 7 兼容包（Python 3.8）")
    ap.add_argument("--arch", default="both", choices=["x64", "x86", "both"])
    ap.add_argument("--dist", default=DIST_DEFAULT)
    ap.add_argument("--build-dir", default=BUILD_DEFAULT)
    ap.add_argument("--python", default=None, help="覆盖解释器（仅单架构时有效）")
    ap.add_argument("--name", default=None, help="覆盖产物名（仅单架构时有效）")
    ap.add_argument("--allow-host", default=None, metavar="VER",
                    help="非常规逃生阀：允许用非 3.8 的宿主解释器运行本脚本，"
                         "VER 填具体版本号（如 3.13）或 any。默认拒绝。")
    args = ap.parse_args(argv)

    # 红线（宿主侧）：脚本自己必须跑在 Python 3.8 上。
    # 为什么必须拦：脚本内部会用 ARCH_DEFAULTS 里的 3.8 venv 去打 PyInstaller，
    # 但"用哪个解释器跑本脚本"本身不受 probe() 管 —— 用 3.13 跑也能打出包来，
    # 于是红线形同虚设。这里在动手之前就掐掉，一行文件都不会写。
    host = "%d.%d" % sys.version_info[:2]
    allow = (args.allow_host or "").strip().lower()
    if host != "3.8" and allow not in ("any", host):
        sys.stderr.write(
            "[拒绝执行] 本脚本当前是用 Python %s 跑的。\n"
            "  打 Win7 包必须用 Python 3.8 的解释器运行本脚本，否则 3.8 + "
            "PyInstaller 5.x 这条红线会被绕过去，\n"
            "  打出来的包在 Win7 上仍然会报 api-ms-win-core-path / "
            "python313.dll 那种错。\n"
            "  正确用法：\n"
            "      D:\\py38-x64\\venv\\Scripts\\python.exe build_win7.py\n"
            "      D:\\py38-x86\\venv\\Scripts\\python.exe build_win7.py --arch x86\n"
            "  确有特殊理由（例如只想看看参数解析）才加 --allow-host %s"
            "（或 --allow-host any）显式放行。\n" % (host, host))
        return 2

    if args.arch == "both":
        arches = ["x64", "x86"]
    else:
        arches = [args.arch]

    dist = os.path.abspath(args.dist)
    build_dir = os.path.abspath(args.build_dir)
    os.makedirs(build_dir, exist_ok=True)

    results = []
    for arch in arches:
        d = ARCH_DEFAULTS[arch]
        py = args.python or d["python"]
        name = args.name or d["name"]
        py_ver, pyi_ver = probe(py)
        print("[%s] 解释器 %s（Python %s / PyInstaller %s）"
              % (arch, py, py_ver, pyi_ver))
        exe = build(arch, py, name, dist, build_dir)
        check_python_dll(exe, arch)
        results.append((arch, exe, os.path.getsize(exe), sha256_of(exe)))

    print("\n==== 打包结果 ====")
    for arch, exe, size, dig in results:
        print("%-4s %s" % (arch, exe))
        print("     %d 字节 (%.1f MB)  sha256=%s"
              % (size, size / 1048576.0, dig))
    return 0


if __name__ == "__main__":
    sys.exit(main())
