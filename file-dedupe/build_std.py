# -*- coding: utf-8 -*-
"""Windows 10/11 正常版打包脚本（独立脚本，绝不复用 build.py 的 dist 目录）。

为什么单独一个脚本
    ``build.py`` 的 ``main()`` 开头会把 ``BUILD`` 与 ``DIST`` 两个目录
    **整个 rmtree 掉**，而 ``DIST`` 默认就是 ``D:\\file-dedupe\\dist`` ——
    那里面躺着已归档的 v2.2 三件交付物（zip + exe + 使用说明），删掉不可恢复。
    所以本脚本**完全不碰 dist\\**，产物单独落 ``dist-std\\``，且产物目录
    **只 mkdir、绝不 rmtree**。

    与 build.py 的差别只有"用哪个解释器 / 产物落在哪 / 中间产物在哪"，
    PyInstaller 参数与 build.py 逐字一致（含 ``--add-data ui.html;dedupe2``
    这个经典坑：漏了就是界面空白）。

用法
    D:\\dedupe-tool\\.venv\\Scripts\\python.exe build_std.py
    D:\\dedupe-tool\\.venv\\Scripts\\python.exe build_std.py --no-verify

可用环境变量覆盖默认值（也可以直接用命令行参数）：
    FD_PYTHON        解释器，默认 D:\\dedupe-tool\\.venv\\Scripts\\python.exe
    FD_DIST          产物目录，默认 D:\\file-dedupe\\dist-std
    FD_BUILD_DIR     中间产物（workpath/specpath），默认 E:\\fd-build-std
    FD_NAME          产物名（不含 .exe），默认 文件去重工具

自检口径（重要）
    PyInstaller 会把 **打包进来的数据文件与 .pyc 全部 zlib 压缩**，所以
    直接在 exe 里搜 ``chrome.exe`` / ``MSIE`` 这种明文关键字，**即使打对了也搜不到**
    （旧包与 Win7 包实测皆如此）。唯一可信的自检是**把包解开来看**：
      1) CArchiveReader 打开 exe，取出 ``dedupe2\\ui.html``，与源码逐字节比对，
         并断言内含 ``MSIE``（证明 IE 拦截层在包里）；
      2) 取 ``PYZ.pyz`` 用 ZlibArchiveReader 打开，反序列化 ``dedupe2.__main__``
         的 code object，在常量里搜 ``chrome.exe`` 等浏览器 exe 名
         （证明 find_browser() 在包里）；
      3) 裸字节搜索 ``python38.dll`` / ``python313.dll`` 只用来确认**解释器对不对**
         —— 这两个名字硬编码在 bootloader 里，未压缩，搜得到。
    第 3 条查解释器是可靠的；前两条必须走解包，不能靠裸搜。
"""
import argparse
import hashlib
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(ROOT, "src")
UI_HTML = os.path.join(SRC, "dedupe2", "ui.html")

NAME = os.environ.get("FD_NAME") or "文件去重工具"
PY_DEFAULT = (os.environ.get("FD_PYTHON")
              or r"D:\dedupe-tool\.venv\Scripts\python.exe")
DIST_DEFAULT = os.environ.get("FD_DIST") or os.path.join(ROOT, "dist-std")
BUILD_DEFAULT = os.environ.get("FD_BUILD_DIR") or r"E:\fd-build-std"

# 必须**保护**的目录：一个字节都不许动（v2.2 归档 / Win7 交付版）。
PROTECTED_DIRS = (
    os.path.join(ROOT, "dist"),
    os.path.join(ROOT, "dist-win7"),
)

# 正常版必须用 3.9+ 的解释器（3.8 那条线是 Win7 包专用，见 build_win7.py）
REQUIRED_PY_MIN = (3, 9)
REQUIRED_PYI_MAJOR = 6

# 期望出现在包内的浏览器 exe 名（对应 __main__.py 里的 _BROWSER_REL）
EXPECT_BROWSER_MARKS = ("chrome.exe", "msedge.exe", "firefox.exe",
                        "360chrome.exe", "360se.exe", "QQBrowser.exe",
                        "SogouExplorer.exe")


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


