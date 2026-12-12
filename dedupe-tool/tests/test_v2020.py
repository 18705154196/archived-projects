# -*- coding: utf-8 -*-
"""v2.0.20 回归：按文件夹查看「列全 + 不给出会自删保留方的建议」，
以及整目录删除前「按指纹库复核保留方」。

覆盖点：
  1) A⊂B⊂C 三层包含要一次列全（不是只报最外面一层），且所有建议的
     保留方都不是别的建议要删的目录；
  2) 父目录只有一个子目录（内容等价）时，绝不能报「删父留子」——
     删父会把子目录（保留方）一起删掉；
  3) 同一份内容有多份副本时全部列出（不是只报一条）；
  4) 冲突判定方向化：两个 drop 指向同一个 keep 都要保留；
  5) verify_contained：保留方缺文件要拒绝、齐全要放行、没记录要拒绝；
  6) delete_folder 在复核不通过时拒绝执行（dry_run 只提示不阻断）。
"""
import os
import sqlite3
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))

from dedupe.folders import build_folder_groups, is_under   # noqa: E402
from dedupe.library import Library                          # noqa: E402
from dedupe.executor import Executor                        # noqa: E402

OK = [0]
BAD = []


def check(name, cond, extra=""):
    if cond:
        OK[0] += 1
        print("  PASS %s" % name)
    else:
        BAD.append(name)
        print("  FAIL %s :: %s" % (name, extra))


def rec(path, size, h):
    return {"path": path, "size": size, "full": h}


def groups(recs, **kw):
    return build_folder_groups(recs, **kw)


def assert_keep_safe(gs, tag):
    """所有建议：保留方与删除方绝不能有任何路径重叠（双向）。

    · keep 在 drop 内 → 删 drop 会把保留方一起删掉；
    · drop 在 keep 内 → 「包含」只是父子结构造成的假象，删掉子目录后
      那份数据就没了（用户实测踩到：删 视频\\5 留 视频）。
    """
    bad = [(g["drop"], g["keep"]) for g in gs
           if is_under(g["keep"], g["drop"]) or is_under(g["drop"], g["keep"])]
    check("%s：删/留目录互不包含" % tag, not bad, str(bad))


