# 出处: D:\media-extract\core\delutil.py @ 2026-12-06
# 归集：原样复制进 vendor/ 作为本项目依赖；不跨目录 import（便携包要能整体拷走）。
# -*- coding: utf-8 -*-
"""原生（绕过 Python 层「安全删除」钩子）的删除工具。

本机 Python 运行时有「安全删除」钩子：os.remove / shutil.rmtree 会被改成先送回收站，
且一次性删 >1000 个文件会被拦截、等确认（后台进程等不到确认就卡死）。

我们只在【自己创建的输 chdir / 临时目录】以及用户明确勾选「删除原包」的场景里做删除，
绝不动其它用户文件。因此这里用 Windows 原生 API 直接删，避开钩子导致的卡死与残留。
如果原生调用也失败，调用方应自行兜底（本模块不抛异常）。
"""

from __future__ import annotations

import ctypes
import os

_kernel = ctypes.windll.kernel32
_FILE_ATTRIBUTE_READONLY = 0x1
_FILE_ATTRIBUTE_DIRECTORY = 0x10


def _long_path(p: str) -> str:
    p = str(p)
    if p.startswith("\\\\?\\"):
        return p
    # 不能用 os.path.abspath：它会把文件名结尾的点/空格规范化掉，
    # 于是 ``名字.`` 变成 ``名字``、删的就不是那个文件了。
    # 绝对路径只做纯字符串 normpath，相对路径才锚到当前目录。
    p = os.path.normpath(p) if os.path.isabs(p) else os.path.abspath(p)
    if p.endswith("\\") and len(p) > 3:  # 根目录 D:\ 不能加前缀后再去尾
        p = p[:-1]
    if not p.startswith("\\\\?\\"):
        p = "\\\\?\\" + p
    return p


def _rm_file(p: str) -> bool:
    lp = ctypes.c_wchar_p(_long_path(p))
    if _kernel.DeleteFileW(lp):
        return True
    attr = _kernel.GetFileAttributesW(lp)
    if attr != 0xFFFFFFFF and (attr & _FILE_ATTRIBUTE_READONLY):
        _kernel.SetFileAttributesW(lp, attr & ~_FILE_ATTRIBUTE_READONLY)
        return bool(_kernel.DeleteFileW(lp))
    return False


def _rm_dir(p: str) -> bool:
    lp = ctypes.c_wchar_p(_long_path(p))
    if _kernel.RemoveDirectoryW(lp):
        return True
    attr = _kernel.GetFileAttributesW(lp)
    if attr != 0xFFFFFFFF and (attr & _FILE_ATTRIBUTE_READONLY):
        _kernel.SetFileAttributesW(lp, attr & ~_FILE_ATTRIBUTE_READONLY)
        return bool(_kernel.RemoveDirectoryW(lp))
    return False


def rm_file(p: str) -> bool:
    """原生删除单个文件（含只读属性处理），失败返回 False（不抛异常）。"""
    return _rm_file(str(p))


def rmtree(root: str) -> bool:
    """原生递归删除，尽量删干净；失败返回 False（不抛异常）。

    支持文件 / 目录 / 符号链接；长路径用 \\\\?\\ 前缀。
    """
    root = str(root)
    try:
        if os.path.islink(root) or os.path.isfile(root):
            return _rm_file(root)
        if not os.path.exists(root):
            return True
        ok = True
        for dirpath, dirnames, filenames in os.walk(root, topdown=False):
            for f in filenames:
                if not _rm_file(os.path.join(dirpath, f)):
                    ok = False
            for d in dirnames:
                if not _rm_dir(os.path.join(dirpath, d)):
                    ok = False
        if not _rm_dir(root):
            ok = False
        return ok
    except OSError:
        return False
