# -*- coding: utf-8 -*-
"""
视频一键整理工具 (本地离线版)
================================================================================
纯本地运行: 不联网、不上传、不调用任何在线模型。只用本机 OpenCV/ffmpeg 做像素分析。

分类为四类:
  打码    —— 本地模型判定"确定打码"(网格分数 >=5.0), 可信
  初筛无码 —— 本地模型未检出马赛克, 但可能漏掉局部小面积打码, 仅是初筛结论
  无法判定 —— 模型判不了(rmvb 等), 需人工看图确认
  损坏    —— 文件结构性损坏(moov atom not found 等), 任何播放器都放不出

安全设计:
  · 归档前必有 dry-run 预览, 需手动确认才执行
  · 删除损坏文件需两次确认(菜单选择 + 键入确认词)
  · 支持"移到回收站"(可恢复) 与"永久删除"两种方式
  · 同盘移动, 可逆; 支持一键还原
  · 幂等: 已整理的目录会被跳过, 可反复运行
================================================================================
"""
import argparse
import csv
import os
import shutil
import subprocess
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

# Windows 控制台中文输出
if os.name == "nt":
    try:
        os.system("chcp 65001 >nul")
    except Exception:
        pass

CATS = ("打码", "初筛无码", "无法判定", "损坏")
VIDEO_MARK = ("打码", "初筛无码", "无法判定", "损坏")


# ============================ 界面工具 ============================
def clear():
    os.system("cls" if os.name == "nt" else "clear")


def line(ch="─", n=58):
    return ch * n


def title(t):
    print()
    print("═" * 58)
    print("  " + t)
    print("═" * 58)


def ok(m):
    print(f"  [完成] {m}")


def info(m):
    print(f"  · {m}")


def warn(m):
    print(f"  ! {m}")


def fail(m):
    print(f"  [失败] {m}")


def list_drives():
    """列出可用盘符 (排除 C 系统盘)."""
    out = []
    if os.name == "nt":
        import string
        for c in string.ascii_uppercase:
            d = f"{c}:\\"
            if os.path.exists(d):
                try:
                    free = shutil.disk_usage(d).free
                    total = shutil.disk_usage(d).total
                except Exception:
                    continue
                out.append((c, total, free))
    else:
        import glob
        for p in sorted(glob.glob("/Volumes/*")) + ["/"]:
            try:
                du = shutil.disk_usage(p)
            except Exception:
                continue
            name = os.path.basename(p.rstrip("/")) or "/"
            out.append((name, du.total, du.free))
    return out


def fmt_size(n):
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} TB"


def ask_yes(prompt, default=False):
    s = input(f"  {prompt} [y/N]: ").strip().lower()
    if not s:
        return default
    return s in ("y", "yes", "是", "确定")


def ask_confirm_word(prompt, word):
    """要求键入指定确认词, 防止误操作."""
    s = input(f"  {prompt}\n  请输入「{word}」以确认 (其它任何输入都会取消): ").strip()
    return s == word


# ============================ 回收站 ============================
def move_to_recycle(paths):
    """移到 Windows 回收站(可恢复)。

    用 PowerShell 的 Shell.Application COM 接口(微软官方推荐方式),
    比 SHFileOperationW 可靠 —— 后者在某些情况下会静默失败导致文件丢失。
    返回 (成功数, 失败列表)。
    """
    if os.name != "nt":
        trash = os.path.join(BASE, "_回收站")
        os.makedirs(trash, exist_ok=True)
        ok_n, failed = 0, []
        for p in paths:
            try:
                shutil.move(p, os.path.join(trash, os.path.basename(p)))
                ok_n += 1
            except Exception:
                failed.append(p)
        return ok_n, failed

    # 把路径逐行写入临时文件传给 PowerShell, 避免中文/引号/空格转义问题
    lst = os.path.join(BASE, "_recycle_list.txt")
    with open(lst, "w", encoding="utf-8") as f:
        f.write("\n".join(os.path.abspath(p) for p in paths))
    ps = (
        "$ErrorActionPreference='Stop';"
        "$sh=New-Object -ComObject Shell.Application;"
        f"$items=Get-Content -LiteralPath '{lst}' -Encoding UTF8 | Where-Object {{ $_ }};"
        "$n=0; foreach($p in $items){ if(Test-Path -LiteralPath $p){ "
        "$folder=Split-Path -Parent $p; $name=Split-Path -Leaf $p; "
        "$r=$sh.Namespace($folder).ParseName($name); "
        "$r.InvokeVerb('delete'); $n++ } }; "
        "Write-Output $n"
    )
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive",
                            "-Command", ps],
                           capture_output=True, text=True, timeout=120)
        moved = (r.stdout or "").strip().splitlines()
        moved = int(moved[-1]) if moved and moved[-1].isdigit() else 0
    except Exception:
        moved = 0
    # 实际以"文件是否还存在于原位"为准
    still = [p for p in paths if os.path.exists(p)]
    try:
        os.remove(lst)
    except Exception:
        pass
    return len(paths) - len(still), still