def _norm(p):
    return os.path.normcase(os.path.abspath(p))


def assert_not_protected(path, what):
    """红线守卫：产物/中间目录不得落在受保护目录里，也不得等于它。"""
    target = _norm(path)
    for prot in PROTECTED_DIRS:
        pr = _norm(prot)
        if target == pr or target.startswith(pr + os.sep):
            raise SystemExit(
                "[拒绝执行] %s 指向受保护目录：%s\n"
                "  dist\\ 是 v2.2 历史归档、dist-win7\\ 是 Win7 交付版，"
                "都一个字节都不许动。\n"
                "  正常版产物目录固定为 %s。"
                % (what, path, DIST_DEFAULT))


def safe_rmtree(path, build_root):
    """只在 build_root 之内递归删除；越界一律拒绝。

    本脚本对**产物目录**永远只 mkdir。这个函数只用于清理
    E:\\fd-build-std 下自己的 work/spec 残留，且必须严格在 build_root 内。
    """
    target = _norm(path)
    root = _norm(build_root)
    if target == root or not target.startswith(root + os.sep):
        raise SystemExit("[拒绝执行] safe_rmtree 越界：%s 不在 %s 之内"
                         % (path, build_root))
    for prot in PROTECTED_DIRS:
        pr = _norm(prot)
        if target == pr or target.startswith(pr + os.sep):
            raise SystemExit("[拒绝执行] safe_rmtree 命中受保护目录：%s" % path)
    if os.path.isdir(target):
        shutil.rmtree(target, ignore_errors=True)


def probe(py):
    """检查解释器与 PyInstaller 版本，返回 (py_ver, pyi_ver)。"""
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
    if major < REQUIRED_PY_MIN:
        raise SystemExit(
            "解释器版本不合格：%s（%s）。正常版必须 3.9+（3.8 那条线是 Win7 "
            "包专用，见 build_win7.py）。" % (py_ver, py))
    if not pyi_ver.startswith("%d." % REQUIRED_PYI_MAJOR):
        raise SystemExit(
            "PyInstaller 版本不合格：%s（%s）。正常版用 6.x。"
            % (pyi_ver, py))
    return py_ver, pyi_ver


def build(py, dist, build_dir):
    """用 3.13 解释器打 onefile/windowed EXE，返回产物路径。

    产物目录只 mkdir，**没有任何 rmtree**；已有同名 exe 由 PyInstaller 的
    --noconfirm 覆盖。
    """
    # 红线守卫放在最前面：一旦 dist 指向受保护目录，一行文件都不会写。
    assert_not_protected(dist, "--dist")
    assert_not_protected(build_dir, "--build-dir")

    work = os.path.join(build_dir, "work")
    spec = os.path.join(build_dir, "spec")
    # 只清理自己的中间产物（严格限定在 build_dir 内）
    safe_rmtree(work, build_dir)
    safe_rmtree(spec, build_dir)

    # 产物目录：只建，不删
    os.makedirs(dist, exist_ok=True)
    os.makedirs(work, exist_ok=True)
    os.makedirs(spec, exist_ok=True)

    sep = ";" if os.name == "nt" else ":"
    cmd = [
        py, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", NAME,
        "--distpath", dist, "--workpath", work, "--specpath", spec,
        # ui.html 必须打进包内，否则界面空白（与 build.py 同款经典坑）
        "--add-data", os.path.join(SRC, "dedupe2", "ui.html") + sep + "dedupe2",
        "--hidden-import", "sqlite3",
        os.path.join(SRC, "launcher.py"),
    ]
    print("打包中…（约 1-2 分钟）")
    print("  " + " ".join(cmd))
    r = subprocess.run(cmd, cwd=ROOT)
    if r.returncode != 0:
        raise SystemExit("打包失败（rc=%d）" % r.returncode)
    exe = os.path.join(dist, NAME + ".exe")
    if not os.path.exists(exe):
        raise SystemExit("未找到产物：%s" % exe)
    return exe


# ---------------------------------------------------------------- 自检


