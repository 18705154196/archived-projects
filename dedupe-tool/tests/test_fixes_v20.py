# -*- coding: utf-8 -*-
"""v2.0 回归测试：整目录重复 + 空文件夹连带清理。

对应两个实际诉求：
  1. "两个大文件夹一个是下完的、一个没下完，能不能直接删整个文件夹"
     → folders.build_folder_groups 找出"内容被完全包含"的目录
  2. "自动删除后，剩下的空文件夹能不能一起删掉"
     → executor.cleanup_empty_dirs，只清"因为这次删文件才变空"的链

会真的把测试目录送进回收站（小文件，可恢复）。
    python tests/test_fixes_v20.py
"""
import os
import shutil
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "src"))

from dedupe.executor import Executor, cleanup_empty_dirs   # noqa: E402
from dedupe.folders import (build_folder_groups, is_under,     # noqa: E402
                            is_drive_root)
from dedupe.library import Library                          # noqa: E402

ROOT = r"C:\存储测试区\_t20"
ok = True


def check(name, cond, extra=""):
    global ok
    print(("  [PASS] " if cond else "  [FAIL] ") + name +
          (" | " + str(extra) if extra else ""))
    if not cond:
        ok = False


def wr(path, size, seed):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(bytes([(seed + i) % 251 for i in range(size)]))
    return path


def rec(path, size, h):
    return {"path": path, "size": size, "full": h}


shutil.rmtree(ROOT, ignore_errors=True)
os.makedirs(ROOT, exist_ok=True)

# ================================================================ 1. 路径判定
print("[1] 路径判定（盘根拼接的经典坑）")
check("E:\\视频4 在 E:\\ 之下", is_under(r"E:\视频4", "E:\\"))
check("E:\\ab 不在 E:\\a 之下", not is_under(r"E:\ab", r"E:\a"))
check("E:\\ 是盘根", is_drive_root("E:\\"))
check("E:\\视频4 不是盘根", not is_drive_root(r"E:\视频4"))

# ================================================================ 2. 目录匹配
print("[2] 整目录重复：下完的那份留下、残缺的那份删掉")
base = os.path.join(ROOT, "media")
full = os.path.join(base, "作品A")
part = os.path.join(base, "作品A-未完成")
recs = []
for i in range(5):
    p = wr(os.path.join(full, "ep%d.mp4" % i), 4000 + i, i)
    recs.append(rec( p, 4000 + i, "hA%d" % i))
for i in range(3):
    p = wr(os.path.join(part, "ep%d.mp4" % i), 4000 + i, i)
    recs.append(rec(p, 4000 + i, "hA%d" % i))
# 残缺那边还有下载残留，不该影响判定
wr(os.path.join(part, "ep3.mp4.!ut"), 100, 9)
# 独有内容不该被报
for i in range(2):
    p = wr(os.path.join(base, "独有", "u%d.mp4" % i), 700 + i, 40 + i)
    recs.append(rec(p, 700 + i, "hU%d" % i))

gs = build_folder_groups(recs, min_files=2)
check("只报 1 组（独有不报）", len(gs) == 1, "实际 %d 组" % len(gs))
if gs:
    g = gs[0]
    check("建议删残缺那份", os.path.normcase(g["drop"]) == os.path.normcase(part),
          g["drop"])
    check("保留完整那份", os.path.normcase(g["keep"]) == os.path.normcase(full),
          g["keep"])
    check("文件数 3 → 5", g["drop_files"] == 3 and g["keep_files"] == 5,
          "%s → %s" % (g["drop_files"], g["keep_files"]))

# ================================================================ 3. 执行
print("[3] 删除前核对夹带文件")
lib = Library(os.path.join(ROOT, "_db", "dedupe.db"))
ex = Executor(lib, os.path.join(ROOT, "_q"), log=lambda m: None)

info = ex.inspect_folder(part)
check("核对出 3 个媒体 + 1 个残留",
      len(info["media"]) == 3 and len(info["junk"]) == 1,
      "media=%d junk=%d others=%d" % (len(info["media"]), len(info["junk"]),
                                      len(info["others"])))

d = ex.delete_folder(gs[0], dry_run=True)
check("预览不真删", d["ok"] and d.get("dry") and os.path.isdir(part))

print("[4] 夹带字幕时拒绝整删")
wr(os.path.join(part, "ep0.srt"), 200, 77)
d = ex.delete_folder(gs[0])
check("有 .srt 时拒绝", (not d["ok"]) and d.get("blockers"),
      d.get("error", ""))
os.remove(os.path.join(part, "ep0.srt"))

d = ex.delete_folder(gs[0])
check("清掉字幕后再删就成功", d["ok"], d.get("error", ""))
check("残缺目录已消失", not os.path.isdir(part))
check("完整目录还在", os.path.isdir(full) and len(os.listdir(full)) == 5)
check("保留了 3 个文件的空间统计", d.get("files") == 4, d.get("files"))

print("[5] 删除目标与保留目录重叠时拒绝")
bad = {"drop": full, "keep": os.path.join(full, "ep0.mp4")}
d2 = ex.delete_folder(bad)
check("拒绝删保留方的父路径", not d2["ok"], d2.get("error", ""))

# ================================================================ 4. 空目录
print("[6] 文件删完后连带清理空文件夹")
# c/d1/x.mp4 与 c/d2/x.mp4 内容相同；删掉 d2 里的文件后 d2 应该被清掉
d1 = os.path.join(ROOT, "c", "d1")
d2 = os.path.join(ROOT, "c", "d2", "inner")     # 多一层，验证向上递归
wr(os.path.join(d1, "x.mp4"), 5000, 11)
wr(os.path.join(d2, "x.mp4"), 5000, 11)
keep_file = os.path.join(ROOT, "c", "d3", "other.mp4")
wr(keep_file, 6000, 12)

os.remove(os.path.join(d2, "x.mp4"))
removed = cleanup_empty_dirs([d2], stop_at=[ROOT], dry_run=True)
check("预览能识别空链", any(os.path.normcase(r) == os.path.normcase(d2)
                            for r in removed), removed)
check("预览不真删", os.path.isdir(d2))
check("预览能连上级一起识别", any(
    os.path.normcase(r) == os.path.normcase(os.path.dirname(d2))
    for r in removed), removed)

removed = cleanup_empty_dirs([d2], stop_at=[ROOT])
check("inner 被删", not os.path.isdir(d2))
check("上级 d2 也被删", not os.path.isdir(os.path.dirname(d2)),
      os.path.dirname(d2))
check("到 c 就停（c 里还有 d1/d3）", os.path.isdir(os.path.join(ROOT, "c")))
check("不碰有文件的目录", os.path.isdir(os.path.dirname(keep_file)))
check("返回清单非空", len(removed) >= 2, removed)

print("[7] 边界：扫描根本身不会被删")
removed = cleanup_empty_dirs([ROOT], stop_at=[ROOT])
check("扫描根保留", os.path.isdir(ROOT))

lib.close()
print("\n结果:", "全部通过" if ok else "有失败项")
sys.exit(0 if ok else 1)
