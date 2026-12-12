# -*- coding: utf-8 -*-
"""入口：默认启动本地 Web 界面；带 --scan 则走命令行输出 JSON。"""
import argparse
import json
import os
import sys
import threading
import time

from . import util


def data_dir_default():
    if getattr(sys, "frozen", False):
        return os.path.join(os.path.dirname(os.path.abspath(
            sys.executable)), "data")
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(here, "data")


# 现代浏览器候选（相对各安装基址的子路径）。
# **故意不含 iexplore.exe**：Windows 7 的系统默认浏览器是 IE8/IE11，而本工具
# 界面用了大量 ES6（箭头函数 / 模板字符串 / fetch / ??），IE 打开只会得到满屏
# 脚本错误 + 白壳，比直接报错更难排查。所以这里只认现代浏览器，宁可回落。
_BROWSER_REL = (
    os.path.join("Google", "Chrome", "Application", "chrome.exe"),
    os.path.join("Microsoft", "Edge", "Application", "msedge.exe"),
    os.path.join("Mozilla Firefox", "firefox.exe"),
    os.path.join("360Chrome", "Chrome", "Application", "360chrome.exe"),
    os.path.join("360se6", "Application", "360se.exe"),
    os.path.join("Tencent", "QQBrowser", "QQBrowser.exe"),
    os.path.join("SogouExplorer", "SogouExplorer.exe"),
)

# 64 位 Win7 上 Chrome / Firefox 常装在 Program Files (x86)，两个基址都要试；
# 360 / QQ / 搜狗经常是当前用户装到 LOCALAPPDATA 下的，也要试。
_BROWSER_BASES = (
    os.environ.get("ProgramFiles(x86)"),
    os.environ.get("ProgramFiles"),
    os.environ.get("LOCALAPPDATA"),
)

# subprocess.CREATE_NO_WINDOW：启动浏览器时不要闪一个黑框
_CREATE_NO_WINDOW = 0x08000000


def find_browser():
    """在常见安装路径里找第一个可用的现代浏览器 exe。

    Returns:
        str: 命中的 exe 绝对路径；一个都没命中返回空字符串。
    """
    for rel in _BROWSER_REL:
        for base in _BROWSER_BASES:
            if not base:
                continue
            path = os.path.join(base, rel)
            try:
                if os.path.isfile(path):
                    return path
            except Exception:
                continue
    return ""


def open_ui(url):
    """用现代浏览器打开界面；全都没命中才回落系统默认（可能是不支持 ES6 的 IE）。

    探测与启动全程异常兜死：界面打不开也绝不影响本地服务继续跑 —— 用户还可以
    按 data\\界面地址.txt 里的地址、或 IE 兜底提示页上显示的地址手动打开。
    """
    exe = ""
    try:
        exe = find_browser()
    except Exception:
        exe = ""
    if exe:
        try:
            import subprocess
            subprocess.Popen([exe, url], close_fds=True,
                             creationflags=_CREATE_NO_WINDOW)
            return
        except Exception:
            pass
    try:
        os.startfile(url)
    except Exception:
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:
            pass


