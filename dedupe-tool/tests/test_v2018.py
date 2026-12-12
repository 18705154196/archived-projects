# -*- coding: utf-8 -*-
"""v2.0.18 回归：一次整体审计后集中修掉的一批问题。

逐条对应（每条都是能在真实数据上造成损失的，不是"代码好看"）：

1. roots 嵌套（E:\\ 与 E:\\视频）→ 同一文件被记两条 → 自己跟自己重复
   → 执行时把唯一那份删掉。修：scanner.normalize_roots。
2. 空字符串指纹覆盖已有 SHA256（COALESCE 只认 NULL）→ 一次读失败就丢掉
   几小时的校验成果。修：UPSERT 用 NULLIF + 调用方传 None。
3. mark_missing 大小写敏感 → 目录只改大小写时整目录被误标"已移走"。
4. 执行去重时"盘没插"被当成"文件已删"→ 整块移动硬盘的历史记录被标
   missing，插回来之前跨盘比对看不到它们。修：区分 DRIVE_READY。
5. 跨盘全量哈希按连续切段分线程 → 某线程收尾慢，其余干等。
   修：统一 util.parallel_map（共享队列）。
6. Range 多段请求让 int("99,200") 抛错 → 顶 206 却返回整个文件。
   修：server.parse_range 只取第一段。
7. 前端 keeperMap 存数组下标 → 结果刷新后顺序变了，下标指到别的文件，
   界面标"保留 A"实际保留 B、把 A 删了。修：存路径。
8. /api/state 每次都对每个盘 CreateFile 探测 → 拖慢且和扫描抢句柄。
   修：util.disk_snapshot 缓存 + ?fresh=1 强制刷新。
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from dedupe import util                                       # noqa: E402
from dedupe.executor import Executor                          # noqa: E402
from dedupe.library import Library                            # noqa: E402
from dedupe.scanner import normalize_roots                    # noqa: E402
from dedupe.server import parse_range                         # noqa: E402

UI = os.environ.get("DEDUPE_UI") or os.path.join(ROOT, "src", "dedupe",
                                                 "ui.html")

ok = 0
fail = 0


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print("  PASS", name)
    else:
        fail += 1
        print("  FAIL", name, (":: " + detail) if detail else "")


# ---------------------------------------------------------------- 1. roots
def test_roots():
    print("\n=== 1. 扫描根规范化（嵌套会导致自己删自己）===")
    got = normalize_roots(["E:\\视频", "E:\\视频\\子目录", "F:\\"])
    check("剔除子目录", got == ["E:\\视频", "F:\\"], repr(got))

    got = normalize_roots(["E:\\", "E:\\视频", "F:\\视频"])
    check("盘根吞掉其下所有目录", got == ["E:\\", "F:\\视频"], repr(got))

    got = normalize_roots(["E:\\视频", "E:\\视频"])
    check("完全重复只留一个", got == ["E:\\视频"], repr(got))

    got = normalize_roots(["E:\\视频2", "E:\\视频"])
    check("前缀相同但不是父子（视频2 vs 视频）都要留",
          len(got) == 2, repr(got))

    got = normalize_roots(["E:", "F:\\"])
    check("E: 与 E:\\ 等价且统一成盘根形式",
          got == ["E:\\", "F:\\"], repr(got))

    got = normalize_roots(["e:\\Video", "E:\\video"])
    check("大小写不同视为同一个根", len(got) == 1, repr(got))

    check("空输入不炸", normalize_roots(None) == [])


# ---------------------------------------------------------------- 2. upsert
def test_upsert_keeps_hash(tmp):
    print("\n=== 2. 空串不能覆盖已有指纹 ===")
    lib = Library(os.path.join(tmp, "u.db"))
    lib.upsert("SER", "X:\\a.mp4", "a.mp4", ".mp4", 10, 1.0, 0, 1,
               "SAMPLE", "FULL", "video")
    # 模拟"这次没算出来"：FileRec.full 默认是 ""，sample 可能是 None
    lib.upsert("SER", "X:\\a.mp4", "a.mp4", ".mp4", 10, 1.0, 0, 1,
               "", "", "video")
    row = lib.get_by_path("SER", "X:\\a.mp4")
    check("sample 保留", row["sample_hash"] == "SAMPLE",
          repr(row["sample_hash"]))
    check("full 保留", row["full_hash"] == "FULL", repr(row["full_hash"]))

    lib.upsert("SER", "X:\\a.mp4", "a.mp4", ".mp4", 10, 1.0, 0, 1,
               None, None, "video")
    row = lib.get_by_path("SER", "X:\\a.mp4")
    check("None 也保留", row["sample_hash"] == "SAMPLE"
          and row["full_hash"] == "FULL")

    # 有新值时正常覆盖
    lib.upsert("SER", "X:\\a.mp4", "a.mp4", ".mp4", 10, 1.0, 0, 1,
               "S2", "F2", "video")
    row = lib.get_by_path("SER", "X:\\a.mp4")
    check("有新值时覆盖", row["sample_hash"] == "S2"
          and row["full_hash"] == "F2")
    lib.close()


# ---------------------------------------------------------------- 3. missing
def test_mark_missing_case(tmp):
    print("\n=== 3. mark_missing 大小写不敏感 ===")
    lib = Library(os.path.join(tmp, "m.db"))
    lib.upsert("SER2", "E:\\Video\\A.mp4", "A.mp4", ".mp4", 10, 1.0,
               0, 1, "s", "f", "video")
    n = lib.mark_missing("SER2", {"e:\\video\\a.mp4"})
    check("只改大小写不算消失", n == 0, "标了 %d 条" % n)
    check("记录仍是 missing=0",
          lib.get_by_path("SER2", "E:\\Video\\A.mp4")["missing"] == 0)

    n = lib.mark_missing("SER2", {"E:\\Video\\B.mp4"})
    check("真的不在了才标", n == 1, "标了 %d 条" % n)
    lib.close()


# ---------------------------------------------------------------- 4. offline
def test_offline_not_missing(tmp):
    print("\n=== 4. 盘没插 ≠ 文件已删 ===")
    lib = Library(os.path.join(tmp, "o.db"))
    qdir = os.path.join(tmp, "_q")
    ex = Executor(lib, quarantine_root=qdir)

    keep = os.path.join(tmp, "keep.mp4")
    with open(keep, "wb") as f:
        f.write(b"x" * 10)
    # Z: 这块盘不存在 → 模拟"移动硬盘没插"
    off = "Z:\\__no_such_drive__\\copy.mp4"
    lib.upsert("SER3", off, "copy.mp4", ".mp4", 10, 200.0, 0, 1,
               "s", "f", "video")
    g = {"key": "k1", "size": 10, "files": [
        {"path": keep, "size": 10, "mtime": 100.0, "kind": "video"},
        {"path": off, "size": 10, "mtime": 200.0, "kind": "video",
         "from_history": True},
    ]}
    r = ex.execute_group(g)
    check("执行本身成功", r.get("ok") is True, str(r.get("error")))
    check("未插盘的副本不进 gone", off not in (r.get("gone") or []),
          repr(r.get("gone")))
    check("未插盘的记录没被标 missing",
          lib.get_by_path("SER3", off)["missing"] == 0)

    # 盘在（本机盘符）但文件确实没了 → 该标
    gone_path = os.path.join(tmp, "gone.mp4")
    lib.upsert("SER3", gone_path, "gone.mp4", ".mp4", 10, 300.0, 0, 1,
               "s", "f", "video")
    g2 = {"key": "k2", "size": 10, "files": [
        {"path": keep, "size": 10, "mtime": 100.0, "kind": "video"},
        {"path": gone_path, "size": 10, "mtime": 300.0, "kind": "video"},
    ]}
    r2 = ex.execute_group(g2)
    check("真幽灵进 gone", gone_path in (r2.get("gone") or []),
          repr(r2.get("gone")))
    check("真幽灵被标 missing",
          lib.get_by_path("SER3", gone_path)["missing"] == 1)
    lib.close()


# ---------------------------------------------------------------- 5. 并行
def test_parallel():
    print("\n=== 5. 并行执行器（共享队列）===")
    acc = []
    lk = threading.Lock()

    def f(x):
        if x == 7:
            raise ValueError("单个失败不能拖垮整轮")
        with lk:
            acc.append(x)

    n = util.parallel_map(range(200), f, 6)
    check("全部项都跑到", len(acc) == 199, "跑了 %d" % len(acc))
    check("返回值是完成数", n == 200, repr(n))

    stop = threading.Event()
    cnt = [0]

    def g(x):
        with lk:
            cnt[0] += 1
            if cnt[0] >= 10:
                stop.set()

    util.parallel_map(range(5000), g, 4, stop=stop)
    check("停止后不再继续啃剩下的", cnt[0] < 5000, "跑了 %d" % cnt[0])

    check("空列表不炸", util.parallel_map([], f, 4) == 0)
    check("workers 超总数也不炸", util.parallel_map([1], f, 16) == 1)


# ---------------------------------------------------------------- 6. Range
def test_range():
    print("\n=== 6. Range 解析（多段/越界）===")
    cases = [
        ("bytes=0-99", 1000, (0, 99, 206)),
        ("bytes=500-", 1000, (500, 999, 206)),
        ("bytes=-100", 1000, (900, 999, 206)),
        ("bytes=0-99999", 1000, (0, 999, 206)),
        ("bytes=0-99,200-299", 1000, (0, 99, 206)),   # 多段只取第一段
        ("bytes=2000-", 1000, (0, 0, 416)),
        ("bytes=999-100", 1000, (0, 0, 416)),         # start > end
        (None, 1000, (0, 999, 200)),
        ("bytes=abc", 1000, (0, 999, 200)),
        ("bytes=-0", 1000, (0, 999, 200)),
        ("bytes=0-0", 1000, (0, 0, 206)),
        ("bytes=-1", 1000, (999, 999, 206)),
    ]
    for spec, total, want in cases:
        got = parse_range(spec, total)
        check("%r / %d -> %r" % (spec, total, want), got == want, repr(got))


# ---------------------------------------------------------------- 7. 路径工具
def test_path_util():
    print("\n=== 7. 长路径前缀剥离 ===")
    check("普通长路径", util.strip_long("\\\\?\\E:\\a\\b.mp4") == "E:\\a\\b.mp4")
    check("UNC", util.strip_long("\\\\?\\UNC\\srv\\share\\a.mp4")
          == "\\\\srv\\share\\a.mp4")
    check("无前缀原样返回", util.strip_long("E:\\a.mp4") == "E:\\a.mp4")
    check("空值", util.strip_long("") == "")
    check("盘根判断", util.is_drive_root("E:\\") and util.is_drive_root("e:"))
    check("非盘根", not util.is_drive_root("E:\\视频"))

    print("\n=== 8. 盘可用性缓存 ===")
    c = util.DriveReadyCache(ttl=0.05)
    check("本机盘在", c.ready(os.path.join(ROOT, "x")) is True)
    check("不存在的盘不在", c.ready("Z:\\x") is False)
    t0 = time.time()
    for _ in range(200):
        c.ready("Z:\\x")
    check("缓存命中足够快（200 次 < 0.2s）", time.time() - t0 < 0.2,
          "%.3fs" % (time.time() - t0))
    time.sleep(0.08)
    check("TTL 过期后重新探测仍正确", c.ready("Z:\\x") is False)

    print("\n=== 9. 盘信息快照缓存 ===")
    a = util.disk_snapshot()
    b = util.disk_snapshot()
    check("TTL 内返回同一份快照", a is b)
    check("快照含盘符/介质/建议线程数",
          "drives" in a and "media" in a and "recommend" in a)
    util.disk_snapshot_reset()
    d = util.disk_snapshot()
    check("reset 后重新探测", d is not a)


# ---------------------------------------------------------------- 10. 前端
def extract_function(js, name):
    m = re.search(r'(?:async\s+)?function\s+' + re.escape(name) + r'\s*\(', js)
    if not m:
        return None
    start = m.start()
    i = js.index('{', m.end() - 1)
    depth = 0
    in_str = None
    esc = False
    while i < len(js):
        c = js[i]
        if in_str:
            if esc:
                esc = False
            elif c == '\\':
                esc = True
            elif c == in_str:
                in_str = None
        else:
            if c in ('"', "'", '`'):
                in_str = c
            elif c == '{':
                depth += 1
            elif c == '}':
                depth -= 1
                if depth == 0:
                    return js[start:i + 1]
        i += 1
    return None


def test_frontend_keeper():
    print("\n=== 10. 前端「保留这一份」必须存路径，不能存下标 ===")
    with open(UI, encoding="utf-8-sig") as f:
        js = f.read()
    parts = {
        "pick": extract_function(js, "pickKeeper"),
        "km": extract_function(js, "keeperMap"),
        "setk": extract_function(js, "setKeeper"),
    }
    for k, v in parts.items():
        check("抽取到 " + k, v is not None)
    if any(v is None for v in parts.values()):
        return

    harness = r"""