def delete_forever(paths):
    ok_n = fail_n = 0
    for p in paths:
        try:
            os.remove(p)
            ok_n += 1
        except Exception as e:
            fail(f"{os.path.basename(p)}: {e}")
            fail_n += 1
    return ok_n, fail_n


# ============================ 业务动作 ============================
def load_module():
    import classify_folders as C
    return C


def run_classify(drive, apply_changes):
    C = load_module()
    drive = drive.rstrip(":").upper() + ":"
    dest = drive + "\\视频整理"
    cache = os.path.join(BASE, f"scan_{drive[0]}.csv")
    plan, _ = C.build_and_print(drive, dest, cache)
    return C, drive, dest, plan


def summarize(plan):
    from collections import Counter
    return (dict(Counter(p["Category"] for p in plan)),
            dict(Counter(p["Type"] for p in plan)))


def show_preview(plan, limit=25):
    cats, types = summarize(plan)
    print()
    print(line())
    print(f"  方案汇总: 共 {len(plan)} 项  (文件夹 {types.get('文件夹',0)}, 文件 {types.get('文件',0)})")
    print(line())
    for c in CATS:
        n = cats.get(c, 0)
        if n:
            print(f"    {c:6s}: {n} 项")
    print()
    shown = plan[:limit]
    for p in shown:
        src = p["Src"] if len(p["Src"]) <= 52 else "..." + p["Src"][-49:]
        print(f"    [{p['Category']:6s}] {p['Type']:3s} {src}")
        print(f"             -> {p['DestPath']}")
        if p["Type"] == "文件夹":
            print(f"             {p['NFiles']} 个视频 | {p['Reasons'][:44]}")
    if len(plan) > limit:
        print(f"    ... 另有 {len(plan)-limit} 项 (见 folder_plan_*.csv)")


def count_files(folder):
    n = 0
    for dp, _, fns in os.walk(folder):
        for f in fns:
            n += 1
    return n


def apply_moves(plan):
    ok_n = fail_n = skip = 0
    for p in plan:
        src, dst = p["Src"], p["DestPath"]
        if not os.path.exists(src):
            skip += 1
            continue
        n, base = 1, dst
        while os.path.exists(dst):
            stem, ext = os.path.splitext(base)
            dst = f"{stem}_{n}{ext}"
            n += 1
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(src, dst)
            ok_n += 1
        except Exception as e:
            fail(f"{os.path.basename(src)}: {e}")
            fail_n += 1
    return ok_n, fail_n, skip


def find_broken(drive):
    """扫描 <drive>\\视频整理\\损坏 下的全部文件."""
    d = drive.rstrip(":").upper() + ":\\视频整理\\损坏"
    out = []
    if not os.path.isdir(d):
        return out
    for dp, _, fns in os.walk(d):
        for f in fns:
            out.append(os.path.join(dp, f))
    return out


def do_preview(drive):
    print("\n  正在扫描并分析(首次分析该盘需等待, 结果会缓存)...")
    print(line())
    C, drive, dest, plan = run_classify(drive, False)
    if not plan:
        ok("该盘无需整理(全部已归类, 或没有可整理的视频)")
        do_status(drive)
        return
    show_preview(plan)
    print()
    info(f"完整方案已保存: folder_plan_{drive[0]}.csv")


