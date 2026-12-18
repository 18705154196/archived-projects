# -*- coding: utf-8 -*-
"""core/report.py —— 报告与等式闭合（T11）。

产出 ``report.html``（内联 CSS、无 JS、无外链）、``report.csv``、``report.xlsx``。
全类别统计（枚举数量动态）+ 分卷清单 + 四清单（未归类/失败/跳过/加密待解）+ 源目录剩余 + 等式结论。
敏感约束：证件只给数量与文件名（路径中段 ``<*>``），凭证只给数量与脱敏账号，
**HTML/CSV 不含任何 key / 密码明文**；明文导出必须显式 ``confirm=True`` 二次确认。
"""

from __future__ import annotations

import csv
import html
import json
import os
from typing import Any, Dict, List, Optional

from . import common, store as store_mod

__all__ = ["build_report", "close_equations", "export_creds_csv", "render_html"]

_FILE_COLS = ("id", "category", "volume", "src_kind", "rel_path", "inner_path", "size", "sha256",
              "state", "errcode", "reason", "ext_mismatch", "from_archive", "depth", "dst_path")
_MAX_LIST = 200
_WALK_CAP = 200000


def _esc(text: Any) -> str:
    return html.escape(str(text if text is not None else ""), quote=True)


def _load_files(st: store_mod.Store, task_id: int) -> List[Dict[str, Any]]:
    rows = st.iter_files(task_id, order_by="id")
    for r in rows:
        r["rel_masked"] = common.redact_path(r.get("rel_path") or r.get("src_path") or "")
        r["dst_masked"] = common.redact_path(r.get("dst_path") or "") if r.get("dst_path") else ""
    return rows


def close_equations(st: store_mod.Store, task_id: int) -> Dict[str, Any]:
    """等式闭合 + 「可以格式化」判定（Q4 最严格口径）。"""
    eq = st.verify_equations(task_id)
    task = st.get_task(task_id) or {}
    by = eq.get("by_state") or {}
    reasons: List[str] = []
    warnings: List[str] = []
    if not eq.get("closed"):
        reasons.append(f"等式未闭合：扫描 {eq.get('total', 0)} 条，已记账 {eq.get('settled', 0)} 条")
    # ``skipped`` 是**用户自己定的**终态（跳过缩略图、跳过 8KB 以下碎片），不该拦住"可格式化"，
    # 否则开了跳过开关的任务永远判"不可格式化"（实测：4.7 万条缩略图把结论锁死在 false）。
    # 其余状态都代表"还没处理"，仍然拦。
    for state, label in (("pending", "未归类"), ("failed", "失败"),
                         ("enc_pending", "加密待解"), ("pulled", "已拉取未落盘")):
        if by.get(state):
            reasons.append(f"{label} {by[state]} 条尚未处理")
    if by.get("skipped"):
        warnings.append(f"按规则跳过 {by['skipped']} 条（缩略图/过小碎片等），原件仍在源目录")
    if eq.get("unhandled"):
        codes = "、".join(f"{k}×{v}" for k, v in sorted(eq.get("unhandled_by_code", {}).items()))
        reasons.append(f"存在未处理错误 {eq['unhandled']} 条（{codes}）")
    if str(task.get("state")) in ("failed", "cancelled"):
        reasons.append(f"任务状态为 {task.get('state')}，未正常完成")
    return {"closed": bool(eq.get("closed")), "can_format": not reasons, "reasons": reasons,
            "warnings": warnings, "equations": eq, "task_state": task.get("state")}


