"""QQ 界面辅助：截图、OCR 定位视频卡片、模拟点击触发下载。

这条链路解决的是「群文件/大视频不点开就不会下载」的问题：
用户不必手动点，程序按顺序滚动会话、识别视频卡片、点开触发下载，
之后再交给 Collector 把下载完成的文件归集走。

前提：QQ 窗口必须是可见的（可以最小化到任务栏，但不能被完全遮挡）。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import time
from dataclasses import dataclass
from pathlib import Path

user32 = ctypes.windll.user32

import numpy as np  # noqa: E402


@dataclass
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    @property
    def center(self) -> tuple[int, int]:
        return (self.left + self.width // 2, self.top + self.height // 2)


def find_qq_windows() -> list[tuple[int, str, Rect, bool]]:
    """枚举 QQ 进程的所有可见窗口（标题为空的也算）。"""
    import win32gui
    import win32process

    # 先找 QQ.exe 的 pid
    pids: set[int] = set()
    hwnds: list[int] = []

    def _enum_top(h, _):
        hwnds.append(h)

    win32gui.EnumWindows(_enum_top, None)

    out: list[tuple[int, str, Rect, bool]] = []
    for h in hwnds:
        try:
            cls = win32gui.GetClassName(h)
            _, pid = win32process.GetWindowThreadProcessId(h)
            exe = _process_exe(pid)
            if not exe or "QQ.exe" not in exe:
                continue
            if cls != "TXGuiFoundation":
                continue
            title = win32gui.GetWindowText(h)
            l, t, r, b = win32gui.GetWindowRect(h)
            visible = bool(win32gui.IsWindowVisible(h))
            if r - l < 300 or b - t < 300:
                continue
            out.append((h, title, Rect(l, t, r, b), visible))
        except Exception:
            continue
    return out


def _process_exe(pid: int) -> str:
    try:
        import win32api
        import win32con
        h = win32api.OpenProcess(
            win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_VM_READ, False, pid
        )
        buf = ctypes.create_unicode_buffer(1024)
        size = ctypes.c_uint(1024)
        ctypes.windll.kernel32.QueryFullProcessImageNameW(int(h), 0, buf, ctypes.byref(size))
        return buf.value
    except Exception:
        return ""


def move_on_screen(hwnd: int, x: int = 60, y: int = 40, w: int = 1100, h: int = 820) -> None:
    """把窗口挪到屏幕内并置前（QQ 常出现窗口跑到屏幕外的情况）。"""
    import win32con
    import win32gui

    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    time.sleep(0.2)
    win32gui.SetWindowPos(hwnd, win32con.HWND_TOP, x, y, w, h, win32con.SWP_SHOWWINDOW)
    time.sleep(0.3)


def grab(rect: Rect) -> "Image.Image":
    """截取屏幕区域。"""
    from PIL import ImageGrab

    return ImageGrab.grab(bbox=(rect.left, rect.top, rect.right, rect.bottom), all_screens=True)


def click_at(x: int, y: int, double: bool = True) -> None:
    """在屏幕坐标点击（偶数双击）. 使用外部工具避免被拦截。"""
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.05)
    for _ in range(2 if double else 1):
        user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
        time.sleep(0.02)
        user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
        time.sleep(0.09)


def scroll_at(x: int, y: int, clicks: int = -3) -> None:
    """在坐标处滚动滚轮（负数向下）。"""
    user32.SetCursorPos(int(x), int(y))
    time.sleep(0.05)
    user32.mouse_event(0x0800, 0, 0, clicks * 120, 0)


# --------------------------------------------------------------------------
# 会话列表 / 视频卡片识别
# --------------------------------------------------------------------------
# 这些是 QQ 旧版主窗口的固定布局比例（基于 608x747 内窗口实测）
SIDEBAR_RATIO = 0.14     # 左侧栏宽度占比（QQ 主窗口内）
LIST_TOP_RATIO = 0.15    # 会话列表起始高度占比

KEYWORDS_VIDEO = ("视频", "mp4", "MP4", "[视频]", "点击播放")
KEYWORDS_FILE = ("文件", "下载", "MB", "KB", "GB")


def ocr_boxes(img) -> list[tuple[str, tuple[int, int, int, int]]]:
    """返回 [(文本, (x1,y1,x2,y2))]。接受 numpy RGB 数组。"""
    arr = np.asarray(img) if not isinstance(img, np.ndarray) else img
    engine = _get_engine()
    result, _ = engine(arr)
    out: list[tuple[str, tuple[int, int, int, int]]] = []
    if not result:
        return out
    for item in result:
        box, text = item[0], item[1]
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        out.append((text, (int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys)))))
    return out


_ENGINE = None


def _get_engine():
    global _ENGINE
    if _ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR

        _ENGINE = RapidOCR()
    return _ENGINE


def detect_message_area(win: Rect) -> Rect:
    """估算消息显示区域（右侧聊天区）。"""
    left = win.left + int(win.width * (0.30 + SIDEBAR_RATIO))
    return Rect(left, win.top + int(win.height * 0.14), win.right - int(win.width * 0.02),
                win.bottom - int(win.height * 0.18))


def detect_session_list(win: Rect) -> Rect:
    left = win.left + int(win.width * SIDEBAR_RATIO)
    return Rect(left, win.top + int(win.height * LIST_TOP_RATIO),
                win.left + int(win.width * 0.32), win.bottom - int(win.height * 0.10))