def main():
    print("=" * 60)
    print("[1] 三层包含 A⊂B⊂C 要列全，且都指向同一个最终保留方")
    r = [rec(r"E:\A\1.jpg", 100, "h1"), rec(r"E:\A\2.jpg", 200, "h2"),
         rec(r"F:\B\1.jpg", 100, "h1"), rec(r"F:\B\2.jpg", 200, "h2"),
         rec(r"F:\B\3.jpg", 300, "h3"),
         rec(r"G:\C\1.jpg", 100, "h1"), rec(r"G:\C\2.jpg", 200, "h2"),
         rec(r"G:\C\3.jpg", 300, "h3"), rec(r"G:\C\4.jpg", 400, "h4")]
    gs = groups(r)
    drops = sorted(g["drop"] for g in gs)
    check("三层都要报出（2 条）", len(gs) == 2,
          "got %d: %s" % (len(gs), drops))
    check("含 E:\\A 与 F:\\B", drops == [r"E:\A", r"F:\B"], str(drops))
    keeps = set(g["keep"] for g in gs)
    check("两条都指向 G:\\C（保留方不会被删）", keeps == {r"G:\C"}, str(keeps))
    assert_keep_safe(gs, "三层")
    for g in gs:
        check("keep_files 与保留方一致：%s" % g["keep"],
              g["keep_files"] == 4, str(g))

    print("\n[2] 父目录只有一个子目录（内容等价）绝不能报「删父留子」")
    r2 = [rec(r"E:\A\B\1.jpg", 100, "h1"), rec(r"E:\A\B\2.jpg", 200, "h2"),
          rec(r"E:\A\B\3.jpg", 300, "h3")]
    gs2 = groups(r2)
    check("不产生任何整目录建议", not gs2, str(gs2))
    assert_keep_safe(gs2, "等价嵌套")

    print("\n[3] 多副本（三份完全相同）每份都列出")
    r3 = []
    for d in (r"E:\A", r"F:\B", r"G:\C"):
        r3 += [rec(d + r"\1.jpg", 100, "h1"), rec(d + r"\2.jpg", 200, "h2")]
    gs3 = groups(r3)
    check("三份 → 2 条建议", len(gs3) == 2, "got %d" % len(gs3))
    check("保留方只有一个", len(set(g["keep"] for g in gs3)) == 1,
          str([g["keep"] for g in gs3]))
    assert_keep_safe(gs3, "多副本")

    print("\n[4] 两个互不相交的 drop 指向同一个 keep 都要保留")
    r4 = [rec(r"E:\A\1.jpg", 100, "h1"), rec(r"E:\A\2.jpg", 200, "h2"),
          rec(r"F:\B\1.jpg", 100, "h1"), rec(r"F:\B\3.jpg", 300, "h3"),
          rec(r"G:\C\1.jpg", 100, "h1"), rec(r"G:\C\2.jpg", 200, "h2"),
          rec(r"G:\C\3.jpg", 300, "h3")]
    gs4 = groups(r4)
    keeps4 = set(g["keep"] for g in gs4)
    drops4 = sorted(g["drop"] for g in gs4)
    check("A、B 各报一条", len(gs4) == 2 and drops4 == [r"E:\A", r"F:\B"],
          "%d 条 drops=%s" % (len(gs4), drops4))
    check("两条方向一致（都留 G:\\C）", keeps4 == {r"G:\C"}, str(keeps4))
    assert_keep_safe(gs4, "同 keep")

    print("\n[5] verify_contained：保留方缺文件必须拒绝")
    tmp = tempfile.mkdtemp(prefix="dedupe20_")
    dbf = os.path.join(tmp, "t.db")
    lib = Library(dbf)
    drop = os.path.join(tmp, "drop")
    keep = os.path.join(tmp, "keep")
    lib.upsert_many([
        ("s1", drop + r"\1.jpg", "1.jpg", ".jpg", 100, 1.0, 0, 0,
         "h1", "", "image"),
        ("s1", drop + r"\2.jpg", "2.jpg", ".jpg", 200, 1.0, 0, 0,
         "h2", "", "image"),
        ("s1", keep + r"\1.jpg", "1.jpg", ".jpg", 100, 1.0, 0, 0,
         "h1", "", "image"),
    ])
    vok, vmiss, vnote = lib.verify_contained(drop, keep)
    check("缺 1 个 → 拒绝", vok is False and len(vmiss) == 1,
          "ok=%s miss=%s note=%s" % (vok, vmiss, vnote))
    check("缺的那条能指出具体文件", vmiss and vmiss[0].endswith("2.jpg"),
          str(vmiss))

    lib.upsert_many([
        ("s1", keep + r"\2.jpg", "2.jpg", ".jpg", 200, 1.0, 0, 0,
         "h2", "", "image"),
    ])
    vok2, vmiss2, _ = lib.verify_contained(drop, keep)
    check("补齐 → 通过", vok2 is True and not vmiss2,
          "ok=%s miss=%s" % (vok2, vmiss2))

    empty_keep = os.path.join(tmp, "empty_keep")
    vok3, _, vnote3 = lib.verify_contained(drop, empty_keep)
    check("保留方没有任何记录 → 拒绝", vok3 is False, str(vnote3))

    print("\n[6] delete_folder 复核不通过时不删")
    drop2 = os.path.join(tmp, "drop2")
    keep2 = os.path.join(tmp, "keep2")
    os.makedirs(drop2)
    os.makedirs(keep2)
    for d, names in ((drop2, ("1.jpg", "2.jpg")), (keep2, ("1.jpg",))):
        for n in names:
            with open(os.path.join(d, n), "wb") as f:
                f.write(b"x" * 64)
    rows = [
        ("s1", os.path.join(drop2, "1.jpg"), "1.jpg", ".jpg", 64, 1.0, 0, 0,
         "k1", "", "image"),
        ("s1", os.path.join(drop2, "2.jpg"), "2.jpg", ".jpg", 64, 1.0, 0, 0,
         "k2", "", "image"),
        # 保留方只有 1.jpg，缺 2.jpg —— 扫描之后被删/被移走的情形
        ("s1", os.path.join(keep2, "1.jpg"), "1.jpg", ".jpg", 64, 1.0, 0, 0,
         "k1", "", "image"),
    ]
    lib.upsert_many(rows)
    ex = Executor(lib, os.path.join(tmp, "q"), log=lambda *a: None)
    r6 = ex.delete_folder({"drop": drop2, "keep": keep2,
                           "key": "d:" + drop2}, force=False)
    check("被拒绝", r6.get("ok") is False, str(r6)[:300])
    check("说明是复核没通过", "复核" in str(r6.get("error", "")), str(r6)[:300])
    check("目录还在", os.path.isdir(drop2))
    dry = ex.delete_folder({"drop": drop2, "keep": keep2,
                            "key": "d:d"}, dry_run=True)
    check("dry_run 只标记 verify_ok=False，不阻断",
          dry.get("ok") is True and dry.get("verify_ok") is False, str(dry)[:300])

    lib.close()
    print("\n[7] 快速校验模式下，删除前逐字节复核要拦住假的重复")
    tmp7 = tempfile.mkdtemp(prefix="dedupe20bv_")
    lib7 = Library(os.path.join(tmp7, "t.db"))

    class FakeQ(object):
        def put(self, p):
            return ""

    ex7 = Executor(lib7, os.path.join(tmp7, "q"), log=lambda *a: None)
    # 两个同大小、采样指纹也相同，但字节不同的文件（模拟批量转码）
    a = os.path.join(tmp7, "a.mp4")
    b = os.path.join(tmp7, "b.mp4")
    with open(a, "wb") as f:
        f.write(b"A" * 4096)
    with open(b, "wb") as f:
        f.write(b"B" * 4096)
    grp = {"key": "s:4096:same", "size": 4096,
           "files": [{"path": a, "size": 4096, "mtime": 2.0, "full": "~abc"},
                     {"path": b, "size": 4096, "mtime": 1.0, "full": "~abc"}]}
    r7 = ex7.execute_group(dict(grp, files=[dict(x) for x in grp["files"]]),
                           byte_verify=True)
    skips = [x for x in r7["actions"] if x.get("result") == "skip"]
    check("内容不同 → 跳过而不是删", len(skips) == 1, str(r7["actions"])[:300])
    check("文件都还在", os.path.isfile(a) and os.path.isfile(b))
    check("原因写明逐字节不一致", skips and "逐字节" in skips[0]["detail"],
          str(skips)[:200])

    print("\n[8] 逐字节复核：保留方缺对应内容时整目录删除被拒")
    keep8 = os.path.join(tmp7, "keep8")
    drop8 = os.path.join(tmp7, "drop8")
    os.makedirs(keep8)
    os.makedirs(drop8)
    with open(os.path.join(drop8, "x.mp4"), "wb") as f:
        f.write(b"X" * 1024)
    with open(os.path.join(keep8, "y.mp4"), "wb") as f:
        f.write(b"Y" * 1024)          # 同大小、不同内容
    lib7.upsert_many([
        ("s1", os.path.join(drop8, "x.mp4"), "x.mp4", ".mp4", 1024, 1.0, 0, 0,
         "sam1", "", "video"),
        ("s1", os.path.join(keep8, "y.mp4"), "y.mp4", ".mp4", 1024, 1.0, 0, 0,
         "sam1", "", "video"),
    ])
    r8 = ex7.delete_folder({"drop": drop8, "keep": keep8, "key": "d:x"},
                           force=True, byte_verify=True)
    check("被拒绝", r8.get("ok") is False, str(r8)[:300])
    check("原因写明逐字节复核", "逐字节" in str(r8.get("error", "")), str(r8)[:300])
    check("目录还在", os.path.isdir(drop8))
    lib7.close()

    print("\n[9] 服务端默认开启逐字节复核")
    srv = open(os.path.join(os.path.dirname(HERE), "src", "dedupe",
                            "server.py"), encoding="utf-8").read()
    check("execute 默认 byte_verify True",
          'body.get("byte_verify", True)' in srv)
    ui = open(os.path.join(os.path.dirname(HERE), "src", "dedupe",
                           "ui.html"), encoding="utf-8").read()
    check("界面有开关且默认勾选", 'id="bv" checked' in ui, "")
    check("两个执行接口都带 byte_verify", ui.count("byte_verify:!!") >= 2, "")

    print("\n[10] 保留方传递不能落到删除目标的父目录（用户实测的 bug）")
    # 真实场景：H:\…\视频\5 的独立副本在 QQ 目录里，而 QQ 目录的内容又被
    # H:\…\视频 包含。传递后保留方一度变成 视频\5 的父目录 视频 ——
    # 按建议删掉子目录，那 149 个文件就只剩这一份，直接丢数据。
    r10 = [rec(r"E:\视频\5\1.jpg", 100, "h1"),
           rec(r"E:\视频\5\2.jpg", 200, "h2"),
           rec(r"F:\QQ\006\1.jpg", 100, "h1"),
           rec(r"F:\QQ\006\2.jpg", 200, "h2"),
           rec(r"F:\QQ\006\3.jpg", 300, "h3"),
           # E:\视频 这个父目录里同时有 5\*、B3\* 和直接文件，因此内容上
           # 也"包含" F:\QQ\006 —— 传递链会指向它
           rec(r"E:\视频\B3\3.jpg", 300, "h3"),
           rec(r"E:\视频\4.jpg", 400, "h4")]
    gs10 = groups(r10)
    for g in gs10:
        print("    删 %s -> 留 %s" % (g["drop"], g["keep"]))
    bad10 = [g for g in gs10
             if is_under(g["drop"], g["keep"]) or is_under(g["keep"], g["drop"])]
    check("没有「删子留父」的建议", not bad10, str(bad10))
    check("E:\\视频\\5 不能被报成删（保留方只有父目录）",
          not any(g["drop"] == r"E:\视频\5" for g in gs10),
          str([g["drop"] for g in gs10]))
    assert_keep_safe(gs10, "传递链")

    print("\n[11] 三层包含仍然列全（回归：别把传递修没了）")
    r11 = [rec(r"E:\A\1.jpg", 100, "h1"), rec(r"E:\A\2.jpg", 200, "h2"),
           rec(r"F:\B\1.jpg", 100, "h1"), rec(r"F:\B\2.jpg", 200, "h2"),
           rec(r"F:\B\3.jpg", 300, "h3"),
           rec(r"G:\C\1.jpg", 100, "h1"), rec(r"G:\C\2.jpg", 200, "h2"),
           rec(r"G:\C\3.jpg", 300, "h3"), rec(r"G:\C\4.jpg", 400, "h4")]
    gs11 = groups(r11)
    check("三层仍是 2 条", len(gs11) == 2, str([g["drop"] for g in gs11]))
    assert_keep_safe(gs11, "三层回归")

    print("\n%s" % ("=" * 60))
    print("结果: %d PASS / %d FAIL" % (OK[0], len(BAD)))
    if BAD:
        for b in BAD:
            print("  FAILED: " + b)
    return 1 if BAD else 0


if __name__ == "__main__":
    sys.exit(main())
