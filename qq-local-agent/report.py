# -*- coding: utf-8 -*-
"""report -- QQ 媒体接收报告（纯只读，不写任何文件）。

回答「这段时间有没有收到媒体」，并指出更关键的一件事：
哪些媒体只下载了预览图 / 视频封面，原件还没落盘（需在 QQ 里点开才会下载）。

报告内容：
  1) 常驻日志：最后启动、最后自动新增、最后轮次；
  2) 已归集：state / manifest / output 三者数量与一致性；
  3) 时间窗内缓存新写入：区分 Ori 原件与 Thumb 预览；
  4) 「只有预览、没有原件」分组清单（可据此去 QQ 点开）；
  5) 当前可归集但未处理的数量（估算，以 _备用\试运行-只报告.cmd 为准）。

红线：只读；不碰 QQ 界面、不发窗口消息、不加载 UIA、不联网、不删源、不写盘。
"""
import argparse
import collections
import datetime
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import media_sink as M  # noqa: E402
import run  # noqa: E402

# _0 / _720 是图片与视频封面，_750 是群里「文件」的预览图
THUMB_RE = re.compile(r"^(?P<stem>.+?)_(?:0|720|750)\.(?:jpg|jpeg|png|gif|webp)$", re.I)
LOG_ROUND = re.compile(r"第 (\d+) 轮")
LOG_NEW = re.compile(r"第 (\d+) 轮：新增 (\d+) 个文件")


# ---------------- 纯函数（可单测） ----------------

def is_thumb(rel):
    """相对路径里含 Thumb 目录即为预览/封面，不是原件。"""
    return "/Thumb" in "/" + rel.replace("\\", "/")


def stem_of(filename):
    """缩略图名 → 原件 stem。xxx_0.jpg / xxx_720.png → xxx；非缩略图返回空串。"""
    m = THUMB_RE.match(os.path.basename(filename))
    return m.group("stem") if m else ""


def kind_of(rel):
    """按所在目录给出可读类别。"""
    p = rel.replace("\\", "/")
    if p.startswith("Video/"):
        return "视频封面" if is_thumb(rel) else "视频原件"
    if p.startswith("Pic/"):
        return "图片预览" if is_thumb(rel) else "图片原件"
    if p.startswith("Ptt/"):
        return "语音预览" if is_thumb(rel) else "语音"
    if p.startswith("File/"):
        return "文件预览" if is_thumb(rel) else "群文件本体"
    if p.startswith("Emoji/"):
        return "表情预览" if is_thumb(rel) else "表情"
    return "其它"


def parse_log(lines):
    """从 serve.log 文本行解析最后启动 / 最后自动新增 / 最后轮次。"""
    out = {"last_start": "", "last_new": "", "last_round": "", "new_total": 0}
    for ln in lines:
        s = ln.strip()
        if "启动（间隔" in s:
            out["last_start"] = s
        if "新增" in s and "个文件" in s and "无新增" not in s:
            m = LOG_NEW.search(s)
            if m:
                out["last_new"] = s
                out["new_total"] += int(m.group(2))
        m = LOG_ROUND.search(s)
        if m:
            out["last_round"] = m.group(1)
    return out


def pending(rows, state, min_kb=20, with_emoji=False):
    """可归集但状态里没有的候选（估算：不做内容指纹去重）。

    语音只有 4~6KB，与 media_sink 保持一致：音频不受 20KB 阈值限制。
    2026-11-15：表情包默认不收，这里也必须一起排除，否则报告会一直显示
    「还有 N 个待收」，而那 N 个是故意不收的群签到表情（用户会以为漏收）。
    """
    return [r for r in rows
            if (with_emoji or r.get("source") != M.EMOJI_SOURCE)
            and r["size"] >= M.size_floor(r.get("category", ""), min_kb)
            # state 的键是「号|相对路径」（多号改造后），单用 rel 会全判成待收
            and ("%s|%s" % (r.get("uin", ""), r["rel"])) not in state
            and r["rel"] not in state]


