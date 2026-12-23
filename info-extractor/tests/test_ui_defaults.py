# -*- coding: utf-8 -*-
"""v2.16：界面「展开压缩包」勾选状态必须与 config.yaml 的 archive.extract 一致。

历史缺陷：页面把 checkbox 写死 ``checked``，而 config.yaml 是 ``extract: false``，
界面一执行就用 overrides 把配置盖回 true —— 两处口径分叉，用户看到的和配置说的不是一回事。
"""
from __future__ import annotations

import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import webui  # noqa: E402
from core import common  # noqa: E402


class UiDefaultsTest(unittest.TestCase):
    def test_checkbox_follows_config(self) -> None:
        orig = common.load_config
        try:
            for val, want in ((False, False), (True, True)):
                common.load_config = lambda v=val: {"archive": {"extract": v}}  # type: ignore[assignment]
                page = webui._page_html()
                m = re.search(r'<input id="arc" type="checkbox"([^>]*)>', page)
                self.assertIsNotNone(m, "页面里找不到展开压缩包勾选框")
                self.assertEqual(" checked" in m.group(1), want, "extract=%r 时勾选状态不对" % val)
                self.assertNotIn("__ARCEXT__", page)
                self.assertNotIn("__VER__", page)
        finally:
            common.load_config = orig  # type: ignore[assignment]

    def test_no_hardcoded_checked_in_source(self) -> None:
        with open(webui.__file__, encoding="utf-8") as f:
            src = f.read()
        self.assertIn("__ARCEXT__", src)
        self.assertIsNone(re.search(r'id="arc"[^>]*\schecked', src),
                          "勾选框又被写死 checked 了")

    def test_overrides_bool_and_string(self) -> None:
        cases = ((False, False), (True, True), ("false", False), ("0", False),
                 ("no", False), ("true", True), ("true ", True), (1, True), (0, False))
        for val, want in cases:
            cfg = webui._cfg_with({"archive_extract": val})
            self.assertEqual(bool(cfg["archive"]["extract"]), want, "overrides=%r" % (val,))

    def test_config_yaml_default_is_kept(self) -> None:
        cfg = common.load_config()
        self.assertFalse(cfg.get("archive", {}).get("extract", True),
                         "config.yaml 的 archive.extract 应为 false（只收原件）")

    def test_unchecked_really_does_not_expand(self) -> None:
        """整条链路：界面不勾 → overrides=False → 压缩包只收原件、不落内层碎片。"""
        import shutil
        import tempfile
        import zipfile

        from core import pipeline as pl

        root = tempfile.mkdtemp(prefix="nodep_")
        try:
            src = os.path.join(root, "src")
            os.makedirs(src)
            with zipfile.ZipFile(os.path.join(src, "包.zip"), "w") as z:
                z.writestr("里层照片.jpg", b"\xff\xd8\xff\xe0" + b"0" * 5000)
                z.writestr("里层说明.txt", "text")
            cfg = webui._cfg_with({"archive_extract": False})
            cfg["app"]["work_dir"] = os.path.join(root, "work")
            cfg["app"]["data_dir"] = os.path.join(root, "data")
            cfg["select"]["min_size_kb"] = 0
            cfg["select"]["skip_categories"] = []
            out = os.path.join(root, "out")
            with pl.Pipeline(cfg) as p:
                tid = p.create_task("run", [src], out)
                p.scan(tid)
                p.run(tid)
                eq = p.store.verify_equations(tid)
            landed = []
            for dp, _dns, fns in os.walk(out):
                for f in fns:
                    landed.append(os.path.relpath(os.path.join(dp, f), out))
            self.assertTrue(any(f.lower().endswith(".zip") for f in landed), landed)
            self.assertFalse(any(f.lower().endswith((".jpg", ".txt")) for f in landed),
                             "不勾「展开压缩包」却落出了内层文件：%r" % (landed,))
            self.assertTrue(eq["closed"], eq)
        finally:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
