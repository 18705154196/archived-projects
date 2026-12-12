# -*- coding: utf-8 -*-
"""v2.0.19 回归：整目录删除的三处安全缺陷。

1) 核对被截断（>20 万文件）仍可整目录删 —— 夹带文件看不见
2) 删目录"边删边失败"被当成完全失败 —— 已进回收站的记录还挂着 missing=0
3) 保留方是长路径（>260 字符）被误判"读不到" —— 整组白白跳过
"""
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from dedupe import executor as ex                       # noqa: E402

OK = [0]
BAD = []


def check(name, cond, extra=""):
    if cond:
        OK[0] += 1
        print("  PASS %s" % name)
    else:
        BAD.append(name)
        print("  FAIL %s :: %s" % (name, extra))


class FakeLib(object):
    def __init__(self):
        self.actions = []
        self.missing = []
        self.under = []

    def log_action(self, *a):
        self.actions.append(a)

    def mark_missing_paths(self, ps):
        self.missing.extend(ps)
        return len(ps)

    def mark_missing_under(self, d):
        self.under.append(d)
        return 1


def mkdir_with(names):
    d = tempfile.mkdtemp(prefix="dedupe19_")
    out = []
    for n in names:
        p = os.path.join(d, n)
        with open(p, "wb") as f:
            f.write(b"x" * 16)
        out.append(p)
    return d, out


def main():
    print("=" * 60)
    print("v2.0.19 整目录删除安全回归")
    print("=" * 60)

    # ---------------------------------------------------------- 1 截断
    print("\n[1] 核对被截断（>20 万文件）")
    d, files = mkdir_with(["a.mp4"])
    lib = FakeLib()
    logs = []
    e = ex.Executor(lib, log=logs.append)
    orig_inspect = e.inspect_folder
    e.inspect_folder = lambda drop: {"media": files, "junk": [], "others": [],
                                     "truncated": True}
    r = e.delete_folder({"drop": d, "keep": "", "key": "d:" + d})
    check("截断时拒绝删除", r.get("ok") is False, r)
    check("提示文件数超 20 万", "20 万" in (r.get("error") or ""), r.get("error"))
    check("回传 truncated 标志", r.get("truncated") is True, r)
    check("目录没被动", os.path.isdir(d))

    # force 放行 + 记警告
    def _fake_recycle(paths, log=None):
        for p in paths:
            if os.path.isdir(p):
                shutil.rmtree(p)
            elif os.path.exists(p):
                os.remove(p)
        return len(paths), []

    ex.send_to_recycle = _fake_recycle
    r2 = e.delete_folder({"drop": d, "keep": "", "key": "d:" + d},
                         force=True)
    check("force 时放行", r2.get("ok") is True, r2)
    check("放行时留下警告日志", any("核对不完整" in m for m in logs), logs)
    check("目录已删", not os.path.isdir(d))
    e.inspect_folder = orig_inspect

    # ---------------------------------------------------------- 2 部分删除
    print("\n[2] 删目录中途失败（只删掉一部分）")
    d2, files2 = mkdir_with(["a.mp4", "b.mp4", "c.mp4"])
    lib2 = FakeLib()
    e2 = ex.Executor(lib2, log=lambda m: None)

    def _partial(paths, log=None):
        # 只删掉第一个文件就"失败"，模拟树里有文件被占用
        os.remove(files2[0])
        return 0, [{"path": paths[0], "error": "SHFileOperationW rc=5"}]

    ex.send_to_recycle = _partial
    r3 = e2.delete_folder({"drop": d2, "keep": "", "key": "d:" + d2})
    check("部分删除不报成功", r3.get("ok") is False, r3)
    check("标记为 partial", r3.get("partial") is True, r3)
    check("统计已删 1 个", r3.get("deleted") == 1, r3)
    check("剩余 2 个", r3.get("remain") == 2, r3)
    check("已删的写进 missing", files2[0] in lib2.missing, lib2.missing)
    check("没把整目录标 missing", not lib2.under, lib2.under)
    check("目录还在", os.path.isdir(d2))
    check("剩余文件没被动", all(os.path.exists(p) for p in files2[1:]))

    # ---------------------------------------------------------- 3 报错但删完了
    print("\n[3] 接口报错但目录实际已删完")
    d3, files3 = mkdir_with(["a.mp4"])

    def _deleted_but_rc(paths, log=None):
        shutil.rmtree(paths[0])
        return 0, [{"path": paths[0], "error": "SHFileOperationW rc=124"}]

    ex.send_to_recycle = _deleted_but_rc
    lib3 = FakeLib()
    e3 = ex.Executor(lib3, log=lambda m: None)
    r4 = e3.delete_folder({"drop": d3, "keep": "", "key": "d:" + d3})
    check("按成功处理", r4.get("ok") is True, r4)
    check("整目录标 missing", lib3.under == [d3], lib3.under)
    check("审计记 ok", any(a[5] == "ok" for a in lib3.actions), lib3.actions)

    # ---------------------------------------------------------- 4 长路径保留方
    print("\n[4] 保留方是长路径（>260 字符）")
    d4, files4 = mkdir_with(["keep.mp4", "drop.mp4"])
    lib4 = FakeLib()
    e4 = ex.Executor(lib4, log=lambda m: None)
    group = {"key": "k1", "size": 16,
             "files": [{"path": files4[0], "size": 16, "mtime": 100},
                       {"path": files4[1], "size": 16, "mtime": 200}]}

    real_isfile = os.path.isfile

    def _isfile_like_windows(p):
        """模拟 Win32：不带 \\\\?\\ 前缀的超长路径一律判不存在。"""
        if len(str(p)) > 250 and not str(p).startswith("\\\\?\\"):
            return False
        return real_isfile(p)

    def _recycle_ok(paths, log=None):
        for p in paths:
            if os.path.exists(p):
                os.remove(p)
        return len(paths), []

    ex.send_to_recycle = _recycle_ok
    # 直接把两条路径"变长"来触发 250 字符阈值不现实，改用长度判断的替身：
    # 让非长路径形式（不带前缀）恒为 False，只有 long_path() 之后才为真。
    def _isfile_strict(p):
        if not str(p).startswith("\\\\?\\"):
            return False
        return real_isfile(str(p)[4:])

    os.path.isfile = _isfile_strict
    try:
        r5 = e4.execute_group(group, keeper_path=files4[0])
    finally:
        os.path.isfile = real_isfile
    check("长路径保留方不被误判", r5.get("ok") is True, r5)
    check("保留的正是选的那份", r5.get("keeper") == files4[0], r5.get("keeper"))
    check("另一份进了回收站", not os.path.exists(files4[1]))
    check("保留那份还在", os.path.exists(files4[0]))

    # ---------------------------------------------------------- 清理
    for d in (d2,):
        shutil.rmtree(d, ignore_errors=True)

    print("\n" + "=" * 60)
    print("PASS %d   FAIL %d" % (OK[0], len(BAD)))
    if BAD:
        for b in BAD:
            print("  ✗", b)
    print("=" * 60)
    return 1 if BAD else 0


if __name__ == "__main__":
    sys.exit(main())