global.window = global;      // 浏览器里 window 就是全局对象，Node 里补一个
%(pick)s
%(km)s
%(setk)s

global.STATE = {groups: [], cross: []};
global.render = function(){};

const A = {path: "E:\\a.mp4", mtime: 100};
const B = {path: "E:\\b.mp4", mtime: 200};
const g = {key: "s:1", files: [A, B]};
STATE.groups = [g];

// 用户手选第一条（较旧的那份，A）
setKeeper("s:1", 0);
const stored = window.__km["s:1"];
const before = pickKeeper(g);

// 模拟结果刷新：files 顺序颠倒（同步磁盘/删完重拉都会改变顺序）
g.files = [B, A];
const after = pickKeeper(g);

let bad = [];
if (stored !== A.path) bad.push("存的不是路径: " + stored);
if (before !== A.path) bad.push("选之前错: " + before);
if (after !== A.path) bad.push("顺序变了之后指错文件: " + after);

// 没手选时按 mtime 最新
const g2 = {key: "s:2", files: [{path: "C:\\old.mp4", mtime: 1},
                                {path: "C:\\new.mp4", mtime: 9}]};
if (pickKeeper(g2) !== "C:\\new.mp4") bad.push("默认没挑最新的");

// 已移走/未插盘的不参与默认保留
const g3 = {key: "s:3", files: [{path: "C:\\ok.mp4", mtime: 1},
                                {path: "C:\\gone.mp4", mtime: 9, missing: true}]};
