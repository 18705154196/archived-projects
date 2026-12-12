# -*- coding: utf-8 -*-
r"""生成「视频归集层」测试样本（幂等、可重复执行、不真占空间）。

设计约束（来自 QA 任务书）：
  * **不真造 GB 级文件**：所有大文件都是 NTFS 稀疏文件（FSCTL_SET_SPARSE +
    truncate），只在"判定需要读到的位置"写入真实字节，其余留空洞；
  * **幂等**：把版本号与文件清单写进 ``.manifest.json``；清单一致就直接跳过，
    改了规格才重建（``--force`` 强制重建）；
  * **只在自己的目录里造样本**：默认 ``E:\fd-test\fixtures``（见 ``tests/fdpaths.py``，
    可用环境变量 ``FD_TEST_ROOT`` 整体搬家），绝不碰用户真实文件，也不改
    ``src\`` 下任何东西。

每个样本夹都对应一条"已知答案"（见 ``CASES`` 说明），测试据此断言，不靠肉眼。

用法：
    PYTHONPATH=D:/file-dedupe/src python tests/make_video_fixtures.py
    PYTHONPATH=D:/file-dedupe/src python tests/make_video_fixtures.py --force
    PYTHONPATH=D:/file-dedupe/src python tests/make_video_fixtures.py E:\somewhere
"""
import ctypes
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fdpaths                              # noqa: E402  落盘根总闸

DEFAULT_ROOT = fdpaths.path(fdpaths.FIXTURES)

MB = 1024 ** 2
GB = 1024 ** 3
KB = 1024

FSCTL_SET_SPARSE = 0x000900C4
MANIFEST_NAME = ".manifest.json"
MANIFEST_VERSION = "v21-fixtures-5"

# ---------------------------------------------------------------- 样本清单
# 每个键就是一个测试用例的根目录名；测试只按这些名字找样本。
CASES = {
    "prefix":     "case_prefix",      # A(2.6G)/B(0.4G) 严格前缀
    "roles":      "case_roles",       # 角色分类：主视频/广告/字幕（含反向边界）
    "single":     "case_single",      # 单份无残留 / 单份有 .td 残留
    "zero":       "case_zero",        # 尾部 1.5MB 全零
    "cap":        "case_cap",         # 比对上限（用 cmp_cap=1MB 模拟，不真造大文件）
    "equal":      "case_equal",       # 9 份完全相同（单组上限 8 → 1 份 overflow）
    "protect":    "case_protect",     # 含 !!! 诱饵的夹（整夹受保护）
    "baitgrp":    "case_baitgrp",     # 受保护份 + 正常完整份 同组（受保护份不进 reclaim）
    "multi":      "case_multi",       # 多正片夹（3 个同量级视频）
    "samehead":   "case_samehead",    # 同尺寸同片头、第 300KB 差 1 字节（已知盲区）
    "small":      "case_small",       # <100MB 小样本集（读盘占比断言用）
    "two":        "case_two",         # 2 份完全相同（可回收基准断言用）
    "collection": "case_collection",   # 多正片夹（只读组）与夹外重复 / 前缀 / 中段差1字节
    "suspect":    "case_suspect",      # 尾部 1.5MB 全零 × 2 份（S1 可回收断言用）
    "budget":     "case_budget",      # 3.1GB 级前缀对（预算 vs 单组上限，真文件）
    "regress":    "case_regress",     # 与视频层无关的"老三层"样本（回归对照用）
}


def _mark_sparse(f):
    """把文件标记为稀疏文件（非 NTFS / 非 Windows 时静默降级）。"""
    try:
        import msvcrt
        h = msvcrt.get_osfhandle(f.fileno())
        ret = ctypes.c_ulong(0)
        ctypes.windll.kernel32.DeviceIoControl(
            ctypes.c_void_p(h), FSCTL_SET_SPARSE, None, 0, None, 0,
            ctypes.byref(ret), None)
        return True
    except Exception:
        return False


