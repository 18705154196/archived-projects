import os
import sqlite3
import sys

sys.path.insert(0, r"C:\软件安装包\重要信息提取器")
from core import wechat  # noqa: E402

DB = r"C:\软件安装包\重要信息提取器\发布\重要信息提取器_便携版\data\taskhub.db"
TASK = 4

c = sqlite3.connect(DB)
rows = list(c.execute(
    "select id, src_path, dst_path from files"
    " where task_id=? and dst_path<>'' and state in ('placed','enc_pending')", (TASK,)
))
todo = [r for r in rows if not os.path.isfile(r[2])]
print("缺件:", len(todo))

ok = bad = 0
for fid, src, dst in todo:
    if not src.lower().endswith(".dat"):
        print("  非 dat，跳过:", dst[:80])
        bad += 1
        continue
    try:
        with open(src, "rb") as fh:
            data = fh.read()
        res = wechat.decrypt_bytes(data)
        plain = getattr(res, "data", None) or getattr(res, "plain", None)
        if not plain:
            print("  解不出:", src[-40:], getattr(res, "reason", ""))
            bad += 1
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as fh:
            fh.write(plain)
        ok += 1
    except OSError as exc:
        print("  失败:", dst[:80], exc)
        bad += 1

print("解码补齐:", ok, "未解决:", bad)
c.close()