if (pickKeeper(g3) !== "C:\\ok.mp4") bad.push("默认挑了已移走的");

// mtime 相同按路径短 → 路径序（与后端 _pick_keeper 一致）
const g4 = {key: "s:4", files: [{path: "C:\\long\\name.mp4", mtime: 5},
                                {path: "C:\\a.mp4", mtime: 5}]};
if (pickKeeper(g4) !== "C:\\a.mp4") bad.push("同 mtime 没按路径短优先");

console.log(bad.length ? ("BAD: " + bad.join(" | ")) : "ALL_OK");
"""
    fd, path = tempfile.mkstemp(suffix=".js")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(harness % parts)
        r = subprocess.run(["node", path], capture_output=True, text=True,
                           timeout=40, encoding="utf-8", errors="replace")
    finally:
        os.remove(path)
    check("node 执行成功", r.returncode == 0, r.stderr[:400])
    check("保留方选择全部正确", "ALL_OK" in r.stdout,
          (r.stdout or "").strip()[:400])


# ---------------------------------------------------------------- main
def main():
    tmp = tempfile.mkdtemp(prefix="dedupe_v2018_")
    try:
        test_roots()
        test_upsert_keeps_hash(tmp)
        test_mark_missing_case(tmp)
        test_offline_not_missing(tmp)
        test_parallel()
        test_range()
        test_path_util()
        test_frontend_keeper()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n结果: %d PASS / %d FAIL" % (ok, fail))
    sys.exit(0 if fail == 0 else 1)


if __name__ == "__main__":
    main()