def orphan_previews(all_files):
    """只有预览/封面、全缓存里找不到同名原件 stem 的分组。

    返回 [(stem, [文件 dict...])]，按最新时间倒序。
    """
    ori_stems = set()
    for f in all_files:
        if not is_thumb(f["rel"]):
            ori_stems.add(os.path.splitext(os.path.basename(f["rel"]))[0])
    groups = collections.defaultdict(list)
    for f in all_files:
        if not is_thumb(f["rel"]):
            continue
        stem = stem_of(f["rel"])
        if stem and stem not in ori_stems:
            groups[stem].append(f)
    return sorted(groups.items(), key=lambda kv: -max(x["mtime"] for x in kv[1]))


def fmt_time(ts):
    return time.strftime("%m-%d %H:%M:%S", time.localtime(ts)) if ts else "-"


def fmt_size(n):
    return "%.1f KB" % (n / 1024.0) if n < 1024 * 1024 else "%.2f MB" % (n / 1024.0 / 1024.0)


# ---------------- IO（只读） ----------------

def walk_all(base):
    """缓存目录下全部文件，不过滤格式与体积（盘点要看全貌）。"""
    out = []
    for kind in M.CACHE_SUBDIRS:
        top = os.path.join(base, kind)
        if not os.path.isdir(top):
            continue
        for dp, _, fn in os.walk(top):
            for f in fn:
                p = os.path.join(dp, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if not os.path.isfile(p) or st.st_size == 0:
                    continue
                out.append({"abs": p, "rel": os.path.relpath(p, base),
                            "size": st.st_size, "mtime": st.st_mtime})
    return out


def count_lines(path):
    if not os.path.isfile(path):
        return 0
    try:
        with open(path, "r", encoding="utf-8") as f:
            return sum(1 for ln in f if ln.strip())
    except OSError:
        return 0


def walk_legacy(base):
    """老版 QQ（QQ9 内核）的媒体文件盘点 —— 结构与新版完全不同。"""
    out = []
    for rel_top, _src in M.LEGACY_SOURCES:
        top = os.path.join(base, *rel_top.split("/"))
        if not os.path.isdir(top):
            continue
        for dp, _, fn in os.walk(top):
            for f in fn:
                p = os.path.join(dp, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if not os.path.isfile(p) or st.st_size == 0:
                    continue
                out.append({"abs": p, "rel": os.path.relpath(p, base),
                            "size": st.st_size, "mtime": st.st_mtime})
    return out


def build(cfg, since_ts, limit=12):
    p = run.resolve(cfg)
    uins = p.get("uins") or [p["uin"]]
    # 多号：把每个号的文件盘点合并（新版走 nt_qq/nt_data，老版走 Video/Image/…）
    # 老号历史动辄几千上万张，全量 stat/sniff 会让报告卡几分钟 —— 所以老号只盘点
    # 最近 7 天（或 --since 给的时间窗），与归集器的默认策略保持一致。
    legacy_since = since_ts or (time.time() - 7 * 86400)
    all_files, rows, bases = [], [], []
    for u in uins:
        if M.has_nt_layout(p["data_root"], u):
            base_u = os.path.join(p["data_root"], u, "nt_qq", "nt_data")
            fs = walk_all(base_u)
            try:
                rs, _b, _lay = M.scan_any(p["data_root"], u, 0, False, False)
            except Exception:
                rs = []
        else:
            base_u = os.path.join(p["data_root"], u)
            try:
                rs, _b = M.scan_legacy(p["data_root"], u, legacy_since, False, False)
            except Exception:
                rs = []
            fs = [{"abs": r["abs"], "rel": r["rel"], "size": r["size"],
                   "mtime": r["mtime"]} for r in rs]
        bases.append((u, base_u))
        all_files.extend(fs)
        for r in rs:
            r["uin"] = u
        rows.extend(rs)
    base = bases[0][1] if bases else ""
    recent = [f for f in all_files if f["mtime"] >= since_ts]
    recent.sort(key=lambda x: -x["mtime"])

    try:
        state = M.load_state(p["state"])
    except Exception:
        state = {}
    try:
        manifest = [json.loads(ln) for ln in open(p["manifest"], encoding="utf-8") if ln.strip()]
    except Exception:
        manifest = []
    out_count = sum(len(fn) for _, _, fn in os.walk(p["out"])) if os.path.isdir(p["out"]) else 0
    out_bytes = 0
    for dp, _, fn in os.walk(p["out"]):
        for f in fn:
            try:
                out_bytes += os.stat(os.path.join(dp, f)).st_size
            except OSError:
                pass

    try:
        with open(os.path.join(HERE, "serve.log"), encoding="utf-8", errors="ignore") as f:
            loginfo = parse_log(f.readlines()[-4000:])
    except OSError:
        loginfo = parse_log([])

    rows_scan = rows
    return {
        "paths": p, "base": base, "all": all_files, "recent": recent,
        "state": state, "manifest": manifest,
        "out_count": out_count, "out_bytes": out_bytes,
        "log": loginfo, "pending": pending(rows_scan, state),
        "orphans": orphan_previews(all_files), "limit": limit,
        "since": since_ts,
        "bases": bases,
    }


def render(rep):
    p = rep["paths"]
    L = []
    add = L.append
    add("=" * 64)
    add(" QQ 媒体接收报告（纯只读，不写任何文件）")
    add("=" * 64)
    add(" 生成时间 : " + datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    add(" 缓存账号 : " + "、".join(p.get("uins") or [p["uin"]]))
    add(" 缓存根   : " + p["data_root"])
    add(" 统计起点 : " + fmt_time(rep["since"]))
    add("")
    add("[常驻日志]")
    add("  最后启动 : " + (rep["log"]["last_start"] or "无记录"))
    add("  最后新增 : " + (rep["log"]["last_new"] or "本段日志内无新增"))
    add("  最后轮次 : 第 %s 轮" % (rep["log"]["last_round"] or "-"))
    add("  日志内累计自动新增 : %s 个" % rep["log"]["new_total"])
    add("")
    add("[已归集]")
    add("  state %s 条 | manifest %s 行 | output %s 个 / %s" %
        (len(rep["state"]), len(rep["manifest"]), rep["out_count"], fmt_size(rep["out_bytes"])))
    # state 会为「内容重复」的缓存多记一条（out 为空、不产文件），
    # 所以一致性只比对真正落盘的 manifest 与 output，不能拿 state 直接比。
    # manifest 里可能是历史流水（表情包归档、语音清理后文件已不在），
    # 2026-11-16 起按「dst 是否仍在磁盘上」判定，失联行单独计数不再算不一致。
    dups = sum(1 for v in rep["state"].values() if not v.get("out"))
    landed = 0
    lost = 0
    for m in rep["manifest"]:
        d = m.get("dst") or ""
        if d and os.path.isfile(os.path.join(p["out"], d.replace("/", os.sep))):
            landed += 1
        else:
            lost += 1
    ok = landed == rep["out_count"]
    add("  一致性   : " + ("一致" if ok else "不一致，建议双击 自动收集-开关.cmd 收一次")
        + "（manifest 在册 %s / output %s）" % (landed, rep["out_count"]))
    if lost:
        add("  manifest 另有 %s 行指向已不在 output 的文件（归档表情/清理语音留下的流水）"
            % lost)
    if dups:
        add("  state 另记内容重复 %s 条（不产文件，属正常）" % dups)
    byday = collections.Counter()
    for m in rep["manifest"]:
        ts = m.get("cache_mtime") or 0
        byday[datetime.date.fromtimestamp(ts).isoformat() if ts else "未知"] += 1
    if byday:
        add("  按缓存日期 : " + ", ".join("%s: %s" % kv for kv in sorted(byday.items())[-8:]))
    add("")
    recent = rep["recent"]
    ori = [f for f in recent if not is_thumb(f["rel"])]
    pre = [f for f in recent if is_thumb(f["rel"])]
    add("[本时段缓存新写入]  共 %s 个：原件 %s 个 / 预览 %s 个" % (len(recent), len(ori), len(pre)))
    bykind = collections.Counter(kind_of(f["rel"]) for f in recent)
    if bykind:
        add("  按类别 : " + ", ".join("%s %s" % kv for kv in bykind.most_common()))
        add("  ↑ 归集范围只含 图片 + 视频（2026-11-16 起语音与群文件不再收）；")
        add("    预览多说明原件还没被 QQ 下载，看完/点开对应消息后会自己补上。")
    for f in ori[:rep["limit"]]:
        add("  原件 %s  %8s  %s  %s" %
            (fmt_time(f["mtime"]), fmt_size(f["size"]), kind_of(f["rel"]), f["rel"]))
    for f in pre[:rep["limit"]]:
        add("  预览 %s  %8s  %s  %s" %
            (fmt_time(f["mtime"]), fmt_size(f["size"]), kind_of(f["rel"]),
             os.path.basename(f["rel"])))
    if len(recent) > rep["limit"] * 2:
        add("  ...（清单截断，共 %s 个）" % len(recent))
    add("")
    orphans = [(s, fs) for s, fs in rep["orphans"]
               if max(x["mtime"] for x in fs) >= rep["since"]]
    add("[只有预览、没有原件]  本时段 %s 组 / 全缓存 %s 组" %
        (len(orphans), len(rep["orphans"])))
    add("  QQ 客户端只下载了预览图或视频封面，原件还没进 nt_data；归集器收不到不存在的文件，这不是漏收。")
    add("  判定依据：预览名去掉 _0 / _720 后缀后与 Ori 原件同名；无同名原件即视为未下载。")
    add("  在 QQ 里点开对应聊天记录 / 视频后，原件才会下载并被自动归集。")
    for stem, fs in orphans[:rep["limit"]]:
        fs = sorted(fs, key=lambda x: -x["mtime"])
        add("  %s  %-5s  %s  等 %s 个预览  例：%s" %
            (fmt_time(fs[0]["mtime"]), kind_of(fs[0]["rel"]), stem[:16],
             len(fs), os.path.basename(fs[0]["rel"])))
    add("")
    add("[当前待收]")
    add("  可归集但未进入 state 的原件：%s 个（估算，不含内容指纹去重）" % len(rep["pending"]))
    for r in rep["pending"][:5]:
        add("    %s  %s" % (fmt_size(r["size"]), r["rel"]))
    if not rep["pending"]:
        add("  无。当前缓存里的合格原件都已归集。")
    add("")
    add("提示：报告只读。要真正落盘用 自动收集-开关.cmd；常驻已在跑时无需任何操作。")
    add("=" * 64)
    return "\n".join(L)


def main(argv=None):
    ap = argparse.ArgumentParser(description="QQ 媒体接收报告（纯只读）")
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--since", default="", help="YYYY-MM-DD，统计该日期之后写入的缓存")
    ap.add_argument("--hours", type=int, default=24, help="未指定 --since 时回看多少小时，默认 24")
    ap.add_argument("--limit", type=int, default=12, help="每类清单最多列几条")
    args = ap.parse_args(argv)

    if args.since:
        since_ts = datetime.datetime.strptime(args.since, "%Y-%m-%d").timestamp()
    else:
        since_ts = time.time() - args.hours * 3600
    try:
        cfg = run.load_cfg(args.config)
    except Exception as e:
        print("[错误] 配置读取失败：", e)
        return 2
    print(render(build(cfg, since_ts, args.limit)))
    return 0


if __name__ == "__main__":
    import procutil as _pu          # 输出编码兜底：群名/文件名带 emoji 时不许崩
    _pu.harden_stdio()
    sys.exit(main())