def _source_remaining(roots: List[Dict[str, Any]], cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """只读统计每个目录根里的剩余文件数与体积（有上限，避免扫爆）。"""
    out: List[Dict[str, Any]] = []
    for root in roots:
        if str(root.get("kind", "dir")) != "dir":
            out.append({"root": f"adb://{root.get('serial', '')}", "files": None, "bytes": None,
                        "note": "ADB 根不做剩余统计"})
            continue
        base = os.path.abspath(common.unlp(str(root.get("root", ""))))
        n, total, capped = 0, 0, False
        if os.path.isdir(common.lp(base)):
            for dirpath, _dirs, files in os.walk(common.lp(base)):
                for f in files:
                    n += 1
                    try:
                        total += os.path.getsize(os.path.join(dirpath, f))
                    except OSError:
                        pass
                    if n >= _WALK_CAP:
                        capped = True
                        break
                if capped:
                    break
        out.append({"root": common.redact_path(base), "files": n, "bytes": total,
                    "note": "达到统计上限，数字为下限" if capped else ""})
    return out


def _collect(st: store_mod.Store, task_id: int, cfg: Dict[str, Any]) -> Dict[str, Any]:
    task = st.get_task(task_id) or {}
    files = _load_files(st, task_id)
    eq = st.verify_equations(task_id)
    try:
        roots = json.loads(str(task.get("roots") or "[]"))
    except ValueError:
        roots = []
    cat_stats: Dict[str, Dict[str, int]] = {
        c.value: {"count": 0, "bytes": 0} for c in common.Category}
    volumes: Dict[str, int] = {}
    lists: Dict[str, List[Dict[str, Any]]] = {"pending": [], "failed": [], "skipped": [],
                                              "enc_pending": []}
    idcards: List[Dict[str, Any]] = []
    errcodes: Dict[str, int] = {}
    for f in files:
        cat = str(f.get("category") or "")
        state = str(f.get("state") or "")
        # 分卷件数只算真落盘的：dup_merged（重复合并，盘上只有前一份）和 skipped
        # （压根没复制）都会带着 volume 字段，算进去就会比文件夹里实际文件多。
        if state == "placed":
            node = cat_stats.setdefault(cat, {"count": 0, "bytes": 0})
            node["count"] += 1
            node["bytes"] += int(f.get("size") or 0)
            vol = str(f.get("volume") or "")
            if vol:
                volumes[vol] = volumes.get(vol, 0) + 1
        if state in lists and len(lists[state]) < _MAX_LIST:
            lists[state].append(f)
        if f.get("errcode"):
            errcodes[str(f["errcode"])] = errcodes.get(str(f["errcode"]), 0) + 1
        if cat == common.Category.IDCARD.value and state == "placed":
            idcards.append({"name": os.path.basename(str(f.get("rel_path") or "")),
                            "path": f.get("rel_masked")})
    creds = []
    for c in st.list_creds(task_id):
        creds.append({"source": c.get("source"), "kind": c.get("kind"), "url": c.get("url") or "",
                      "user": common.redact(c.get("user") or "") if c.get("user") else "",
                      "state": c.get("secret_state") or "", "note": c.get("note") or "",
                      "file": common.redact_path(c.get("file_path") or "")})
    try:
        counters = json.loads(str(task.get("counters") or "{}"))
    except ValueError:
        counters = {}
    try:
        creds_disabled = not bool((cfg.get("creds") or {}).get("enabled", False))
    except AttributeError:
        creds_disabled = True
    degraded: List[str] = list(counters.get("degraded") or [])
    id_mode = str(((cfg.get("idcard") or {}).get("mode") or "fast")).lower()
    if id_mode != "ocr":
        degraded.append("证件只按文件名关键词认（idcard.mode=fast）：改过名的证件照不会被认出，"
                        "跑完后用「复检证件」工具加 --ocr 再扫一遍")
    else:
        try:
            from . import idcard_ocr
            if not idcard_ocr.available():
                degraded.append("要求读字判证件，但本机 OCR 不可用，已退回关键词")
        except Exception:  # noqa: BLE001
            degraded.append("要求读字判证件，但本机 OCR 不可用，已退回关键词")
    if creds_disabled:
        degraded.append("凭证收集未开启（config.yaml: creds.enabled=false）")
    for code in (common.E_TOOL_MISSING, common.E_CRED_V20, common.E_NO_DEVICE):
        if errcodes.get(code):
            degraded.append(f"{code} × {errcodes[code]}")
    try:
        chat_rows = st.chat_summary(task_id) if hasattr(st, "chat_summary") else []
    except Exception:  # noqa: BLE001 - 老库没这两列时报告照样要能出
        chat_rows = []
    return {"task": task, "roots": roots, "files": files, "equations": eq, "cat_stats": cat_stats,
            "volumes": volumes, "lists": lists, "idcards": idcards, "creds": creds,
            "errcodes": errcodes, "remaining": _source_remaining(roots, cfg),
            "chat_rows": chat_rows, "degraded": degraded}


def _html(data: Dict[str, Any], concl: Dict[str, Any]) -> str:
    t = data["task"]
    eq = data["equations"]
    ok = concl["can_format"]
    color = "#1a7f37" if ok else "#cf222e"
    parts: List[str] = []
    parts.append(f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>重要信息提取报告 · 任务 {t.get('id')}</title><style>
body{{font-family:"Microsoft YaHei",sans-serif;margin:24px;color:#24292f;background:#fff}}
h1{{font-size:22px;margin:0 0 4px}}h2{{font-size:17px;margin:26px 0 8px;border-left:4px solid #0969da;padding-left:8px}}
table{{border-collapse:collapse;width:100%;font-size:13px}}th,td{{border:1px solid #d0d7de;padding:5px 8px;text-align:left;vertical-align:top}}
th{{background:#f6f8fa}}tr:nth-child(even) td{{background:#fafbfc}}
.banner{{border:2px solid {color};color:{color};padding:12px 16px;font-weight:700;font-size:18px;margin:14px 0}}
.muted{{color:#57606a;font-size:12px}}.sensitive{{border:1px solid #d4a72c;background:#fff8c5;padding:10px 14px}}
pre{{white-space:pre-wrap;font-size:12px;margin:4px 0}}
</style></head><body>""")
    parts.append(f"<h1>重要信息提取报告 · 任务 {_esc(t.get('id'))}</h1>")
    parts.append(f"<div class='muted'>模式 {_esc(t.get('mode'))} ｜ 状态 {_esc(t.get('state'))} ｜ "
                 f"生成 {_esc(common.now_iso())} ｜ 输出根 {_esc(common.redact_path(t.get('out_root') or ''))}</div>")
    parts.append(f"<div class='banner'>{'可以格式化（等式全绿，四清单为空）' if ok else '不可格式化'} —— "
                 f"{'未发现未处理项' if ok else '；'.join(concl['reasons'])}</div>")
    # 敏感置顶
    parts.append("<h2>敏感文件清单（置顶）</h2><div class='sensitive'>")
    parts.append(f"<b>证件 {len(data['idcards'])} 个</b>（只列文件名，不提供缩略图）<br>")
    if data["idcards"]:
        parts.append("；".join(f"{_esc(x['name'])}" for x in data["idcards"][:200]))
    else:
        parts.append("无")
    parts.append(f"<br><b>凭证 {len(data['creds'])} 条</b>（账号脱敏，密码一律 ***，明文不出库）")
    if data["creds"]:
        parts.append("<table><tr><th>来源</th><th>URL</th><th>账号</th><th>状态</th><th>文件</th></tr>")
        for c in data["creds"][:200]:
            parts.append(f"<tr><td>{_esc(c['kind'] or c['source'])}</td><td>{_esc(c['url'][:120])}</td>"
                         f"<td>{_esc(c['user'])}</td><td>{_esc(c['state'])}</td><td>{_esc(c['file'])}</td></tr>")
        parts.append("</table>")
    parts.append("</div>")
    # 全类别统计（标题数量随枚举自动变化）
    _ncat = len(list(common.Category))
    parts.append(f"<h2>{_ncat} 类统计</h2><table><tr><th>类别</th><th>文件数</th><th>源体积</th><th>目录</th></tr>")
    total_n = total_b = 0
    for cat in common.Category:
        node = data["cat_stats"].get(cat.value) or {"count": 0, "bytes": 0}
        total_n += node["count"]
        total_b += node["bytes"]
        parts.append(f"<tr><td>{_esc(cat.value)}</td><td>{node['count']}</td>"
                     f"<td>{_esc(common.human_size(node['bytes']))}</td><td>out/{_esc(cat.value)}/</td></tr>")
    parts.append(f"<tr><th>合计</th><th>{total_n}</th><th>{_esc(common.human_size(total_b))}</th><th></th></tr></table>")
    for cat, node in data["cat_stats"].items():
        if cat not in common.CATEGORY_BY_NAME and node["count"]:
            parts.append(f"<div class='muted'>未识别类别留空：{_esc(cat)} × {node['count']}</div>")
    # 分卷
    parts.append("<h2>分卷清单</h2>")
    if data["volumes"]:
        parts.append("<table><tr><th>卷</th><th>文件数</th></tr>")
        for vol in sorted(data["volumes"]):
            parts.append(f"<tr><td>{_esc(vol)}</td><td>{data['volumes'][vol]}</td></tr>")
        parts.append("</table>")
    else:
        parts.append("<div class='muted'>无</div>")
    # 聊天数据画像（QQ / 微信）
    parts.append("<h2>聊天数据画像（QQ / 微信）</h2>")
    rows = data.get("chat_rows") or []
    if not rows:
        parts.append("<div class='muted'>本任务没有识别到聊天目录。若确实拷过 "
                     "tencent/MobileQQ、tencent/MicroMsg、WeChat Files 这类目录，"
                     "请确认 config.yaml 里 chat.enabled 为 true。</div>")
    else:
        from .chatdir import AREA_LABELS  # 局部导入：报告不依赖聊天模块也能出
        accounts: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            plat = str(r.get("platform") or "未识别")
            acct = str(r.get("account") or "默认账号")
            key = f"{plat}-{acct}" if plat != "未识别" else "未识别平台"
            node = accounts.setdefault(key, {"areas": {}, "n": 0, "bytes": 0})
            area = str(r.get("area") or "other")
            node["areas"][area] = node["areas"].get(area, 0) + int(r.get("n") or 0)
            node["n"] += int(r.get("n") or 0)
            node["bytes"] += int(r.get("bytes") or 0)
        parts.append("<table><tr><th>账号</th><th>内容分布</th><th>文件数</th><th>体积</th></tr>")
        for key, node in sorted(accounts.items()):
            cells = "；".join(f"{AREA_LABELS.get(a, a)} {n}"
                              for a, n in sorted(node["areas"].items(), key=lambda x: -x[1]))
            parts.append(f"<tr><td>{_esc(key)}</td><td>{_esc(cells)}</td>"
                         f"<td>{node['n']}</td><td>{_esc(common.human_size(node['bytes']))}</td></tr>")
        parts.append("</table>")
        parts.append("<div class='muted'>缩略图/表情/头像已单列到「聊天缩略图」——它们通常是聊天目录里"
                     "文件数最多、体积最小的一类，确认不需要可以直接整类删除；"
                     "聊天原图/视频/语音仍按图片/视频/音频归档，按账号分得清清楚楚。</div>")
        parts.append("<div class='muted'>消息库（EnMicroMsg.db / &lt;QQ号&gt;.db）是 SQLCipher 加密，"
                     "密钥不是登录密码，而是 md5(IMEI+uin) 前 7 位；未 root 的手机一般也拷不到这两个库。"
                     "需要解密请在 config.yaml 填 chat.imei / chat.uin，并放入 "
                     "bin\\sqlcipher\\sqlcipher.exe。</div>")
    # 四清单
    labels = [("pending", "未归类（未处理）"), ("failed", "失败"), ("skipped", "跳过"),
              ("enc_pending", "加密待解（等 key）")]
    for key, label in labels:
        rows = data["lists"].get(key) or []
        parts.append(f"<h2>{_esc(label)} · {len(rows)} 条（最多列 {_MAX_LIST} 条）</h2>")
        if not rows:
            parts.append("<div class='muted'>无</div>")
            continue
        parts.append("<table><tr><th>路径</th><th>大小</th><th>错误码</th><th>原因</th></tr>")
        for f in rows:
            parts.append(f"<tr><td>{_esc(f['rel_masked'])}</td>"
                         f"<td>{_esc(common.human_size(f.get('size') or 0))}</td>"
                         f"<td>{_esc(f.get('errcode'))}</td><td>{_esc(f.get('reason'))}</td></tr>")
        parts.append("</table>")
    # 源剩余
    parts.append("<h2>源目录剩余统计</h2><table><tr><th>根（脱敏）</th><th>剩余文件</th><th>剩余体积</th><th>说明</th></tr>")
    for r in data["remaining"]:
        parts.append(f"<tr><td>{_esc(r['root'])}</td><td>{_esc(r['files'] if r['files'] is not None else '-')}</td>"
                     f"<td>{_esc(common.human_size(r['bytes']) if r['bytes'] is not None else '-')}</td>"
                     f"<td>{_esc(r['note'])}</td></tr>")
    parts.append("</table>")
    # 等式结论
    by = eq.get("by_state") or {}
    parts.append("<h2>等式闭合结论</h2><table><tr><th>项</th><th>值</th></tr>")
    parts.append(f"<tr><td>扫描总数</td><td>{eq.get('total', 0)}</td></tr>")
    parts.append(f"<tr><td>已记账（终态）</td><td>{eq.get('settled', 0)}</td></tr>")
    parts.append(f"<tr><td>等式闭合</td><td>{'是' if eq.get('closed') else '否'}</td></tr>")
    parts.append(f"<tr><td>各状态</td><td>{_esc(json.dumps(by, ensure_ascii=False))}</td></tr>")
    parts.append(f"<tr><td>未处理错误</td><td>{eq.get('unhandled', 0)}</td></tr>")
    parts.append(f"<tr><td>结论</td><td><b style='color:{color}'>{'可以格式化' if ok else '不可格式化'}</b></td></tr></table>")
    if data["degraded"]:
        parts.append("<h2>降级说明</h2><ul>")
        for note in data["degraded"]:
            parts.append(f"<li>{_esc(note)}</li>")
        parts.append("</ul>")
    parts.append("<div class='muted'>本报告由本地工具生成，不含任何 key / 密码明文；证件仅计数量与文件名。</div>")
    parts.append("</body></html>")
    return "".join(parts)


def _write_csv(path: str, data: Dict[str, Any]) -> None:
    with open(common.lp(path), "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["task_id", "category", "volume", "state", "size", "errcode", "reason",
                    "path_masked", "inner_path", "from_archive", "ext_mismatch"])
        for f in data["files"]:
            w.writerow([data["task"].get("id"), f.get("category"), f.get("volume"), f.get("state"),
                        f.get("size"), f.get("errcode"), f.get("reason"), f.get("rel_masked"),
                        f.get("inner_path"), int(f.get("from_archive") or 0),
                        int(f.get("ext_mismatch") or 0)])


def _write_xlsx(path: str, data: Dict[str, Any], concl: Dict[str, Any]) -> bool:
    try:
        from vendor.xlsxwriter_lite import S, Workbook
    except Exception:  # noqa: BLE001 - 缺 vendor 时只是没有 xlsx，不拖死报告
        return False
    wb = Workbook()
    ws = wb.sheet("统计")
    ws.append(["类别", "文件数", "源体积"], S.HEAD)
    for cat in common.Category:
        node = data["cat_stats"].get(cat.value) or {"count": 0, "bytes": 0}
        ws.append([cat.value, node["count"], node["bytes"]], S.BODY)
    ws.append(["结论", "可以格式化" if concl["can_format"] else "不可格式化"], S.BOLD)
    for reason in concl["reasons"]:
        ws.append(["不可格式化原因", reason], S.BODY)
    ws.widths([16, 12, 14])
    vs = wb.sheet("分卷")
    vs.append(["卷", "文件数"], S.HEAD)
    for vol in sorted(data["volumes"]):
        vs.append([vol, data["volumes"][vol]], S.BODY)
    vs.widths([24, 10])
    ls = wb.sheet("清单")
    ls.append(["状态", "类别", "路径（脱敏）", "大小", "错误码", "原因"], S.HEAD)
    for key in ("pending", "failed", "skipped", "enc_pending"):
        for f in data["lists"].get(key) or []:
            ls.append([key, f.get("category"), f.get("rel_masked"), f.get("size"),
                       f.get("errcode"), f.get("reason")], S.BODY)
    ls.widths([12, 12, 48, 12, 14, 40])
    wb.save(common.lp(path))
    return True


def build_report(task_id: int, *, st: Optional[store_mod.Store] = None,
                 cfg: Optional[Dict[str, Any]] = None, out_root: str = "") -> Dict[str, Any]:
    """生成 HTML/CSV/XLSX 并返回结论。``out_root`` 缺省取任务记录里的输出根。"""
    cfg = cfg or common.load_config()
    own = st is None
    st = st or store_mod.Store(cfg=cfg)
    try:
        task = st.get_task(task_id) or {}
        if not task:
            raise ValueError(f"任务不存在: {task_id}")
        out_root = out_root or str(task.get("out_root") or os.path.join(common.project_root(), "out"))
        report_dir = os.path.join(out_root, "report", f"task_{int(task_id)}")
        os.makedirs(common.lp(report_dir), exist_ok=True)
        data = _collect(st, task_id, cfg)
        concl = close_equations(st, task_id)
        html_path = os.path.join(report_dir, "report.html")
        csv_path = os.path.join(report_dir, "report.csv")
        xlsx_path = os.path.join(report_dir, "report.xlsx")
        with open(common.lp(html_path), "w", encoding="utf-8") as fh:
            fh.write(_html(data, concl))
        _write_csv(csv_path, data)
        xlsx_ok = _write_xlsx(xlsx_path, data, concl)
        common.logx("INFO", "报告已生成", task_id=task_id, can_format=concl["can_format"],
                    html=common.redact_path(html_path))
        return {"task_id": int(task_id), "html": html_path, "csv": csv_path,
                "xlsx": xlsx_path if xlsx_ok else "", "xlsx_ok": xlsx_ok,
                "conclusion": "可以格式化" if concl["can_format"] else "不可格式化",
                "can_format": concl["can_format"], "reasons": concl["reasons"],
                "equations": concl["equations"], "stats": data["cat_stats"],
                "counts": {k: len(v) for k, v in data["lists"].items()},
                "idcards": len(data["idcards"]), "creds": len(data["creds"])}
    finally:
        if own:
            st.close()


def render_live(task_id: int, *, st: Optional[store_mod.Store] = None,
                cfg: Optional[Dict[str, Any]] = None) -> str:
    """跑任务时的**轻量实时报告**：只做几条聚合查询，不读全表、不扫源目录。

    完整报告要 1~2 秒（几万行逐条过一遍 Python），跑任务时每 5 秒刷一次会把库锁占满；
    这个版本只给「N 类统计 + 分卷 + 各状态」，几十毫秒就能出，专供自动刷新用。
    """
    cfg = cfg or common.load_config()
    own = st is None
    st = st or store_mod.Store(cfg=cfg)
    try:
        t = st.get_task(task_id) or {}
        eq = st.verify_equations(task_id)
        cat: Dict[str, Dict[str, int]] = {}
        vols: Dict[str, int] = {}
        sql = ("SELECT category, volume, COUNT(*) AS n, COALESCE(SUM(size),0) AS b"
               " FROM files WHERE task_id=? AND state='placed' GROUP BY category, volume")
        for r in st.conn.execute(sql, (int(task_id),)).fetchall():
            node = cat.setdefault(str(r["category"] or ""), {"count": 0, "bytes": 0})
            node["count"] += int(r["n"])
            node["bytes"] += int(r["b"])
            vol = str(r["volume"] or "")
            if vol:
                vols[vol] = vols.get(vol, 0) + int(r["n"])
        ncat = len(list(common.Category))
        parts = [f"<!doctype html><html><head><meta charset='utf-8'><title>实时统计 · 任务 {_esc(task_id)}</title>",
                 "<style>body{font-family:system-ui,'Microsoft YaHei',sans-serif;margin:16px;color:#1f2328}"
                 "table{border-collapse:collapse;width:100%;font-size:13px}"
                 "th,td{border:1px solid #d0d7de;padding:5px 8px;text-align:left}"
                 "th{background:#f6f8fa}.muted{color:#57606a;font-size:12px}</style></head><body>"]
        parts.append(f"<h3>任务 {_esc(task_id)} · 实时统计（每 5 秒自动刷新）</h3>")
        _tot = int(eq.get("total", 0) or 0)
        _pending = int((eq.get("by_state") or {}).get("pending", 0) or 0)
        _pct = f"{(_tot - _pending) * 100.0 / _tot:.1f}%" if _tot else "—"
        parts.append(f"<div class='muted'>状态 {_esc(t.get('state'))} ｜ 完成度 {_pct}"
                     f"（{(max(0, _tot - _pending))}/{_tot}） ｜ 扫描 {_tot} ｜ "
                     f"已记账 {eq.get('settled', 0)} ｜ 闭合 {'是' if eq.get('closed') else '否'} ｜ "
                     f"未处理 {eq.get('unhandled', 0)} ｜ 生成 {_esc(common.now_iso())}</div>")
        parts.append(f"<h4>{ncat} 类统计（已落盘）</h4><table><tr><th>类别</th><th>文件数</th><th>源体积</th></tr>")
        total_n = total_b = 0
        for c in common.Category:
            node = cat.get(c.value) or {"count": 0, "bytes": 0}
            total_n += node["count"]
            total_b += node["bytes"]
            parts.append(f"<tr><td>{_esc(c.value)}</td><td>{node['count']}</td>"
                         f"<td>{_esc(common.human_size(node['bytes']))}</td></tr>")
        parts.append(f"<tr><th>合计</th><th>{total_n}</th><th>{_esc(common.human_size(total_b))}</th></tr></table>")
        parts.append("<h4>各状态</h4><table><tr><th>状态</th><th>文件数</th></tr>")
        for k, v in sorted((eq.get("by_state") or {}).items()):
            parts.append(f"<tr><td>{_esc(k)}</td><td>{v}</td></tr>")
        parts.append("</table>")
        if vols:
            parts.append("<h4>分卷</h4><table><tr><th>卷</th><th>文件数</th></tr>")
            for vol in sorted(vols):
                parts.append(f"<tr><td>{_esc(vol)}</td><td>{vols[vol]}</td></tr>")
            parts.append("</table>")
        parts.append("<div class='muted'>这是实时简表；要完整报告（敏感清单/聊天画像/等式结论）"
                     "点上面的「打开报告」</div></body></html>")
        return "".join(parts)
    finally:
        if own:
            st.close()


def render_html(task_id: int, *, st: Optional[store_mod.Store] = None,
                cfg: Optional[Dict[str, Any]] = None) -> str:
    """直接返回 HTML 文本（Web 用；不落盘）。"""
    cfg = cfg or common.load_config()
    own = st is None
    st = st or store_mod.Store(cfg=cfg)
    try:
        data = _collect(st, task_id, cfg)
        return _html(data, close_equations(st, task_id))
    finally:
        if own:
            st.close()


def export_creds_csv(st: store_mod.Store, task_id: int, path: str, *, confirm: bool = False) -> Optional[str]:
    """导出凭证 CSV。**默认拒绝明文**：必须 ``confirm=True``（Web 二次确认）才写密码列。"""
    if not confirm:
        common.logx("WARN", "拒绝导出凭证明文：缺少二次确认", task_id=task_id)
        return None
    rows = st.list_creds(task_id)
    with open(common.lp(path), "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["source", "kind", "url", "user", "secret", "secret_state", "file_path", "line", "note"])
        for r in rows:
            w.writerow([r.get("source"), r.get("kind"), r.get("url"), r.get("user"),
                        r.get("secret"), r.get("secret_state"), r.get("file_path"),
                        r.get("line"), r.get("note")])
    st.audit(task_id, "cred_parse", os.path.basename(path), "ok", "用户二次确认后导出明文")
    return path
