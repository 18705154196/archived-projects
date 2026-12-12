# -*- coding: utf-8 -*-
"""多图纸批量验证：转换 + 抽取 + 审查"""
import sys, os, time
sys.path.insert(0, r"D:\cad-review\src")
from dwg2dxf import CadConverter
from profile import extract
from checker import load_rules, run_checks, summarize

DESK = r"C:\Users\Administrator\Desktop"
TARGETS = [
    os.path.join(DESK, "大唐路2000.dwg"),
    os.path.join(DESK, "码头西街北侧人行道绿化带.dwg"),
    os.path.join(DESK, "5.管道设计总平面图1.dwg"),
    os.path.join(DESK, "5.管道设计总平面图.dwg"),
]

rules = load_rules(r"D:\cad-review\src\rules.json")
t_all = time.time()
conv = CadConverter(r"D:\cad-review\out\dxf_cache")
try:
    for t in TARGETS:
        name = os.path.basename(t)
        try:
            t1 = time.time()
            dxf = conv.to_dxf(t)
            p = extract(dxf)
            issues = run_checks(p, rules)
            s = summarize(issues)
            print(f"\n{'='*70}", flush=True)
            print(f"{name} | 总耗时 {time.time()-t1:.0f}s", flush=True)
            print(f"  实体 {p['entity_total']} | 图层 {len(p['layers'])} | 单位 {p['header']['INSUNITS_NAME']}", flush=True)
            print(f"  图框 {[(f['name'], round(f['width']), round(f['height']), f.get('coverage')) for f in p['frames'][:3]]}", flush=True)
            print(f"  问题 P0={s['counts']['P0']} P1={s['counts']['P1']} P2={s['counts']['P2']}", flush=True)
            for i in issues[:8]:
                print(f"    [{i['level']}] {i['title']}", flush=True)
        except Exception as e:
            print(f"\n[失败] {name}: {e}", flush=True)
            import traceback; traceback.print_exc()
finally:
    conv.close()
    print(f"\n全部完成，总耗时 {time.time()-t_all:.0f}s", flush=True)
