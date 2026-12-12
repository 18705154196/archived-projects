# -*- coding: utf-8 -*-
"""v2.7 回归：智能保留精度的「输出树结构」判据。

背景（用户实测反例，2026-12-12）：
    H:\\...\\out\\文档其他\\009\\princessIdleCN.pkm                 ← 工具选了它
    H:\\...\\out\\压缩包\\程序包\\放逐之城V6.02整合包\\...\\Windata\\princessIdleCN.pkm

两份都带"程序包内"标记（009 里确实有一个 exe），都命中旧的 `\\out\\` -200，
于是同分，最后靠"路径更短"决胜 —— 正好选中被别的工具错分类到「文档」里的那份。
v2.7 把 out\\ 树拆开看：分类桶（文档/图片/视频/xx其他）重罚，归档桶
（压缩包，保留原始目录结构）不罚，并把"程序包/整合包/安装包"这类分发标记加分。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))

from dedupe2 import util

MB = 1024 * 1024
ok, bad = 0, []


def chk(cond, msg):
    global ok
    if cond:
        ok += 1
        print("[OK] " + msg)
    else:
        bad.append(msg)
        print("[FAIL] " + msg)


def sc(path, prog=""):
    return util.keeper_score(path, prog)


OUT = r"H:\手机图片、短视频\out"
DUMP = OUT + r"\文档其他\009\princessIdleCN.pkm"
PKG = OUT + r"\压缩包\程序包\放逐之城V6.02整合包\Banished V6H\Windata\princessIdleCN.pkm"

print("\n=== 1. 输出树：分类桶 vs 归档桶 ===")

chk(sc(DUMP, "x") < sc(PKG, "x"),
    "同为程序目录内：压缩包\\程序包 得分为正、文档其他 只在低位（%+.0f < %+.0f）"
    % (sc(DUMP, "x"), sc(PKG, "x")))
chk(sc(DUMP, "x") == 40.0, "out\\分类桶 + 程序包内 = +40（300 - 260）")
chk(sc(PKG, "x") == 420.0, "out\\归档桶 + 程序包内 + 分发标记 = +420（300 + 120）")

files = [
    {"path": DUMP, "mtime": 1600000000.0, "size": 39 * MB, "prog": "009"},
    {"path": PKG, "mtime": 1600000000.0, "size": 39 * MB, "prog": "放逐之城"},
]
i = util.pick_keeper(files, "keep_smart")
chk(files[i]["path"] == PKG, "用户那组：智能保留选「压缩包\\程序包」那份")

# 目录序号更小、路径更短也不该翻盘（旧逻辑正是靠 len 决胜）
chk(len(DUMP) < len(PKG), "反例前提成立：错的那份路径更短（旧逻辑才会选错）")

print("\n=== 2. out 树下三种桶的区别 ===")

chk(sc(OUT + r"\文档\a.txt") == -260.0, "out\\文档 → -260")
chk(sc(OUT + r"\视频其他\a.mp4") == -260.0, "out\\视频其他 → -260（“xx其他”变体）")
chk(sc(OUT + r"\未分类\a.bin") == -260.0, "out\\未分类 → -260")
chk(sc(OUT + r"\压缩包\某游戏\a.bin") == 0.0, "out\\压缩包 → 0（保留原始结构，不罚）")
chk(sc(OUT + r"\随便一个桶\a.bin") == -200.0, "out\\其它桶 → -200（与旧口径一致）")
chk(sc(r"H:\资料\压缩包\a.zip") == 0.0, "不在 out 下的「压缩包」不再被当整理目录重罚")
chk(sc(r"H:\out\图片\a.jpg") == -260.0, "小写 out 同样识别")

print("\n=== 3. 备份 / 副本（段内子串，不再只认整段）===")

chk(sc(OUT + r"\文档库备份\x.pk") < sc(OUT + r"\压缩包\程序包\某包\x.pk"),
    "「文档库备份」按备份重罚（旧逻辑只认 \\备份\\，漏掉了）")
chk(sc(OUT + r"\文档库备份\x.pk") == -400.0, "文档库备份 = -200（out 默认）-200（备份）")
b1 = OUT + r"\压缩包\某包\a.dll"
b2 = OUT + r"\压缩包\某包 - 副本\a.dll"
chk(sc(b2) < sc(b1), "「xxx - 副本」比原件低（-120）")
chk(sc(b1) == 0.0 and sc(b2) == -120.0, "副本扣 120，不按备份同罪（-200）")

print("\n=== 4. 分发标记 ===")

for mark, path in [
    ("程序包", OUT + r"\压缩包\程序包\a\f.bin"),
    ("整合包", OUT + r"\压缩包\某V6整合包\a\f.bin"),
    ("汉化版", OUT + r"\压缩包\某游戏汉化版\f.bin"),
    ("绿色版", OUT + r"\压缩包\某工具绿色版\f.bin"),
    ("Portable", OUT + r"\压缩包\FooPortable\f.bin"),
]:
    chk(sc(path) == 120.0, "分发标记「%s」+120" % mark)

chk(sc(OUT + r"\压缩包\某包\f.bin") == 0.0, "没有分发标记的归档副目录不加分")

print("\n=== 5. 真实安装目录仍然优先 ===")

real = r"H:\软件\Adobe Acrobat XI Pro\Acrobat\Data1.cab"
outcopy = OUT + r"\压缩包\程序包\Adobe\Data1.cab"
chk(sc(real, "Adobe Acrobat XI Pro") > sc(outcopy, ""),
    "真安装目录（prog, +300）压过 out\\压缩包\\程序包 副本（+120）")
chk(util.pick_keeper([
    {"path": outcopy, "mtime": 1.0, "size": 1, "prog": ""},
    {"path": real, "mtime": 1.0, "size": 1, "prog": "Adobe Acrobat XI Pro"},
], "keep_smart") == 1, "Adobe 那组仍选安装目录里的 Data1.cab（v2.6 不回退）")

print("\n=== 6. 旧规则未被改坏 ===")

chk(sc(r"H:\Downloads\a.zip") == -100.0, "下载目录 -100")
# 同时命中 \\temp\\（-200）与 AppData\\Local\\Temp（-100），双重扣分是既有口径
chk(sc(r"C:\Users\x\AppData\Local\Temp\a.tmp") == -300.0, "系统临时目录 -300（-200 -100）")
chk(sc(r"H:\Downloads\a(1).zip") == -160.0, "重复下载命名 -60（叠加下载 -100）")
chk(sc(r"H:\文件整理\整理后\a.zip") == -200.0, "整理后 -200")
chk(sc(r"H:\文件整理\临时\a.zip") == -200.0, "临时 -200")
chk(sc(r"H:\新建文件夹\a.zip") == -200.0, "新建文件夹 -200")

print("\n=== 7. 其它模式与稳定性 ===")

three = [
    {"path": PKG, "mtime": 1000.0, "size": 9, "prog": "放逐之城"},
    {"path": DUMP, "mtime": 3000.0, "size": 9, "prog": "009"},
    {"path": r"H:\短\a.pkm", "mtime": 2000.0, "size": 9, "prog": ""},
]
chk(util.pick_keeper(three, "keep_shortest") == 2, "keep_shortest 仍按长度（对照）")
chk(util.pick_keeper(three, "keep_newest") == 1, "keep_newest 仍按时间（对照）")
chk(util.pick_keeper(three, "keep_oldest") == 0, "keep_oldest 仍按时间（对照）")
chk(util.pick_keeper(three, "keep_smart") == 0, "keep_smart 选程序包（不受时间/长度影响）")
a = util.pick_keeper(three, "keep_smart")
b = util.pick_keeper(list(reversed(three)), "keep_smart")
chk(three[a]["path"] == list(reversed(three))[b]["path"], "同分/同组：输入顺序不影响结果（确定性）")

print("\n" + "=" * 40)
print("PASS %d / FAIL %d" % (ok, len(bad)))
if bad:
    for m in bad:
        print("  - " + m)
    sys.exit(1)
