# -*- coding: utf-8 -*-
"""真实图纸批量验证脚本"""
import sys, time, os
sys.path.insert(0, r"D:\cad-review\src")
from dwg2dxf import CadConverter
from profile import extract

DESKTOP = r"C:\Users\Administrator\Desktop"
TARGETS = [
    os.path.join(DESKTOP, "Drawing1shuichang1.dwg"),
    os.path.join(DESKTOP, "大唐路2000.dwg"),
    os.path.join(DESKTOP, "码头西街北侧人行道绿化带.dwg"),
]

t_all = time.time()
conv = CadConverter(r"D:\cad-review\out\dxf_cache")
try:
    for t in TARGETS:
        try:
            dxf = conv.to_dxf(t, force=True)
            p = extract(dxf)
            print("\n" + "=" * 70, flush=True)
            print("文件:", p["file"]["name"], "| 实体数:", p["entity_total"],
                  "| 抽取:", p["extract_seconds"], "s", flush=True)
            print("单位:", p["header"]["INSUNITS_NAME"], "| 图层:", len(p["layers"]),
                  "| 图块:", len(p["blocks"]), "| XREF:", p["xrefs"], flush=True)
            print("实体类型:", p["entity_types"], flush=True)
            print("图层名:", [l["name"] for l in p["layers"]][:30], flush=True)
            print("图框:", [(f["kind"], f["name"], round(f["width"]), round(f["height"]))
                            for f in p["frames"][:6]], flush=True)
            print("布局:", [(l["name"], l["entity_count"]) for l in p["layouts"]], flush=True)
            print("文字:", len(p["texts"]), flush=True)
            for tx in p["texts"][:15]:
                print("   ", repr(tx["text"])[:70], "| 高", tx["height"], "| 层", tx["layer"], flush=True)
        except Exception as e:
            print(f"[失败] {os.path.basename(t)}: {e}", flush=True)
            import traceback; traceback.print_exc()
finally:
    conv.close()
    print(f"\n总耗时 {time.time() - t_all:.1f}s", flush=True)