def _iter_code_strings(code, texts, names, depth=0):
    """递归遍历 code object 的常量，收集字符串常量与 co_names。"""
    import types
    if depth > 30:
        return
    for c in getattr(code, "co_consts", ()) or ():
        if isinstance(c, str):
            texts.append(c)
        elif isinstance(c, types.CodeType):
            _iter_code_strings(c, texts, names, depth + 1)
    for n in getattr(code, "co_names", ()) or ():
        if isinstance(n, str):
            names.append(n)


def verify(exe, build_dir):
    """解包核对：界面是新版、find_browser 在包里、解释器不是 3.8。

    返回 dict 形式的自检报告；任一条不满足直接 SystemExit(非 0)。
    """
    from PyInstaller.archive.readers import CArchiveReader

    report = {}
    with open(exe, "rb") as f:
        blob = f.read()
    report["size"] = len(blob)

    # ---- 1) 解释器（靠 bootloader 里的未压缩 dll 名）
    has_py38 = b"python38.dll" in blob
    has_py313 = b"python313.dll" in blob
    report["raw_python38_dll"] = has_py38
    report["raw_python313_dll"] = has_py313
    if has_py38:
        raise SystemExit(
            "[自检失败] 产物里含 python38.dll —— 用错了 3.8 解释器，这是 Win7 "
            "那条线，正常版必须 3.13：%s" % exe)
    if not has_py313:
        raise SystemExit(
            "[自检失败] 产物里没有 python313.dll —— 解释器不是 3.13，来源不明：%s"
            % exe)

    # ---- 2) 裸字节搜关键字（仅作旁证，压缩后搜不到属正常）
    report["raw_chrome_exe"] = b"chrome.exe" in blob
    report["raw_msie"] = b"MSIE" in blob

    # ---- 3) 解包核对 ui.html（数据文件走 zlib 压缩，必须解开比对）
    reader = CArchiveReader(exe)
    keys = list(reader.toc.keys())
    ui_key = ""
    for k in keys:
        if k.replace("\\", "/").lower().endswith("dedupe2/ui.html"):
            ui_key = k
            break
    if not ui_key:
        raise SystemExit("[自检失败] 包内没有 dedupe2/ui.html，界面必空白：%s"
                         % exe)
    packed_ui = reader.extract(ui_key)
    with open(UI_HTML, "rb") as f:
        src_ui = f.read()
    report["packed_ui_len"] = len(packed_ui)
    report["src_ui_len"] = len(src_ui)
    report["packed_ui_has_msie"] = b"MSIE" in packed_ui
    if packed_ui != src_ui:
        raise SystemExit(
            "[自检失败] 包内 ui.html 与源码不一致（包内 %d 字节 / 源码 %d 字节），"
            "打进去的很可能是旧界面：%s"
            % (len(packed_ui), len(src_ui), exe))
    if b"MSIE" not in packed_ui:
        raise SystemExit(
            "[自检失败] 包内 ui.html 不含 IE 拦截层关键字 MSIE，"
            "旧界面才会这样：%s" % exe)

    # ---- 4) 解包核对 find_browser（.pyc 在 PYZ 里，同样必须解开）
    pyz_key = ""
    for k in keys:
        if os.path.basename(k.replace("\\", "/")) == "PYZ.pyz":
            pyz_key = k
            break
    if not pyz_key:
        cand = [k for k in keys if k.lower().endswith(".pyz")]
        if not cand:
            raise SystemExit("[自检失败] 包内找不到 PYZ 归档：%s" % exe)
        pyz_key = cand[0]
    pyz_bytes = reader.extract(pyz_key)
    pyz_path = os.path.join(build_dir, "_std_selfcheck.pyz")
    os.makedirs(build_dir, exist_ok=True)
    with open(pyz_path, "wb") as f:
        f.write(pyz_bytes)

    from PyInstaller.archive.readers import ZlibArchiveReader
    zreader = ZlibArchiveReader(pyz_path)
    mod_key = ""
    for k in list(zreader.toc.keys()):
        if k.replace("\\", "/").replace("/", ".") == "dedupe2.__main__":
            mod_key = k
            break
    if not mod_key:
        raise SystemExit("[自检失败] PYZ 里找不到 dedupe2.__main__：%s" % exe)
    code = zreader.extract(mod_key)
    texts, names = [], []
    _iter_code_strings(code, texts, names)
    joined = "\n".join(texts)
    report["module_find_browser"] = "find_browser" in names
    report["module_open_ui"] = "open_ui" in names
    missing = [m for m in EXPECT_BROWSER_MARKS if m not in joined]
    report["module_browser_marks_found"] = len(EXPECT_BROWSER_MARKS) - len(missing)
    report["module_browser_marks_missing"] = missing
    if not report["module_find_browser"]:
        raise SystemExit(
            "[自检失败] 包内 dedupe2.__main__ 没有 find_browser()，"
            "打进去的是旧启动逻辑：%s" % exe)
    if missing:
        raise SystemExit(
            "[自检失败] 包内 find_browser 的浏览器候选缺项：%s：%s"
            % (", ".join(missing), exe))

    try:
        os.remove(pyz_path)
    except OSError:
        pass
    return report


