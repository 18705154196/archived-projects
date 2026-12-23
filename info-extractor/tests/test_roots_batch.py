# -*- coding: utf-8 -*-
"""tests/test_roots_batch.py —— v2.14 来源目录批量录入。

覆盖：
* ``_split_pasted``：资源管理器「复制为路径」的两种形态（每行一个 / 一行并排几个）、
  中英文引号、换行、制表符、中英文分号混用
* ``_norm_roots``：去成对引号、去尾部斜杠、大小写去重、盘符不可被削成 ``C:``
* ``_ls_dirs``：空 path 返回盘符列表、不存在路径给 error、真实目录只列一层子目录
  并带子项数

直接运行：``python tests/test_roots_batch.py``
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import webui  # noqa: E402


class SplitPasted(unittest.TestCase):
    def test_lines(self):
        got = webui._split_pasted("C:\\a\\1\nC:\\a\\2\r\n\nC:\\a\\3")
        self.assertEqual(got, ["C:\\a\\1", "C:\\a\\2", "C:\\a\\3"])

    def test_quoted_same_line(self):
        # Win11 多选后“复制为路径”会把几个路径挤在一行
        got = webui._split_pasted('"C:\\a\\1" "C:\\a\\2"')
        self.assertEqual(got, ["C:\\a\\1", "C:\\a\\2"])

    def test_quoted_multiline(self):
        got = webui._split_pasted('"C:\\a\\1"\n"C:\\a\\2"')
        self.assertEqual(got, ["C:\\a\\1", "C:\\a\\2"])

    def test_cn_quotes(self):
        got = webui._split_pasted("\u201cC:\\a\\1\u201d \u201cC:\\a\\2\u201d")
        self.assertEqual(got, ["C:\\a\\1", "C:\\a\\2"])

    def test_tab_and_semicolon(self):
        got = webui._split_pasted("C:\\a\\1\tC:\\a\\2;C:\\a\\3\uff1bC:\\a\\4")
        self.assertEqual(got, ["C:\\a\\1", "C:\\a\\2", "C:\\a\\3", "C:\\a\\4"])

    def test_mixed_quoted_and_plain(self):
        got = webui._split_pasted('"C:\\a\\1"\nC:\\手输\\2')
        self.assertEqual(got, ["C:\\a\\1", "C:\\手输\\2"])

    def test_empty(self):
        self.assertEqual(webui._split_pasted(""), [])
        self.assertEqual(webui._split_pasted("  \n\t "), [])


class NormRoots(unittest.TestCase):
    def test_strip_quotes_and_slash(self):
        got = webui._norm_roots(['"C:\\a\\b"', "C:\\a\\b\\", " c:\\A\\B "])
        self.assertEqual(got, ["C:\\a\\b"])

    def test_drive_kept(self):
        # 不能把 C:\ 削成 C:
        self.assertEqual(webui._norm_roots(["C:\\", "D:\\"]), ["C:\\", "D:\\"])

    def test_order_kept(self):
        got = webui._norm_roots(["D:\\z", "C:\\a", "E:\\m"])
        self.assertEqual(got, ["D:\\z", "C:\\a", "E:\\m"])

    def test_skips_blank(self):
        self.assertEqual(webui._norm_roots(["", "  ", "C:\\x"]), ["C:\\x"])


class LsDirs(unittest.TestCase):
    def test_drives(self):
        r = webui._ls_dirs("")
        self.assertTrue(r.get("drives"))
        self.assertIsNone(r.get("error"))
        self.assertTrue(len(r["items"]) >= 1)
        self.assertRegex(r["items"][0]["name"], r"^[A-Za-z]:\\$")

    def test_missing(self):
        r = webui._ls_dirs("C:\\__绝不存在_9f3a__")
        self.assertTrue(r.get("error"))

    def test_file_not_dir(self):
        fd, path = tempfile.mkstemp(suffix=".txt")
        os.close(fd)
        try:
            r = webui._ls_dirs(path)
            self.assertTrue(r.get("error"))
        finally:
            os.remove(path)

    def test_real_dir(self):
        base = tempfile.mkdtemp()
        try:
            for n in ("2024-08", "2024-09", "2025-01"):
                os.makedirs(os.path.join(base, n))
                for i in range(3):
                    with open(os.path.join(base, n, "f%d.txt" % i), "w", encoding="utf-8") as fh:
                        fh.write("x")
            with open(os.path.join(base, "loose.txt"), "w", encoding="utf-8") as fh:
                fh.write("x")
            r = webui._ls_dirs(base)
            self.assertIsNone(r.get("error"))
            self.assertEqual(r["total"], 3)
            self.assertEqual(r["files"], 1)          # 同层散文件数单独给
            names = sorted(i["name"] for i in r["items"])
            self.assertEqual(names, ["2024-08", "2024-09", "2025-01"])
            self.assertTrue(all(i["n"] == 3 for i in r["items"]))
        finally:
            import shutil
            shutil.rmtree(base, ignore_errors=True)


class EndToEndParse(unittest.TestCase):
    def test_paste_then_norm(self):
        raw = ('"D:\\媒体\\2024-08" "D:\\媒体\\2024-09"\n'
               '"D:\\媒体\\2024-08\\"\nD:\\媒体\\2025-01')
        got = webui._norm_roots(webui._split_pasted(raw))
        self.assertEqual(got, ["D:\\媒体\\2024-08", "D:\\媒体\\2024-09", "D:\\媒体\\2025-01"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
