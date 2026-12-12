"""试跑前体检：只查本机状态，**不联网、不登录、不启动任何进程**。

为什么要这个：换一个新账号试跑，最怕的不是"跑不起来"，而是
  1) 拿错号（例如把仍在处罚期的 [QQ号已脱敏] 又登一次）；*1
  2) 上一个实例没停干净，端口被占，起了第二个内核（＝多一次登录）；
  3) 令牌对不上，起来后 3001 一直 401，界面上却"看着都正常"；
  4) 上一次快速登录被拒后仍在冷却期，又去试一次。
这些都能在动手之前查出来。

用法：
  python preflight.py            # 体检
  python preflight.py --quiet    # 只输出失败项（供启动脚本调用，有失败则退出码 1）

*1 处罚期的判断写死在 PENALTY 里，是本项目唯一"硬拦截"项——必须人工确认后才放行。
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR / "src"))

PORT_FIRST = 3001      # OneBot WS
PORT_WEBUI = 6099      # NapCat WebUI
PORT_PANEL = int(os.environ.get("QQVC_PANEL_PORT", "8770"))

# 已知受罚账号：uin -> (说明, 可以再登录的最早时间；None 表示日期未知)
# ★ 这里是硬拦截。新增受罚号请追加，不要为了让体检"通过"而删掉。
PENALTY = {
    "[QQ号已脱敏]": ("限制社交功能 7 天 + 需验证身份（11-02 13:50 处置）",
                   datetime(2026, 11, 9, 13, 50)),
    "[QQ号已脱敏]": ("10-30 18:31 限制社交功能直至完成身份验证（日期未知）", None),
}

OK, WARN, FAIL = "ok", "warn", "fail"
_rows: list[tuple[str, str, str]] = []


def add(level: str, name: str, detail: str = "") -> None:
    _rows.append((level, name, detail))


def _port_busy(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.35):
            return True
    except OSError:
        return False


def _load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def check_account() -> str:
    """检查目标账号；返回账号字符串（可能为空）。"""
    from qqvc import account as A

    uin = ""
    # 与 choose_account 的优先级保持一致：环境变量 > config/config.json。
    # 否则"临时指定一个号试跑"时，体检查的是配置里那个旧号，判断会错位。
    try:
        uin = (os.environ.get("QQVC_TARGET_QQ") or "").strip()
    except Exception:
        uin = ""
    if not uin:
        try:
            uin = A.read_target_qq()
        except Exception as e:
            add(FAIL, "读取目标账号", f"config/config.json 读不出来：{e}")
            return ""

    if not uin:
        add(FAIL, "目标账号", "config/config.json 里没有 target_qq，启动时无法确定登哪个号")
        return ""
    if not (uin.isdigit() and 5 <= len(uin) <= 12):
        add(FAIL, "目标账号", f"target_qq 不是合理的 QQ 号：{uin!r}")
        return uin

    src = "环境变量" if (os.environ.get("QQVC_TARGET_QQ") or "").strip() == uin else "配置文件"
    bad = PENALTY.get(uin)
    if not bad:
        add(OK, "目标账号", f"{uin}（来自{src}，不在已知处罚名单里）")
        return uin

    desc, until = bad
    if until is None:
        add(WARN, "目标账号", f"{uin} 曾受罚：{desc}。能用但风险高，建议换一个干净的老号")
    elif datetime.now() < until:
        left = until - datetime.now()
        hours = int(left.total_seconds() // 3600)
        add(FAIL, "目标账号",
            f"{uin} 仍在处罚期：{desc}；{until:%Y-%m-%d %H:%M} 才能再登录（还剩约 {hours} 小时）。"
            f"现在登一次只会再叠一条违规记录")
    else:
        add(OK, "目标账号", f"{uin}（来自{src}，处罚期已过：{until:%Y-%m-%d %H:%M}）")
    return uin


def check_ports() -> None:
    busy = [p for p in (PORT_FIRST, PORT_WEBUI, PORT_PANEL) if _port_busy(p)]
    if busy:
        add(WARN, "端口占用",
            f"{', '.join(map(str, busy))} 仍在监听 —— 上一次的实例没停干净？"
            f"先用「停止.cmd」清掉，否则会起第二个内核（＝多一次登录）")
    else:
        add(OK, "端口占用", f"{PORT_FIRST}/{PORT_WEBUI}/{PORT_PANEL} 都空闲")


def check_token(uin: str) -> None:
    from qqvc import account as A

    if not uin:
        return
    cfg_tok = A.onebot_config_token(uin)
    file_tok = ""
    try:
        if A.ONEBOT_TOKEN_FILE.is_file():
            file_tok = A.ONEBOT_TOKEN_FILE.read_text(encoding="utf-8").strip()
    except Exception:
        pass

    if cfg_tok is None:
        add(OK, "OneBot 令牌", f"{uin} 还没有 onebot 配置，首次启动会自动生成（含令牌）")
        return
    if cfg_tok == "":
        add(WARN, "OneBot 令牌", f"{uin} 的配置里 token 为空（内核不校验）。"
                                f"启动时会按新逻辑补上令牌，属正常")
        return
    if cfg_tok == file_tok:
        add(OK, "OneBot 令牌", "配置文件与 onebot_凭据字段.txt 一致")
    else:
        add(WARN, "OneBot 令牌",
            "配置文件里的令牌和 onebot_凭据字段.txt 不一致；bot 会以配置为准（不会连不上），"
            "但建议启动一次让两边自动对齐")


def check_auth_cooldown(uin: str) -> None:
    from qqvc import account as A

    path = Path(A.INBOX) / "qq_auth_invalid.json"
    data = _load_json(path)
    if not isinstance(data, dict) or not uin:
        add(OK, "登录态熔断", "没有快速登录被拒的记录")
        return
    ent = data.get(uin)
    if not isinstance(ent, dict):
        add(OK, "登录态熔断", f"{uin} 没有快速登录被拒的记录")
        return
    try:
        ts = float(ent.get("ts") or 0)
    except Exception:
        ts = 0
    hours = int(os.environ.get("QQVC_AUTH_INVALID_COOLDOWN_H", "6"))
    left = ts + hours * 3600 - time.time()
    if left <= 0:
        add(OK, "登录态熔断", f"{uin} 上次被拒已过冷却期")
    else:
        add(WARN, "登录态熔断",
            f"{uin} 上次快速登录被拒（{ent.get('reason', '')}），冷却还剩 "
            f"{int(left // 60)} 分钟。期间启动会跳过静默登录、直接弹扫码，属预期")


def check_logins_today() -> None:
    from qqvc import account as A

    d = Path(A.INBOX).parent / "napcat-logs"
    if not d.is_dir():
        add(OK, "今日登录次数", "还没有内核日志")
        return
    t0 = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    n = 0
    for p in d.glob("*.log"):
        try:
            if p.stat().st_mtime >= t0:
                n += 1
        except OSError:
            pass
    if n == 0:
        add(OK, "今日登录次数", "今天还没启动过内核")
    elif n <= 2:
        add(OK, "今日登录次数", f"今天启动内核 {n} 次（一次启动＝一次登录尝试）")
    else:
        add(WARN, "今日登录次数",
            f"今天已启动内核 {n} 次。每次启动都会用缓存凭证发起一次快速登录，"
            f"次数本身就是风控信号，别再反复起停")


def check_disk() -> None:
    from qqvc import account as A

    root = Path(A.INBOX).parent
    try:
        usage = shutil.disk_usage(str(root))
    except Exception as e:
        add(WARN, "磁盘空间", f"读不到 {root} 的容量：{e}")
        return
    free_gb = usage.free / (1024 ** 3)
    if free_gb < 5:
        add(FAIL, "磁盘空间", f"{root.drive} 只剩 {free_gb:.1f} GB，装不下视频")
    elif free_gb < 20:
        add(WARN, "磁盘空间", f"{root.drive} 剩 {free_gb:.1f} GB，建议先清一些")
    else:
        add(OK, "磁盘空间", f"{root.drive} 剩 {free_gb:.1f} GB")


def check_leftovers() -> None:
    from qqvc import account as A

    inbox = Path(A.INBOX)
    if not inbox.is_dir():
        add(FAIL, "inbox", f"数据目录不存在：{inbox}")
        return
    part = 0
    for pat in ("*.part", "*.tmp"):
        part += len(list(inbox.glob(pat)))
    if part:
        add(WARN, "残留临时文件", f"inbox 里有 {part} 个 .part/.tmp（上次中断留下的），可留可删")
    else:
        add(OK, "残留临时文件", "inbox 无 .part/.tmp")

    probe = inbox / ".preflight_probe"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        add(OK, "inbox 可写", str(inbox))
    except Exception as e:
        add(FAIL, "inbox 可写", f"写不进去：{e}")


def check_switches() -> None:
    images = os.environ.get("QQVC_IMAGES", "0")
    inc = os.environ.get("QQVC_INCREMENTAL_ONLY", "1")
    add(OK, "图片提取", "关闭（默认）" if images == "0" else f"开启 ({images})：会明显增加请求量")
    add(OK, "只收增量", "开启（不翻历史）" if inc != "0" else "关闭！会翻历史，风控风险高")


def main() -> int:
    quiet = "--quiet" in sys.argv
    _rows.clear()          # 同一进程内重复体检时不能把上一轮结论累加进来

    print("=" * 66)
    print(" QQ 视频归集器 · 试跑前体检（零网络、不登录、不启动进程）")
    print("=" * 66)

    uin = check_account()
    check_ports()
    check_token(uin)
    check_auth_cooldown(uin)
    check_logins_today()
    check_disk()
    check_leftovers()
    check_switches()

    icon = {OK: "  ok  ", WARN: " 提醒 ", FAIL: " 失败 "}
    if not quiet:
        for level, name, detail in _rows:
            print(f"[{icon[level]}] {name}" + (f"：{detail}" if detail else ""))
    else:
        for level, name, detail in _rows:
            if level != OK:
                print(f"[{icon[level]}] {name}" + (f"：{detail}" if detail else ""))

    n_fail = sum(1 for r in _rows if r[0] == FAIL)
    n_warn = sum(1 for r in _rows if r[0] == WARN)
    n_ok = sum(1 for r in _rows if r[0] == OK)
    print("-" * 66)
    print(f" 结果：{n_ok} 项正常 / {n_warn} 项提醒 / {n_fail} 项失败")
    if n_fail:
        print(" ★ 有失败项，先处理再启动（尤其是处罚期账号，登一次就多一条违规记录）")
    print("=" * 66)
    return 1 if n_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
