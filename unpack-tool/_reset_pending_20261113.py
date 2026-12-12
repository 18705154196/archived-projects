"""把待续试队列里所有记录的断点归零，让修复后的代码完整重跑一遍。"""
import json
from pathlib import Path

REL = Path(__file__).resolve().parent / "发布包_20261113" / "批量解压器完整版_20261113"
p = REL / "cache" / "pending.json"
d = json.loads(p.read_text("utf-8"))
n = 0
for k, v in d.items():
    v["tried_base"] = 0
    v["tried_var"] = 0
    v["tried"] = 0
    v["candLen"] = 0
    v["exhausted"] = False
    v["note"] = "已用修复后的校验重跑"
    n += 1
p.write_text(json.dumps(d, ensure_ascii=False, indent=1), "utf-8")

alive = [v["path"] for v in d.values() if Path(v["path"]).exists()]
(REL / "logs" / "待重跑_20261113.txt").write_text("\n".join(alive), "utf-8")
print("重置记录", n, "条；磁盘上还在的包", len(alive))
for a in alive[:5]:
    print("  ", Path(a).name)