def pat(seed, n):
    """确定性伪随机字节：同 seed 同长度恒等（跨进程、跨机器都一样）。"""
    unit = bytes(((seed * 131 + i * 7) % 250) + 1 for i in range(4096))
    if n <= 0:
        return b""
    return (unit * (n // len(unit) + 1))[:n]


def make(path, size, regions=(), fills=()):
    """造一个"表观 size 字节"的文件。

    regions = [(offset, bytes)]  在指定偏移写入真实字节
    fills   = [(start, end, byte)]  用同一字节填充区间（会真占空间，慎用大区间）
    其余位置是稀疏空洞 —— 读出来是 0，但几乎不占磁盘。
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    chunk = 4 * MB
    with open(path, "wb") as f:
        _mark_sparse(f)
        for start, end, bv in fills:
            start, end = int(start), int(end)
            if end <= start:
                continue
            f.seek(start)
            blk = bytes([bv]) * chunk
            left = end - start
            while left > 0:
                n = min(chunk, left)
                f.write(blk[:n])
                left -= n
        for off, data in regions:
            f.seek(int(off))
            f.write(data)
        f.truncate(int(size))


def _rewrite_byte(path, offset, new_byte):
    with open(path, "r+b") as f:
        f.seek(offset)
        cur = f.read(1)
        assert cur, "偏移越界：%s @ %d" % (path, offset)
        f.seek(offset)
        f.write(bytes([new_byte if cur != bytes([new_byte]) else (new_byte ^ 0xFF)]))


def _dir(root, name):
    p = os.path.join(root, name)
    os.makedirs(p, exist_ok=True)
    return p


# ---------------------------------------------------------------- 构造

def build(root):
    """按规格重建全部样本，返回 {case_key: 目录}。"""
    out = {}

    # ---- 1) 严格前缀对：B(0.4G) 是 A(2.6G) 的前 N 字节（U2 确定性证据）
    d = _dir(root, CASES["prefix"])
    a_big = 2 * GB + int(0.6 * GB)
    b_small = int(0.4 * GB)
    make(os.path.join(d, "A_big", "沙丘2.mkv"), a_big, regions=[
        (0, pat(1, 256 * KB)),                       # 头部（head_fp 用）
        (b_small - 2 * MB, pat(3, 2 * MB)),          # 小份尾部所在区间（L2 用）
        (a_big - MB, pat(2, MB)),                    # 大份尾部（避免误判全零）
    ])
    make(os.path.join(d, "B_pre", "沙丘2.mkv"), b_small, regions=[
        (0, pat(1, 256 * KB)),
        (b_small - 2 * MB, pat(3, 2 * MB)),
    ])
    out["prefix"] = d

    # ---- 2) 角色分类：主视频 22GB（稀疏），夹里塞广告与 7 种字幕
    d = _dir(root, CASES["roles"])
    main_size = 22 * GB
    main_path = os.path.join(d, "R_main", "沙丘2 4K.mkv")
    make(main_path, main_size, regions=[
        (0, pat(11, 256 * KB)),
        (main_size - MB, pat(12, MB)),               # 尾部非零 → 不触发 S1
    ])
    # 反向边界（产品经理专门给的）：1.2MB 的推广视频，同夹主视频 22GB
    make(os.path.join(d, "R_main", "解压密码www.abc.com.mp4"), int(1.2 * MB),
         regions=[(0, pat(13, int(1.2 * MB)))])
    # 7 种字幕扩展名，名字都带推广词（必须判字幕，不得判广告）
    sub_names = [
        "影片名-更多资源请关注www.xxx.com.srt",
        "扫码关注公众号.ass",
        "解压密码.ssa",
        "最新地址.sub",
        "站A推广.idx",
        "加群获取资源.vtt",
        "www.abc.com.sup",
    ]
    for i, nm in enumerate(sub_names):
        make(os.path.join(d, "R_main", nm), 900 + i * 10,
             regions=[(0, pat(20 + i, 900 + i * 10))])
    # 普通广告：图片 / 文本 / 快捷方式
    make(os.path.join(d, "R_main", "扫码关注公众号.jpg"), 320 * KB,
         regions=[(0, pat(30, 320 * KB))])
    make(os.path.join(d, "R_main", "更多资源请访问.txt"), 2048,
         regions=[(0, pat(31, 2048))])
    make(os.path.join(d, "R_main", "最新电影获取.url"), 1024,
         regions=[(0, pat(32, 1024))])
    # 主视频旁边的"其他无关"（体积达标的图片，不该被当广告）
    make(os.path.join(d, "R_main", "自己的素材.png"), 21 * MB,
         regions=[(0, pat(33, 21 * MB))])
    out["roles"] = d

    # ---- 3) 单份：有残留 / 无残留
    d = _dir(root, CASES["single"])
    make(os.path.join(d, "S_res", "影片W.mkv"), 8 * MB, regions=[
        (0, pat(40, 256 * KB)), (MB, pat(41, MB)), (7 * MB, pat(42, MB))])
    make(os.path.join(d, "S_res", "影片W.mkv.td"), 0)     # U1 确定性证据
    make(os.path.join(d, "S_one", "影片V.mkv"), 8 * MB, regions=[
        (0, pat(43, 256 * KB)), (MB, pat(44, MB)), (7 * MB, pat(45, MB))])
    out["single"] = d

    # ---- 4) 尾部 1.5MB 全零（S1 弱证据）
    d = _dir(root, CASES["zero"])
    total = 40 * MB
    make(os.path.join(d, "Z_tail", "影片Y.mkv"), total,
         regions=[(0, pat(50, 256 * KB))],
         fills=[(256 * KB, total - int(1.5 * MB), 0xAA)])
    out["zero"] = d

    # ---- 5) 比对上限：8MB 完整 + 4MB 前缀（真跑时把 cmp_cap 调到 1MB 模拟超限）
    d = _dir(root, CASES["cap"])
    head4 = pat(60, 4 * MB)
    make(os.path.join(d, "C_big", "影片C.mkv"), 8 * MB,
         regions=[(0, head4)], fills=[(4 * MB, 8 * MB, 0xBB)])
    make(os.path.join(d, "C_small", "影片C.mkv"), 4 * MB, regions=[(0, head4)])
    out["cap"] = d

    # ---- 6) 9 份完全相同（单组上限 8 → 第 9 份进 overflow）
    d = _dir(root, CASES["equal"])
    same = pat(70, 2 * MB)
    for i in range(9):
        make(os.path.join(d, "E%d" % (i + 1), "影片D.mkv"), 2 * MB,
             regions=[(0, same)])
    out["equal"] = d

    # ---- 7) 含 !!! 诱饵的夹（整个夹受保护）
    d = _dir(root, CASES["protect"])
    make(os.path.join(d, "J_bait", "影片U.mkv"), 6 * MB, regions=[
        (0, pat(80, 256 * KB)), (MB, pat(81, MB)), (5 * MB, pat(82, MB))])
    make(os.path.join(d, "J_bait", "!!!sangfor.doc"), 4096,
         regions=[(0, pat(83, 4096))])
    out["protect"] = d

    # ---- 8) 受保护份 + 正常完整份同组（受保护份的体积必须从 reclaim 扣除）
    d = _dir(root, CASES["baitgrp"])
    body = pat(90, 6 * MB)
    make(os.path.join(d, "Bt_ok", "影片U2.mkv"), 6 * MB, regions=[(0, body)])
    make(os.path.join(d, "Bt_bait", "影片U2.mkv"), 6 * MB, regions=[(0, body)])
    make(os.path.join(d, "Bt_bait", "!!!xxx.doc"), 2048,
         regions=[(0, pat(91, 2048))])
    out["baitgrp"] = d

    # ---- 9) 多正片夹（3 个同量级视频 → 判不出主视频）
    d = _dir(root, CASES["multi"])
    for i in range(3):
        make(os.path.join(d, "M_multi", "ep%02d.mkv" % (i + 1)), 6 * MB,
             regions=[(0, pat(100 + i, 256 * KB)), (MB, pat(110 + i, MB)),
                      (5 * MB, pat(120 + i, MB))])
    out["multi"] = d

    # ---- 10) 同尺寸同片头、第 300KB 差 1 字节（v2.1 已知盲区）
    d = _dir(root, CASES["samehead"])
    h1 = os.path.join(d, "H1", "影片Z.mkv")
    h2 = os.path.join(d, "H2", "影片Z.mkv")
    make(h1, 5 * MB, regions=[(0, pat(130, 5 * MB))])
    with open(h1, "rb") as f:
        data = f.read()
    make(h2, 5 * MB, regions=[(0, data)])
    # 差异点放在 300KB：既在 256KB 头指纹之外，也在末 128KB 尾块之外 ——
    # 浅层比对（头指纹 + 尾块）必然判成"完全相同"，这是 v2.1 的已知盲区。
    _rewrite_byte(h2, 300000, 0xAF)
    out["samehead"] = d

    # ---- 11) 小样本集（<100MB）：读盘占比断言用
    d = _dir(root, CASES["small"])
    big = pat(140, 12 * MB)
    make(os.path.join(d, "sm1", "片A.mkv"), 12 * MB, regions=[(0, big)])
    make(os.path.join(d, "sm2", "片A.mkv"), 2 * MB, regions=[(0, big[:2 * MB])])
    make(os.path.join(d, "sm3", "片B.mkv"), 16 * MB,
         regions=[(0, pat(141, 16 * MB))])
    make(os.path.join(d, "sm4", "片C.mkv"), 16 * MB,
         regions=[(0, pat(142, 16 * MB))])
    out["small"] = d

    # ---- 12) 2 份完全相同（可回收基准 / 多完整份断言用）
    d = _dir(root, CASES["two"])
    two = pat(150, 5 * MB)
    make(os.path.join(d, "T1", "影片T.mkv"), 5 * MB, regions=[(0, two)])
    make(os.path.join(d, "T2", "影片T.mkv"), 5 * MB, regions=[(0, two)])
    out["two"] = d

    # ---- 12c) 合集夹（多正片）与夹外重复：裁定 S3「只读组」的专用样本
    #   Col_main/  : 4 个视频（8.0 / 7.6 / 7.4 / 1.2 MB），top1_share≈0.33 → 多正片
    #   X1/ep01    : 与 Col_main/ep01 逐字节相同（跨夹重复）
    #   X2/ep03    : 与 Col_main/ep03 同尺寸同头同尾，但 50% 处差 1 字节
    #                （快扫判"互为见证"，深度校验能拆开）
    #   X3/ep04    : 完整件；Col_main/ep04 是它的前 1.2MB（未完整件在合集夹里）
    #   注意：X1/X2/X3 必须是**各自单视频夹**，否则它们自己的夹也变多正片、
    #         一个候选都不剩，这条用例就测不到"跨夹成组"。
    d = _dir(root, CASES["collection"])
    e1 = pat(200, 8 * MB)
    e2 = pat(201, int(7.6 * MB))
    e3 = pat(202, int(7.4 * MB))
    e4 = pat(204, int(7.4 * MB))
    make(os.path.join(d, "Col_main", "ep01.mkv"), 8 * MB, regions=[(0, e1)])
    make(os.path.join(d, "Col_main", "ep02.mkv"), int(7.6 * MB),
         regions=[(0, e2)])
    make(os.path.join(d, "Col_main", "ep03.mkv"), int(7.4 * MB),
         regions=[(0, e3)])
    make(os.path.join(d, "Col_main", "ep04.mkv"), int(1.2 * MB),
         regions=[(0, e4[:int(1.2 * MB)])])
    make(os.path.join(d, "X1", "ep01.mkv"), 8 * MB, regions=[(0, e1)])
    make(os.path.join(d, "X2", "ep03.mkv"), int(7.4 * MB), regions=[(0, e3)])
    _rewrite_byte(os.path.join(d, "X2", "ep03.mkv"),
                  int(7.4 * MB * 0.50), 0x5A)   # 正中 50%，深度校验才看得见
    make(os.path.join(d, "X3", "ep04.mkv"), int(7.4 * MB), regions=[(0, e4)])
    out["collection"] = d

    # ---- 12b) 两份"尾部 1.5MB 全零"的同内容文件 → 都是 suspect（证据 S1），
    #           但互为见证（同尺寸同头同尾）→ 同组。用来验 S1 可回收口径。
    d = _dir(root, CASES["suspect"])
    total = 40 * MB
    for nm in ("Q1", "Q2"):
        make(os.path.join(d, nm, "影片Q3.mkv"), total,
             regions=[(0, pat(70, 256 * KB))],
             fills=[(256 * KB, total - int(1.5 * MB), 0xCC)])

    # ---- 13) 3.1GB 级前缀对（裁定 ③1：全局预算不得架空单组 8GiB 上限）
    #          大份 3.1GiB、小份 0.35GiB —— 需要读 2×0.35=0.7GiB，
    #          远小于 24GiB 预算，但旧常量 6GiB 时代也过得去；
    #          这里真正验证的是"3.1GB 量级的组不会因为预算被降级成 capped"。
    d = _dir(root, CASES["budget"])
    big31 = 3 * GB + int(0.1 * GB)
    small35 = int(0.35 * GB)
    head_b = pat(170, 256 * KB)
    tail_b = pat(171, 2 * MB)
    make(os.path.join(d, "Bg_big", "影片Q.mkv"), big31, regions=[
        (0, head_b),
        (small35 - 2 * MB, tail_b),          # 小份尾部区间（L2 用）
        (big31 - MB, pat(172, MB)),          # 大份尾部非零
    ])
    make(os.path.join(d, "Bs_pre", "影片Q.mkv"), small35, regions=[
        (0, head_b),
        (small35 - 2 * MB, tail_b),
    ])
    out["budget"] = d

    # ---- 14) 回归对照：两个"整目录相同"的夹（带 exe、带视频），
    #          用来验证视频层开关**不影响**目录签名与程序聚类。
    d = _dir(root, CASES["regress"])
    clip = pat(160, int(1.5 * MB))
    exe_src = None
    for cand in (r"C:\Windows\System32\notepad.exe",
                 r"C:\Windows\System32\calc.exe",
                 sys.executable):
        if os.path.exists(cand):
            exe_src = cand
            break
    for name in ("D1", "D2"):
        base = os.path.join(d, name)
        make(os.path.join(base, "note.txt"), 1600,
             regions=[(0, b"hello duplicate\n" * 100)])
        make(os.path.join(base, "cfg", "app.cfg"), 650,
             regions=[(0, b"[cfg]\nk=v\n" * 50)])
        make(os.path.join(base, "clip.mp4"), int(1.5 * MB), regions=[(0, clip)])
        if exe_src:
            with open(exe_src, "rb") as f:
                data = f.read()
            make(os.path.join(base, os.path.basename(exe_src)), len(data),
                 regions=[(0, data)])
    out["regress"] = d

    return out


# ---------------------------------------------------------------- 幂等控制

def _wipe(root):
    """只删除 root 之下的文件/目录（绝不越界）。"""
    if not os.path.isdir(root):
        return
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        for fn in filenames:
            try:
                os.remove(os.path.join(dirpath, fn))
            except OSError:
                pass
        for dn in dirnames:
            try:
                os.rmdir(os.path.join(dirpath, dn))
            except OSError:
                pass


def _snapshot(root):
    files = {}
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root)
            if rel == MANIFEST_NAME:
                continue
            try:
                files[rel] = os.path.getsize(full)
            except OSError:
                return None
    return files


def _manifest_ok(root, snap):
    path = os.path.join(root, MANIFEST_NAME)
    try:
        with open(path, "r", encoding="utf-8") as f:
            m = json.load(f)
    except (OSError, ValueError):
        return False
    if m.get("version") != MANIFEST_VERSION:
        return False
    return m.get("files") == snap


def _safe_root(root):
    root = os.path.abspath(root)
    if len(root) <= 3:                      # 盘根（D:\）绝不碰
        raise ValueError("拒绝在盘根造样本：%s" % root)
    return root


def ensure(root=DEFAULT_ROOT, force=False, quiet=True):
    """确保样本存在且与规格一致；返回 {case_key: 目录}。"""
    root = _safe_root(root)
    os.makedirs(root, exist_ok=True)
    if not force:
        snap = _snapshot(root)
        if snap is not None and _manifest_ok(root, snap):
            if not quiet:
                print("样本已存在且与规格一致，跳过重建：%s" % root)
            return dict((k, os.path.join(root, v)) for k, v in CASES.items())
    _wipe(root)
    os.makedirs(root, exist_ok=True)
    cases = build(root)
    snap = _snapshot(root) or {}
    with open(os.path.join(root, MANIFEST_NAME), "w", encoding="utf-8") as f:
        json.dump({"version": MANIFEST_VERSION, "files": snap}, f,
                  ensure_ascii=False, indent=1, sort_keys=True)
    if not quiet:
        print("样本已生成：%s（%d 个文件）" % (root, len(snap)))
    return cases


def apparent_bytes(root):
    """表观总大小（稀疏文件按 size 计）。"""
    n = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            try:
                n += os.path.getsize(os.path.join(dirpath, fn))
            except OSError:
                pass
    return n


def disk_bytes(root):
    """实际占用磁盘的字节数（GetCompressedFileSizeW 会把稀疏空洞算成 0）。"""
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            try:
                if os.name == "nt":
                    lo = ctypes.windll.kernel32.GetCompressedFileSizeW(
                        ctypes.c_wchar_p(full), None)
                    total += int(lo)
                else:
                    total += os.path.getsize(full)
            except Exception:
                pass
    return total


def main(argv):
    root = DEFAULT_ROOT
    force = False
    for a in argv[1:]:
        if a == "--force":
            force = True
        elif a.startswith("-"):
            print("未知参数：%s" % a)
            return 2
        else:
            root = a
    cases = ensure(root, force=force, quiet=False)
    print("\n各用例目录：")
    for k in sorted(cases):
        print("  %-10s %s" % (k, cases[k]))
    app = apparent_bytes(root)
    print("\n表观总大小 %.1f MB / 实际占盘 %.1f MB（稀疏文件，其余是空洞）"
          % (app / float(MB), disk_bytes(root) / float(MB)))
    for k in sorted(cases):
        p = cases[k]
        n = 0
        for dirpath, _d, filenames in os.walk(p):
            n += len(filenames)
        print("  %-10s %2d 个文件，表观 %.1f MB"
              % (k, n, apparent_bytes(p) / float(MB)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