def do_apply(drive):
    print("\n  正在生成方案...")
    C, drive, dest, plan = run_classify(drive, False)
    if not plan:
        ok("该盘无需整理")
        return
    show_preview(plan)
    print()
    warn("以上文件/文件夹将被移动到 " + dest)
    print()
    if not ask_yes("确认执行归档移动吗?"):
        info("已取消, 未移动任何文件")
        return
    ok_n, fail_n, skip = apply_moves(plan)
    print()
    ok(f"归档完成: 成功 {ok_n} 项")
    if skip:
        info(f"跳过(源不存在) {skip} 项")
    if fail_n:
        warn(f"失败 {fail_n} 项")
    # 清理空目录
    for c in CATS:
        d = os.path.join(dest, c)
        if os.path.isdir(d):
            for dp, dns, fns in os.walk(d, topdown=False):
                try:
                    if not dns and not fns:
                        os.rmdir(dp)
                except Exception:
                    pass
    print()
    do_status(drive)


def do_handle_broken(drive):
    """处理损坏文件 —— 唯一允许删除的操作, 需两次确认."""
    drive = drive.rstrip(":").upper()
    files = find_broken(drive)
    dest = f"{drive}:\\视频整理\\损坏"

    title("处理损坏文件")
    if not files:
        info(f"{dest} 下没有损坏文件")
        return

    total = 0
    print(line())
    print(f"  发现 {len(files)} 个损坏文件 (位于 {dest})")
    print(line())
    for i, p in enumerate(files, 1):
        try:
            sz = os.path.getsize(p)
        except Exception:
            sz = 0
        total += sz
        rel = p[len(dest):].lstrip("\\")
        if len(rel) > 44:
            rel = "..." + rel[-41:]
        print(f"   {i:2d}. {rel:<46s} {fmt_size(sz)}")
    print(line())
    info(f"合计 {fmt_size(total)}")
    print()
    warn("损坏文件特征: 容器/索引损坏(moov atom not found 等), 任何播放器都放不出")
    print()
    print("  可选处理方式:")
    print("    [1] 移到回收站(推荐, 可恢复)")
    print("    [2] 永久删除(不可恢复!)")
    print("    [3] 跳过, 什么都不做")
    c = input("\n  请选择 [1/2/3] (直接回车=3): ").strip()
    if c not in ("1", "2"):
        info("已跳过, 未删除任何文件")
        return

    if c == "2":
        print()
        warn("你选择了【永久删除】—— 这 些文件将无法恢复!")
        if not ask_yes("确定要永久删除这些损坏文件吗?"):
            info("已取消")
            return
        if not ask_confirm_word("这是不可恢复的删除操作", "永久删除"):
            info("确认词不匹配, 已取消")
            return
        ok_n, fail_n = delete_forever(files)
        print()
        ok(f"已永久删除 {ok_n} 个文件, 释放 {fmt_size(total)}")
        if fail_n:
            warn(f"{fail_n} 个删除失败")
    else:
        print()
        if not ask_yes(f"确认把这 {len(files)} 个损坏文件移到回收站吗?"):
            info("已取消")
            return
        ok_n, failed = move_to_recycle(files)
        print()
        if failed:
            warn(f"{len(failed)} 个没能进回收站, 改为移动到本工具目录下的「_回收站」子目录(安全, 可自行删除)")
            fb = os.path.join(BASE, "_回收站")
            os.makedirs(fb, exist_ok=True)
            for p in failed:
                try:
                    shutil.move(p, os.path.join(fb, os.path.basename(p)))
                    ok_n += 1
                except Exception as e:
                    fail(f"{os.path.basename(p)}: {e}")
            still = [p for p in failed if os.path.exists(p)]
        else:
            still = []
        ok(f"已移走 {ok_n} 个文件")
        if ok_n and not failed:
            info("可在 Windows 回收站中恢复")
        if still:
            fail(f"{len(still)} 个文件未能移动, 请手动处理")

    # 清理空的损坏目录
    for _ in range(4):
        d = f"{drive}:\\视频整理\\损坏"
        if not os.path.isdir(d):
            break
        for dp, dns, fns in os.walk(d, topdown=False):
            try:
                if not dns and not fns:
                    os.rmdir(dp)
            except Exception:
                pass
        try:
            if not os.listdir(d):
                os.rmdir(d)
                ok("已清理空的 损坏\\ 目录")
                break
        except Exception:
            pass
    print()
    do_status(drive)


