"""把「历史回补」请求写进 inbox/backfill_request.json。

为什么要走文件而不是直接拉：
  真正能拉历史的只有那个已经连着 OneBot 的 bot 进程（它持有 WS 连接和限速状态）。
  独立脚本硬连一个 WS 会和它抢连接、也没法共享"每批间隔"的节奏控制。
  所以这里只投递请求，bot 30 秒内自己认领，按它自己的慢节奏跑。

用法：
    python backfill_req.py          # 默认回补最近 3 天
    python backfill_req.py 7        # 回补最近 7 天（1~30）
    python backfill_req.py stop     # 请求停止（当前这批处理完就停）
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE / "src"))

try:
    from qqvc.paths import pick_data_root
    DATA_ROOT = pick_data_root()
except Exception:
    DATA_ROOT = Path(r"D:\qq-video-collector")

INBOX = Path(os.environ.get("QQVC_INBOX", str(DATA_ROOT / "inbox")))


def main() -> int:
    arg = (sys.argv[1] if len(sys.argv) > 1 else "").strip().lower()
    INBOX.mkdir(parents=True, exist_ok=True)

    if arg in ("stop", "s"):
        (INBOX / "backfill_stop").write_text(str(time.time()), encoding="utf-8")
        print("已请求停止：当前这批处理完就停，进度已保存。")
        return 0

    try:
        days = int(arg) if arg else 3
    except ValueError:
        print(f"参数看不懂：{arg}（用 1~30 的天数，或 stop）")
        return 2
    days = max(1, min(30, days))

    (INBOX / "backfill_request.json").write_text(
        json.dumps({"days": days, "by": "cmd", "at": time.time()}, ensure_ascii=False),
        encoding="utf-8")
    print(f"已排队：回补最近 {days} 天。机器人最多 30 秒内开始（要它正在运行才有用）。")
    print(f"  请求文件：{INBOX / 'backfill_request.json'}")
    print("  进度看控制面板 http://127.0.0.1:8770/ 的「历史回补」一栏")
    return 0


if __name__ == "__main__":
    sys.exit(main())
