# -*- coding: utf-8 -*-
"""tests/test_incomplete.py —— v2.15 未完成下载的续传临时文件不提取。

真实场景（K:\\h）：一个下载目录里躺着 `X.rar.xltd`（6.4GB）、`Y.mp4.bt.xltd`（6.8GB）
这类迅雷/BT 半成品，被当成「压缩包」「视频」统计进去，88GB 里 55GB 是它们。
拷到别处既打不开也无法续传，搬过去纯浪费。

直接运行：``python tests/test_incomplete.py``
"""

from __future__ import annotations

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core import pipeline  # noqa: E402


class IncompletePattern(unittest.TestCase):
    def test_xunlei(self):
        for n in ("Vici.rar.xltd", "210.rar.XLTD", "FC2-PPV-3197356.mp4.bt.xltd"):
            self.assertTrue(pipeline._INCOMPLETE_RE.search(n), n)

    def test_xunlei_cfg(self):
        for n in ("Vici.rar.xltd.cfg", "0528.rar.xltd.cfg"):
            self.assertTrue(pipeline._INCOMPLETE_RE.search(n), n)

    def test_other_downloaders(self):
        for n in ("movie.mkv.!ut", "big.iso.part", "big.iso.part07",
                  "setup.exe.crdownload", "x.bin.aria2", "y.bc!", "z.td"):
            self.assertTrue(pipeline._INCOMPLETE_RE.search(n), n)

    def test_finished_files_not_matched(self):
        # 已经下完的真文件、以及只是名字里带 part 的正常文件，都不能误伤
        for n in ("Vici.rar", "movie.mp4", "报告.docx", "partlist.txt",
                  "spare_parts.xlsx", "deep.part.of.me.jpg", "a.zip"):
            self.assertFalse(pipeline._INCOMPLETE_RE.search(n), n)

    def test_not_matched_by_extension_alone(self):
        # .cfg 单独不算未完成（App 配置走别的规则），只有 .xltd.cfg 才算
        self.assertFalse(pipeline._INCOMPLETE_RE.search("Bulging.rar.cfg"))
        self.assertTrue(pipeline._INCOMPLETE_RE.search("Bulging.rar.xltd.cfg"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
