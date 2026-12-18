import hashlib
import os
import shutil
import sqlite3

DB = r"<运行时数据库>"
OUT = r"<实测输出目录>"
TASK = 4


def sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for blk in iter(lambda: fh.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


c = sqlite3.connect(DB)
rows = list(c.execute(
    "select id, src_path, dst_path, size, sha256 from files"
    " where task_id=? and dst_path<>'' and state in ('placed','enc_pending')", (TASK,)
))
missing = [r for r in rows if not os.path.isfile(r[2])]
print("缺件:", len(missing))

fixed = bad = 0
for fid, src, dst, size, sha in missing:
    if not os.path.isfile(src):
        print("  源也没了:", src[:100])
        bad += 1
        continue
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + ".repair"
    try:
        shutil.copy2(src, tmp)
        got = sha256_of(tmp)
        if sha and got != sha:
            print("  sha 不符:", dst[:90])
            os.remove(tmp)
            bad += 1
            continue
        os.replace(tmp, dst)
        fixed += 1
    except OSError as exc:
        print("  复制失败:", dst[:90], exc)
        bad += 1

print("补齐:", fixed, "失败:", bad)
c.close()