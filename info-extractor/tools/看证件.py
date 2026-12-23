import sqlite3

DB = r"C:\软件安装包\重要信息提取器\发布\重要信息提取器_便携版\data\taskhub.db"
c = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
rows = list(c.execute(
    "select rel_path, dst_path, size from files where task_id=4 and category='证件' order by size desc"
))
print("证件总数:", len(rows))
for rel, dst, size in rows[:10]:
    print("%9d  %s" % (size, rel[-70:]))
    print("          ", dst)