# -*- coding: utf-8 -*-
"""清理残留 CAD 实例 + 诊断 COM 打开失败原因"""
import os, sys, time
import win32com.client as wc

DWG = r"C:\Users\Administrator\Desktop\Drawing1shuichang1.dwg"

print("== 实际路径 ==")
p = os.path.normpath(os.path.abspath(DWG))
print(repr(p), "| 存在:", os.path.isfile(p))
print("反斜杠:", "\\" in p, "| 正斜杠:", "/" in p)

print("\n== 尝试优雅关闭残留实例 ==")
try:
    app = wc.GetActiveObject("ZWCAD.Application.2022")
    print("  拿到活动实例")
    try:
        print("  可见性:", app.Visible)
        print("  已打开文档数:", app.Documents.Count)
    except Exception as e:
        print("  查询失败:", e)
    try:
        app.Quit()
        print("  Quit 已调用")
    except Exception as e:
        print("  Quit 失败:", e)
except Exception as e:
    print("  无活动实例:", e)

time.sleep(3)

import subprocess
print("\n== 剩余进程 ==")
try:
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq ZWCAD.exe"],
                         capture_output=True, text=True, timeout=20).stdout
    print(out.strip()[:500])
except Exception as e:
    print("  tasklist 不可用:", e)

print("\n== 用 DispatchEx 新建实例并打开 ==")
try:
    app = wc.DispatchEx("ZWCAD.Application.2022")
    print("  新建实例 OK")
    try:
        app.Visible = False
    except Exception:
        pass
    t0 = time.time()
    doc = app.Documents.Open(p)
    print(f"  打开成功 {time.time()-t0:.1f}s | {doc.Name} | 实体 {doc.ModelSpace.Count}")
    doc.Close(False)
    app.Quit()
    print("  已清理")
except Exception as e:
    print("  失败:", e)
    import traceback; traceback.print_exc()
