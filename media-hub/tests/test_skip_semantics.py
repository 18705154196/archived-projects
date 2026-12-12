# -*- coding: utf-8 -*-
"""tests/test_skip_semantics.py —— 钉死「缺真实语料 → 诚实 SKIP」语义。

背景：真实语料（身份证/账号密码/微信 dat）按隐私红线不随离线包分发。
若干测试因此把「语料目录不存在」当硬前置而 FAIL，导致离线包开箱自检非零退出。
现已改为：缺语料 → skipTest/SKIP（不计 PASS 也不计 FAIL）；有语料 → 原验证照常执行。

本用例用 AST 静态校验守卫结构，避免依赖本机是否恰好放有语料：
1. 守卫条件必须是「目录不存在」；
2. 守卫体内必须调用 skip；
3. 守卫体内不得用 require/断言把缺语料判成失败；
4. 守卫必须位于函数体前部（在真实校验之前）。

直接运行：``python tests/test_skip_semantics.py``
"""

from __future__ import annotations

import ast
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests"))

from qa_util import QACase  # noqa: E402


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _func_ast(relpath: str, cls: str, func: str):
    path = os.path.join(ROOT, relpath)
    tree = ast.parse(_read(path), filename=path)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == cls:
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name == func:
                    return sub
    raise AssertionError(f"未找到函数 {relpath}::{cls}::{func}")


def _selftest_e2e_body() -> str:
    """取 selftest.py::test_e2e 的源码文本（它是独立函数，不在类里）。"""
    path = os.path.join(ROOT, "selftest.py")
    src = _read(path)
    tree = ast.parse(src, filename=path)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "test_e2e":
            return ast.get_source_segment(src, node) or ""
    raise AssertionError("未找到 selftest.py::test_e2e")


class TestSkipSemantics(QACase):
    MODULE = "skip_semantics"

    def test_selftest_e2e_missing_corpus_is_skip_not_fail(self) -> None:
        body = _selftest_e2e_body()
        self.assertIn("if not os.path.isdir(corp)", body,
                      "e2e 必须以「目录不存在」为守卫条件")
        self.assertIn("skip(", body, "e2e 缺语料必须调用 skip()")
        self.assertNotIn('check("e2e: 语料存在", False', body,
                         "e2e 缺语料不得再判 FAIL")

    def _assert_skip_guard(self, relpath: str, cls: str, func: str,
                           guard_name: str = "corp") -> None:
        fn = _func_ast(relpath, cls, func)
        # 找第一个 if 语句（守卫），必须在真实校验代码之前
        ifs = [n for n in fn.body if isinstance(n, ast.If)]
        self.assertTrue(ifs, f"{func} 缺少缺语料守卫 if")
        guard = ifs[0]
        cond = ast.dump(guard.test)
        # 条件形如 `not os.path.isdir(...)` → AST 里是 UnaryOp(Not(...))
        self.assertIn("UnaryOp", cond, "守卫条件必须是对 isdir 的否定（not）")
        self.assertIn("isdir", cond, "守卫条件应基于 os.path.isdir")
        # 守卫体内必须 skipTest，且不得 require
        body_dump = ast.dump(ast.Module(body=guard.body, type_ignores=[]))
        self.assertIn("skipTest", body_dump, f"{func} 缺语料必须 self.skipTest()")
        self.assertNotIn("require", body_dump, f"{func} 缺语料不得用 require 判失败")

    def test_typer_real_corpus_v2_skip_guard(self) -> None:
        self._assert_skip_guard("tests/test_typer.py", "TestTyper",
                                "test_dat_v2_header_from_real_corpus")

    def test_typer_real_corpus_kinds_skip_guard(self) -> None:
        self._assert_skip_guard("tests/test_typer.py", "TestTyper", "test_real_corpus_kinds",
                                "E2E")

    def test_wechat_25_samples_skip_guard(self) -> None:
        self._assert_skip_guard("tests/test_wechat.py", "TestWechatPipeline",
                                "test_real_25_samples_all_enc_pending")


if __name__ == "__main__":
    unittest.main(verbosity=2)
