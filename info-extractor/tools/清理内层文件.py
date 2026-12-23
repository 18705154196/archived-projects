import os
import sqlite3

DB = r"C:\软件安装包\重要信息提取器\发布\重要信息提取器_便携版\data\taskhub.db"
OUT = r"C:\微信4.0提取_20261206"
TASK = 4

c = sqlite3.connect(DB)
rows = c.execute(
    "select id, dst_path, from_archive from files where task_id=? and from_archive=1", (TASK,)
).fetchall()
print("内层行数:", len(rows))

removed = files_gone = 0
for fid, dst, _fa in rows:
    if dst:
        low = os.path.abspath(dst).lower()
        if low.startswith(os.path.abspath(OUT).lower()) and os.path.isfile(dst):
            try:
                os.remove(dst)
                files_gone += 1
            except OSError:
                pass
    c.execute("delete from files where id=?", (fid,))
    removed += 1

c.execute("delete from archives where task_id=? and status='extracted'", (TASK,))
c.commit()
print("删行:", removed, "删文件:", files_gone)

# 清空目录（自底向上）
for root, dirs, files in os.walk(OUT, topdown=False):
    if not dirs and not files:
        try:
            os.rmdir(root)
        except OSError:
            pass

print("剩余:", c.execute(
    "select state,count(*) from files where task_id=? group by state", (TASK,)
).fetchall())
c.close()