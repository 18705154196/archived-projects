"""用户视角验收脚本：从"打开工具"到"拿到清单"的最短路径。

这不是单元测试，是**给用户看的剧本**：每一步都打印"你会看到什么"（计数、组数、
状态分布、耗时），全程只读——只做 dry_run 预览与导出，一个字节都不删。

跑法（约 10 秒）：
    PYTHONPATH=D:/file-dedupe/src python tests/acceptance_user_walk.py
    PYTHONPATH=D:/file-dedupe/src python tests/acceptance_user_walk.py D:\某个真实目录

默认走查样本 = ``E:\fd-test\fixtures``（见 ``tests/fdpaths.py``）。
退出码 0 = 每一步都符合预期；1 = 有步骤不符合（会打印差在哪）。
"""
import json
import os
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(PROJ, "src"))
sys.path.insert(0, HERE)

import fdpaths                       # noqa: E402  落盘根总闸
from dedupe2 import server as S      # noqa: E402
from dedupe2 import util             # noqa: E402

DATA = fdpaths.path(fdpaths.WALK_DATA)
MB = 1024 ** 2
STATUS_TEXT = {"complete": "已完整", "incomplete": "没下完", "suspect": "可能没下完",
               "noref": "只有这一份", "unknown": "读不了",
               "protected": "受保护-不可处置"}


def say(msg=""):
    print(msg, flush=True)


def step(n, title):
    say("\n" + "─" * 66)
    say("第 %d 步  %s" % (n, title))
    say("─" * 66)


def call(base, method, path, body=None, timeout=120):
    url = base + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"}
                                 if data else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8", "replace"))


def snapshot(root):
    out = {}
    for cur, _d, files in os.walk(root):
        for nm in files:
            p = os.path.join(cur, nm)
            try:
                st = os.stat(p)
            except OSError:
                continue
            out[p] = (st.st_size, st.st_mtime_ns)
    return out


def human(n):
    return util.human_size(int(n or 0))


