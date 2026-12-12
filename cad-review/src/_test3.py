# -*- coding: utf-8 -*-
"""逐步打点，定位 COM 卡在哪一步；同时枚举 ZWCAD 窗口看是否弹窗"""
import os, sys, time, threading
import win32com.client as wc

DWG = os.path.normpath(os.path.abspath(r"C:\Users\Administrator\Desktop\Drawing1shuichang1.dwg"))
OUT = os.path.normpath(r"D:\cad-review\out\_t3.dxf")

def log(m): print(f"[{time.strftime('%H:%M:%S')}] {m}", flush=True)

def dump_windows(tag):
    try:
        import win32gui, win32process
        found = []
        def cb(hwnd, _):
            try:
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                title = win32gui.GetWindowText(hwnd)
                cls = win32gui.GetClassName(hwnd)
                if win32gui.IsWindowVisible(hwnd) and (title or cls):
                    found.append((pid, cls, title))
            except Exception:
                pass
        win32gui.EnumWindows(cb, None)
        z = [f for f in found if "CAD" in f[1].upper() or "ZW" in f[1].upper() or "ZWCAD" in str(f[2]).upper()]
        if z:
            for pid, cls, title in z[:12]:
                log(f"  [{tag}] 窗口 pid={pid} class={cls} title={title!r}")
        else:
            log(f"  [{tag}] 未发现 CAD 相关可见窗口（共 {len(found)} 个窗口）")
    except Exception as e:
        log(f"  [{tag}] 枚举失败: {e}")

log(f"DWG={DWG}")
log("DispatchEx ...")
app = wc.DispatchEx("ZWCAD.Application.2022")
log("DispatchEx OK")

try:
    app.Visible = False
    log("Visible=False OK")
except Exception as e:
    log(f"Visible 失败: {e}")

time.sleep(1)
log("Documents.Add ...")
d0 = app.Documents.Add()
log("Add OK")

VARS = {"FILEDIA":0,"CMDDIA":0,"EXPERT":5,"PROXYNOTICE":0,"PROXYSHOW":0,
        "DEMANDLOAD":0,"XLOADCTL":0,"FONTALT":"simplex.shx","INSUNITS":4,
        "MEASUREMENT":1,"RECOVERYMODE":0,"AUDITCTL":0,"LAYOUTREGENCTL":0}
for k, v in VARS.items():
    try:
        d0.SetVariable(k, v)
    except Exception as e:
        log(f"  {k} 失败: {e}")
log("系统变量设置完毕")

log("Close 空文档 ...")
d0.Close(False)
log("Close OK")

dump_windows("Open前")
log("Documents.Open ...（若无后续日志即为卡在此步）")
doc = app.Documents.Open(DWG)
log(f"Open OK | {doc.Name} | 实体 {doc.ModelSpace.Count}")

dump_windows("Open后")
log("SaveAs ...")
doc.SaveAs(OUT, 6)
log(f"SaveAs OK | {os.path.getsize(OUT)/1024:.0f} KB")
doc.Close(False)
app.Quit()
log("全部完成")
