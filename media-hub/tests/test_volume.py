# -*- coding: utf-8 -*-
"""tests/test_volume.py —— 必测清单 5：分卷上限与跨次续分。

覆盖：
* ``limits.image = 5`` + 12 个文件：任何 ``图片/00N`` ≤ 5
* 第二次执行（新任务、同一 out_root）**不回到 001**，而是接着装
* ``limits.video = 300`` + 301 个文件：``视频/002`` 恰 1 个
* 同任务重跑：``pending = 0``、文件数不增长

直接运行：``python tests/test_volume.py``
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_util import QACase, count_files, dir_names, jpeg_bytes, mp4_bytes  # noqa: E402

from core import common, pipeline  # noqa: E402


def _volume_counts(cat_dir: str) -> dict:
    """``{卷名: 文件数}``（只数三位数字卷目录里的常规文件）。"""
    out = {}
    for name in dir_names(cat_dir):
        full = os.path.join(cat_dir, name)
        if len(name) == 3 and name.isdigit() and os.path.isdir(common.lp(full)):
            out[name] = count_files(full)
    return out


class TestVolume(QACase):
    MODULE = "volume"

    def _mk_images(self, root: str, n: int, *, offset: int = 0) -> str:
        for i in range(n):
            idx = offset + i
            self.write(os.path.join(root, f"img_{idx:03d}.jpg"),
                       jpeg_bytes(300, 300, tag=b"\x00" + idx.to_bytes(4, "little")))
        return root

    def test_image_limit_and_second_run_continues(self) -> None:
        run1 = self.write  # noqa: F841 - 仅为可读性
        src1 = self._mk_images(self.p("corpus1"), 12, offset=0)
        src2 = self._mk_images(self.p("corpus2"), 12, offset=100)
        self.require(count_files(src1) == 12 and count_files(src2) == 12,
                     "前置条件：两批各 12 个文件")
        limit = 5
        cfg = self.cfg(limits__image=limit)
        out = self.p("out")

        with pipeline.Pipeline(cfg) as p:
            tid1 = p.create_task("run", [src1], out)
            p.scan(tid1)
            p.run(tid1, mode="copy")
            counts1 = _volume_counts(os.path.join(out, "图片"))
            vol1_files = set(os.listdir(common.lp(os.path.join(out, "图片", "001"))))

        self.assertEqual(sum(counts1.values()), 12,
                         f"第一轮应落 12 个，实际={counts1}")
        self.assertLessEqual(max(counts1.values()), limit,
                             f"任何卷都不得超过 {limit}，实际={counts1}")
        self.assertEqual(counts1.get("001"), limit,
                         f"001 应刚好装满 {limit}，实际={counts1}")
        self.assertIn("003", counts1,
                      f"12 个 / 每卷 {limit} 应产生 003 卷，实际={counts1}")

        with pipeline.Pipeline(cfg) as p:
            tid2 = p.create_task("run", [src2], out)
            p.scan(tid2)
            p.run(tid2, mode="copy")
            counts2 = _volume_counts(os.path.join(out, "图片"))
            vol1_after = set(os.listdir(common.lp(os.path.join(out, "图片", "001"))))
            sizes = {v: c for v, c in counts2.items()}

        self.assertLessEqual(max(sizes.values()), limit,
                             f"第二轮后任何卷仍不得超过 {limit}，实际={sizes}")
        self.assertEqual(sum(sizes.values()), 24, f"两轮合计应 24 个，实际={sizes}")
        self.assertEqual(vol1_after, vol1_files,
                         f"第二轮**不得写回 001**（001 内容必须逐字不变）\n"
                         f"  第一轮: {sorted(vol1_files)}\n  第二轮后: {sorted(vol1_after)}")
        self.assertIn("005", sizes,
                      f"第二轮应从 003 续装并产生 005，实际={sizes}")

    def test_same_task_rerun_is_idempotent(self) -> None:
        src = self._mk_images(self.p("corpus"), 12, offset=0)
        cfg = self.cfg(limits__image=5)
        out = self.p("out")
        with pipeline.Pipeline(cfg) as p:
            tid = p.create_task("run", [src], out)
            p.scan(tid)
            p.run(tid, mode="copy")
            before = count_files(out)
            counts_before = _volume_counts(os.path.join(out, "图片"))
            p.scan(tid)
            p.run(tid, mode="copy")          # 同任务重跑
            after = count_files(out)
            counts_after = _volume_counts(os.path.join(out, "图片"))
            pend = p.store.count_files(tid, "pending")

        self.assertEqual(pend, 0, f"同任务重跑后不应有 pending，实际 {pend} 条")
        self.assertEqual(after, before,
                         f"同任务重跑不得产生副本（{before} → {after}）")
        self.assertEqual(counts_after, counts_before,
                         f"分卷分布不应变化：{counts_before} → {counts_after}")

    def test_video_limit_301(self) -> None:
        src = self.p("corpus")
        n = 301
        for i in range(n):
            self.write(os.path.join(src, f"clip_{i:03d}.mp4"),
                       mp4_bytes(900, tag=b"\x00" + i.to_bytes(4, "little")))
        self.require(count_files(src) == n, f"前置条件：应造出 {n} 个视频")
        limit = 300
        cfg = self.cfg(limits__video=limit)
        out = self.p("out")

        with pipeline.Pipeline(cfg) as p:
            tid = p.create_task("run", [src], out)
            p.scan(tid)
            p.run(tid, mode="copy")
            counts = _volume_counts(os.path.join(out, "视频"))

        self.assertEqual(counts.get("001"), limit,
                         f"视频/001 应 {limit} 个，实际={counts}")
        self.assertEqual(counts.get("002"), n - limit,
                         f"视频/002 应恰 {n - limit} 个，实际={counts}")
        self.assertLessEqual(len(counts), 2,
                             f"301 个不应产生第 3 卷，实际={counts}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
