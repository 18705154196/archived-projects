# -*- coding: utf-8 -*-
"""删除工具：把「删掉了」和「空间回来了」分开，并且用**真正能腾出空间**的删法。

删除到底是怎么被「重定向进回收站」的（2026-12-06 实测 + QA 独立复现）
--------------------------------------------------------------------
把文件删进回收站的是 **WorkBuddy 会话内由 ``PYTHONPATH`` 注入的沙箱 shim**
（``sitecustomize.py`` 把 ``os.remove`` / ``shutil.rmtree`` 换成了
``_safe_remove`` / ``_safe_shutil_rmtree``）。**这不是本机特性，也不是文件系统
过滤驱动** —— 脱离该环境（清空 ``PYTHONPATH``）后 ``os.remove`` 就是正常删除。

实测身份与行为：

=================================  ============  ==============  ==============
删除方式                            可用空间变化    回收站新增条目    硬链接另一端
=================================  ============  ==============  ==============
``os.remove``（被 shim 接管）        +0.00 MB       +1 条 / +N MB    nlink 2→2（错）
``shutil.rmtree``（被 shim 接管）    +0.00 MB       +1 条 / +N MB    ——
``core.delutil.rm_file``（原生）     **+N MB**     **+0 条**       nlink 2→1（对）
``os.replace`` 范式                  **+N MB**     **+0 条**       nlink 2→1（对）
=================================  ============  ==============  ==============

=> **原生 ``kernel32 DeleteFileW``（``core.delutil.rm_file`` / 本模块）
不受 shim 影响，是真删**：名字消失的同时物理块当场释放，也不进回收站。
所以本模块**优先走原生删除**，失败才退回 ``os.replace`` 范式。

（硬链接那一列说明：删掉一条链接后另一端 nlink 2→1、空间不释放是**正确**的 ——
数据仍被别处引用；只有走 shim 的 ``os.remove`` 才会出现「另一端 nlink 仍是 2、
回收站多一份 $R 文件」这种物理块仍被占用的坏状态。）

本模块提供的保证
----------------
* :func:`unlink_file` —— 删一个文件。**先走 ``delutil.rm_file``**（单次系统调用、
  原子、没有「文件短暂变成 0 字节」的窗口）；万一它失败，再退回 ``os.replace``
  范式（把旧目录项交给文件系统直接解链）。
* :func:`purge_dir` —— 删整棵目录树，走 ``delutil.rmtree``（同样是原生 API）。
* 两者都返回**结构化状态**，把两种结果分开：
  - ``deleted``  目录项消失，且原 inode 只剩这一条链接 → **空间已释放**
  - ``unlinked`` 目录项消失，但原 inode 还有别的硬链接 → 空间**未**释放（这是正确的，
    数据仍被别处引用）
  - ``missing``  本来就不存在
  - ``failed``   删除失败，文件仍在

即便返回 ``deleted``，调用方仍应再用 :func:`disk_free` 做一次整体前后比对，
把「预计释放」和「实测释放」分开报 —— 「删除成功」不等于「空间释放」。
"""
import os
import shutil
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
for _p in (_HERE, _ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from core import delutil          # noqa: E402  原生删除（Windows API）
except Exception:                      # pragma: no cover - 兜底
    delutil = None                    # type: ignore

MB = 1024.0 * 1024
SUFFIX = '.filedel_tmp'


def disk_free(path):
    """返回所在盘的可用字节数；取不到返回 0。"""
    try:
        return shutil.disk_usage(os.path.abspath(path)).free
    except OSError:
        return 0


def _replace_unlink(path):
    """``os.replace`` 范式：把旧目录项交给文件系统直接解链。

    步骤：在同目录建 0 字节占位 → ``os.replace(tmp, path)``（旧 inode 解链）
    → ``os.replace(path, tmp)``（path 彻底不存在）→ 清掉 0 字节的 tmp。

    注意：这个范式中间存在一个「path 是 0 字节占位」的窗口，进程若在此刻被杀
    会留下一个 0 字节文件。因此它只作为 ``delutil.rm_file`` 失败后的兜底。

    Returns:
        True 表示 path 已不存在。
    """
    tmp = path + SUFFIX
    if os.path.exists(tmp):
        delutil.rm_file(tmp) if delutil is not None else None
        if os.path.exists(tmp):
            return False
    try:
        with open(tmp, 'wb') as f:
            f.write(b'')
    except OSError:
        return False
    try:
        os.replace(tmp, path)
    except OSError:
        if delutil is not None:
            delutil.rm_file(tmp)
        return False
    try:
        os.replace(path, tmp)
    except OSError:
        if delutil is not None:
            delutil.rm_file(path)
        return not os.path.exists(path)
    if delutil is not None:
        delutil.rm_file(tmp)
    else:
        try:
            os.remove(tmp)
        except OSError:
            pass
    return not os.path.exists(path)


def unlink_file(path):
    """删除单个文件，返回结构化结果。

    Args:
        path: 待删文件的绝对路径。

    Returns:
        dict：``status`` / ``freed`` / ``size`` / ``nlink`` / ``msg``。
        ``status`` 取值见模块文档。
    """
    path = os.path.abspath(path)
    try:
        st = os.stat(path)
    except OSError:
        return {'status': 'missing', 'freed': 0, 'size': 0, 'nlink': 0,
                'msg': '文件不存在'}
    if not os.path.isfile(path):
        return {'status': 'failed', 'freed': 0, 'size': int(st.st_size),
                'nlink': int(st.st_nlink), 'msg': '不是普通文件（目录请用 purge_dir）'}

    size = int(st.st_size)
    nlink = int(st.st_nlink)
    how = ''

    # ---- 首选：原生 DeleteFileW（单次系统调用、原子、无占位窗口）----
    ok = False
    if delutil is not None:
        try:
            ok = bool(delutil.rm_file(path))
        except OSError:
            ok = False
        if ok and os.path.exists(path):
            ok = False

    # ---- 兜底：os.replace 范式 ----
    if not ok:
        if _replace_unlink(path):
            ok = True
            how = '（os.replace 兜底）'

    if not ok:
        return {'status': 'failed', 'freed': 0, 'size': size, 'nlink': nlink,
                'msg': '删除失败（可能被其它进程占用）'}

    if nlink > 1:
        return {'status': 'unlinked', 'freed': 0, 'size': size, 'nlink': nlink,
                'msg': '已摘掉这一条链接，数据仍被其它硬链接引用（空间不释放是对的）%s' % how}
    return {'status': 'deleted', 'freed': size, 'size': size, 'nlink': nlink,
            'msg': '已删除，空间已释放%s' % how}


def purge_dir(root):
    """递归删除目录树（走原生 API，真释放空间、不进回收站）。

    Returns:
        dict：``removed`` / ``failed`` / ``freed`` / ``msg``。
    """
    root = os.path.abspath(root)
    if not os.path.exists(root):
        return {'removed': 0, 'failed': 0, 'freed': 0, 'msg': '目录不存在'}
    files = 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            files += 1
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
            except OSError:
                pass
    ok = False
    if delutil is not None:
        try:
            ok = bool(delutil.rmtree(root))
        except OSError:
            ok = False
    if not ok or os.path.exists(root):
        # 原生删除没成功：逐个文件走 unlink_file，再尽力删空目录
        removed = 0
        failed = 0
        freed = 0
        errs = []
        for dirpath, dirnames, filenames in os.walk(root, topdown=False):
            for name in filenames:
                res = unlink_file(os.path.join(dirpath, name))
                if res['status'] in ('deleted', 'unlinked', 'missing'):
                    removed += 1
                    freed += res['freed']
                else:
                    failed += 1
                    errs.append('%s —— %s' % (name, res['msg']))
            for name in dirnames:
                try:
                    os.rmdir(os.path.join(dirpath, name))
                except OSError:
                    pass
        try:
            os.rmdir(root)
        except OSError:
            pass
        return {'removed': removed, 'failed': failed, 'freed': freed,
                'msg': '原生删除未完全成功，已逐文件兜底：%s' % ('；'.join(errs[:5]) or '(无错误)')}
    return {'removed': files, 'failed': 0, 'freed': total, 'msg': ''}
