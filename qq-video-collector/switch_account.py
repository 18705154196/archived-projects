"""换号：先选一个号，体检通过后再用正常节奏启动。

为什么要单独一个入口：`启动.cmd` 会沿用 config/config.json 里记着的上次那个号
（日常启动不该每次都问）。但真要换号时，如果还是沿用旧号就等于"选了没用"。
本脚本先让你选、把选中的号通过环境变量交给启动器，再走体检 + 正常启动。

用法：双击 `换号.cmd`，或 `python switch_account.py`
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR / "src"))


def main() -> int:
    from qqvc import account as ACC

    cur = ""
    try:
        cur = ACC.read_target_qq()
    except Exception:
        pass

    print()
    print("=" * 60)
    print(" 换一个 QQ 号来抓取")
    print("=" * 60)
    if cur:
        print(f" 当前配置的账号：{cur}")
    print(" 注意：同一个号一天内反复起停会增加风控风险，换号前先退出 QQ 客户端。")
    print()

    accounts = ACC.list_local_accounts()
    if accounts:
        print(" 本机检测到的账号：")
        for i, a in enumerate(accounts, 1):
            tag = "可直接登录" if a["has_token"] else "需扫码登录"
            mark = "  ← 当前" if a["uin"] == cur else ""
            print(f"   {i}. {a['uin']}   ({tag}){mark}")
        print(f"   {len(accounts) + 1}. 手动输入其它 QQ 号")
        print()

    try:
        s = input(" 输入序号或直接输入 QQ 号（回车取消）: ").strip()
    except (EOFError, KeyboardInterrupt):
        return 1
    if not s:
        print(" 已取消。")
        return 1

    uin = ""
    if s.isdigit() and accounts and 1 <= int(s) <= len(accounts):
        uin = accounts[int(s) - 1]["uin"]
    elif s.isdigit() and accounts and int(s) == len(accounts) + 1:
        v = input(" 请输入 QQ 号: ").strip()
        uin = v if v.isdigit() else ""
    elif s.isdigit() and 5 <= len(s) <= 12:
        uin = s
    if not uin:
        print(" 输入无效，已取消。")
        return 1

    os.environ["QQVC_TARGET_QQ"] = uin
    print(f"\n 本次使用账号：{uin}")

    # 体检（含"是否仍在处罚期"的硬拦截）——换号最容易踩这个坑
    sys.argv = ["preflight", "--quiet"]
    import preflight

    if preflight.main() != 0:
        print()
        print(" 体检未通过，已中止。处理好上面标「失败」的项再试。")
        return 1
    print()

    import launcher

    return launcher.main()


if __name__ == "__main__":
    raise SystemExit(main())
