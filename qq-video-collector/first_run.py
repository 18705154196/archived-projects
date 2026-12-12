"""首次在一个新账号上试跑：先体检，再用「保守档」参数启动。

为什么单独做一个入口，而不是改默认值：
  默认参数是给"已经稳定跑起来的账号"用的（每 60 分钟一轮、每轮 3 次重试）。
  新账号第一次上线，风控基线还没建立，应该用最省的姿势先跑通一次：
      - 不补抓历史（只收增量）
      - 不启动就回扫
      - 定时器拉到 4 小时（增量模式下它只做本地清理，本身不联网）
      - 每轮只重试 1 次、间隔拉到 15 秒
      - 图片提取关闭
  跑通、确认这个号没问题之后，再换回「启动.cmd」用正常节奏。

用法：
  python first_run.py                  （或双击「首次试跑-保守.cmd」）
  python first_run.py --account [QQ号已脱敏]   # 直接指定要试跑的老号
  加 --no-preflight 可跳过体检（不建议）
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

# ★ 保守档：这些值会**强制覆盖**环境里已有的同名变量，
#   否则用户上一次留下的宽松参数（或用例里 export 的）会悄悄生效。
CONSERVATIVE = {
    "QQVC_INCREMENTAL_ONLY": "1",     # 只收增量，绝不翻历史
    "QQVC_IMAGES": "0",               # 图片提取关闭（当前 NapCat 取不到图片直链）
    "QQVC_BOOT_SCAN": "0",            # 启动时不补抓
    "QQVC_SCAN_MIN": "240",           # 定时器 4 小时（增量模式下只做本地清理）
    "QQVC_ROUNDS": "1",               # 每轮只重试 1 次
    "QQVC_GAP_MS": "15000",           # 重试间隔 15 秒
    "QQVC_COLD_START": "baseline",    # 冷启动只记最新游标，不展开历史
    "QQVC_AUTH_INVALID_COOLDOWN_H": "12",  # 登录态被拒后冷却 12 小时
}


def _arg_account() -> str:
    """取 --account 指定的 QQ 号（支持 `--account 123` 和 `--account=123`）。"""
    argv = sys.argv[1:]
    for i, a in enumerate(argv):
        if a == "--account" and i + 1 < len(argv):
            return argv[i + 1].strip()
        if a.startswith("--account="):
            return a.split("=", 1)[1].strip()
    return ""


def _run_preflight():
    """跑体检（静默模式只打印异常项）。返回 (是否通过, 模块)。"""
    sys.argv = ["preflight", "--quiet"]
    import preflight

    preflight._rows.clear()          # 二次体检不能把上一轮的结果累加进来
    return preflight.main() == 0, preflight


def _ask_account(reason: str) -> str:
    print()
    print(f" {reason}")
    print(" 请输入要用来试跑的老号 QQ 号（留空 = 退出）：")
    try:
        s = input("    QQ 号: ").strip()
    except (EOFError, KeyboardInterrupt):
        return ""
    if not s:
        return ""
    if not (s.isdigit() and 5 <= len(s) <= 12):
        print(" 不是一个有效的 QQ 号，已取消。")
        return ""
    return s


def main() -> int:
    print("=" * 66)
    print(" QQ 视频归集器 · 首次试跑（保守档）")
    print("=" * 66)
    print(" 本次使用的参数（强制覆盖）：")
    for k, v in CONSERVATIVE.items():
        old = os.environ.get(k)
        note = f"（原值 {old}）" if old is not None and old != v else ""
        print(f"   {k:<30} = {v}{note}")
        os.environ[k] = v
    print("=" * 66)

    acc = _arg_account()
    if acc:
        os.environ["QQVC_TARGET_QQ"] = acc
        print(f" 本次试跑账号（命令行指定）：{acc}")

    if "--no-preflight" not in sys.argv:
        ok, _pf = _run_preflight()
        if not ok and not acc:
            # 体检没过最常见的原因就是"配置里那个号还在处罚期"。
            # 与其让人自己去找配置文件改，不如就地让人报一个新号。
            acc = _ask_account("体检未通过（详见上面标「失败」的项）。")
            if not acc:
                print()
                print(" 已取消，没有启动任何东西。")
                return 1
            os.environ["QQVC_TARGET_QQ"] = acc
            print(f" 改用账号：{acc}")
            ok, _pf = _run_preflight()
        if not ok:
            print()
            print(" 体检未通过，已中止启动。处理好上面标「失败」的项再试。")
            print(" 只想看体检详情：双击「试跑前体检.cmd」。")
            return 1
        print()

    import launcher

    return launcher.main()


if __name__ == "__main__":
    raise SystemExit(main())
