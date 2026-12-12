# -*- coding: utf-8 -*-
"""测试：先抑制所有 CAD 对话框，再打开图纸"""
import os, sys, time
import win32com.client as wc

DWG = os.path.normpath(r"C:\Users\Administrator\Desktop\Drawing1shuichang1.dwg")
OUT = os.path.normpath(r"D:\cad-review\out\_t1.dxf")

def step(m): print(f"[{time.strftime('%H:%M:%S')}] {m}", flush=True)

app = wc.DispatchEx("ZWCAD.Application.2022")
step(f"实例就绪 | {app.Version}")
try:
    app.Visible = False
except Exception:
    pass

# 用空文档设置全局系统变量，抑制各类对话框
step("新建空白文档用于设置系统变量 ...")
d0 = app.Documents.Add()
SYSVARS = {
    "FILEDIA": 0,      # 关闭文件对话框
    "CMDDIA": 0,       # 关闭命令对话框
    "EXPERT": 5,       # 抑制"是否继续"提示
    "PROXYNOTICE": 0,  # 不提示代理对象
    "PROXYSHOW": 0,
    "DEMANDLOAD": 0,
    "XLOADCTL": 0,
    "FONTALT": "simplex.shx",  # 缺失字体替换
    "FONTMAP": "",
    "SDI": 1,
    "INSUNITS": 4,
    "MEASUREMENT": 1,
}
for k, v in SYSVARS.items():
    try:
        d0.SetVariable(k, v)
        step(f"  {k} = {v}  ok")
    except Exception as e:
        step(f"  {k} 设置失败: {e}")
d0.Close(False)
step("空文档已关闭，开始打开目标图纸 ...")

t0 = time.time()
doc = app.Documents.Open(DWG)
step(f"打开成功 {time.time()-t0:.1f}s | {doc.Name} | 实体 {doc.ModelSpace.Count}")

doc.SaveAs(OUT, 6)
step(f"导出 {os.path.getsize(OUT)/1024:.0f} KB")
doc.Close(False)
app.Quit()
step("完成")
