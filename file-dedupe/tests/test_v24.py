# -*- coding: utf-8 -*-
r"""v2.4 回归：程序安装识别 + 免重扫重算。

钉死的六件事（每一条都对应实扫里真撞到的坑）：
  1. 一个安装被拆成 bin / cmd / mingw64\bin 多个含 exe 的子目录时，
     必须归并成一"份"，不能报「Git x16」；
  2. 通用产品名（Microsoft® Windows® Operating System / MSI 3.1 …）
     不许当"同一程序的多份"，且不给可回收；
  3. 用户自己的目录（桌面/文档）绝不能被当成"一份程序安装"；
  4. 依赖库目录（site-packages / node_modules）里的工具不算安装；
  5. 用扫描记录重算的结果，必须与实扫一致（文件组/目录组/程序组）；
  6. 中途停止时，已经算出来的指纹要留在库里（only_dirty 落库）。
"""
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, HERE)

from dedupe2 import progid as P              # noqa: E402
from dedupe2 import scanner as S            # noqa: E402
from dedupe2.library import Library         # noqa: E402

ok = 0
bad = []


def chk(cond, msg):
    global ok
    if cond:
        ok += 1
        print("  [OK]   " + msg)
    else:
        bad.append(msg)
        print("  [FAIL] " + msg)


