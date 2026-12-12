# -*- coding: utf-8 -*-
"""run -- 一键编排：先点开转发触发客户端缓存，再增量归集落盘。

默认顺序（都不联网、都不登录）：
  0. watch_ui --probe  探测界面无障碍树是否就绪
  1. watch_ui --once   读会话 / 逐层点开合并转发卡片 / 只对被 @ 的消息写拟稿
  2. media_sink --commit 把客户端刚下载的媒体按真实格式归集到 output\

★ 自动降级：UIA 未就绪（当前 QQ 没带 --force-renderer-accessibility）时，
  跳过第 1 步并明确提示，**仍然照常归集**，返回码以归集为准。
  理由：媒体落盘不依赖界面自动化，不该因为看守不可用就报「一键归集失败」。
  要恢复严格模式（看守失败即整体失败）加 --strict-watch。

安全默认：只拟稿不真发；归集只做硬链接，绝不删源、绝不改 QQ 数据。
"""
import argparse
import json
import os
import subprocess
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable

try:  # 子进程静默参数：auto.py 是无控制台常驻进程，子进程不加会new一个黑框闪一下
    import procutil as _pu
except Exception:  # pragma: no cover
    class _pu(object):
        @staticmethod
        def hidden(**kw):
            kw["creationflags"] = 0x08000000
            return kw


def load_cfg(path):
    cfg = {}
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception as e:
            print("[警告] 配置读取失败:", e)
    return cfg


def resolve(cfg):
    """配置 → 实际路径。serve.py 也调用这里，保证编排与常驻同一真源。

    状态文件路径允许由配置覆盖：不填时仍是 BASE 下的默认值（行为不变），
    填上后可在完全隔离的目录做端到端验证，或给多账号各用一套状态而不串数据。
    """
    uins = cfg.get("uins")
    if not isinstance(uins, list) or not uins:
        uins = [cfg.get("uin") or "<UIN>"]
    return {
        "uin": str(uins[0]),
        "uins": [str(x) for x in uins if str(x).strip()],
        "data_root": cfg.get("data_root") or r"D:\Documents\Tencent Files",
        "out": cfg.get("output") or os.path.join(BASE, "output"),
        "state": cfg.get("state") or os.path.join(BASE, "state.json"),
        "sessions": cfg.get("sessions") or os.path.join(BASE, "sessions.jsonl"),
        "manifest": cfg.get("manifest") or os.path.join(BASE, "manifest.jsonl"),
    }


def sink_argv(cfg, dry_run=False, since=""):
    """组装 media_sink 参数（不含解释器与脚本名前的 python）。"""
    p = resolve(cfg)
    argv = [os.path.join(BASE, "media_sink.py"),
            "--data-root", p["data_root"], "--uin", ",".join(p["uins"]),
            "--out", p["out"],
            "--state", p["state"],
            "--sessions", p["sessions"],
            "--manifest", p["manifest"]]
    argv.append("--dry-run" if dry_run else "--commit")
    if cfg.get("video_only"):
        argv.append("--only-video")
    elif "video_only" in cfg:
        # 显式 false 要传 --all-categories：否则 media_sink 会回落到 config.json 的
        # video_only=true（2026-11-15 加，e2e 隔离测试就是被这个默认值坑到的）
        argv.append("--all-categories")
    # 表情包默认不收（群里签到表情包太多）；要收必须显式 emoji=true
    if cfg.get("emoji"):
        argv.append("--with-emoji")
    if since:
        argv += ["--since", since]
    return argv


def step(name, argv, quiet=False):
    print(f"\n===== {name} =====", flush=True)
    if quiet:
        r = subprocess.run([PY] + argv, cwd=BASE, capture_output=True,
                           text=True, errors="ignore", timeout=60, **_pu.hidden())
        out = r.stdout or ""
        print(out.strip()[:800], flush=True)
        if r.returncode and (r.stderr or "").strip():
            print((r.stderr or "").strip()[:300], flush=True)
        print(f"===== {name} 结束 (exit={r.returncode}) =====", flush=True)
        return r.returncode, out
    r = subprocess.run([PY] + argv, cwd=BASE)
    print(f"===== {name} 结束 (exit={r.returncode}) =====", flush=True)
    return r.returncode, ""


