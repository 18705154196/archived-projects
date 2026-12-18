# -*- coding: utf-8 -*-
"""tests/test_tamper.py —— 必测清单 4：**篡改检测（强制）**。

这是唯一能证明「三次 sha256」不是装饰的测试。

两组用例：
1. ``place()`` 返回前把落盘副本改 1 字节（保持大小）→ 落盘校验必须发现
   → ``E_TAMPERED`` + 任务 ``failed``；
2. 解压动作“碰了”落盘副本（monkeypatch ``Archiver.extract`` 在成功返回前改 1 字节）
   → 解压后回读校验必须发现 → ``E_TAMPERED`` + 任务 ``failed`` + **temp 保留**（供取证）。

两组都断言：**源包 sha256 一字未变**、篡改确实发生过（否则测试自身失效）。

直接运行：``python tests/test_tamper.py``
"""

from __future__ import annotations

import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_util import (  # noqa: E402
    QACase, corrupt_one_byte, jpeg_bytes, sha256_file, walk_files, zip_bytes,
)

from core import archiver as archiver_mod  # noqa: E402
from core import common, pipeline, placer as placer_mod  # noqa: E402

_HEX8 = re.compile(r"^[0-9a-f]{8}$")


def _temp_dirs(work_dir: str, task_id: int) -> list:
    root = os.path.join(work_dir, "temp", str(task_id))
    if not os.path.isdir(common.lp(root)):
        return []
    return [os.path.join(root, n) for n in os.listdir(common.lp(root))
            if os.path.isdir(common.lp(os.path.join(root, n))) and _HEX8.match(n)]


class TestTamper(QACase):
    MODULE = "tamper"

    def _make_corpus(self) -> tuple:
        src = self.p("corpus")
        payload = {
            "photo.jpg": jpeg_bytes(300, 300, tag=b"\x01"),
            "note.txt": b"tamper-canary-body\n" * 40,
        }
        pack = self.write(os.path.join(src, "pack.zip"), zip_bytes(payload))
        sha0 = sha256_file(pack)
        self.require(sha0, "前置条件：源包可读", pack)
        self.require(zip_bytes(payload), "前置条件：样本可重复构造")
        return src, pack, sha0

    # -------------------------------------------------- 1) 落盘即篡改
    def test_place_corruption_detected(self) -> None:
        src, pack, sha0 = self._make_corpus()
        touched = []
        original = placer_mod.place

        def evil_place(*args, **kwargs):
            pr = original(*args, **kwargs)
            if pr.ok and pr.dst and kwargs.get("category") is common.Category.ARCHIVE:
                corrupt_one_byte(pr.dst)      # 保持大小，只改 1 字节
                touched.append(pr.dst)
            return pr

        placer_mod.place = evil_place
        try:
            cfg = self.cfg()
            with pipeline.Pipeline(cfg) as p:
                tid = p.create_task("run", [src], self.p("out"))
                p.scan(tid)
                p.run(tid, mode="copy")
                task = p.store.get_task(tid)
                rows = p.store.iter_files(tid)
                arch = [dict(r) for r in p.store.conn.execute(
                    "SELECT * FROM archives WHERE task_id=?", (tid,)).fetchall()]
        finally:
            placer_mod.place = original

        # 0) 测试自身有效性：patch 真的生效、篡改真的发生
        self.assertTrue(touched, "monkeypatch 未生效（没有落盘副本被篡改）——测试本身失效")
        self.assertNotEqual(sha256_file(touched[0]), sha0,
                            "篡改后副本 sha256 必须不同于源包，否则测试没造出篡改")

        # 1) 源包必须一字未变
        self.assertEqual(sha256_file(pack), sha0, "源包 sha256 必须保持原值（只读红线）")

        # 2) 必须报 E_TAMPERED、任务 failed
        self.assertEqual(len(rows), 1, f"应只 1 行账本，实际 {len(rows)}")
        row = rows[0]
        self.assertEqual(row["errcode"], common.E_TAMPERED,
                         f"落盘校验必须报 E_TAMPERED，实际={row['errcode']} ({row.get('reason')})")
        self.assertEqual(row["state"], "failed",
                         f"篡改行应为 failed，实际={row['state']}")
        self.assertEqual(task["state"], "failed",
                         f"篡改必须让任务 failed，实际={task['state']}")
        self.assertEqual([a["status"] for a in arch], ["tampered"],
                         f"archives.status 应为 tampered，实际={arch}")
        manifest = os.path.join(self.p("out"), "manifest.jsonl")
        self.require(os.path.isfile(manifest), "前置条件：manifest 应已写出", manifest)
        with open(manifest, "r", encoding="utf-8") as fh:
            body = fh.read()
        self.assertIn(common.E_TAMPERED, body, "manifest 必须留痕 E_TAMPERED")

    # -------------------------------------------------- 2) 解压后回读篡改 → temp 保留
    def test_post_extract_corruption_keeps_temp(self) -> None:
        src, pack, sha0 = self._make_corpus()
        touched = []
        original = archiver_mod.Archiver.extract

        def evil_extract(self, path, dest, **kwargs):
            er = original(self, path, dest, **kwargs)
            if er.ok:
                # path 就是 pipeline 落盘的那份副本；模拟“解压动作碰了原包”
                corrupt_one_byte(path)
                touched.append(path)
            return er

        archiver_mod.Archiver.extract = evil_extract
        try:
            cfg = self.cfg(archive__extract=True)   # 要真的解压才能模拟「解压后篡改」
            with pipeline.Pipeline(cfg) as p:
                tid = p.create_task("run", [src], self.p("out"))
                p.scan(tid)
                p.run(tid, mode="copy")
                task = p.store.get_task(tid)
                rows = p.store.iter_files(tid)
                temps = _temp_dirs(self.p("work"), tid)
                temp_files = [f for d in temps for f in walk_files(d)]
        finally:
            archiver_mod.Archiver.extract = original

        self.assertTrue(touched, "monkeypatch 未生效——测试本身失效")
        self.assertNotEqual(sha256_file(touched[0]), sha0,
                            "篡改后副本 sha256 必须不同于源包，否则测试没造出篡改")
        self.assertEqual(sha256_file(pack), sha0, "源包 sha256 必须保持原值（只读红线）")

        row = rows[0]
        self.assertEqual(row["errcode"], common.E_TAMPERED,
                         f"解压后回读校验必须报 E_TAMPERED，实际={row['errcode']} "
                         f"({row.get('reason')})")
        self.assertEqual(task["state"], "failed", f"任务应 failed，实际={task['state']}")
        self.assertTrue(any("解压后" in str(r.get("reason") or "") for r in rows),
                        f"reason 应指明是解压后回读校验，实际={[r.get('reason') for r in rows]}")

        # 取证要求：temp 必须还在（不能一边报篡改一边清理现场）
        self.assertTrue(temps, f"篡改后必须保留 temp 供取证，实际 temp 目录={temps}")
        self.assertTrue(temp_files, f"保留的 temp 里应有解压产物，实际={temps}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
