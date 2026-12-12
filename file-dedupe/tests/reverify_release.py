# -*- coding: utf-8 -*-
r"""发布前复验：源码版本核对 → 三套测试 → 按缺陷编号出闸门表。

用法：
    python tests/reverify_release.py            # 全量复验（约 25 秒）
    python tests/reverify_release.py --fast     # 只跑 test_videos + test_api
    python tests/reverify_release.py --save     # 额外把本次源码版本存成基线

设计约束（team-lead 第 3 条纪律）：
  * **一切以磁盘为准**：先算 src/dedupe2 四个文件的 sha1 + 行数并打印，
    与上次基线不一致就直说"源码变过"，不与任何消息里的版本号对齐；
  * 只认断言名，不认口头结论：P1/S1/S2 三个待修缺陷各自映射到断言前缀，
    逐条列出通过/失败/跳过；
  * S3（合集只读组）自 v2.2 起**计入发布闸门**（视频层 J1~J9/A8/V1~V6、
    API 层 T10、界面层 U7~U14），不再是"排期项"；
  * 有跳过就单列——跳过不是通过。
  * 所有测试落盘（样本树、库、闸门输出）都在 ``FD_TEST_ROOT`` 下（默认
    ``E:\fd-test``，见 ``tests/fdpaths.py``），不写 D 盘。
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import fdpaths                                   # noqa: E402  落盘根总闸

SRC = os.path.join(PROJ, "src", "dedupe2")
OUTDIR = fdpaths.path(fdpaths.VERIFY)
BASELINE = os.path.join(OUTDIR, "source_baseline.json")
PY = sys.executable

SOURCE_FILES = ("videos.py", "library.py", "server.py", "executor.py",
                "scanner.py", "hashing.py", "ui.html")

# 缺陷编号 → (跑哪套, 断言名前缀)
S3_VIDEO_PREFIXES = ("J1", "J2", "J3", "J4", "J5", "J6", "J7", "J8", "J9",
                     "J10", "V1", "V2", "V3", "V4", "V5", "V6", "A8", "W")
GATES = [
    ("P1  R1 前缀缓存改 mtime 后未失效", "test_api.py", ("T08",)),
    ("S1  suspect 组的可回收口径", "test_videos.py", ("E24",)),
    ("S2  动作 C 的证据闸门", "test_videos.py", ("G25d",)),
    ("U1/U2  界面默认零勾选 + 默认动作", "test_ui.py", ("U1", "U2")),
    ("U3/U4  界面证据提示与按键置灰", "test_ui.py", ("U3", "U4")),
    ("U5/U6  界面文案与体积口径", "test_ui.py", ("U5", "U6")),
    # ---- v2.2 S3「合集只读组」：自本轮起计入发布闸门
    ("S3  只读组 · 视频层（候选/只读/零删除）", "test_videos.py",
     S3_VIDEO_PREFIXES),
    ("S3  只读组 · API 层（同一入口/凭据/导出）", "test_api.py", ("T10",)),
    ("S3  只读组 · 界面层（徽标/汇总/预设）", "test_ui.py",
     ("U7", "U8", "U9", "U10", "U11", "U12", "U13", "U14")),
]

SUITES = [
    ("test_videos.py", []),
    ("test_api.py", []),
    ("test_ui.py", []),
    ("acceptance_user_walk.py", []),
]

LINE = re.compile(r"^\s*\[(OK|FAIL|SKIP|GAP)\]\s+(.*)$")


def sha1(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot_sources():
    out = {}
    for name in SOURCE_FILES:
        p = os.path.join(SRC, name)
        if not os.path.exists(p):
            out[name] = {"sha1": "", "bytes": 0, "lines": 0}
            continue
        with open(p, "rb") as f:
            data = f.read()
        out[name] = {"sha1": hashlib.sha1(data).hexdigest()[:8],
                     "bytes": len(data),
                     "lines": data.count(b"\n") + (0 if data.endswith(b"\n") else 1)}
    return out


def print_sources(cur):
    print("=" * 78)
    print("第 0 步  源码版本（以磁盘为准，不采信任何消息里的版本号）")
    print("=" * 78)
    old = {}
    if os.path.exists(BASELINE):
        try:
            with open(BASELINE, "r", encoding="utf-8") as f:
                old = json.load(f)
        except Exception:
            old = {}
    changed = []
    for name in SOURCE_FILES:
        s = cur[name]
        tag = ""
        if name in old:
            o = old[name]
            if o.get("sha1") != s["sha1"]:
                tag = "  ← 变过（上次 %s/%d行）" % (o.get("sha1"), o.get("lines", 0))
                changed.append(name)
        print("  %-12s %s  %7d B  %5d 行%s"
              % (name, s["sha1"] or "(缺失)", s["bytes"], s["lines"], tag))
    if changed:
        print("\n  本轮源码有变动：%s —— 以下结论只对当前磁盘版本成立。"
              % "、".join(changed))
    elif old:
        print("\n  与上次基线一致，没有新代码落盘（若工程师说已修，就是没交付）。")
    else:
        print("\n  无历史基线，本次结果作为基线。")
    print()
    return changed


def run_suite(name):
    path = os.path.join(HERE, name)
    if not os.path.exists(path):
        return -1, "缺文件：%s" % path
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.join(PROJ, "src")
    fdpaths.apply_env(env)
    t0 = time.time()
    p = subprocess.run([PY, path], cwd=PROJ, env=env, capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    out = (p.stdout or "") + (p.stderr or "")
    os.makedirs(OUTDIR, exist_ok=True)
    dest = os.path.join(OUTDIR, "last_%s.txt" % os.path.splitext(name)[0])
    with open(dest, "w", encoding="utf-8", errors="replace") as f:
        f.write(out)
    print("  %-26s rc=%d  %.1fs  → %s"
          % (name, p.returncode, time.time() - t0, dest))
    return p.returncode, out


def parse(out):
    """[(kind, name)]，kind ∈ OK/FAIL/SKIP/GAP。

    只解析「测试汇总」之前的**运行期输出**：汇总段落会把失败断言再列一遍，
    整段解析会把同一处缺陷数成两次（统计虚高最常见的原因）。
    """
    head = out.split("测试汇总：")[0]
    rows = []
    for line in head.splitlines():
        m = LINE.match(line)
        if m:
            rows.append((m.group(1), m.group(2).strip()))
    return rows


def _match(name, prefix):
    """断言名是否属于某个闸门前缀。

    规则：``name.startswith(prefix)``，但**前缀与名字都以数字相接时不算**
    （`U1` 不匹配 `U10 ...`，否则 U10/U11 会被重复算进 U1/U2 那一行）；
    `J1` 仍能匹配 `J1b ...`（后面是字母），保持老的细分断言不丢。
    """
    if not name.startswith(prefix):
        return False
    rest = name[len(prefix):]
    if rest[:1].isdigit() and prefix[-1:].isdigit():
        return False
    return True


def judge(rows, prefixes):
    """按断言名前缀统计：返回 (ok, fail, skip, gap, [(kind, name)])。"""
    hit = [(k, n) for k, n in rows
           if any(_match(n, p) for p in prefixes)]
    ok = sum(1 for k, _ in hit if k == "OK")
    bad = sum(1 for k, _ in hit if k == "FAIL")
    skp = sum(1 for k, _ in hit if k == "SKIP")
    gap = sum(1 for k, _ in hit if k == "GAP")
    return ok, bad, skp, gap, hit


def clear_api_data():
    """跑测试前把 API 层的**运行时数据目录**清空，并把结果印出来。

    为什么必须在闸门里做这件事（team-lead 实测）：本机安全删除钩子对 E: 的
    回收站操作会报 `SAFE_DELETE_FAIL_CLOSED`，`api_data` 有时删不干净。带着
    上一轮的库启动，T08 的「第一次扫描没有可命中的缓存」会命中旧缓存而
    **假绿** —— 比红更危险。所以：清不干净要 `[WARN]` 出声（不用
    `ignore_errors=True` 闷掉），并且这一项直接计入 blocking（结论不能是
    "可以打包"）。
    """
    try:
        import test_api as A
    except Exception as e:                      # 导入失败也得说，不许静默
        print("  [WARN] 无法导入 test_api，api 数据目录未清理：%r" % (e,))
        print("  api 数据目录：清理失败（未执行）")
        return False

    targets = [("运行时数据目录", getattr(A, "DATA", ""))]
    # 样本树一起报，删不掉同样出声（上一轮"复用旧样本"就是这么来的）
    for label, name in (("缓存样本树", "CACHE_TREE"), ("合集样本树", "COLL_TREE"),
                        ("API 样本树", "TREE")):
        p = getattr(A, name, "")
        if p:
            targets.append((label, p))

    ok = True
    for label, path in targets:
        if not path:
            continue
        last = ""
        for _i in range(5):
            if not os.path.exists(path):
                break
            try:
                shutil.rmtree(path)
            except OSError as e:
                last = str(e)
            if not os.path.exists(path):
                break
            time.sleep(0.2)
        if os.path.exists(path):
            ok = False
            print("  [WARN] %s 清理失败：%s（%s）—— 结论可能被旧数据污染"
                  % (label, path, last or "目录仍存在"))
    print("  api 数据目录：%s" % ("已清空（含样本树）" if ok else "清理失败"))
    return ok


def main(argv):
    save = "--save" in argv
    fast = "--fast" in argv
    print("测试落盘根：%s" % fdpaths.describe())
    cur = snapshot_sources()
    print_sources(cur)

    print("=" * 78)
    print("第 0.5 步  清空 API 层运行时数据（防旧缓存把 T08 弄成假绿）")
    print("=" * 78)
    clean_ok = clear_api_data()

    print()
    print("=" * 78)
    print("第 1 步  跑测试")
    print("=" * 78)
    outputs = {}
    suites = SUITES[:2] if fast else SUITES
    for name, _ in suites:
        rc, out = run_suite(name)
        outputs[name] = out
        if rc == -1:
            print("  !! %s" % out)

    print()
    print("=" * 78)
    print("第 2 步  发布闸门（P1/S1/S2 + U1~U6 + S3 必须 0 红、0 跳过）")
    print("=" * 78)
    blocking = 0 if clean_ok else 1
    for label, suite, prefixes in GATES:
        rows = parse(outputs.get(suite, ""))
        ok, bad, skp, gap, hit = judge(rows, prefixes)
        verdict = "PASS" if (bad == 0 and skp == 0 and hit) else "FAIL"
        if skp:
            verdict = "SKIP"          # 跳过不是通过
        if not hit:
            verdict = "NO-RUN"        # 一条断言都没跑 = 最危险
        if verdict != "PASS":
            blocking += 1
        print("  [%s] %-38s 通过 %2d / 失败 %2d / 跳过 %2d / gap %d"
              % (verdict, label, ok, bad, skp, gap))
        for k, n in hit:
            if k in ("FAIL", "SKIP", "GAP"):
                print("         %-6s %s" % (k, n))

    print()
    print("=" * 78)
    print("第 3 步  四套总账")
    print("=" * 78)
    for name, _ in suites:
        out = outputs.get(name, "")
        line = [l for l in out.splitlines()
                if "测试汇总" in l or "全程文件变化" in l]
        if "acceptance" in name:
            print("  %-26s %s" % (name, (line[0].strip() if line else "无汇总行")))
            continue
        rows = parse(out)
        ok = sum(1 for k, _ in rows if k == "OK")
        bad = sum(1 for k, _ in rows if k == "FAIL")
        skp = sum(1 for k, _ in rows if k == "SKIP")
        gap = sum(1 for k, _ in rows if k == "GAP")
        print("  %-26s 通过 %3d / 失败 %2d / 跳过 %2d / gap %d"
              % (name, ok, bad, skp, gap))

    # 跑完再拍一次源码快照：工程师可能边跑边改，混合结果不能当结论
    after = snapshot_sources()
    drifted = [n for n in SOURCE_FILES
               if after[n]["sha1"] != cur[n]["sha1"]]

    print()
    print("=" * 78)
    print("本次发布范围：视频归集层 v2.2（v2.1 的 P1 + S1 + S2 + 界面 T04，")
    print("  加上 S3「合集只读组」：每集都成候选、跨夹成组只读、三删除禁用、")
    print("  仅 export_only 可用、新增只读组数/字节两个独立指标、导出带「组类型」列）。")
    print("=" * 78)
    if drifted:
        print("!! 注意：跑测试期间源码被改过（%s），本次结论作废，请重跑。"
              % "、".join(drifted))
        return 2
    if not clean_ok:
        print("!! 注意：API 运行时数据/样本目录没清干净 —— T08 那两条「没有缓存」"
              "的结论不可全信（已计入 blocking，先清目录再重跑）。")
    if blocking:
        print("结论：**不能发布** —— 还有 %d 个闸门未通过。" % blocking)
    else:
        print("结论：**可以打包** —— P1/S1/S2 + U1~U6 + S3 全绿、0 跳过。")
        print("（闸门以缺陷编号为准，不以各套 rc 为准。）")
    print("=" * 78)

    if save:
        os.makedirs(OUTDIR, exist_ok=True)
        with open(BASELINE, "w", encoding="utf-8") as f:
            json.dump(cur, f, ensure_ascii=False, indent=2)
        print("源码版本基线已写入 %s" % BASELINE)
    return 0 if blocking == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
