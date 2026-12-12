# -*- coding: utf-8 -*-
"""DOCX -> PDF -> PNG，用于检查报告版面"""
import os, sys, time
import win32com.client as wc

DOCX = os.path.normpath(r"D:\cad-review\out\report_test.docx")
PDF = os.path.normpath(r"D:\cad-review\out\report_test.pdf")

print("启动 Word ...", flush=True)
app = wc.DispatchEx("Word.Application")
app.Visible = False
app.DisplayAlerts = 0
try:
    print("打开文档 ...", flush=True)
    doc = app.Documents.Open(DOCX, ReadOnly=False)
    print(f"页数: {doc.ComputeStatistics(2)}", flush=True)
    print("导出 PDF ...", flush=True)
    doc.ExportAsFixedFormat(PDF, 17)  # 17 = wdExportFormatPDF
    doc.Close(False)
    print("OK:", PDF, os.path.getsize(PDF) // 1024, "KB", flush=True)
finally:
    app.Quit()

# 渲染成图片
import pymupdf
d = pymupdf.open(PDF)
print("PDF 页数:", d.page_count, flush=True)
for i in range(min(d.page_count, 6)):
    page = d[i]
    pix = page.get_pixmap(dpi=110)
    out = rf"D:\cad-review\out\page_{i+1}.png"
    pix.save(out)
    print("已渲染", out, flush=True)