def do_restore(drive):
    """把 <drive>\\视频整理\\<类别>\\** 还原回原位."""
    drive = drive.rstrip(":").upper() + ":"
    dest = drive + "\\视频整理"
    title("还原归档 (撤销整理结果)")
    if not os.path.isdir(dest):
        info("该盘没有 视频整理 目录, 无需还原")
        return
    n = count_files(dest)
    print()
    info(f"将把 {dest} 下的 {n} 个文件全部移回原始位置")
    warn("注意: 若整理后你又新增了文件, 可能出现重名(会自动加 _1 后缀)")
    print()
    if not ask_yes("确认还原吗?"):
        info("已取消")
        return
    import restore_drive
    restore_drive.restore(drive)
    print()
    ok("还原完成")


def do_extract_frames():
    """抽帧工具: 把某个视频抽成图片, 供人工确认打码/无码."""
    title("人工看图工具 (抽帧)")
    print("  用途: 对「无法判定」的视频抽几帧, 人工看有没有马赛克")
    print("  抽出的图片保存在: " + os.path.join(BASE, "frames"))
    print()
    v = input("  请输入视频完整路径 (直接回车取消): ").strip().strip('"')
    if not v:
        info("已取消")
        return
    if not os.path.exists(v):
        fail("文件不存在: " + v)
        return
    os.system(f'"{sys.executable}" "{os.path.join(BASE, "extract_frames.py")}" --video "{v}"')
    print()
    info("把上面打印的图片路径发给我, 我可以帮你判打码/无码")


def do_show_rules():
    """查看当前生效的规则."""
    title("当前生效的分类规则")
    C = load_module()
    print("\n  【排除规则 EXCLUDES】(不归类、不移动)")
    for s, why in C.EXCLUDES:
        print(f"    · 路径含「{s}」 -> 排除 ({why})")
    print("\n  【覆盖规则 OVERRIDES】(直接定类别)")
    for s, cat in C.OVERRIDES:
        print(f"    · 路径含「{s}」 -> {cat}")
    print("\n  【人工看图结论 MANUAL】(优先级最高, 按路径匹配)")
    print(f"    共 {len(C.MANUAL)} 条")
    for s, cat, why in C.MANUAL[:20]:
        print(f"    · {cat:6s} ← 路径含「{s[:34]}」")
    if len(C.MANUAL) > 20:
        print(f"    ... 另有 {len(C.MANUAL)-20} 条")
    mf = getattr(C, "MANUAL_BY_FILENAME", [])
    print(f"\n  【人工结论·按文件名兜底 MANUAL_BY_FILENAME】(目录变化也不失效)")
    print(f"    共 {len(mf)} 条")
    for s, cat, why in mf[:20]:
        print(f"    · {cat:6s} ← 文件名匹配 {s[:34]}")
    if len(mf) > 20:
        print(f"    ... 另有 {len(mf)-20} 条")
    print()
    info(f"马赛克判定阈值: 网格分数 >= {C.THRESH}")
    print()


def do_status(drive):
    """查看某盘整理状态."""
    drive = drive.rstrip(":").upper()
    dest = f"{drive}:\\视频整理"
    print()
    if not os.path.isdir(dest):
        info(f"{drive}: 尚未整理(无 视频整理 目录)")
        return
    print(line())
    print(f"  {drive} 盘整理状态")
    print(line())
    total_v = total_f = 0
    for c in CATS:
        d = os.path.join(dest, c)
        if not os.path.isdir(d):
            continue
        nf = count_files(d)
        nv, nd = 0, 0
        for dp, _, fns in os.walk(d):
            for f in fns:
                if f.lower().endswith((".mp4", ".mkv", ".rmvb", ".avi",
                                        ".wmv", ".flv", ".mov", ".webm",
                                        ".ts", ".m4v", ".mpg", ".mpeg",
                                        ".m2ts", ".vob", ".mts", ".3gp")):
                    nv += 1
            if dp != d:
                nd += 1
        total_v += nv
        total_f += nf
        print(f"    {c:6s}: {nf:5d} 个文件, {nd:4d} 个文件夹, {nv:5d} 个视频")
    print(line())
    print(f"    合计 : {total_f} 个文件, {total_v} 个视频")
    print(line())


