# -*- coding: utf-8 -*-
"""
DWG -> DXF 转换（基于中望 ZWCAD 2022 COM 接口）

踩过的坑（勿改动）：
1. 必须用 DispatchEx 新建独立实例。用 Dispatch 会连到残留的隐藏实例，
   该实例的 Documents.Open 会抛 E_INVALIDARG。
2. 打开图纸前必须把 FILEDIA/CMDDIA/EXPERT/PROXYNOTICE 等变量置零，
   否则图纸里缺失字体、外部参照时会弹出模态对话框 —— 隐藏模式下无人点击，进程直接挂死。
3. COM 接口只认反斜杠路径，正斜杠报 E_INVALIDARG。
4. Quit() 不保证进程退出，结束后要按 PID 兜底清理。
"""
from __future__ import annotations

import os
import time
import hashlib
import subprocess
import traceback

AC2007_DXF = 6
AC2013_DXF = 8
AC2018_DXF = 9

CREATE_NO_WINDOW = 0x08000000

# 抑制对话框的系统变量
QUIET_SYSVARS = {
    "FILEDIA": 0,
    "CMDDIA": 0,
    "EXPERT": 5,
    "PROXYNOTICE": 0,
    "PROXYSHOW": 0,
    "DEMANDLOAD": 0,
    "XLOADCTL": 0,
    "FONTALT": "simplex.shx",
    "INSUNITS": 4,
    "MEASUREMENT": 1,
    "RECOVERYMODE": 0,   # 不弹「图形恢复」提示
    "AUDITCTL": 0,
    "LAYOUTREGENCTL": 0,
}

PROGIDS_EX = ("ZWCAD.Application.2022", "ZWCAD.Application")


def list_cad_pids() -> set:
    """列出当前 CAD 进程 PID（用于结束后兜底清理自己拉起的实例）"""
    pids = set()
    for name in ("ZWCAD.exe", "acad.exe"):
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {name}", "/FO", "CSV", "/NH"],
                capture_output=True, timeout=20, creationflags=CREATE_NO_WINDOW,
            ).stdout
            text = out.decode("gbk", errors="ignore")
            for line in text.splitlines():
                parts = [p.strip('"') for p in line.split('","')]
                if len(parts) >= 2 and parts[1].strip().isdigit():
                    pids.add(int(parts[1].strip()))
        except Exception:  # noqa: BLE001
            pass
    return pids


def kill_pids(pids) -> int:
    n = 0
    for pid in pids:
        try:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True, timeout=15,
                           creationflags=CREATE_NO_WINDOW)
            n += 1
        except Exception:  # noqa: BLE001
            pass
    return n


def visible_pids() -> set:
    """有可见主窗口的进程 PID —— 这些是用户自己打开的，不能动"""
    s = set()
    try:
        import win32gui
        import win32process

        def cb(hwnd, _):
            try:
                if win32gui.IsWindowVisible(hwnd) and win32gui.GetWindowText(hwnd):
                    _, pid = win32process.GetWindowThreadProcessId(hwnd)
                    s.add(pid)
            except Exception:  # noqa: BLE001
                pass

        win32gui.EnumWindows(cb, None)
    except Exception:  # noqa: BLE001
        pass
    return s


def cleanup_stale_cad(verbose: bool = True) -> int:
    """
    清理「隐藏的」CAD 残留实例。

    这是本模块最关键的一步：自动化启动的 CAD 都是 Visible=False，
    进程异常退出后会留下来并持有 DWG 文件锁，导致下一次 Open 无限挂起。
    用户手动打开的 CAD 有可见窗口，一律不动。
    """
    cad = list_cad_pids()
    if not cad:
        return 0
    keep = visible_pids()
    stale = [p for p in cad if p not in keep]
    if not stale:
        return 0
    if verbose:
        print(f"  清理残留 CAD 实例 {len(stale)} 个（PID {stale}）", flush=True)
    return kill_pids(stale)