def main(argv=None):
    ap = argparse.ArgumentParser(description="打 Windows 10/11 正常版（Python 3.13）")
    ap.add_argument("--python", default=PY_DEFAULT)
    ap.add_argument("--dist", default=DIST_DEFAULT)
    ap.add_argument("--build-dir", default=BUILD_DEFAULT)
    ap.add_argument("--no-verify", action="store_true",
                    help="跳过解包自检（仅排障用，正常交付不许用）")
    args = ap.parse_args(argv)

    py = os.path.abspath(args.python)
    dist = os.path.abspath(args.dist)
    build_dir = os.path.abspath(args.build_dir)

    # 红线守卫：进任何 IO 之前先掐一遍
    assert_not_protected(dist, "--dist")
    assert_not_protected(build_dir, "--build-dir")
    if not os.path.exists(UI_HTML):
        raise SystemExit("找不到界面文件：%s" % UI_HTML)

    py_ver, pyi_ver = probe(py)
    print("解释器 %s（Python %s / PyInstaller %s）" % (py, py_ver, pyi_ver))
    print("产物目录 %s" % dist)
    print("中间产物 %s" % build_dir)

    exe = build(py, dist, build_dir)
    size = os.path.getsize(exe)
    print("\n打包成功: %s (%d 字节 / %.2f MB)"
          % (exe, size, size / 1048576.0))

    if args.no_verify:
        print("!! 已按 --no-verify 跳过自检，此产物不得直接交付")
        return 0

    report = verify(exe, build_dir)
    print("\n==== 自检（解包核对）====")
    print("  产物大小            %d 字节" % report["size"])
    print("  裸搜 python38.dll   %s（必须 False）" % report["raw_python38_dll"])
    print("  裸搜 python313.dll  %s（必须 True）" % report["raw_python313_dll"])
    print("  裸搜 chrome.exe     %s（压缩后搜不到属正常，以解包为准）"
          % report["raw_chrome_exe"])
    print("  裸搜 MSIE           %s（同上，以解包为准）" % report["raw_msie"])
    print("  包内 ui.html        %d 字节（源码 %d 字节，逐字节一致）"
          % (report["packed_ui_len"], report["src_ui_len"]))
    print("  包内 ui.html MSIE   %s（必须 True）" % report["packed_ui_has_msie"])
    print("  包内 find_browser() %s（必须 True）" % report["module_find_browser"])
    print("  包内 open_ui()      %s（必须 True）" % report["module_open_ui"])
    print("  包内浏览器候选      命中 %d/%d（缺项：%s）"
          % (report["module_browser_marks_found"], len(EXPECT_BROWSER_MARKS),
             ", ".join(report["module_browser_marks_missing"]) or "无"))
    print("  自检结论            通过")

    print("\n==== 产物 ====")
    print("  路径   %s" % exe)
    print("  字节   %d" % size)
    print("  sha256 %s" % sha256_of(exe))
    return 0


if __name__ == "__main__":
    sys.exit(main())
