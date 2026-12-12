"""自动接力：等 T0 批次结束 → 自动启动 T1 挂机枚举。

用途：用户不常在电脑前，让两梯队自己串起来跑完，不用人工点。
判断 T0 结束：日志出现「本轮汇总」或 T0 进程全部退出。
"""
from __future__ import annotations

import json
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
T0_LOG = BASE / "logs" / "batch_20261112_run.log"


def log(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] [chain] {msg}"
    print(line, flush=True)
    with open(BASE / "logs" / "chain_20261112.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def t0_finished() -> bool:
    if not T0_LOG.exists():
        return False
    try:
        return "本轮汇总" in T0_LOG.read_text("utf-8", "replace")
    except OSError:
        return False


def main() -> None:
    log("接力看门狗启动，等待 T0 结束...")
    waited = 0
    while not t0_finished():
        time.sleep(20)
        waited += 20
        if waited % 300 == 0:
            log(f"T0 仍在跑（已等 {waited//60} 分钟）")
        if waited > 3 * 3600:
            log("等待超过 3 小时，T0 疑似异常，仍继续启动 T1（T1 会自动跳过已解出的包）")
            break
    log(f"T0 已结束（等待 {waited//60} 分钟），启动 T1 挂机枚举")
    # 给 T0 线程一点收尾时间
    time.sleep(5)
    import batch_enum_20261112
    batch_enum_20261112.main()
    log("T1 结束，全链路完成")


if __name__ == "__main__":
    main()
