# -*- coding: utf-8 -*-
"""单实例守卫（v2.3，移植自「视频图片去重工具」v2.0.14）。

问题：双击两次 exe 会起两个本地服务，两个进程各扫各的、各写各的临时结果，
用户在前台页面看到的进度和后台的不是同一份 —— 表现为"关掉页面进度丢了"。

做法：进程级命名互斥（按 data_dir 哈希，不同数据目录互不干扰）。
抢不到锁时读取 data\\界面地址.txt 里的地址，GET /api/state 比对 db_path，
确认是同一个数据目录才把浏览器指过去，然后自己退出。
"""
import ctypes
import hashlib
import json
import os
import urllib.request

_CREATE_MUTEX = None
try:
    if os.name == "nt":
        # 必须 use_last_error=True：否则 ctypes.get_last_error() 读的是
        # 另一份线程局部副本，永远拿不到 ERROR_ALREADY_EXISTS(183)，
        # 结果每次双击都"抢锁成功"，单实例守卫形同虚设。
        _K32 = ctypes.WinDLL("kernel32", use_last_error=True)
        _CREATE_MUTEX = _K32.CreateMutexW
        _CREATE_MUTEX.argtypes = (ctypes.c_void_p, ctypes.c_bool,
                                  ctypes.c_wchar_p)
        _CREATE_MUTEX.restype = ctypes.c_void_p
except Exception:
    _CREATE_MUTEX = None


def _mutex_name(data_dir):
    h = hashlib.md5(os.path.abspath(data_dir).lower().encode("utf-8"))
    return "Local\\FileDedupe_" + h.hexdigest()


def acquire(data_dir):
    """抢锁成功返回句柄（必须一直持有到进程退出）；失败返回 None。"""
    if _CREATE_MUTEX is None:
        return None
    try:
        handle = _CREATE_MUTEX(None, True, _mutex_name(data_dir))
        if not handle:
            return None
        # ERROR_ALREADY_EXISTS = 183
        if ctypes.get_last_error() == 183:
            return None
        return handle
    except Exception:
        return None


def find_running(data_dir, timeout=2.0):
    """找到同数据目录的正在运行实例，返回其 URL；否则返回 ""。"""
    path = os.path.join(data_dir, "界面地址.txt")
    try:
        with open(path, encoding="utf-8") as f:
            url = f.readline().strip()
    except Exception:
        return ""
    if not url.startswith("http://127.0.0.1:"):
        return ""
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(url.rstrip("/") + "/api/state",
                                     headers={"User-Agent": "fd-instance"})
        with opener.open(req, timeout=timeout) as r:
            data = json.load(r)
        db = data.get("db_path") or ""
        if not db:
            return ""
        mine = os.path.abspath(os.path.join(data_dir, "dedupe.db")).lower()
        if os.path.abspath(db).lower() != mine:
            return ""
        return url
    except Exception:
        return ""
