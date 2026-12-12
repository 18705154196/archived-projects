# -*- coding: utf-8 -*-
"""测试 ZWCAD COM 读取 DWG 并导出 DXF 的可行性"""
import os, sys, time, traceback

DWG = r"C:\Users\Administrator\Desktop\Drawing1.dwg"
OUT = r"D:\cad-review\out\_probe.dxf"

def try_progid(progid):
    import win32com.client as wc
    print(f"[*] 尝试 ProgID: {progid}")
    t0 = time.time()
    app = wc.Dispatch(progid)
    print(f"    连接成功，耗时 {time.time()-t0:.1f}s")
    print(f"    版本: {getattr(app,'Version','?')}  名称: {getattr(app,'Name','?')}")
    try:
        app.Visible = False
    except Exception as e:
        print(f"    隐藏界面失败: {e}")
    return app

def main():
    import win32com.client as wc
    app = None
    for pid in ("ZWCAD.Application.2022", "ZWCAD.Application"):
        try:
            app = try_progid(pid)
            break
        except Exception as e:
            print(f"    失败: {e}")
    if app is None:
        print("[x] 所有 ProgID 都连不上")
        return 1

    print(f"[*] 打开图纸: {DWG}")
    t0 = time.time()
    doc = app.Documents.Open(DWG)
    print(f"    打开成功，耗时 {time.time()-t0:.1f}s")
    print(f"    图纸名: {doc.Name}")
    print(f"    模型空间实体数: {doc.ModelSpace.Count}")
    print(f"    图层数: {doc.Layers.Count}")
    print(f"    布局数: {doc.Layouts.Count}")

    # 导出 DXF：ac2007_dxf = 6
    print(f"[*] 导出 DXF -> {OUT}")
    t0 = time.time()
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    try:
        doc.SaveAs(OUT, 6)
        print(f"    SaveAs 成功，耗时 {time.time()-t0:.1f}s")
    except Exception as e:
        print(f"    SaveAs 失败: {e}")
        return 1

    if os.path.exists(OUT):
        print(f"[OK] DXF 已生成: {os.path.getsize(OUT)/1024:.0f} KB")
    else:
        print("[x] DXF 文件不存在")

    doc.Close(False)
    try:
        app.Quit()
    except Exception:
        pass
    return 0

if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(2)