def w(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


# ================================================================ 1. 路径归并
print("\n=== 1. 安装根归并（纯路径）===")

c1 = P.install_root(r"C:\PF\App\bin")
chk(c1[0] == r"C:\PF\App" and c1[-1] == r"C:\PF\App\bin",
    "bin 的候选链是 [App, App\\bin]（浅→深）")

c2 = P.install_root(r"C:\PF\PortableGit\mingw64\libexec\git-core")
chk(c2 == [r"C:\PF\PortableGit", r"C:\PF\PortableGit\mingw64",
           r"C:\PF\PortableGit\mingw64\libexec",
           r"C:\PF\PortableGit\mingw64\libexec\git-core"],
    "git-core 一路归到 PortableGit（4 层链）")

c3 = P.install_root(r"C:\Users\x\proj\venv\Scripts")
chk(r"C:\Users\x\proj\venv" in c3 and r"C:\Users\x\proj" in c3,
    "venv\\Scripts 的链包含 proj\\venv 与 proj（靠校验挑，不靠路径猜）")

c4 = P.install_root(r"C:\PF\App\Data")
chk(c4 == [r"C:\PF\App\Data"], "Data 不是布局名 → 链只有自己，不乱归并")

c5 = P.install_root(r"D:\bin")
chk(c5 == [r"D:\bin"], "盘根下的 bin 不归并到盘根（_too_shallow 生效）")

# 校验器：venv 有 Lib/Scripts 所以是安装根；proj 只有 src/docs 所以不是
subs = {
    r"C:\Users\x\proj": ["src", "docs", "venv"],
    r"C:\Users\x\proj\venv": ["Lib", "Scripts", "include"],
    r"C:\Users\x\proj\venv\Scripts": ["nt", "posix"],
}
r1, up1 = P.resolve_install_root(r"C:\Users\x\proj\venv\Scripts",
                                 lambda p: subs.get(p))
chk(r1 == r"C:\Users\x\proj\venv",
    "resolve：proj 不像安装根 → 选 proj\\venv，绝不吞掉整个项目")

py_subs = {
    r"C:\PF\python": ["Lib", "DLLs", "Scripts"],
    r"C:\PF\python\Lib": ["venv", "site-packages"],
    r"C:\PF\python\Lib\venv": ["scripts"],
    r"C:\PF\python\Lib\venv\scripts": ["nt", "posix"],
    r"C:\PF\python\Lib\venv\scripts\nt": [],
}
r2, up2 = P.resolve_install_root(r"C:\PF\python\Lib\venv\scripts\nt",
                                 lambda p: py_subs.get(p))
chk(r2 == r"C:\PF\python",
    "resolve：venv 模板（Lib\\venv\\scripts\\nt）归到 python 安装根，不是自成一份")

# ================================================================ 2. 分类
print("\n=== 2. 通用产品名 / 个人目录 / 库目录 ===")

k, note = P.classify_product("Microsoft® Windows® Operating System",
                             "Microsoft Corporation")
chk(k == "generic" and note, "Windows 自带 exe 的通用产品名 → generic")

chk(P.classify_product("MSI 3.1", "Microsoft Corporation")[0] == "generic",
    "MSI 3.1 → generic（安装器组件随各安装包各带一份）")
chk(P.classify_product("Launcher", "")[0] == "generic",
    "产品名字面就叫 Launcher → generic（几十个软件都这么叫）")
chk(P.classify_product("Git", "The Git Development Community")[0] == "",
    "Git → 普通程序，可处理")
chk(P.classify_product(".NET Framework 3.5",
                       "Microsoft Corporation")[0] == "caution",
    ".NET / VC++ 运行库 → caution（多版本共存是常态，可处理但要谨慎）")

chk(P.is_personal_dir(r"C:\Users\Administrator\Desktop"),
    "桌面绝不算程序安装位置")
chk(P.is_personal_dir(r"C:\Users\Administrator"),
    "用户主目录本身也不算")
chk(not P.is_personal_dir(r"C:\Program Files\Foo"),
    "Program Files 下的程序目录照常识别")

chk(P.in_library_tree(r"C:\py\Lib\site-packages\torch"),
    "site-packages 下的 torch 不算安装（曾报出「Protocol Buffers 3.9GB」）")
chk(P.in_library_tree(r"C:\app\node_modules\node-pty\conpty"),
    "node_modules 下的 conpty 不算安装")
chk(not P.in_library_tree(r"C:\Program Files\Git"),
    "普通安装目录不受影响")

chk(P.is_system_prog_dir(r"C:\Windows\System32"), "System32 → 系统目录")
chk(P.is_system_prog_dir(r"C:\Program Files\WindowsApps\x"), "WindowsApps → 系统目录")
chk(not P.is_system_prog_dir(r"C:\Program Files\Git"),
    "Program Files 下的第三方程序不算「系统位置」（否则每组都戴红帽）")

chk(P.is_embedded_runtime(r"C:\proj\novelai-webui-aki-v3\py310"),
    "py310 是项目自带的解释器 → 标「随软件附带」")
chk(P.is_embedded_runtime(
        r"C:\PF\WorkBuddy\versions\5.12.3\resources\vendor\python"),
    "resources\\vendor 下的 python 是软件自带的")
chk(not P.is_embedded_runtime(r"C:\Program Files\Python311"),
    "独立安装的 Python311 不算嵌入式（不能把正常安装也标成危险）")

# ================================================================ 3. 端到端
print("\n=== 3. 端到端：一个安装拆成多个子目录 ===")

os.makedirs(r"C://存储测试区//_t", exist_ok=True)
tmp = tempfile.mkdtemp(prefix="fd_v24_", dir=r"C://存储测试区//_t")
src_exe = None
for cand in (sys.executable, r"C:\Windows\System32\notepad.exe"):
    if cand and os.path.exists(cand):
        src_exe = cand
        break

if not src_exe:
    print("  [SKIP] 找不到可用的真实 exe 样本")
else:
    exe_name = os.path.basename(src_exe)
    blob = open(src_exe, "rb").read()

    def make_app(base):
        # 一个"Git 形状"的安装：bin / cmd / mingw64\bin 都有同一个 exe
        for sub in ("bin", "cmd", r"mingw64\bin"):
            w(os.path.join(base, sub, exe_name), blob)
            w(os.path.join(base, sub, "helper.dll"), b"DLL" * 500)
        w(os.path.join(base, "share", "doc", "readme.txt"), b"docs" * 100)
        w(os.path.join(base, "usr", "bin", "bash.exe"), b"BASH" * 300)

    appA = os.path.join(tmp, "AppA")
    appB = os.path.join(tmp, "AppB")
    make_app(appA)
    make_app(appB)
    # 桌面上的一个同名程序：不许被当成"第三份安装"
    desk = os.path.join(tmp, "Desktop")
    w(os.path.join(desk, exe_name), blob)

    lib = Library(os.path.join(tmp, "t.db"))
    sc = S.Scanner(lib, log=lambda m: None)
    res = sc.scan([tmp], min_size=0, workers=2, dir_min_files=2,
                  dir_min_bytes=1)

    groups = [g for g in res.prog_groups if g["copies"] >= 2]
    chk(len(groups) == 1, "只出 1 组程序（实际 %d 组）" % len(groups))
    if groups:
        g = groups[0]
        chk(g["copies"] == 2,
            "归并后是 2 份安装，不是 6 份（bin/cmd/mingw64\\bin 各算一份）")
        dirs = {it["dir"] for it in g["items"]}
        chk(dirs == {appA, appB},
            "两份就是 AppA / AppB 本身，没被拆成子目录")
        chk(all(len(it["parts"]) == 3 for it in g["items"]),
            "每份都记录了 3 个含 exe 的子目录（界面可展开）")
        chk(not any(P.is_personal_dir(d) for d in dirs),
            "桌面上的同名 exe 没被当成一份安装")
        chk(g["same_content"] and len(g["identical_sets"]) == 1,
            "AppA 与 AppB 内容完全相同")
        size_b = [it["size"] for it in g["items"] if it["dir"] == appB][0]
        chk(g["reclaim"] == size_b,
            "可回收 = 一整份安装的体积（%d 字节）" % g["reclaim"])
        chk(g["reclaim"] > len(blob) * 3,
            "可回收是整份安装（>3 个 exe），不是单个子目录的体积")

    # ---------------------------------------------------------- 4. 重算一致
    print("\n=== 4. 用扫描记录重算，结果必须与实扫一致 ===")
    db = os.path.join(tmp, "t.db")

    def snap(r):
        return {
            "files": sorted(sorted(f.path for f in g["files"])
                            for g in r.file_groups),
            "dirs": sorted(sorted(d["path"] for d in g["dirs"])
                           for g in r.dir_groups),
            "progs": sorted(sorted(it["dir"] for it in g["items"])
                            for g in r.prog_groups),
        }

    a = snap(res)
    lib.close()

    lib2 = Library(db)
    sc2 = S.Scanner(lib2, log=lambda m: None)
    rb = sc2.rebuild(roots=[tmp], min_size=0, dir_min_files=2,
                     dir_min_bytes=1)
    b = snap(rb)
    chk(rb.stats.get("rebuilt") is True, "stats 标了 rebuilt")
    chk(b["files"] == a["files"], "重算的「重复文件」组与实扫完全一致")
    chk(b["dirs"] == a["dirs"], "重算的「重复文件夹」组与实扫完全一致")
    chk(b["progs"] == a["progs"], "重算的「程序安装」组与实扫完全一致")
    chk(rb.stats.get("dirs_exact") is True,
        "实扫写下了目录清单 → 重算的目录树是精确的")
    chk(lib2.dir_count() > 0, "目录清单已落库（%d 条）" % lib2.dir_count())
    chk(rb.reclaim_prog == res.reclaim_prog,
        "重算的程序可回收与实扫相同")

    # ---------------------------------------------------------- 5. 中途落库
    print("\n=== 5. 中途停止：已算出的指纹要留下 ===")
    from dedupe2.scanner import FileRec
    recs = []
    p1 = os.path.join(tmp, "half", "a.bin")
    p2 = os.path.join(tmp, "half", "b.bin")
    w(p1, b"HALF" * 100)
    w(p2, b"HALF" * 100)
    for p in (p1, p2):
        st = os.stat(p)
        r = FileRec(p, os.path.basename(p), ".bin", st.st_size, st.st_mtime,
                    st.st_ino, st.st_nlink, "testser", "T:")
        r.sample = S.sample_hash(p, r.size)
        recs.append(r)
    before = lib2.stats()["files"]
    sc2._persist(recs, mark_missing=False, only_dirty=True)
    mid = lib2.stats()["files"]
    chk(mid > before, "第一次中途落库：新增 %d 条" % (mid - before))
    chk(all(r.saved for r in recs), "落库后记录被标记为已保存")
    sc2._persist(recs, mark_missing=False, only_dirty=True)
    chk(lib2.stats()["files"] == mid, "第二次中途落库不重复写（saved 生效）")
    lib2.close()

    shutil.rmtree(tmp, ignore_errors=True)

# ================================================================ 汇总
print("\n" + "=" * 60)
print("汇总：通过 %d / 失败 %d" % (ok, len(bad)))
if bad:
    for m in bad:
        print("  ✗ " + m)
sys.exit(1 if bad else 0)