class CadConverter:
    """持有一个 CAD COM 连接，批量转 DWG -> DXF"""

    def __init__(self, cache_dir: str, verbose: bool = True):
        self.cache_dir = cache_dir
        self.verbose = verbose
        self.app = None
        self.progid_used = None
        self._pids_before = set()
        os.makedirs(cache_dir, exist_ok=True)

    def _log(self, msg: str):
        if self.verbose:
            print(msg, flush=True)

    # ---------- 连接 ----------
    def _connect(self):
        import win32com.client as wc

        # 先把上次异常残留的隐藏实例清干净，否则 Open 会挂在文件锁上
        cleanup_stale_cad(self.verbose)
        time.sleep(0.8)
        self._pids_before = list_cad_pids()
        last_err = None
        for pid in PROGIDS_EX:
            try:
                t0 = time.time()
                self.app = wc.DispatchEx(pid)
                self.progid_used = pid
                self._log(f"  已连接 {pid}（新建实例 {time.time() - t0:.1f}s）")
                try:
                    self.app.Visible = False
                except Exception:  # noqa: BLE001
                    pass
                self._apply_quiet_vars()
                return
            except Exception as e:  # noqa: BLE001
                last_err = e
                self.app = None
                continue
        raise RuntimeError(f"无法启动 CAD：{last_err}")

    def _apply_quiet_vars(self):
        """通过临时空文档设置全局系统变量，抑制模态对话框"""
        d0 = None
        try:
            d0 = self.app.Documents.Add()
            ok, fail = [], []
            for k, v in QUIET_SYSVARS.items():
                try:
                    d0.SetVariable(k, v)
                    ok.append(k)
                except Exception:  # noqa: BLE001
                    fail.append(k)
            self._log(f"  对话框抑制：成功 {len(ok)} 项" + (f"，忽略 {fail}" if fail else ""))
        except Exception as e:  # noqa: BLE001
            self._log(f"  [警告] 系统变量设置跳过：{e}")
        finally:
            if d0 is not None:
                try:
                    d0.Close(False)
                except Exception:  # noqa: BLE001
                    pass

    def ensure(self):
        if self.app is None:
            self._connect()

    def close(self, force_cleanup: bool = True):
        if self.app is not None:
            try:
                self.app.Quit()
            except Exception:  # noqa: BLE001
                pass
            self.app = None
        if force_cleanup:
            time.sleep(1.5)
            left = list_cad_pids() - self._pids_before
            if left:
                n = kill_pids(left)
                self._log(f"  清理残留 CAD 进程 {n} 个")

    def __enter__(self):
        self.ensure()
        return self

    def __exit__(self, *exc):
        self.close()

    # ---------- 转换 ----------
    def _cache_path(self, dwg_path: str) -> str:
        st = os.stat(dwg_path)
        key = f"{dwg_path.lower()}|{st.st_size}|{int(st.st_mtime)}"
        h = hashlib.md5(key.encode("utf-8")).hexdigest()[:12]
        base = os.path.splitext(os.path.basename(dwg_path))[0]
        safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in base)[:60]
        return os.path.normpath(os.path.join(self.cache_dir, f"{safe}_{h}.dxf"))

    def to_dxf(self, dwg_path: str, force: bool = False) -> str:
        dwg_path = os.path.normpath(os.path.abspath(dwg_path))
        if not os.path.isfile(dwg_path):
            raise FileNotFoundError(dwg_path)

        out = self._cache_path(dwg_path)
        if not force and os.path.isfile(out) and os.path.getsize(out) > 0:
            self._log(f"  命中缓存：{os.path.basename(out)}")
            return out

        self.ensure()
        self._log(f"  转换中：{os.path.basename(dwg_path)}")
        t0 = time.time()

        doc = None
        try:
            doc = self.app.Documents.Open(dwg_path)
            try:
                doc.SaveAs(out, AC2007_DXF)
            except Exception:  # noqa: BLE001
                time.sleep(1.0)
                doc.SaveAs(out, AC2007_DXF)
            self._log(f"  完成（{time.time() - t0:.1f}s，{os.path.getsize(out) / 1024:.0f} KB）")
        finally:
            if doc is not None:
                try:
                    doc.Close(False)
                except Exception:  # noqa: BLE001
                    pass

        if not (os.path.isfile(out) and os.path.getsize(out) > 0):
            raise RuntimeError(f"DXF 未生成：{out}")
        return out

    def batch(self, dwg_paths, force: bool = False):
        result = {}
        for p in dwg_paths:
            try:
                result[p] = self.to_dxf(p, force=force)
            except Exception as e:  # noqa: BLE001
                self._log(f"  [失败] {os.path.basename(str(p))}：{e}")
                traceback.print_exc()
                result[p] = e
        return result


if __name__ == "__main__":
    import sys
    src = sys.argv[1] if len(sys.argv) > 1 else r"C:\Users\Administrator\Desktop\Drawing1.dwg"
    with CadConverter(r"D:\cad-review\out\dxf_cache") as conv:
        print(conv.to_dxf(src, force=True))
