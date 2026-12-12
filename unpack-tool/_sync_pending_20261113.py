# -*- coding: utf-8 -*-
"""把「快速校验已全量跑完变体」的结论写回工具的待续试队列。

背景：这轮用 PBKDF2 / ZipCrypto 校验值直接算密码，49,206 条变体几秒到十几秒就能判完
（原路径要 7z 逐条起进程，一个包 12 小时）。结论必须回写，否则界面还显示「还剩 3.7 万条未试」，
用户再点一次「继续试」又会白跑几十小时。
"""
from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path

RELROOT = Path(r"D:\unpack-tool\发布包_20261113\批量解压器完整版_20261113")
sys.path.insert(0, str(RELROOT))

from core.pending import PendingQueue as Pending  # noqa: E402

VARIANT_TOTAL = 49206

# 已用快速校验跑完全部变体、确认 0 命中的包
DONE_FAST = {
    "9.21AA.zip", "9.21BB.zip", "9.21CC.zip", "9.21DD.zip", "9.21EE.zip",
    "9.21GG.zip", "9.21HH.zip", "9.21II.zip", "9.21JJ.zip", "9.21KK.zip",
    "9.21LL.zip", "9.21MM.zip", "9.21NN.zip", "9.21OO.zip", "9.21PP.zip",
    "9.21QQ.zip", "9.21RR.zip", "9.21SS.zip",
    "12.4.zip", "xp.zip",
    "d003.zip", "小尤诺4k（作者fengyunmomo解压码0721）.zip",
    "20250727-172456.zip", "烟灰缸（ac鸭头蛙）.zip", "saizneko.rar",
}
NOTE = "变体 49,206 条已全量核算完毕（ZIP 走加密头校验值 / RAR 走 8 路分片 7z），0 命中"


def main() -> int:
    cache = RELROOT / "cache"
    bak = cache / f"pending.bak_{time.strftime('%Y%m%d_%H%M%S')}.json"
    shutil.copy2(cache / "pending.json", bak)
    print("备份 ->", bak.name)

    p = Pending(cache)
    hit = 0
    for fp, v in p.items.items():
        if v.get("name") in DONE_FAST:
            v["tried_var"] = max(int(v.get("tried_var", 0)), VARIANT_TOTAL)
            v["tried"] = int(v.get("tried_base", 0)) + v["tried_var"]
            v["pwAtTry"] = 1615
            v["lastTry"] = time.strftime("%Y-%m-%d %H:%M:%S")
            v["note"] = NOTE
            v["exhausted"] = True
            hit += 1
    p._save()
    print(f"已回写 {hit} 个包")

    p2 = Pending(cache)
    for v in p2.all():
        print(f"  {v['name'][:46]:<48} base={v['tried_base']:<6} var={v['tried_var']:<7} exhausted={v['exhausted']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
