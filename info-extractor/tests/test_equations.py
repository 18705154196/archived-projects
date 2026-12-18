# -*- coding: utf-8 -*-
"""tests/test_equations.py —— 必测清单 6：等式闭合与「不可格式化」。

构造三类“未完成”一起跑：
1. 权限拒绝文件（Windows 独占句柄，**真 PermissionError**，非 monkeypatch）
2. 嵌套超过 depth 的压缩包（``E_DEPTH``）
3. 无 key 的微信 V2 ``.dat``（``E_NO_KEY`` → ``加密待解/``）

断言：
* 报告结论必须「不可格式化」，且 ``closed=True``（不是靠“没扫到”蒙混）
* 四清单（未归类/失败/跳过/加密待解）都在报告里出现
* 每一类都能追到 ``reason``；``E_NO_KEY`` 不计入「未处理」（Q4/§5.3 口径）
* 无 key 的 ``.dat`` **不得**出现在 ``_failed/``

直接运行：``python tests/test_equations.py``
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_util import (  # noqa: E402
    QACase, count_files, find_named, jpeg_bytes, lock_file, unlock_file,
    v2_dat, zip_bytes,
)

from core import common, pipeline, report  # noqa: E402


class TestEquations(QACase):
    MODULE = "equations"

    def test_four_lists_and_cannot_format(self) -> None:
        src = self.p("corpus")
        os.makedirs(src, exist_ok=True)

        # 1) 权限拒绝文件：以独占句柄锁住，任何人 open 都会 PermissionError
        locked = self.write(os.path.join(src, "locked.jpg"),
                            jpeg_bytes(300, 300, tag=b"\x09"))
        handle = lock_file(locked)
        self._handles.append(handle)
        try:
            open(locked, "rb")
            self.fail("前置条件不成立：独占锁未生效（open 竟然成功），无法构造 E_PERM")
        except PermissionError:
            pass

        # 2) 超过 depth 的嵌套包（root → d1 → d2 → d3 → d4）
        d4 = zip_bytes({"deep.txt": b"level-4"})
        d3 = zip_bytes({"d4.zip": d4})
        d2 = zip_bytes({"d3.zip": d3})
        d1 = zip_bytes({"d2.zip": d2})
        self.write(os.path.join(src, "root.zip"), zip_bytes({"d1.zip": d1}))

        # 3) 无 key 的 V2 .dat
        self.write(os.path.join(src, "wx_pic.dat"), v2_dat(jpeg_bytes(100, 120), bytes(range(16))))

        cfg = self.cfg(archive__extract=True, app__max_depth=3)     # 不配 wechat key
        out = self.p("out")
        with pipeline.Pipeline(cfg) as p:
            tid = p.create_task("run", [src], out)
            p.scan(tid)
            p.run(tid, mode="copy")
            eq = p.store.verify_equations(tid)
            rows = p.store.iter_files(tid)
            res = report.build_report(tid, st=p.store, cfg=cfg)
        unlock_file(handle)
        self._handles.remove(handle)

        # ---- 前置条件自检（证明三类确实都造出来了）
        self.require(any(r["errcode"] == common.E_PERM for r in rows),
                     "前置条件：应有一行 E_PERM", str([(r["errcode"], r["rel_path"]) for r in rows]))
        self.require(any(r["errcode"] == common.E_DEPTH for r in rows),
                     "前置条件：应有一行 E_DEPTH")
        self.require(any(r["errcode"] == common.E_NO_KEY for r in rows),
                     "前置条件：应有一行 E_NO_KEY")

        # ---- 等式与结论
        self.assertTrue(eq["closed"], f"等式应闭合（每条都有终态），实际={eq['by_state']}")
        self.assertFalse(res["can_format"],
                         f"存在失败/跳过/加密待解时**必须**不可格式化，实际={res['conclusion']}")
        self.assertEqual(res["conclusion"], "不可格式化", "报告结论文字应为「不可格式化」")

        by = eq["by_state"]
        self.assertGreaterEqual(by.get("failed", 0), 1, f"应有失败项，实际={by}")
        self.assertGreaterEqual(by.get("skipped", 0), 1, f"应有跳过项，实际={by}")
        self.assertGreaterEqual(by.get("enc_pending", 0), 1, f"应有加密待解项，实际={by}")

        codes = eq["unhandled_by_code"]
        self.assertIn(common.E_PERM, codes, f"E_PERM 应计入未处理，实际={codes}")
        self.assertIn(common.E_DEPTH, codes, f"E_DEPTH 应计入未处理，实际={codes}")
        self.assertNotIn(common.E_NO_KEY, codes,
                         f"E_NO_KEY 属「等人给 key」，不得计入未处理，实际={codes}")

        # ---- 四清单齐备 + 每行可追溯
        with open(res["html"], "r", encoding="utf-8") as fh:
            html = fh.read()
        for label in ("未归类", "失败", "跳过", "加密待解"):
            self.assertIn(label, html, f"报告必须包含「{label}」清单")

        for state in ("failed", "skipped", "enc_pending"):
            group = [r for r in rows if r["state"] == state]
            self.assertTrue(group, f"{state} 组不应为空")
            for row in group:
                self.assertTrue(str(row.get("reason") or "").strip(),
                                f"{state} 的每一行都必须有 reason，问题行={row}")

        depth_rows = [r for r in rows if r["errcode"] == common.E_DEPTH]
        self.assertTrue(any("depth" in str(r.get("reason") or "") for r in depth_rows),
                        f"深度跳过的 reason 应可追溯，实际={[r.get('reason') for r in depth_rows]}")

        # ---- 无 key 的 dat 必须落 加密待解/，不得进 _failed/
        self.assertTrue(find_named(os.path.join(out, "加密待解"), "wx_pic.dat"),
                        "无 key 的 .dat 应原样归档到 加密待解/")
        failed_dat = [n for n in find_named(os.path.join(out, "_failed"), "wx_pic.dat")]
        self.assertEqual(failed_dat, [], f"无 key 的 .dat 绝不能进 _failed/，实际={failed_dat}")

        # ---- 报告必须解释为什么不可格式化
        reasons = " ".join(res["reasons"])
        self.assertIn("未处理错误", reasons, f"报告应指出未处理错误，实际={res['reasons']}")
        self.assertIn("加密待解", reasons, f"报告应指出加密待解，实际={res['reasons']}")
        self.assertTrue(os.path.isfile(res["csv"]), "CSV 必须生成")

    def test_clean_corpus_can_format(self) -> None:
        """反向对照：全绿语料必须给出「可以格式化」，否则结论就是恒定 False 的摆设。"""
        src = self.p("clean")
        self.write(os.path.join(src, "pic.jpg"), jpeg_bytes(300, 300, tag=b"\x02"))
        self.write(os.path.join(src, "note.txt"), b"plain notes\n")

        cfg = self.cfg()
        out = self.p("out")
        with pipeline.Pipeline(cfg) as p:
            tid = p.create_task("run", [src], out)
            p.scan(tid)
            p.run(tid, mode="copy")
            res = report.build_report(tid, st=p.store, cfg=cfg)

        self.assertEqual(count_files(out) > 0, True, "前置条件：应有产物")
        self.assertTrue(res["can_format"],
                        f"无失败/无待解的语料应可格式化，实际={res['conclusion']} "
                        f"reasons={res['reasons']}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
