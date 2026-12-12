# -*- coding: utf-8 -*-
"""
CAD 图纸审查 —— 统一入口

用法：
    python main.py <图纸或目录> [--out 输出目录] [--rules 规则文件]
                   [--reviewer 审查人] [--project 工程名称]
                   [--no-report] 只审查不出报告

支持 .dwg（经 CAD 转 DXF）和 .dxf（直接读）。
目录模式会递归查找所有图纸，逐张出报告，最后汇总。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

from checker import load_rules, run_checks, summarize      # noqa: E402
from profile import extract                                # noqa: E402
from report import build_report                            # noqa: E402

DXF_CACHE = os.path.join(os.path.dirname(BASE), "out", "dxf_cache")


def find_drawings(path: str):
    if os.path.isfile(path):
        return [path]
    out = []
    for root, _, files in os.walk(path):
        for f in files:
            if f.lower().endswith((".dwg", ".dxf")):
                out.append(os.path.join(root, f))
    return sorted(out)


def review_one(src: str, out_dir: str, rules: dict, conv=None,
               reviewer: str = "", project: str = "", make_report: bool = True,
               project_type: str = ""):
    t0 = time.time()
    base = os.path.splitext(os.path.basename(src))[0]

    # 1. 拿到 DXF
    if src.lower().endswith(".dxf"):
        dxf_path = src
    else:
        if conv is None:
            from dwg2dxf import CadConverter
            conv = CadConverter(DXF_CACHE)
        dxf_path = conv.to_dxf(src)

    # 2. 抽取 + 审查
    prof = extract(dxf_path)
    prof["file"]["source_name"] = os.path.basename(src)
    prof["file"]["source_path"] = os.path.abspath(src)
    issues = run_checks(prof, rules, project_type=project_type)
    s = summarize(issues)

    result = {
        "source": src,
        "dxf": dxf_path,
        "summary": s,
        "issues": issues,
        "seconds": round(time.time() - t0, 1),
        "report": None,
    }

    # 3. 出报告
    if make_report:
        os.makedirs(out_dir, exist_ok=True)
        out = os.path.join(out_dir, f"{base}_审查意见.docx")
        build_report(prof, issues, rules, out, reviewer=reviewer,
                     project=project, project_type=project_type)
        result["report"] = out

    return result, prof


def main():
    ap = argparse.ArgumentParser(description="CAD 图纸自动审查")
    ap.add_argument("target", help="图纸文件或目录")
    ap.add_argument("--out", default=os.path.join(os.path.dirname(BASE), "out", "reports"))
    ap.add_argument("--rules", default=os.path.join(BASE, "rules.json"))
    ap.add_argument("--reviewer", default="")
    ap.add_argument("--project", default="")
    ap.add_argument("--type", dest="project_type", default="",
                    choices=["", "residential", "commercial", "municipal"],
                    help="项目类型：residential=住宅，commercial=商业/公建，"
                         "municipal=室外管线综合（市政配套）")
    ap.add_argument("--no-report", action="store_true")
    args = ap.parse_args()

    if not os.path.exists(args.target):
        print(f"路径不存在：{args.target}")
        return 2

    rules = load_rules(args.rules)
    files = find_drawings(args.target)
    if not files:
        print("未找到 .dwg / .dxf 文件")
        return 2

    print(f"待审查图纸 {len(files)} 张")
    print(f"输出目录：{args.out}")
    print("=" * 68)

    conv = None
    results = []
    t_all = time.time()

    try:
        for i, f in enumerate(files, 1):
            print(f"\n[{i}/{len(files)}] {os.path.basename(f)}")
            try:
                if f.lower().endswith(".dwg") and conv is None:
                    from dwg2dxf import CadConverter
                    conv = CadConverter(DXF_CACHE)

                res, prof = review_one(f, args.out, rules, conv,
                                       args.reviewer, args.project,
                                       not args.no_report,
                                       args.project_type)
                results.append(res)
                c = res["summary"]["counts"]
                print(f"  实体 {prof.get('entity_expanded') or prof['entity_total']} | "
                      f"图层 {len(prof['layers'])} | 耗时 {res['seconds']}s")
                print(f"  P0={c['P0']}  P1={c['P1']}  P2={c['P2']}")
                if res["report"]:
                    print(f"  报告：{res['report']}")
            except Exception as e:  # noqa: BLE001
                print(f"  [失败] {e}")
                traceback.print_exc()
                results.append({"source": f, "error": str(e)})
    finally:
        if conv is not None:
            conv.close()

    # 汇总
    print("\n" + "=" * 68)
    total = {"P0": 0, "P1": 0, "P2": 0}
    ok, fail = 0, 0
    for r in results:
        if "error" in r:
            fail += 1
            continue
        ok += 1
        for k in total:
            total[k] += r["summary"]["counts"][k]

    print(f"完成：成功 {ok} 张，失败 {fail} 张，总耗时 {time.time() - t_all:.0f}s")
    print(f"问题合计：严重 {total['P0']}，一般 {total['P1']}，提示 {total['P2']}")

    # 保存机读结果
    if results:
        os.makedirs(args.out, exist_ok=True)
        jp = os.path.join(args.out, f"_审查数据_{datetime.now():%Y%m%d_%H%M%S}.json")
        with open(jp, "w", encoding="utf-8") as fh:
            json.dump(results, fh, ensure_ascii=False, indent=2, default=str)
        print(f"机读数据：{jp}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