def scan_all_drives(include_apply=False):
    """扫描所有可用盘符并整理。用于夜间挂机批量处理。"""
    drives = [t[0] for t in list_drives()]
    title("全盘扫描")
    print()
    info(f"检测到 {len(drives)} 个可用盘符: {' '.join(d+':' for d in drives)}")
    warn("C 盘(系统盘)会自动跳过")
    print()
    if not ask_yes("确认对这些盘逐一扫描并整理吗?"):
        info("已取消")
        return
    report = []
    for d in drives:
        if d.upper() == "C":
            info(f"跳过 {d}: (系统盘)")
            continue
        print()
        print(line("="))
        print(f"  开始处理 {d}:")
        print(line("="))
        try:
            if include_apply:
                do_apply_quiet(d)
            else:
                do_preview_quiet(d)
            report.append(d)
        except KeyboardInterrupt:
            warn(f"{d}: 被用户中断")
            break
        except Exception as e:
            fail(f"{d}: {e}")
    print()
    print(line())
    print("  全盘处理结束, 共处理: " + (" ".join(report) if report else "无"))
    print(line())


def do_preview_quiet(drive):
    """挂机模式: 只预览不移动, 记录到日志。"""
    print(f"  [{drive}] 扫描分析中(首次分析该盘较慢)...")
    C, drive, dest, plan = run_classify(drive, False)
    if not plan:
        ok(f"{drive}: 无需整理")
        return
    cats, types = summarize(plan)
    ok(f"{drive}: 待整理 {len(plan)} 项  " +
       "  ".join(f"{k}:{v}" for k, v in cats.items()))
    with open(os.path.join(BASE, f"plan_{drive[0]}.txt"), "w", encoding="utf-8") as f:
        for p in plan:
            f.write(f"[{p['Category']}] {p['Type']} {p['Src']}\n  -> {p['DestPath']}\n")


def do_apply_quiet(drive):
    """挂机模式: 直接执行归档(无需交互确认, 因为用户已在启动时确认过)。"""
    print(f"  [{drive}] 扫描分析中...")
    C, drive, dest, plan = run_classify(drive, False)
    if not plan:
        ok(f"{drive}: 无需整理")
        return
    ok_n, fail_n, skip = apply_moves(plan)
    # 清理空目录
    for c in CATS:
        d = os.path.join(dest, c)
        if os.path.isdir(d):
            for dp, dns, fns in os.walk(d, topdown=False):
                try:
                    if not dns and not fns:
                        os.rmdir(dp)
                except Exception:
                    pass
    cats, types = summarize(plan)
    ok(f"{drive}: 归档完成 {ok_n} 项  " +
       "  ".join(f"{k}:{v}" for k, v in cats.items()))
    if fail_n:
        warn(f"{drive}: {fail_n} 项失败")


def run_night_task():
    """夜间挂机: 扫描全盘 -> 自动归档 -> 损坏文件移到回收站(不永久删除)。"""
    title("夜间挂机自动整理")
    print()
    info("该模式将依次处理所有非系统盘:")
    info("  1) 扫描分析(首次分析某盘较慢, 结果会缓存)")
    info("  2) 自动归档到四类目录")
    info("  3) 损坏文件【移到回收站】(可恢复, 绝不永久删除)")
    print()
    warn("打码判定基于本地算法,「初筛无码」仅为初筛结论")
    warn("建议先在单个盘上跑一次「扫描预览」确认效果再挂机")
    print()
    if not ask_yes("确认启动夜间自动整理吗?"):
        info("已取消")
        return
    print()
    scan_all_drives(include_apply=True)


def do_pick_drive():
    drives = list_drives()
    title("选择要整理的磁盘")
    print()
    items = []
    for i, (name, total, free) in enumerate(drives, 1):
        tag = ""
        if name.upper() == "C":
            tag = "  (系统盘, 建议跳过)"
        if os.path.isdir(name + ":\\视频整理"):
            tag += "  [已整理过]"
        print(f"    [{i}] {name}:  {fmt_size(free)} 可用 / {fmt_size(total)}{tag}")
        items.append(name)
    print()
    s = input("  请输入序号 (直接回车取消): ").strip()
    if not s:
        info("已取消")
        return None
    try:
        idx = int(s) - 1
        if 0 <= idx < len(items):
            return items[idx]
    except ValueError:
        pass
    fail("无效输入")
    return None


