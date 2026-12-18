# -*- coding: utf-8 -*-
r"""v2.0.24 两个回归测试（都是 2026-12-13 全盘 31.7TB 扫描踩出来的）。

钉死两件事：
1. 「跳过 ≠ 不存在」：被 min_size / 程序资源图标规则跳过的文件，必须算进
   mark_missing 的 present 集合。否则本次扫描会把几十万个仍然存在的文件
   标成 missing，它们从此不再作为历史副本参与跨盘匹配。
   （实测：J: 卷 727228 条里 401463 条被误标，55%）
2. log() 永远不能因为控制台编码抛异常：GBK 撞上路径里的 emoji（U+26AB）时，
   异常从 build_folder_groups 内部一路穿到扫描主流程的 except，
   把**整目录重复结果整体丢弃**（folder_groups=[]）。
   （实测：已识别 21 个整目录组，因最后一条日志失败而全部作废）
"""
import io
import os
import sys
import sqlite3
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "src"))

from dedupe.library import Library
from dedupe.scanner import Scanner, FileRec

PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS", name)
    else:
        FAIL += 1
        print("  FAIL", name, "::", extra)


def rec(path, size=4096, serial="s1"):
    return FileRec(path=path, name=os.path.basename(path),
                   ext=os.path.splitext(path)[1].lower(), size=size,
                   mtime=1.0, inode=0, nlink=1, drive="Z:",
                   serial=serial, vol="T")


def main():
    print("=" * 70)
    print("v2.0.24 跳过≠不存在 + 日志编码兜底")
    print("=" * 70)
    tmp = tempfile.mkdtemp(prefix="v2024_")
    db = os.path.join(tmp, "t.db")

    # ================= 1. present 必须含被跳过的路径 =================
    print("\n[1] 被规则跳过的文件不能标 missing")
    lib = Library(db)
    sc = Scanner(lib)

    keep = [r"Z:\相册\a.jpg", r"Z:\相册\b.jpg"]
    skipped = [r"Z:\游戏\game\gui\button\ok.png",      # 程序资源图标
               r"Z:\游戏\gui\arrow.png",               # 同上
               r"Z:\相册\tiny.jpg"]                    # min_size 跳过
    # 先把「上次扫描」的 5 条都写进库（missing=0）
    lib.upsert_many([("s1", p, os.path.basename(p),
                      os.path.splitext(p)[1].lower(), 4096, 1.0, 0, 1,
                      None, None, "image") for p in keep + skipped])
    before = lib.con.execute(
        "select count(*) from files where serial='s1' and missing=0"
    ).fetchone()[0]
    check("初始 5 条都在库（missing=0）", before == 5, "before=%s" % before)

    # 模拟本次扫描：keep 被收录，skipped 走 _mark_seen_skip（不写库）
    sc._seen_skip = {}
    for p in skipped:
        sc._mark_seen_skip("s1", p)
    sc._persist([rec(p) for p in keep], mark_missing=True)

    still = lib.con.execute(
        "select count(*) from files where serial='s1' and missing=0"
    ).fetchone()[0]
    check("被跳过的 3 条没有被误标 missing（仍 missing=0）", still == 5,
          "missing=0 只剩 %s 条（应 5）" % still)
    marked = lib.con.execute(
        "select count(*) from files where serial='s1' and missing=1"
    ).fetchone()[0]
    check("没有凭空多出 missing 记录", marked == 0, "marked=%s" % marked)

    # ============ 反例：真的没见到的文件，必须标 missing ============
    print("\n[2] 真被删掉的文件仍然要标 missing（不能矫枉过正）")
    # 新一轮遍历：这次没有跳过任何东西（scan() 的 reset 会清空 _seen_skip，
    # 这里手动清，模拟"这些文件确实不在了"）
    sc._seen_skip = {}
    sc._persist([rec(p) for p in keep], mark_missing=True)
    gone = lib.con.execute(
        "select path from files where serial='s1' and missing=1"
    ).fetchall()
    gpaths = sorted(x[0] for x in gone)
    check("3 条跳过的文件这次真没见到 → 全标 missing",
          len(gone) == 3, "gone=%s" % gpaths)

    # ============ 3. log() 遇 emoji 不抛异常 ============
    print("\n[3] log() 撞上 GBK 无法编码的字符不抛异常")
    from dedupe import server as S

    class FakeStdout:                     # 模拟 GBK 控制台
        encoding = "gbk"

        def write(self, s):
            s.encode("gbk")               # 不可编码就抛 UnicodeEncodeError
            return len(s)

        def flush(self):
            pass

    class St:
        logs = []

    st = St()
    # 借用真的 log 实现
    orig = sys.stdout
    sys.stdout = FakeStdout()
    err = ""
    try:
        S.AppState.log(st, "整目录重复：O:\\⚫️B站删减版（8 个文件）")
    except Exception as e:                # noqa: BLE001
        err = repr(e)
    finally:
        sys.stdout = orig
    check("emoji 路径打日志不抛异常", err == "", err)
    check("日志行仍然记录下来（只是控制台做了替换）",
          any("B站删减版" in x for x in st.logs), st.logs[-1:] if st.logs else "")

    # 正常字符仍然原样输出
    buf = io.StringIO()

    class Cap:
        encoding = "gbk"

        def write(self, s):
            buf.write(s)
            return len(s)

        def flush(self):
            pass

    sys.stdout = Cap()
    try:
        S.AppState.log(st, "普通日志 abc 123")
    finally:
        sys.stdout = orig
    check("普通日志内容未被改动", "普通日志 abc 123" in buf.getvalue(),
          buf.getvalue()[:60])

    lib.close()
    print("\n" + "=" * 70)
    print("PASS %d / FAIL %d" % (PASS, FAIL))
    print("=" * 70)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
