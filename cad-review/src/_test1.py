# -*- coding: utf-8 -*-
"""干净环境下的单文件转换测试（每步打点，便于定位卡点）"""
import os, sys, time
import win32com.client as wc

DWG = os.path.normpath(r"C:\Users\Administrator\Desktop\Drawing1shuichang1.dwg")
OUT = os.path.normpath(r"D:\cad-review\out\_t1.dxf")

def step(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

step(f"目标: {DWG}")
step(f"输出: {OUT}")
if os.path.exists(OUT):
    os.remove(OUT)

step("DispatchEx 新建实例...")
t0 = time.time()
app = wc.DispatchEx("ZWCAD.Application.2022")
step(f"实例就绪 {time.time()-t0:.1f}s | Version={app.Version}")

try:
    app.Visible = False
    step("已隐藏窗口")
except Exception as e:
    step(f"隐藏失败: {e}")

step("Documents.Open ...")
t0 = time.time()
doc = app.Documents.Open(DWG)
step(f"打开成功 {time.time()-t0:.1f}s | {doc.Name} | 实体 {doc.ModelSpace.Count} | 图层 {doc.Layers.Count}")

step("SaveAs DXF(6) ...")
t0 = time.time()
doc.SaveAs(OUT, 6)
step(f"导出完成 {time.time()-t0:.1f}s | {os.path.getsize(OUT)/1024:.0f} KB")

step("Close ...")
doc.Close(False)
step("Quit ...")
app.Quit()
step("全部完成")