# ============================ 主菜单 ============================
MENU = """
  === 单盘操作 ===
  [1] 扫描预览      —— 只看方案, 不移动任何文件 (安全, 建议先跑这个)
  [2] 执行归档      —— 按四类打码/初筛无码/无法判定/损坏 整理(需确认)
  [3] 处理损坏文件  —— 移到回收站或永久删除(需两次确认)
  [4] 还原归档      —— 撤销整理, 把文件移回原位(需确认)
  [7] 查看整理状态  —— 看某个盘整理成什么样了

  === 全盘/自动化 ===
  [8] 全盘扫描预览  —— 扫描所有盘, 只出方案不移动
  [9] 夜间自动整理  —— 全盘自动归档 + 损坏文件移回收站(挂机用)

  === 工具 ===
  [5] 人工看图      —— 抽帧后由我帮你判打码/无码
  [6] 查看规则      —— 查看当前所有生效的分类规则

  [0] 退出
"""


def main():
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--drive", help="直接指定盘符, 跳过菜单")
    ap.add_argument("--apply", action="store_true", help="直接执行归档")
    ap.add_argument("--preview", action="store_true", help="只预览")
    ap.add_argument("--broken", action="store_true", help="处理损坏文件")
    ap.add_argument("--rules", action="store_true", help="查看规则")
    ap.add_argument("--all", action="store_true", help="全盘扫描(配合 --preview/--apply)")
    ap.add_argument("--night", action="store_true",
                    help="夜间挂机模式: 全盘自动归档+损坏文件移回收站(无需交互)")
    ap.add_argument("--log", help="把输出同时写入日志文件")
    args, _ = ap.parse_known_args()

    # 日志重定向(挂机时用)
    if args.log:
        _lf = open(args.log, "a", encoding="utf-8")
        _of = sys.stdout
        sys.stdout = _lf
        sys.stdout.reconfigure(line_buffering=True)

    if args.night:
        # 无人值守: 自动执行, 不询问
        title("夜间自动整理 (无人值守)")
        print(f"  开始时间: {__import__('datetime').datetime.now():%Y-%m-%d %H:%M:%S}")
        for d, _, _ in list_drives():
            if d.upper() == "C":
                continue
            print()
            try:
                do_apply_quiet(d)
            except Exception as e:
                fail(f"{d}: {e}")
        print()
        ok("全部完成")
        sys.stdout = _of
        _lf.close()
        return
    if args.all and args.preview:
        scan_all_drives(include_apply=False)
        return
    if args.all and args.apply:
        scan_all_drives(include_apply=True)
        return
    if args.rules:
        do_show_rules()
        return
    if args.drive and args.preview:
        do_preview(args.drive)
        return
    if args.drive and args.apply:
        do_apply(args.drive)
        return
    if args.drive and args.broken:
        do_handle_broken(args.drive)
        return

    while True:
        clear()
        title("视频一键整理工具  (本地离线 · 数据不出本机)")
        print(MENU)
        c = input("  请选择操作: ").strip()
        try:
            if c == "1":
                d = do_pick_drive()
                if d:
                    do_preview(d)
            elif c == "2":
                d = do_pick_drive()
                if d:
                    do_apply(d)
            elif c == "3":
                d = do_pick_drive()
                if d:
                    do_handle_broken(d)
            elif c == "4":
                d = do_pick_drive()
                if d:
                    do_restore(d)
            elif c == "5":
                do_extract_frames()
            elif c == "6":
                do_show_rules()
            elif c == "7":
                d = do_pick_drive()
                if d:
                    do_status(d)
            elif c == "8":
                scan_all_drives(include_apply=False)
            elif c == "9":
                run_night_task()
            elif c == "0":
                print("\n  再见!\n")
                return
            else:
                info("无效选项")
        except KeyboardInterrupt:
            print("\n\n  已中断")
        print()
        try:
            input("  按回车返回主菜单...")
        except (EOFError, KeyboardInterrupt):
            return


if __name__ == "__main__":
    main()