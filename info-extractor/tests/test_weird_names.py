# -*- coding: utf-8 -*-
"""v2.17：文件名结尾带「点」或「空格」时，提取必须照样成功。

线上实况（K 盘 ``2026-04 - 副本(1)``）：
    Ori\\5a15bb83abb0162fe7d744a1c579b8fa.        ← 结尾一个点
    Thumb\\5a15bb83abb0162fe7d744a1c579b8fa_0.   ← 结尾一个点

旧版本两个都 failed「源文件不可读:FileNotFoundError」，根因是
``os.path.abspath()`` 内部走 ``GetFullPathNameW``，把结尾的点/空格规范掉了，
于是程序拿着 ``名字`` 去找 ``名字.``，永远找不到。
连带的后果：资源管理器删这种目录也会中断，用户删不掉整个文件夹。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import common, pipeline as pl  # noqa: E402
from core import scanner  # noqa: E402
from vendor import delutil  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 4000 + b"\xff\xd9"


def make_file(dir_abs: str, name: str, data: bytes = JPEG) -> str:
    """造一个名字不规范的源文件（必须用 \\\\?\\ 前缀，否则 Win32 层建不出来）。"""
    full = os.path.join(dir_abs, name)
    with open(common.lp(full), "wb") as f:
        f.write(data)
    return full


class AbsKeepTest(unittest.TestCase):
    def test_keeps_trailing_dot(self) -> None:
        self.assertEqual(common.abs_keep(r"K:\a\b."), r"K:\a\b.")
        self.assertTrue(common.lp(r"K:\a\b.").endswith(r"\b."))

    def test_keeps_trailing_space(self) -> None:
        self.assertTrue(common.abs_keep("K:\\a\\b ").endswith("b "))

    def test_still_normalizes_dotdot_and_slash(self) -> None:
        self.assertEqual(common.abs_keep(r"K:\a\..\b"), r"K:\b")
        self.assertEqual(common.abs_keep("K:/a/b"), r"K:\a\b")

    def test_lp_is_prefix_and_roundtrip(self) -> None:
        p = common.lp(r"K:\a\b.")
        self.assertTrue(p.startswith("\\\\?\\"))
        self.assertEqual(common.unlp(p), r"K:\a\b.")


class SafeNameTest(unittest.TestCase):
    def test_strips_trailing_dot_and_space(self) -> None:
        self.assertEqual(common.safe_name("abc."), "abc")
        self.assertEqual(common.safe_name("abc "), "abc")
        self.assertEqual(common.safe_name("abc. . "), "abc")

    def test_illegal_chars_and_reserved(self) -> None:
        self.assertEqual(common.safe_name('a<b>c.jpg'), "a_b_c.jpg")
        self.assertNotEqual(common.safe_name("CON").lower(), "con")


class RelOfTest(unittest.TestCase):
    def test_keeps_name_with_trailing_dot(self) -> None:
        root = r"K:\h\x"
        self.assertEqual(scanner.rel_of(root + r"\Ori\abc.", root), r"Ori\abc.")

    def test_falls_back_on_other_root(self) -> None:
        self.assertEqual(scanner.rel_of(r"K:\o\a\b.txt", r"K:\o"), r"a\b.txt")

    def test_similar_name_prefix_not_mistaken(self) -> None:
        # K:\h 不能把 K:\h2\a.txt 当成 own 的子路径
        self.assertEqual(scanner.rel_of(r"K:\h2\a.txt", r"K:\h"), r"..\h2\a.txt")

    def test_root_with_trailing_sep_and_case(self) -> None:
        self.assertEqual(scanner.rel_of(r"K:\H\X\a.jpg", "k:\\h\\x\\"), r"a.jpg")


class EndToEndTest(unittest.TestCase):
    def test_weird_names_are_placed(self) -> None:
        root = tempfile.mkdtemp(prefix="wn_")
        try:
            src = os.path.join(root, "src")
            os.makedirs(src)
            names = ["正常.jpg", "结尾有点.", "结尾有空格 ."]
            for i, n in enumerate(names):
                make_file(src, n, JPEG + bytes([i]))
            cfg = common.load_config()
            cfg["app"]["work_dir"] = os.path.join(root, "work")
            cfg["app"]["data_dir"] = os.path.join(root, "data")
            cfg["select"]["min_size_kb"] = 0
            cfg["select"]["skip_categories"] = []
            out = os.path.join(root, "out")
            with pl.Pipeline(cfg) as p:
                tid = p.create_task("run", [src], out)
                p.scan(tid)
                p.run(tid)
                rows = p.store.find_files(tid, "", states=("placed", "failed", "skipped"), limit=50)
                eq = p.store.verify_equations(tid)
            failed = [r for r in rows if r["state"] != "placed"]
            self.assertEqual(failed, [], "仍有文件没落盘：%r" % ([dict(r) for r in failed],))
            self.assertTrue(eq["closed"], eq)

            landed = []
            for dp, dns, fns in os.walk(out):
                if os.path.basename(dp) == "report":
                    continue
                for f in fns:
                    if f == "manifest.jsonl":
                        continue
                    landed.append(f)
            self.assertEqual(len(landed), 3, landed)
            for f in landed:
                self.assertFalse(f.endswith((".", " ")), "落盘名不该以点/空格结尾：%r" % f)

            # 内容必须一字不差：按 size 集合比对（排除清单文件）
            src_sizes = sorted(os.path.getsize(common.lp(os.path.join(src, n))) for n in names)
            dst_sizes = sorted(
                os.path.getsize(common.lp(os.path.join(dp, f)))
                for dp, dns, fs in os.walk(out) if os.path.basename(dp) != "report"
                for f in fs if f != "manifest.jsonl"
            )
            self.assertEqual(src_sizes, dst_sizes)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_delete_dotted_source(self) -> None:
        root = tempfile.mkdtemp(prefix="wn2_")
        try:
            f = make_file(root, "待删.")
            self.assertTrue(os.path.exists(common.lp(f)))
            self.assertTrue(delutil.rm_file(f), "带结尾点的源文件删不掉")
            self.assertFalse(os.path.exists(common.lp(f)))
        finally:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
