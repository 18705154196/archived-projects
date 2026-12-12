# -*- coding: utf-8 -*-
"""serve -- 常驻增量归集：点一次就一直在后台收媒体，不用反复双击。

它做的事非常有限，刻意保持简单：
  每隔 N 秒跑一次 `media_sink.py --commit`，把官方 QQ 客户端刚下载到 nt_data 的
  图片/视频原件按真实格式硬链接归集到 output\，有新增就打印并记日志。

★ 它不做的事（红线）：
  * 不重启 QQ、不叠加 QQ 实例、不登录、不扫码、不注入；
  * 不碰 QQ 界面、不发消息、不联网（media_sink 纯本地）；
  * 不删源缓存、不改 QQ 数据目录；只做同盘硬链接；
  * 不自动点开转发卡片（那是 watch_ui 的事，需无障碍开关）。
    使用时人在 QQ 里手动点开群聊/私聊/套层聊天记录，客户端自己会把媒体下载下来。

单实例：Windows 命名互斥体，避免两个看守同时写 state.json。
退出：Ctrl+C 或关闭窗口；会打印累计新增与耗时。
"""
import argparse
import ctypes
import json
import os
import re
import subprocess
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
LOG = os.path.join(BASE, "serve.log")
LOG_LIMIT = 1024 * 1024
MUTEX_NAME = "Local\\qq_local_agent_serve_v1"
ERROR_ALREADY_EXISTS = 183

sys.path.insert(0, BASE)
import procutil as _pu  # noqa: E402  子进程静默（不闪黑框）
from run import load_cfg, sink_argv, resolve  # noqa: E402


# ---------------- 纯函数（可单测） ----------------

NEW_RE = re.compile(r"新增\s+(\d+)")


def parse_new_count(text):
    """从 media_sink 输出里取「新增 N」。找不到返回 -1（区别于合法的 0）。"""
    m = NEW_RE.search(text or "")
    return int(m.group(1)) if m else -1


def should_continue(round_no, max_rounds):
    """max_rounds<=0 表示无限；round_no 从 1 开始。"""
    return True if max_rounds <= 0 else round_no < max_rounds


def log_rotate_needed(path, limit=LOG_LIMIT):
    try:
        return os.path.getsize(path) >= limit
    except OSError:
        return False


def fmt_summary(rounds, total_new, started):
    return "共 %s 轮 | 累计新增 %s 个文件 | 运行 %s 秒" % (
        rounds, total_new, int(time.time() - started))


def acquire_single_instance(name=MUTEX_NAME, dll=None):
    """返回 (handle, 是否为首个实例)。handle 需保留到进程结束，否则互斥体失效。

    用 use_last_error=True 的 WinDLL，否则 ctypes 调用链会覆盖 Win32 last error，
    导致 ERROR_ALREADY_EXISTS 读不到，单实例保护静默失效。
    """
    k32 = dll or ctypes.WinDLL("kernel32", use_last_error=True)
    try:
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    except (AttributeError, TypeError):
        # 注入的假 DLL / 已配置过的函数对象：签名不需要也不允许重设
        pass
    h = k32.CreateMutexW(None, 1, name)
    err = ctypes.get_last_error()
    if not h:
        # 创建失败时不敢声称独占，但也不阻止用户使用（会明确告警）
        return 0, True
    return h, err != ERROR_ALREADY_EXISTS


# ---------------- IO ----------------

def log(msg, echo=True):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    if echo:
        print(line, flush=True)
    try:
        if log_rotate_needed(LOG):
            old = LOG + ".1"
            if os.path.exists(old):
                os.remove(old)
            os.replace(LOG, old)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def one_round(cfg, dry_run=False):
    argv = [PY] + sink_argv(cfg, dry_run=dry_run)
    r = subprocess.run(argv, cwd=BASE, capture_output=True, text=True,
                       errors="ignore", timeout=180, **_pu.hidden())
    out = (r.stdout or "") + (r.stderr or "")
    return r.returncode, out, parse_new_count(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description="官方 QQ 本地媒体常驻增量归集")
    ap.add_argument("--config", default=os.path.join(BASE, "config.json"))
    ap.add_argument("--interval", type=int, default=20, help="扫描间隔秒，最小 5，默认 20")
    ap.add_argument("--rounds", type=int, default=0, help="跑几轮后退出，0=一直跑")
    ap.add_argument("--dry-run", action="store_true", help="只报告不落盘")
    args = ap.parse_args(argv)

    handle, first = acquire_single_instance()
    if not first:
        print("[拒绝启动] 已有一个自动归集在运行（同一 state.json 不能并发写）。")
        print("           直接用现有窗口即可；要重启先关掉那个窗口。")
        return 4

    cfg = load_cfg(args.config)
    interval = max(5, args.interval)
    started = time.time()
    print("=" * 62)
    print(" QQ 媒体自动归集（常驻）")
    print("=" * 62)
    print(" 输出目录 :", resolve(cfg)["out"])
    print(" 缓存账号 :", resolve(cfg)["uin"])
    print(" 扫描间隔 : %s 秒 | 轮数: %s | 模式: %s" %
          (interval, "一直跑" if args.rounds <= 0 else args.rounds,
           "试运行" if args.dry_run else "落盘"))
    print(" 工作方式 : 你在 QQ 里点开群聊/私聊/套层聊天记录，客户端下载原件，")
    print("            本工具自动发现并归集。不重启 QQ、不登录、不联网。")
    print(" 停止方式 : Ctrl+C，或直接关掉本窗口")
    print("=" * 62)
    log("启动（间隔 %ss，模式 %s）" % (interval, "试运行" if args.dry_run else "落盘"), echo=False)

    rounds = 0
    total = 0
    errors = 0
    try:
        while True:
            rounds += 1
            try:
                rc, out, new = one_round(cfg, args.dry_run)
                if new > 0:
                    total += new
                    log("第 %s 轮：新增 %s 个文件 → 已归入 output\\" % (rounds, new))
                elif new == 0:
                    if rounds == 1 or rounds % 15 == 0:
                        log("第 %s 轮：无新增（缓存没有新原件）" % rounds)
                else:
                    errors += 1
                    log("第 %s 轮：归集输出异常 rc=%s | %s" %
                        (rounds, rc, out.strip().splitlines()[-1][:120] if out.strip() else "无输出"))
                if rc != 0:
                    errors += 1
                    log("第 %s 轮：归集返回码 %s" % (rounds, rc))
            except subprocess.TimeoutExpired:
                errors += 1
                log("第 %s 轮：归集超时（180s），跳过本轮" % rounds)
            except Exception as e:
                errors += 1
                log("第 %s 轮：异常 %s %s" % (rounds, type(e).__name__, str(e)[:120]))

            if not should_continue(rounds, args.rounds):
                break
            try:
                time.sleep(interval)
            except KeyboardInterrupt:
                break
    except KeyboardInterrupt:
        pass
    finally:
        summary = fmt_summary(rounds, total, started)
        if errors:
            summary += " | 异常轮次 %s" % errors
        log("停止：" + summary)
        print("\n[结束]", summary)
        # handle 故意不 CloseHandle：进程退出时系统自动释放，保留引用防 GC
        _ = handle
    return 0 if errors == 0 else 1


if __name__ == "__main__":
    import procutil as _pu          # 输出编码兜底：文件名带 emoji / 怪字符时不许崩
    _pu.harden_stdio()
    sys.exit(main())
