# -*- coding: utf-8 -*-
"""PyInstaller 入口。"""
import os
import sys


def _setup():
    if getattr(sys, "frozen", False):
        base = sys._MEIPASS
        if base not in sys.path:
            sys.path.insert(0, base)


if __name__ == "__main__":
    _setup()
    from dedupe2.__main__ import main
    sys.exit(main() or 0)
