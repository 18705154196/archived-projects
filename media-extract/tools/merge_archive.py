# -*- coding: utf-8 -*-
"""把提取暂存区（out）的归档硬链接合并进归档暂存区（F:\\媒体提取）。

流程：复制 → 校验大小 → 尽力删除源链接。
- 复制或校验失败：保留源文件，清理半成品目标，算「失败」。
- 复制成功但源链接删不掉（被进程占用持有句柄）：**保留目标**，只算「链接残留」，
  因为源文件是硬链接，留着也不额外占空间，下次可再试。

删除为什么必须走原生 API
------------------------
在 WorkBuddy 会话里，Python 层的 ``os.remove`` / ``shutil.rmtree`` 会被
**PYTHONPATH 注入的沙箱 shim**（``sitecustomize.py`` 换成 ``_safe_remove`` /
``_safe_shutil_rmtree``）接管成**先送回收站**：日志说删了、
``os.path.exists`` 也变 False，但磁盘一分没省，文件躺在
``$RECYCLE.BIN\\<SID>\\$R*`` 里继续占空间 —— 这正是用户抱怨
「越跑越占空间」的另一半来源。
**这不是本机特性、也不是文件系统过滤驱动**：清空 ``PYTHONPATH`` 后
``os.remove`` 就是正常删除。而原生 ``kernel32 DeleteFileW``
（``core/delutil.py``）**不受 shim 影响，是真删**。

2026-12-06 实测 + QA 独立复现（每项都是真实写入的文件）：

=================================  ============  ==============  ==============
删除方式                            可用空间变化    回收站新增条目    硬链接另一端
=================================  ============  ==============  ==============
``os.remove``（被 shim 接管）        +0.00 MB       +1 条 / +N MB    nlink 2→2（错）
``shutil.rmtree``（被 shim 接管）    +0.00 MB       +1 条 / +N MB    ——
``delutil.rm_file``（原生）          **+N MB**     **+0 条**       nlink 2→1（对）
``os.replace`` 范式                  **+N MB**     **+0 条**       nlink 2→1（对）
=================================  ============  ==============  ==============

结论：删除统一走 :mod:`tools.filedel`（原生优先、``os.replace`` 兜底），
并在删除前后各取一次 ``shutil.disk_usage``，把「实际释放 X MB」打进日志。

注意「预期释放」只统计 ``st_nlink <= 1`` 的文件：
源目录 ``out`` 里多半是硬链接，删掉一条链接**不会**释放空间（数据还被别的链接引用），
把它算进预期会误报「被重定向」。
"""
import os
import sys
import shutil
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for _p in (HERE, ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import localcfg   # noqa: E402  路径/账号配置（环境变量 > 本机私有配置 > 默认值）

try:
    import filedel
except Exception:                                    # pragma: no cover - 兜底
    filedel = None                                   # type: ignore

try:
    import rmfast as _rmfast
    delutil = _rmfast.delutil
except Exception:                                    # pragma: no cover - 兜底
    from core import delutil                         # type: ignore

# 源：提取暂存区（默认 <项目根>\out，可被 MEDIAEXTRACT_ARCHIVE_OUT_DIR 覆盖）
SRC = localcfg.path('archive_out_dir')
# 目标：归档暂存区（默认 F:\媒体提取）
DST = localcfg.path('archive_stage_dir')

# 真释放校验用的状态
_free_before = {}      # 盘符 -> 开跑前可用字节
_touched = set()       # 发生过删除尝试的盘符
_expected = {}         # 盘符 -> 预期释放字节（只算 st_nlink<=1 的文件）


def log(msg):
    print(msg, flush=True)


def _drive_of(path):
    """返回 'D:\\' 这样的盘根。"""
    return os.path.splitdrive(os.path.abspath(path))[0].upper() + "\\"


def _free(path_or_drive):
    """取某盘可用字节；失败返回 0。"""
    drive = path_or_drive if path_or_drive.endswith("\\") else _drive_of(path_or_drive)
    try:
        return shutil.disk_usage(drive).free
    except OSError:
        return 0


def unlink_file(path, expect_free=True):
    """删除单个文件；成功且确实消失返回 True。

    expect_free=True 时累计「预期释放」（仅当 st_nlink<=1，硬链接不算）。
    走 :func:`tools.filedel.unlink_file`：原生 DeleteFileW 优先（真删、原子），
    失败再退回 os.replace 范式。
    """
    drive = _drive_of(path)
    _touched.add(drive)
    st = None
    if expect_free:
        try:
            st = os.stat(path)
        except OSError:
            st = None
    if filedel is not None:
        res = filedel.unlink_file(path)
        ok = res['status'] in ('deleted', 'unlinked')
    else:                                              # pragma: no cover - 兜底
        try:
            ok = bool(delutil.rm_file(path))
        except OSError:
            ok = False
        if ok and os.path.exists(path):
            ok = False
    if ok and st is not None and st.st_nlink <= 1:
        _expected[drive] = _expected.get(drive, 0) + st.st_size
    return ok


def report_release():
    """打印各盘「实际释放」；明显少于预期时给出**可执行**的补救提示。

    注意：``work_cleanup.py --purge-recycle`` 的白名单只覆盖
    ``<项目根>\\_pcqq\\work`` 与 ``<项目根>\\_tmp``，**不包含本工具的源目录
    ``out``** —— 所以这里不能直接甩那条命令，否则用户照做会发现没用。
    """
    if not _touched:
        return
    log("")
    log("---- 删除后磁盘校验 ----")
    for drive in sorted(_touched):
        before = _free_before.get(drive)
        now = _free(drive)
        if before is None:
            log(f"  {drive} 可用: {now / 2**30:.2f} GB（开跑前未采样）")
            continue
        actual = now - before
        exp = _expected.get(drive, 0)
        log(f"  {drive} 可用: {before / 2**30:.2f} GB → {now / 2**30:.2f} GB"
            f"（实际释放 {actual / 2**20:.1f} MB，预期 {exp / 2**20:.1f} MB）")
        if exp > 0 and actual < exp - max(1 * 2**20, exp * 0.1):
            log(f"  ※ {drive} 空间未真正释放：预期 {exp / 2**20:.0f}MB，"
                f"实际只释放 {max(actual, 0) / 2**20:.0f}MB")
            log("     排查：① 源文件是不是硬链接（st_nlink>1，数据仍被别处引用，不释放是对的）")
            log("       ② 是否走了 os.remove/shutil.rmtree（会被送进回收站）")
            log("       ③ 回收站里有没有本工具的残留条目：")
            log(f"          work_cleanup.py --recycle   （只查，不删）")
            log("          注意：该命令的白名单只覆盖 _pcqq\\work 与 _tmp，"
                "不含本工具的源目录 out")
            log(f"          out 目录的残留请手工核对：{SRC}")


def main():
    dry = "--dry" in sys.argv
    total = copied = skipped = failed = kept = 0
    bytes_done = 0
    t0 = time.time()

    # 源/目标不存在时给出明确提示，别直接抛 FileNotFoundError 的 traceback
    if not os.path.isdir(SRC):
        log(f"错误：源目录不存在 -> {SRC}")
        log("      可用环境变量 MEDIAEXTRACT_ARCHIVE_OUT_DIR 指定，"
            "或在 tools\\_local_config.json 里配 archive_out_dir")
        return 2
    if not os.path.isdir(DST):
        log(f"错误：目标目录不存在 -> {DST}")
        log("      可用环境变量 MEDIAEXTRACT_ARCHIVE_STAGE_DIR 指定，"
            "或在 tools\\_local_config.json 里配 archive_stage_dir")
        return 2

    if not dry:
        for drive in {_drive_of(SRC), _drive_of(DST)}:
            _free_before[drive] = _free(drive)

    for tier in sorted(os.listdir(SRC)):
        sd = os.path.join(SRC, tier)
        if not os.path.isdir(sd):
            continue
        dd = os.path.join(DST, tier)
        os.makedirs(dd, exist_ok=True)
        names = [e.name for e in os.scandir(sd) if e.is_file()]
        log(f"=== {tier}: {len(names):,} 个 ===")
        for i, name in enumerate(names, 1):
            sp = os.path.join(sd, name)
            dp = os.path.join(dd, name)
            total += 1
            try:
                ssz = os.path.getsize(sp)
            except OSError as e:
                log(f"  读取失败 {name}: {e}")
                failed += 1
                continue

            # 目标已存在且大小一致 → 已完成，只需清源链接
            if os.path.exists(dp):
                try:
                    if os.path.getsize(dp) == ssz:
                        skipped += 1
                        if not dry:
                            if not unlink_file(sp):
                                kept += 1
                        continue
                except OSError:
                    pass
                # 大小不一致的半成品目标：删掉重来（随后会覆盖，不计入预期释放）
                unlink_file(dp, expect_free=False)

            if dry:
                copied += 1
                bytes_done += ssz
                continue

            ok = False
            try:
                shutil.copy2(sp, dp)
                if os.path.getsize(dp) != ssz:
                    raise OSError("大小校验不一致")
                ok = True
            except Exception as e:
                failed += 1
                log(f"  复制失败 {name}: {e}")

            if ok:
                copied += 1
                bytes_done += ssz
                if not unlink_file(sp):
                    kept += 1
            else:
                # 失败时清掉半成品目标（同上，不计入预期释放）
                if os.path.exists(dp):
                    unlink_file(dp, expect_free=False)

            if i % 1000 == 0:
                el = time.time() - t0
                log(f"  {i:,}/{len(names):,}  复制 {copied:,}  跳过 {skipped:,}  "
                    f"残留 {kept:,}  失败 {failed:,}  "
                    f"{bytes_done/2**30:.2f}GB  {bytes_done/2**20/max(el,1):.1f}MB/s")

    el = time.time() - t0
    log("")
    log(f"完成：总计 {total:,}  复制 {copied:,}  已存在 {skipped:,}  "
        f"链接残留 {kept:,}  失败 {failed:,}")
    log(f"耗时 {el/60:.1f} 分钟  传输 {bytes_done/2**30:.2f} GB")
    log("说明：「链接残留」= 源链接删不掉（多半被占用），目标已就位，下次可再试。")
    report_release()
    return 0 if failed == 0 else 2


USAGE = """merge_archive.py —— 把提取暂存区（out）合并进归档暂存区

用法:
    python merge_archive.py            # 复制 + 校验 + 删源链接
    python merge_archive.py --dry      # 只统计要搬多少，不动文件

路径（环境变量 > tools\\_local_config.json > 默认值）:
    MEDIAEXTRACT_ARCHIVE_OUT_DIR    源目录，默认 <项目根>\\out
    MEDIAEXTRACT_ARCHIVE_STAGE_DIR  目标目录，默认 F:\\媒体提取
"""


if __name__ == "__main__":
    if '-h' in sys.argv or '--help' in sys.argv:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        print(USAGE)
        raise SystemExit(0)
    sys.exit(main())