def _fatal(msg):
    """无控制台模式下也要让用户看到错误，不能静默退出。"""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, str(msg), "文件去重工具 - 启动失败",
                                         0x10)
    except Exception:
        print(msg, file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(description="文件去重工具（文件 / 文件夹 / 程序）")
    ap.add_argument("--scan", nargs="*", metavar="ROOT",
                    help="命令行扫描指定目录/盘符")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--data", default=None, help="数据目录")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--min-size", type=int, default=1024)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--no-dirs", action="store_true", help="跳过文件夹比对")
    ap.add_argument("--json", default=None, help="结果输出为 JSON 文件")
    # ---- v2.1 视频归集
    ap.add_argument("--no-video", action="store_true",
                    help="不做视频归集（行为与 v2.0 完全一致）")
    ap.add_argument("--video-min-size", type=int, default=1024 * 1024,
                    help="参与内容比对的主视频最小体积（字节，默认 1MB）")
    ap.add_argument("--video-max-parts", type=int, default=8,
                    help="单组最多比对份数（4~16，默认 8）")
    ap.add_argument("--video-cmp-cap", type=float, default=8.0,
                    help="单组内容比对的字节上限（GB，默认 8）")
    ap.add_argument("--video-io-budget", type=float, default=24.0,
                    help="整次扫描视频比对的读盘预算（GB，默认 24；"
                         "不得小于 2×单组上限，否则 F4 会把它抬到 2×单组上限）")
    args = ap.parse_args()

    data_dir = args.data or data_dir_default()
    try:
        os.makedirs(data_dir, exist_ok=True)
    except OSError as e:
        _fatal("无法创建数据目录：%s\n%s" % (data_dir, e))
        return 1

    if args.scan:
        return cli_scan(args, data_dir)

    # v2.3：单实例守卫 —— 重复双击时接管已有窗口，而不是再起一个。
    # --port 显式指定时跳过（测试/多实例调试需要）。
    _mutex = None
    if not args.port:
        from . import instance
        _mutex = instance.acquire(data_dir)
        if _mutex is None:
            url = instance.find_running(data_dir)
            if url:
                print("已有一个实例在运行，正在打开它的界面：%s" % url)
                if not args.no_browser:
                    open_ui(url)
                return 0
            # 锁在但地址文件还没写出来（启动竞态）：稍等再试一次
            import time as _t
            _t.sleep(0.6)
            url = instance.find_running(data_dir)
            if url:
                print("已有一个实例在运行，正在打开它的界面：%s" % url)
                if not args.no_browser:
                    open_ui(url)
                return 0
            print("检测到已有实例但无法取得其地址；本次退出，避免双开丢进度。")
            return 0

    from . import server as server_mod
    try:
        httpd, url = server_mod.serve(args.port, data_dir)
    except Exception as e:
        _fatal("无法启动本地服务：%s" % e)
        return 1
    try:
        with open(os.path.join(data_dir, "界面地址.txt"), "w",
                  encoding="utf-8") as f:
            f.write(url + "\n")
    except OSError:
        pass
    print("文件去重工具已启动: %s" % url)
    print("数据目录: %s" % data_dir)
    print("关闭这个窗口即可退出")
    if not args.no_browser:
        threading.Timer(0.7, open_ui, args=(url,)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
    return 0


def _fd(f):
    return f.to_dict() if hasattr(f, "to_dict") else f


def cli_scan(args, data_dir):
    from .library import Library
    from .scanner import Scanner

    lib = Library(os.path.join(data_dir, "dedupe.db"))
    sc = Scanner(lib, log=lambda m: print(m, flush=True))
    t0 = time.time()
    video_opts = None
    if not args.no_video:
        video_opts = {
            "enable": True,
            "group_limit": max(4, min(16, int(args.video_max_parts))),
            "cmp_cap": int(args.video_cmp_cap * (1024 ** 3)),
            "io_budget": int(args.video_io_budget * (1024 ** 3)),
            "min_size": int(args.video_min_size),
            "workers": 1,
        }
    res = sc.scan(args.scan, min_size=args.min_size,
                  workers=args.workers, do_dirs=not args.no_dirs,
                  video_opts=video_opts)

    out = {
        "stats": res.stats,
        "files": [{
            "size": g["size"], "size_h": util.human_size(g["size"]),
            "count": len(g["files"]), "kind": g["kind"],
            "danger": g["danger"],
            "reclaim_h": util.human_size(g["reclaim"]),
            "paths": [f["path"] for f in map(_fd, g["files"])],
        } for g in res.file_groups],
        "dirs": [{
            "size": g["size"], "size_h": util.human_size(g["size"]),
            "files": g["files"], "copies": g["copies"],
            "covered": g.get("covered", 0),
            "prog": g.get("prog", ""), "is_prog": g.get("is_prog"),
            "reclaim_h": util.human_size(g["reclaim"]),
            "paths": [d["path"] for d in g["dirs"]],
        } for g in res.dir_groups],
        "progs": [{
            "name": g["name"], "company": g["company"],
            "copies": g["copies"], "versions": g["versions"],
            "same_content": g["same_content"],
            "reclaim_h": util.human_size(g["reclaim"]),
            "paths": [i["dir"] for i in g["items"]],
        } for g in res.prog_groups],
        "videos": [{
            "id": g["id"], "title": g["title"], "count": g["count"],
            "overflow": g["overflow"],
            "total_h": g["total_h"], "reclaim_h": g["reclaim_h"],
            "reclaim_unique_h": g["reclaim_unique_h"],
            "keeper_id": g["keeper_id"],
            "status_count": g["status_count"],
            "evidence_level": g["evidence_level"],
            "deep_verified": g.get("deep_verified", False),
            "protected": g["protected"],
            # v2.2 S3：合集只读组标记（CLI/JSON 消费方也要能区分）
            "readonly": bool(g.get("readonly")),
            "readonly_reason": g.get("readonly_reason") or "",
            # multi_main 在组级与 part 级都是恒假的死字段，已随 v2.1 契约一并删除；
            # 需要这个信息就读顶层 multi_main_folders / multi_main。
            "warnings": [w["text"] for w in g["warnings"]],
            "paths": [p["path"] for p in g["parts"]],
            "statuses": [p["status"] for p in g["parts"]],
            "evidences": [[e["text"] for e in p["evidence"]]
                          for p in g["parts"]],
        } for g in (res.video.get("groups") or [])],
        # R3：含多个正片的夹（合集/剧集）不猜、不悄悄丢，必须显式报数
        "multi_main_folders": int(
            (res.stats or {}).get("video_multi_main_folders") or 0),
        "multi_main": list((res.video or {}).get("multi_main") or []),
        "video_groups_noref": int(
            (res.stats or {}).get("video_groups_noref") or 0),
        "elapsed": round(time.time() - t0, 2),
    }
    text = json.dumps(out, ensure_ascii=False, indent=2)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            f.write(text)
        print("结果已写入 %s" % args.json)
        _brief(out)
    else:
        print(text)
    return 0


def _brief(out):
    s = out["stats"]
    print("\n==== 汇总 ====")
    print("文件 %d 个 / 目录 %d 个，用时 %ss"
          % (s.get("scanned", 0), s.get("dirs", 0), s.get("seconds", 0)))
    print("重复文件   %d 组，可回收 %s"
          % (len(out["files"]), util.human_size(s.get("reclaim_files", 0))))
    print("重复文件夹 %d 组，可回收 %s"
          % (len(out["dirs"]), util.human_size(s.get("reclaim_dirs", 0))))
    print("程序重复   %d 组，可回收 %s"
          % (len(out["progs"]), util.human_size(s.get("reclaim_prog", 0))))
    vids = out.get("videos") or []
    if vids or s.get("video_groups"):
        print("视频归集   %d 组，可回收 %s，未完整 %d 份，疑似 %d 份，读盘 %s"
              % (len(vids), util.human_size(s.get("reclaim_video", 0)),
                 s.get("video_incomplete", 0), s.get("video_suspect", 0),
                 util.human_size(s.get("video_io_bytes", 0))))
        print("  受保护跳过 %d / 多正片夹 %d / 未比对 %d / 单份组 %d / "
              "快扫缓存命中 %d 次 / 用时 %ss"
              % (s.get("video_protected_skip", 0),
                 s.get("video_multi_main_folders", 0),
                 s.get("video_overflow", 0),
                 s.get("video_groups_noref", 0),
                 s.get("video_l4_cached", 0), s.get("video_seconds", 0)))
        if s.get("video_multi_main_folders"):
            print("  ! 发现 %d 个含多个正片的文件夹（如合集/剧集）：夹内每个视频"
                  "都已单独列为候选，成组的作只读提示（可导出清单，不提供一键清理）"
                  % s.get("video_multi_main_folders"))
        if s.get("video_readonly_groups"):
            print("  只读提示 %d 组 / %s（仅供参考，不计入「视频可回收」）"
                  % (s.get("video_readonly_groups"),
                     util.human_size(s.get("video_readonly_bytes", 0))))
    if s.get("root_errors"):
        for k, v in s["root_errors"].items():
            print("  扫描源不可用：%s（%s）" % (k, v))
    if vids:
        print("\n-- 视频归集 Top10 --")
        for g in vids[:10]:
            print("  %-9s %d 份 %-9s 可回收 %-9s %s  [%s]%s"
                  % (g["id"], g["count"], g["total_h"],
                     g["reclaim_unique_h"], (g["title"] or "")[:32],
                     "/".join(g["statuses"]),
                     "（只读提示）" if g.get("readonly") else ""))
    if out["dirs"]:
        print("\n-- 重复文件夹 Top10 --")
        for g in out["dirs"][:10]:
            print("  %-10s %s个文件 x%d %s%s" % (
                g["size_h"], g["files"], g["copies"],
                " = ".join(g["paths"])[:110],
                ("  [程序:%s]" % g["prog"]) if g["prog"] else ""))
    if out["progs"]:
        print("\n-- 同一程序多份 --")
        for g in out["progs"][:10]:
            print("  %s x%d 版本%s 内容相同=%s" % (
                g["name"], g["copies"], ",".join(g["versions"]) or "-",
                g["same_content"]))


if __name__ == "__main__":
    sys.exit(main())
