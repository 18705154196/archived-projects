# -*- coding: utf-8 -*-
"""重建 展开转发并提链接.cmd：纯 ASCII / GBK 兼容 / CRLF / 无 BOM。

为什么单独写个脚本：直接用 shell heredoc 塞反斜杠会被层层转义改坏
（实测 `D:\\media-extract` 被写成了 `D://media-extract`、`\\r\\n` 变成字面 `/r/n`），
所以把内容放在 .py 里，由 Python 按自身转义规则生成字节。
"""
import os

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NAME = "展开转发并提链接.cmd"

LINES = [
    "@echo off",
    'cd /d "%~dp0"',
    "echo ============================================================",
    "echo   Expand forwarded chats -^> threads .txt   (new QQ / QQNT)",
    "echo ============================================================",
    "echo.",
    "echo   Requires: QQ visible, started with the accessibility flag.",
    "echo   It switches sessions, opens history cards (up to 3 levels),",
    "echo   reads message text, closes every window after writing.",
    "echo.",
    "echo   Step 2 runs by itself when thread_expand finishes:",
    "echo   the txt files are merged into the link library.",
    "echo.",
    "pause >nul",
    'call "%~dp0_python.cmd" thread_expand.py --all --commit --i-allow-ui-clicks --max-chats 12 --max-cards 3',
    "if errorlevel 1 goto :PIPE_SKIP",
    'set "MPY=D:\\media-extract\\python\\python.exe"',
    'if not exist "%MPY%" goto :PIPE_SKIP',
    'if not exist "D:\\media-extract\\tools\\qq_links_pipeline.py" goto :PIPE_SKIP',
    "echo.",
    "echo   [2/2] merging threads\\*.txt into the link library ...",
    '"%MPY%" -u "D:\\media-extract\\tools\\qq_links_pipeline.py" --txt-dir "%~dp0threads"',
    "if errorlevel 1 echo   [warn] link pipeline failed, the txt files are kept",
    ":PIPE_SKIP",
    "pause",
]


def main():
    body = "\r\n".join(LINES) + "\r\n"
    raw = body.encode("ascii")
    assert not raw.startswith(b"\xef\xbb\xbf"), "no BOM"
    assert b"chcp 65001" not in raw.lower(), "no chcp"
    assert raw.count(b"\r\n") == len(LINES), "every line must end with CRLF"
    assert raw.count(b"\n") == len(LINES), "no bare LF"
    p = os.path.join(BASE, NAME)
    if os.path.exists(p):
        backup = p + ".bak"
        with open(backup, "wb") as f:
            f.write(open(p, "rb").read())
        print("[备份]", backup)
    with open(p, "wb") as f:
        f.write(raw)
    print("[写入]", p, len(raw), "字节 ·", len(LINES), "行 · 全 CRLF · 纯 ASCII")


if __name__ == "__main__":
    main()
