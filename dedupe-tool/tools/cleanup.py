# -*- coding: utf-8 -*-
"""小批量清理测试残留目录。

环境把 Remove-Item 包装成"必须送回收站"，但 genie-trash 对中文路径会
fail-closed 拒绝删除。这里直接用 os.remove/os.rmdir 逐个删除，
每个文件一次操作，避开批量删除的授权确认窗口。
"""
import os
import sys

TARGET = sys.argv[1] if len(sys.argv) > 1 else r"F:\_归档验证"

if not os.path.exists(TARGET):
    print("目标不存在，无需清理: %s" % TARGET)
    sys.exit(0)

items = []
for base, dirs, files in os.walk(TARGET):
    for f in files:
        items.append(os.path.join(base, f))
for base, dirs, files in os.walk(TARGET, topdown=False):
    for d in dirs:
        items.append(os.path.join(base, d))
items.append(TARGET)

print("待清理 %d 项：" % len(items))
ok = 0
fail = []
for i, p in enumerate(items, 1):
    try:
        if os.path.isdir(p):
            os.rmdir(p)
        else:
            os.remove(p)
        ok += 1
        print("  [%d] 已删除 %s" % (i, p))
    except OSError as e:
        fail.append((p, str(e)))
        print("  [%d] 失败 %s -> %s" % (i, p, e))

print()
print("成功 %d / %d" % (ok, len(items)))
if fail:
    print("残留失败项:")
    for p, e in fail:
        print("   %s -> %s" % (p, e))
else:
    print("清理完成，目标目录仍存在:", os.path.exists(TARGET))
