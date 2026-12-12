"""引导式浏览 + 实时归集。

由于 QQ 的防护模块会拦截一切合成输入（鼠标/键盘/消息/UIA 注入全部无效），
"完全无人值守点击"在客户端层面无法实现。本模块采用引导式方案：

1. 程序把 QQ 主窗口摆到屏幕固定位置
2. 在屏幕角落显示一个置顶小窗，提示「请在 QQ 中打开并浏览群 X」
3. 程序通过 OCR 检测当前打开的会话，自动完成打标
4. 用户滚动浏览历史（触发视频下载），程序后台每 N 秒扫描一次缓存，
   把新落地的视频实时归档
5. 用户浏览完按回车（或关闭提示窗）进入下一个群

人的参与被压缩到：切群 + 滚滚轮。其余全自动。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

from .collector import Collector
from .config import Config
from .ui import find_qq_windows, grab, move_on_screen, ocr_boxes
import numpy as np


# ---------------------------------------------------------------------------
def _current_chat_title(win) -> str | None:
    """OCR 识别当前打开的会话标题（聊天窗口顶部）。"""
    boxes = ocr_boxes(np.array(grab(win).convert("RGB")))
    # 聊天标题一般在窗口右上部（列表右侧）
    for text, (x1, y1, x2, y2) in boxes:
        # 粗略过滤：位置在右侧 1/3 区域、y 在顶部 25% 内
        cy = (y1 + y2) / 2
        cx = (x1 + x2) / 2
        if cx > win.width * 0.45 and cy < win.height * 0.18 and 2 <= len(text) <= 30:
            return text.strip()
    return None


def _find_chat_window():
    """找独立的聊天窗口（与主面板区分）。"""
    wins = find_qq_windows()
    chat = []
    for h, title, rect, vis in wins:
        if vis and title and title != "QQ":
            chat.append((h, title, rect))
    return chat


class _PromptWindow:
    """置顶提示小窗（tkinter，无外部依赖）。"""

    def __init__(self, text: str):
        import tkinter as tk

        self.root = tk.Tk()
        self.root.attributes("-topmost", True)
        self.root.geometry("+40+40")
        self.root.title("QQ 视频归集器")
        self.lbl = tk.Label(
            self.root, text=text, font=("Microsoft YaHei", 13),
            fg="#ffffff", bg="#1f6feb", padx=24, pady=16, justify="left",
        )
        self.lbl.pack()
        self.root.protocol("WM_DELETE_WINDOW", self._close)
        self.closed = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def update(self, text: str) -> None:
        try:
            self.lbl.config(text=text)
        except Exception:
            pass

    def _close(self):
        self.closed.set()
        try:
            self.root.destroy()
        except Exception:
            pass

    def _loop(self):
        try:
            self.root.mainloop()
        except Exception:
            pass

    def wait_closed(self, timeout: float | None = None) -> bool:
        return self.closed.wait(timeout)

    def close(self):
        self._close()
        self._thread.join(timeout=2)


# ---------------------------------------------------------------------------
def run_guided(
    cfg: Config,
    groups: list[str],
    poll_seconds: int = 15,
    watch_seconds: int | None = None,
) -> dict:
    """引导式归集主流程。

    对每个群：
      * 提示用户打开该群
      * OCR 检测到用户打开了该群 -> 打标
      * 持续扫描归集新视频，直到用户关闭提示窗 / 切到下一群
    """
    result: dict = {"per_group": {}, "total": 0, "notes": []}

    # 摆正 QQ 窗口
    wins = find_qq_windows()
    if wins:
        move_on_screen(wins[0][0], 220, 60, 1000, 800)

    col = Collector(cfg)
    prompt = _PromptWindow("准备开始…")

    try:
        for idx, g in enumerate(groups, 1):
            prompt.update(
                f"[{idx}/{len(groups)}] 请在 QQ 中打开群：\n\n《{g}》\n\n"
                f"打开后滚动浏览聊天记录（让视频下载），\n"
                f"本程序会自动归集新视频。\n\n"
                f"浏览完点右上角 × 进入下一个群。"
            )
            tagged = False
            collected_here = 0
            deadline = time.time() + (watch_seconds or 3600)

            while time.time() < deadline:
                # 检测当前会话标题
                wins = find_qq_windows()
                title = None
                if wins:
                    title = _current_chat_title(wins[0][2])
                if title and (g in title or title in g):
                    if not tagged:
                        col.set_group_window(g)
                        tagged = True
                        result["notes"].append(f"检测到已打开「{g}」，开始打标归集")
                        prompt.update(
                            f"[OK] 已识别《{g}》——请滚动浏览聊天记录\n\n"
                            f"（正在自动归集新视频…浏览完点 × 继续）"
                        )
                # 归集一轮
                stats = col.run_once(verbose=False)
                collected_here += stats.collected
                if tagged and stats.collected:
                    prompt.update(
                        f"[OK]《{g}》已归集 {collected_here} 个新视频\n\n"
                        f"继续浏览，或点 × 进入下一个群。"
                    )
                # 用户关闭窗口 -> 下一群
                if prompt.closed.is_set():
                    break
                time.sleep(poll_seconds)

            result["per_group"][g] = collected_here
            result["total"] += collected_here
            prompt.closed.clear()

            if not tagged:
                result["notes"].append(f"[!] 未检测到打开「{g}」，跳过")
    finally:
        prompt.close()
        col.index.close()

    return result
