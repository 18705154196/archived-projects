# -*- coding: utf-8 -*-
"""v2.0.10 回归：整目录删除后，文件视图要联动清理。

用户实测：在「按文件夹看」删了文件夹，文件不在了（点位置报路径不存在），
但「按文件看」仍显示这些文件的重复、顶部"可回收空间"也没变。

根因：/api/execute-folders 成功后只摘了 st.folder_groups，没同步裁剪
st.groups / st.cross_groups 里位于被删目录下的文件；前端也只重渲染文件夹视图。

本测试：
  * 直接调用 _prune_groups_by_dirs 验证裁剪规则（FileRecord / dict 两种文件）；
  * 静态确认服务端在成功分支调用裁剪、前端 execFolders 成功后 loadResults()。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))
from dedupe.server import _prune_groups_by_dirs  # noqa: E402


class FileRecStub(object):
    """模拟 scanner.FileRec —— 裁剪逻辑只读 .path"""
    def __init__(self, path):
        self.path = path

ok = fail = 0


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print("  PASS", name)
    else:
        fail += 1
        print("  FAIL", name, (":: " + str(detail)) if detail else "")


DROP = r"E:\media\videos4\BigAlbum5020"


def fdict(path):
    return {"path": path, "size": 100}


def fobj(path):
    return FileRecStub(path)


print("=== 1. 组内一份在被删目录、一份在保留目录 → 不足2份整组丢弃 ===")
groups = [{
    "key": "s:aaa", "size": 100,
    "files": [fobj(DROP + r"\a.jpg"), fobj(r"F:\keep\a.jpg")],
}]
out = _prune_groups_by_dirs(groups, [DROP])
check("整组被丢弃", out == [], out)

print("=== 2. 三份里删掉被删目录那份，剩2份 → 保留并摘掉那一份 ===")
groups = [{
    "key": "s:bbb", "size": 100,
    "files": [fobj(DROP + r"\b.jpg"), fobj(r"F:\keep\b.jpg"),
              fobj(r"D:\other\b.jpg")],
}]
out = _prune_groups_by_dirs(groups, [DROP])
check("组保留", len(out) == 1, out)
check("只剩两份", len(out[0]["files"]) == 2,
      [f.path for f in out[0]["files"]])
check("被删目录那份已移除",
      all(not f.path.startswith(DROP) for f in out[0]["files"]))

print("=== 3. dict 形式的文件记录同样被裁剪 ===")
groups = [{
    "key": "s:ccc", "size": 100,
    "files": [fdict(DROP + r"\c.jpg"), fdict(r"F:\keep\c.jpg"),
              fdict(r"D:\other\c.jpg")],
}]
out = _prune_groups_by_dirs(groups, [DROP])
check("dict 组裁剪到两份", len(out) == 1 and len(out[0]["files"]) == 2,
      [f["path"] for f in out[0]["files"]] if out else out)

print("=== 4. 与任何被删目录无关的组原样保留 ===")
groups = [{
    "key": "s:ddd", "size": 100,
    "files": [fobj(r"F:\keep\d.jpg"), fobj(r"D:\other\d.jpg")],
}]
out = _prune_groups_by_dirs(groups, [DROP])
check("无关组保留", len(out) == 1 and len(out[0]["files"]) == 2)
check("原对象未被原地修改", groups[0] is out[0], "应为同一个对象引用")

print("=== 5. 多个被删目录一起生效 ===")
DROP2 = r"E:\media\videos5\backup"
groups = [{
    "key": "s:eee", "size": 100,
    "files": [fobj(DROP + r"\e.jpg"), fobj(DROP2 + r"\e.jpg"),
              fobj(r"F:\keep\e.jpg")],
}]
out = _prune_groups_by_dirs(groups, [DROP, DROP2])
check("两份被删只剩一份 → 整组丢弃", out == [], out)

print("=== 6. 路径前缀边界：同名前缀目录不误伤 ===")
# 被删 E:\media\videos4，但有 E:\media\videos40 不该被匹配
groups = [{
    "key": "s:fff", "size": 100,
    "files": [fobj(r"E:\media\videos40\x.jpg"), fobj(r"F:\keep\x.jpg")],
}]
out = _prune_groups_by_dirs(groups, [r"E:\media\videos4"])
check("videos40 不被误删", len(out) == 1 and len(out[0]["files"]) == 2)

print("=== 7. 服务端/前端静态联动确认 ===")
sv = open(os.path.join(ROOT, "src", "dedupe", "server.py"),
          encoding="utf-8").read()
ui = open(os.path.join(ROOT, "src", "dedupe", "ui.html"),
          encoding="utf-8").read()
check("execute-folders 成功分支调用 _prune_groups_by_dirs",
      "_prune_groups_by_dirs(st.groups, deleted_dirs)" in sv and
      "_prune_groups_by_dirs(\n                        st.cross_groups, deleted_dirs)" in sv)
check("前端 execFolders 成功后 loadResults()",
      "if(okKeys.size) await loadResults();" in ui)

print("\n结果: %d PASS / %d FAIL" % (ok, fail))
if fail:
    raise SystemExit(1)
