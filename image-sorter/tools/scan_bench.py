# -*- coding: utf-8 -*-
"""对比扫描新旧实现：结果是否一致 + 耗时。不写文件。"""
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from gui import scanner

TARGET = sys.argv[1] if len(sys.argv) > 1 else os.path.expanduser("~")


# ---------------- 旧实现（os.walk + 每文件 os.stat） ----------------
def old_scan(roots, full_disk=False):
    out = []
    seen = {}
    for root in roots:
        root = os.path.abspath(root)
        if not os.path.isdir(root):
            continue
        for cur, dirs, files in os.walk(root, topdown=True, onerror=lambda e: None):
            low = cur.lower()
            dirs[:] = [d for d in dirs
                       if d.lower() not in scanner.SKIP_DIR_NAMES and not d.startswith("$")]
            if full_disk and any(s in low for s in scanner.EXCLUDE_SUBSTR):
                dirs[:] = []
                continue
            real = os.path.normcase(cur)
            if real in seen:
                continue
            seen[real] = 1
            for f in files:
                ext = os.path.splitext(f)[1].lower()
                if ext not in scanner.IMAGE_EXT:
                    continue
                p = os.path.join(cur, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if st.st_size == 0:
                    continue
                parts = cur.replace("/", "\\").split("\\")
                src = "\\".join(parts[:3]) if len(parts) >= 3 else (parts[0] if parts else "其他")
                out.append((p, st.st_size, int(st.st_mtime), ext, src))
    return out


print(f"目标: {TARGET}")
print()

t0 = time.time()
old = old_scan([TARGET])
t_old = time.time() - t0
print(f"旧实现(单线程 os.walk+stat): {t_old:6.2f}s  → {len(old):,} 张")

for nt in (1, 4, 8):
    t0 = time.time()
    new = list(scanner.iter_images([TARGET], threads=nt))
    t_new = time.time() - t0
    so, sn = set(old), set(new)
    same = so == sn
    sp = f"{t_old/t_new:.1f}x" if t_new else "-"
    print(f"新实现(threads={nt}): {t_new:6.2f}s  → {len(new):,} 张  "
          f"提速 {sp}  结果一致={same}")
    if not same:
        only_old = so - sn
        only_new = sn - so
        print(f"    仅旧有 {len(only_old)} 例: {list(only_old)[:2]}")
        print(f"    仅新有 {len(only_new)} 例: {list(only_new)[:2]}")
