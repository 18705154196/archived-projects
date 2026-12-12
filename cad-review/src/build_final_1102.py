# -*- coding: utf-8 -*-
"""生成溧阳高新区科技新城7#A、B地块项目审查意见（含上一版复核）"""
import sys, glob, os
sys.path.insert(0, r"D:/cad-review/src")
from profile import extract
from checker import load_rules, run_checks, summarize
from report import build_report

SRC = r"D:/xwechat_files/mc2016_66a9/msg/file/2026-11/溧阳高新区科技新城7#A、B地块项目管线综合20261102(根据意见调整).dwg"
OUT = r"D:/cad-review/out/reports/溧阳高新区科技新城7#AB地块_管线综合_审查意见20261104.docx"

rules = load_rules(r"D:/cad-review/src/rules.json")
p = extract(glob.glob(r"D:/cad-review/out/dxf_cache/*20261102*.dxf")[0])
p["file"]["source_name"] = os.path.basename(SRC)
p["file"]["source_path"] = SRC
iss = run_checks(p, rules)

prev_compare = [
    {"opinion": "字体不统一", "reply": "调整字体样式。",
     "finding": "非 Standard 样式文字 5425/5429 处（上一版 5428/5432 处），仍以 JSZY-SongTi 2695 处、宋体 1142 处、黑体 325 处为主",
     "verdict": "未见修改"},
    {"opinion": "删掉多余的节点", "reply": "删除多余节点。",
     "finding": "重复叠加图元 61 组、冗余 82 个，与上一版 61 组/82 个完全一致",
     "verdict": "未见修改"},
    {"opinion": "标错位置", "reply": "调整标注引线。",
     "finding": "标注引线指向是否正确需人工比对图形，自动核查无法判定",
     "verdict": "人工复核"},
    {"opinion": "路名大小统一", "reply": "调整路名文字大小，保持一致。",
     "finding": "路名文字 9 处，字高均为 8.0mm（上一版 6 处亦为 8.0mm）",
     "verdict": "已统一"},
    {"opinion": "标注位置偏移", "reply": "调整标注文字。",
     "finding": "标注文字相对管线的偏移量需人工核对，自动核查无法判定",
     "verdict": "人工复核"},
    {"opinion": "（本次新增核查）图签签署栏", "reply": "—",
     "finding": "设计、审核、校对已签署（王旭、马会珍、黄维嘉）；批准栏无签署人，标题栏缺日期栏",
     "verdict": "未签署"},
]

build_report(p, iss, rules, OUT, reviewer="自动审查",
             project="溧阳高新区科技新城7#A、B地块项目管线综合",
             prev_compare=prev_compare, prev_label="20261029 版")
s = summarize(iss)
print("问题:", s["counts"], "总", s["total"], "| 报告:", OUT, os.path.getsize(OUT)//1024, "KB")
