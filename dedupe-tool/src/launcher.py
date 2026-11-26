# -*- coding: utf-8 -*-
"""PyInstaller 打包入口脚本。

用这个文件而不是直接打包 __main__.py：直接打包包内模块会破坏相对导入
（`from dedupe import ...` 会失效），入口脚本负责补好 sys.path 再转发。
"""
import os
import sys

if getattr(sys, "frozen", False):
    BASE = os.path.dirname(sys.executable)
else:
    BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(BASE, "src")
if os.path.isdir(SRC) and SRC not in sys.path:
    sys.path.insert(0, SRC)

from dedupe.__main__ import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
