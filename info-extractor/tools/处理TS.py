"""整理 .ts（命令行壳）：真正的逻辑在 core\tsfix.py，打包后的 exe 走 fix-ts 子命令。

用法：
  python tools\处理TS.py --task 5              # 只看会怎么处理（dry-run）
  python tools\处理TS.py --task 5 --apply      # 真合并 / 改名 / 归堆
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import tsfix  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", type=int, required=True)
    ap.add_argument("--db", default=os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "data", "taskhub.db"))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--keep", action="store_true")
    a = ap.parse_args()
    return tsfix.run(a.task, db=a.db, apply=a.apply, keep=a.keep)


if __name__ == "__main__":
    sys.exit(main())