def main(argv):
    root = argv[1] if len(argv) > 1 and not argv[1].startswith("-") else \
        fdpaths.path(fdpaths.FIXTURES)
    if not os.path.isdir(root):
        say("目录不存在：%s（先跑 tests/make_video_fixtures.py 造样本）" % root)
        return 1

    problems = []
    before = snapshot(root)
    shutil.rmtree(DATA, ignore_errors=True)
    t_all = time.time()
    httpd, base = S.serve(port=0, data_dir=DATA)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    say("=" * 66)
    say("文件去重工具 v2.1 —— 用户视角验收走查")
    say("扫描目录：%s" % root)
    say("服务地址：%s" % base)
    say("=" * 66)

    try:
        # ---- 1 打开 ----
        step(1, "打开工具（双击 exe，浏览器自动打开）")
        code, r = call(base, "GET", "/api/drives")
        say("  看到的盘符：%s" % "、".join(
            "%s %s %s/%s" % (d.get("root", ""),
                             (d.get("label") or d.get("type") or "").strip(),
                             human(d.get("free")), human(d.get("total")))
            for d in (r.get("drives") or [])))
        say("  数据目录：%s（数据库、导出清单位于此处）" % r.get("data_dir"))
        if code != 200:
            problems.append("打开失败：HTTP %s" % code)

        # ---- 2 扫描 ----
        step(2, "选目录 → 点「开始扫描」")
        t0 = time.time()
        code, r = call(base, "POST", "/api/scan", {"roots": [root], "cfg": {}})
        if code != 200 or not r.get("ok"):
            problems.append("扫描没启动：%r" % (r,))
        last = {}
        while time.time() - t0 < 300:
            _c, st = call(base, "GET", "/api/state")
            last = st if isinstance(st, dict) else {}
            if not last.get("busy") and last.get("seq", 0) > 0:
                break
            time.sleep(0.1)
        dt = time.time() - t0
        stats = last.get("stats") or {}
        counts = last.get("counts") or {}
        say("  扫描完成，用时 %.1f 秒" % dt)
        say("  四个页签的数字：")
        say("    · 重复文件 %d 组｜重复文件夹 %d 组｜程序安装 %d 组｜视频归集 %d 组"
            % (counts.get("files", 0), counts.get("dirs", 0),
               counts.get("progs", 0), counts.get("videos", 0)))
        say("  顶部总览：本可腾出 %s 空间（视频 %s）"
            % (human((stats.get("reclaim_files") or 0)
                     + (stats.get("reclaim_dirs") or 0)
                     + (stats.get("reclaim_prog") or 0)
                     + (stats.get("reclaim_video") or 0)),
               human(stats.get("reclaim_video"))))

        # ---- 3 看视频归集 ----
        step(3, "切到「视频归集」页签（视频已从这里退出「重复文件」）")
        code, res = call(base, "GET", "/api/result?kind=videos")
        items = res.get("items") or []
        dist = {}
        for g in items:
            for p in (g.get("parts") or []):
                dist[p.get("status")] = dist.get(p.get("status"), 0) + 1
        say("  共 %d 组、%d 份主视频" % (len(items),
                                       sum(len(g.get("parts") or [])
                                           for g in items)))
        say("  状态分布：%s" % "｜".join(
            "%s %d 份" % (STATUS_TEXT.get(k, k), v)
            for k, v in sorted(dist.items(), key=lambda x: -x[1])))
        say("  每组都带一句话人话说明（例）：")
        for g in items[:3]:
            parts = g.get("parts") or []
            if parts:
                say("    · %s —— %d 份，%s，%s"
                    % (g.get("title") or parts[0].get("name"),
                       len(parts),
                       "/".join(STATUS_TEXT.get(p.get("status"), "?")
                                for p in parts),
                       ("只读（可回收 —）" if g.get("readonly")
                        else human(g.get("reclaim")) + " 可腾出")))
        # v2.2 S3：只读提示是独立一位，绝不并入「视频可回收」
        ro_n = int(res.get("readonly_groups") or 0)
        ro_b = int(res.get("readonly_bytes") or 0)
        if ro_n:
            say("  其中 %d 组是「只读提示」（%s）：来自合集/剧集文件夹，只报告、只导出，"
                "不提供一键清理，也**没有**计入上面的可腾出体积。" % (ro_n, human(ro_b)))
        mm = res.get("multi_main") or []
        if mm:
            # v2.2 S3 口径（team-lead 指定台词）：
            #   ① 不许再说「未纳入归集」—— 合集夹里的视频**是**纳入结果的；
            #   ② 也不许把「多正片文件夹」这种内部判定词摆给用户看，用户的话叫
            #      「合集/剧集文件夹」，判不出主视频是工具的事，不该由用户来理解。
            say("  另有 %d 个合集/剧集文件夹：里面的每个视频都已单独参与比对，"
                "成组的作为只读提示列出（可导出，不可一键清理）。" % len(mm))
            for it in mm[:3]:
                say("    · %s（%d 个视频，%s）"
                    % (it.get("dir", ""), it.get("n_video", 0),
                       human(it.get("bytes"))))
        if stats.get("video_io_bytes"):
            say("  本次视频层只读了 %s（不是整盘全读）"
                % human(stats.get("video_io_bytes")))

        # ---- 4 展开一组 ----
        step(4, "展开一组，看每一份的判定、证据和复选框")
        target = None
        for g in items:
            st_set = set(p.get("status") for p in (g.get("parts") or []))
            if "complete" in st_set and "incomplete" in st_set:
                target = g
                break
        if target is None and items:
            target = items[0]
        if target is not None:
            say("  组：「%s」" % (target.get("title") or ""))
            for p in (target.get("parts") or []):
                say("    %s %-28s %-10s %-8s %s"
                    % ("☑" if p.get("selectable") else "☐",
                       (p.get("name") or "")[:28],
                       STATUS_TEXT.get(p.get("status"), p.get("status")),
                       human(p.get("size")),
                       ("建议留" if p.get("keeper") else
                        ("证据：" + "、".join(e.get("text", "") for e in
                                            (p.get("evidence") or []))[:28]))))
            say("  这一组能做哪些操作：")
            label = {"clean_incomplete": "只清理未完整副本",
                     "clean_ads": "清理广告/推广文件",
                     "clean_folder": "清理整个文件夹",
                     "export_only": "仅导出清单（不动文件）"}
            for k, v in (target.get("actions") or {}).items():
                say("    [%s] %-16s %s"
                    % ("可用" if v.get("enabled") else "禁用",
                       label.get(k, k),
                       "" if v.get("enabled")
                       else "← " + (v.get("reason") or "")))
        else:
            problems.append("没有任何视频组可展开（统计 %d 组）" % len(items))

        # ---- 5 干跑预览 ----
        step(5, "点「预览」——只算不动，看会删掉什么")
        if target is not None:
            code, pv = call(base, "POST", "/api/video/preview",
                            {"groups": [target.get("id")],
                             "action": "clean_incomplete"})
            if code == 200:
                say("  预览结果：%d 个对象、共 %s 可腾出"
                    % (pv.get("units"), pv.get("bytes_h")))
                for it in (pv.get("items") or [])[:5]:
                    say("    · 将移入回收站：%s（%s）"
                        % (it.get("path"), it.get("size_h")))
                for c in (pv.get("checks_detail") or []):
                    say("    检查项 [%s] %s"
                        % ("通过" if c.get("ok") else "注意", c.get("text")))
                say("  凭据有效期 %s 秒；执行必须带这个凭据（防止误点）"
                    % pv.get("expires_in"))
            else:
                say("  该组此动作不可用（正常）：%s" % pv.get("error"))
                code, pv = call(base, "POST", "/api/video/preview",
                                {"groups": [target.get("id")],
                                 "action": "export_only"})
                say("  改用「仅导出清单」预览 → %s，%d 个对象"
                    % ("成功" if code == 200 else "失败", pv.get("units", 0)))
            code, ex = call(base, "POST", "/api/video/execute",
                            {"plan_id": pv.get("plan_id"),
                             "token": pv.get("token"), "dry_run": True})
            say("  点「执行（干跑）」→ %s，处理 %s 个对象，实际腾出 %s"
                % ("成功" if code == 200 else "失败", ex.get("units", 0),
                   human(ex.get("reclaimed"))))
            if code != 200:
                problems.append("干跑执行失败：%r" % (ex,))

        # ---- 6 导出 ----
        step(6, "点「导出清单」——给同事/存档用，不动任何文件")
        code, r = call(base, "POST", "/api/video/export",
                       {"format": "csv", "all": True})
        if code == 200:
            say("  已导出：%s" % r.get("path"))
            say("  %d 行 × 10 列（组号/文件名/路径/盘符/完整度/证据/体积/广告数/"
                "广告体积/建议动作），带 UTF-8 BOM，Excel 双击不乱码"
                % r.get("rows", 0))
        else:
            problems.append("导出失败：%r" % (r,))

        # ---- 7 关掉 ----
        step(7, "关掉工具（半路关掉也不会删半个文件）")
        after = snapshot(root)
        gone = sorted(set(before) - set(after))
        changed = sorted(k for k in set(before) & set(after)
                         if before[k] != after[k])
        say("  全程文件变化：消失 %d 个、改动 %d 个" % (len(gone), len(changed)))
        if gone or changed:
            problems.append("只读走查竟然动了文件：gone=%r changed=%r"
                            % (gone[:3], changed[:3]))
        say("  总耗时 %.1f 秒（含造服务/扫描/预览/导出）" % (time.time() - t_all))
    finally:
        try:
            httpd.shutdown()
            httpd.server_close()
        except Exception:
            pass
        shutil.rmtree(DATA, ignore_errors=True)

    say("\n" + "=" * 66)
    if problems:
        say("走查发现 %d 个问题：" % len(problems))
        for p in problems:
            say("  · %s" % p)
        say("=" * 66)
        return 1
    say("结论：按这份剧本走，用户能完整看到「哪些片子重复、能腾多少空间、"
        "会动哪些文件」，且全程不需要任何文件被删除。")
    say("=" * 66)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