def ui_ready():
    """返回 (是否就绪, 说明)。**纯进程命令行判断，绝不碰 QQ 界面。**

    ★ 2026-11-13 事故复盘：这里原来会跑 `watch_ui.py --probe`（UIA 遍历）。
      实测对未带无障碍开关的 QQ 做 UIA 遍历 / WM_GETOBJECT / 屏幕阅读器广播 /
      强制显示隐藏窗口后，QQ 会进入「窗口 enabled、未 hung、能画不能点」的假死。
      故改为只读 CIM 命令行：不向 QQ 发任何窗口消息、不加载 UIA、不改窗口状态。
      一键归集是日常高频动作，绝不能每次都去戳一下 QQ。
    """
    try:
        from check_env import qq_processes, FLAG
        rows, err = qq_processes()
    except Exception as e:
        return False, "命令行体检异常：%s" % e
    if err:
        return False, "命令行体检失败：%s" % err
    mains = [r for r in rows
             if "--type=" not in r["cmd"] and r["exe"].lower().endswith("qq.exe")]
    if not mains:
        return False, "官方 QQ 主进程未运行"
    if any(FLAG in r["cmd"] for r in rows):
        return True, "QQ 主进程带无障碍开关"
    return False, "QQ 未带无障碍开关（按事故复盘，不做 UIA 探测，直接降级）"


def main(argv=None):
    ap = argparse.ArgumentParser(description="官方 QQ 本地媒体归集一键编排")
    ap.add_argument("--config", default=os.path.join(BASE, "config.json"))
    ap.add_argument("--probe", action="store_true", help="只体检，不点卡片、不落盘")
    ap.add_argument("--sink-only", action="store_true", help="只归集，不操作 QQ 界面")
    ap.add_argument("--watch-only", action="store_true", help="只跑界面看守，不归集")
    ap.add_argument("--dry-run", action="store_true", help="归集只报告不写盘")
    ap.add_argument("--since", default="", help="归集时间下限 YYYY-MM-DD")
    ap.add_argument("--send", action="store_true", help="允许看守真发消息（默认只拟稿）")
    ap.add_argument("--strict-watch", action="store_true",
                    help="看守不可用即整体失败（默认自动降级为只归集）")
    args = ap.parse_args(argv)

    cfg = load_cfg(args.config)

    if args.probe:
        # 纯只读体检：check_env 只用 CIM + win32gui 枚举，不加载 UIA、不发窗口消息
        rc, _ = step("只读体检（不碰 QQ 界面）", [os.path.join(BASE, "check_env.py")])
        return rc

    rc1 = 0
    degraded = False
    if not args.sink_only:
        ready, why = ui_ready()
        if not ready:
            if args.strict_watch:
                print("\n[严格模式] %s → 中止（加不加 --strict-watch 决定是否降级）" % why)
                return 1
            print("\n[自动降级] %s → 跳过界面看守，改为「只归集」。" % why)
            print("[自动降级] 媒体落盘不受影响：在 QQ 里手动点开转发后，本命令照样把新媒体收进 output\\")
            print("[自动降级] 想启用自动点开：正常退出 QQ → 双击 启动QQ-无障碍.cmd（一次即可）")
            degraded = True
            rc1 = 0
        else:
            watch = [os.path.join(BASE, "watch_ui.py"), "--once", "--config", args.config]
            if args.send:
                watch.append("--send")
            rc1, _ = step("界面看守（点开套层转发 / @ 才拟稿）", watch)

    rc2 = 0
    if not args.watch_only:
        rc2, _ = step("媒体增量归集", sink_argv(cfg, args.dry_run, args.since))

    print("\n[汇总] 看守 exit=%s%s | 归集 exit=%s" %
          (rc1, "（已降级跳过）" if degraded else "", rc2))
    print("[汇总] 输出:", resolve(cfg)["out"])
    print("[汇总] 待回复拟稿:", os.path.join(BASE, "outbox.jsonl"))
    ok = (rc1 == 0 and rc2 == 0)
    print("[汇总] 结论:", "成功" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    import procutil as _pu          # 输出编码兜底
    _pu.harden_stdio()
    sys.exit(main())
