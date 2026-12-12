# -*- coding: utf-8 -*-
"""v1.6 浏览器探测回归测试。

对应问题：桌面上明明有绿色版浏览器（exe 被改名成 chromex.exe / edgex.exe），
旧版只按 chrome.exe / msedge.exe 硬匹配，一个都找不到，于是弹
「未能自动找到 Edge / Chrome / Firefox」。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))

from dedupe.__main__ import _name_ok, _lnk_exe, find_browsers  # noqa: E402

ok = True


def check(name, cond, extra=""):
    global ok
    print("  [%s] %s %s" % ("PASS" if cond else "FAIL", name, extra))
    if not cond:
        ok = False


print("=" * 70)
print("① 改名后的绿色版必须被认出来")
print("=" * 70)
for n in ("chromex", "edgex", "chrome", "msedge", "firefox",
          "chrome_portable", "chrome64", "edgex64"):
    check("认出 %s" % n, _name_ok(n) == "strong", "-> %s" % _name_ok(n))

print()
print("=" * 70)
print("② 辅助程序 / 同名混淆项必须排除")
print("=" * 70)
for n in ("chrome_proxy", "msedgewebview2", "edgegdi", "chrome_crashpad",
          "knowledge", "msedge_helper", "setup", "uninstall"):
    check("排除 %s" % n, _name_ok(n) is None, "-> %s" % _name_ok(n))

print()
print("=" * 70)
print("③ 快捷方式解析：能从 .lnk 抠出目标 exe")
print("=" * 70)
desk = os.path.join(os.path.expanduser("~"), "Desktop")
lnks = []
if os.path.isdir(desk):
    lnks = [os.path.join(desk, f) for f in os.listdir(desk)
            if f.lower().endswith(".lnk")]
parsed = []
for p in lnks:
    t = _lnk_exe(p)
    if t:
        parsed.append((os.path.basename(p), t))
print("  桌面 .lnk %d 个，解析出目标 %d 个" % (len(lnks), len(parsed)))
for a, b in parsed:
    print("    %-24s -> %s" % (a, b))
check("至少解析出一个目标", bool(parsed) or not lnks)

print()
print("=" * 70)
print("④ find_browsers 在本机必须非空，且路径真实存在")
print("=" * 70)
bs = find_browsers()
print("  找到 %d 个:" % len(bs))
for b in bs:
    print("    ", b)
check("至少找到一个浏览器", len(bs) > 0)
check("每个路径都存在", all(os.path.isfile(b) for b in bs))
renamed = [b for b in bs if os.path.basename(b).lower() in
           ("chromex.exe", "edgex.exe")]
print("  其中改名绿色版: %d 个 %s" % (len(renamed), renamed))

print()
print("=" * 70)
print("总体结果: %s" % ("全部通过" if ok else "存在失败"))
print("=" * 70)
sys.exit(0 if ok else 1)
