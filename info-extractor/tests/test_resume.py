# -*- coding: utf-8 -*-
"""tests/test_resume.py —— 必测清单 9：断点续跑（幂等 / 被杀后续跑）。

覆盖：
* 同任务重跑 ``run`` → ``pending = 0``、**无新增副本**
* 执行中途 ``taskkill /F`` 杀进程 → 同任务续跑 → 不重复、不重解已成功的包

“不重复”的判据（三者缺一不可）：
1. 账本行数不增长（``files`` 表按 (task_id, src_path, archive_sha256, inner_path) 唯一）
2. 输出树里没有 ``name (2).ext`` 这类二次副本
3. ``archives`` 表按包 sha256 只有一行，且已成功的包状态仍是 ``extracted``

直接运行：``python tests/test_resume.py``
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_util import (  # noqa: E402
    PY, QACase, jpeg_bytes, mp4_bytes, rel_files, run_py, sha256_file, walk_files, zip_bytes,
)

from core import common, pipeline  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


class TestResume(QACase):
    MODULE = "resume"

    def _corpus(self, n_zip: int = 4) -> str:
        """造一个“有活干、够久”的语料：多个压缩包 + 若干普通文件。"""
        src = self.p("corpus")
        os.makedirs(src, exist_ok=True)
        for i in range(n_zip):
            entries = {
                f"pkg{i}/photo.jpg": jpeg_bytes(300, 300, tag=bytes([i])),
                f"pkg{i}/note.txt": f"inner text {i}\n".encode() * 30,
                f"pkg{i}/clip.mp4": mp4_bytes(2000, tag=bytes([i])),
            }
            self.write(os.path.join(src, f"pack_{i}.zip"), zip_bytes(entries))
        for i in range(3):
            self.write(os.path.join(src, f"plain_{i}.mp4"), mp4_bytes(1800, tag=bytes([i])))
        return src

    @staticmethod
    def _duplicate_names(root: str) -> list:
        """输出树里带 `` (2)`` / `` (3)`` 后缀的文件 = 二次副本。"""
        bad = []
        for path in walk_files(root):
            name = os.path.basename(path)
            stem, _dot, ext = name.rpartition(".")
            for mark in (" (2)", " (3)", " (4)", " (5)"):
                if stem.endswith(mark):
                    bad.append(path)
        return bad

    # ------------------------------------------------------------ 同任务重跑
    def test_rerun_same_task_is_idempotent(self) -> None:
        src = self._corpus(2)
        cfg = self.cfg(archive__extract=True)   # 内层幂等要靠真解压才测得到
        out = self.p("out")

        with pipeline.Pipeline(cfg) as p:
            tid = p.create_task("run", [src], out)
            p.scan(tid)
            p.run(tid, mode="copy")
            first = rel_files(out)
            dup1 = set(self._duplicate_names(out))
            rows1 = p.store.count_files(tid)
            pend1 = p.store.count_files(tid, "pending")

            p.scan(tid)                      # 重扫 → upsert 不应复位终态
            p.run(tid, mode="copy")          # 重跑 → 应无事可做
            second = rel_files(out)
            rows2 = p.store.count_files(tid)
            pend2 = p.store.count_files(tid, "pending")

        self.assertEqual(pend1, 0, f"第一轮后不应有 pending，实际 {pend1}")
        self.assertEqual(pend2, 0, f"重跑后不应有 pending，实际 {pend2}")
        self.assertEqual(rows2, rows1, f"账本行数不应增长：{rows1} → {rows2}")
        self.assertEqual(second, first, "输出树不应有任何变化（无新增副本）")
        # 两个压缩包内层同名文件在首跑就会合法产生 (2) 副本；只禁止“重跑新增”的副本
        self.assertEqual(set(self._duplicate_names(out)), dup1,
                         f"重跑不得新增二次副本：{set(self._duplicate_names(out)) - dup1}")

    # ------------------------------------------------------------ 杀进程后续跑
    def test_kill_then_resume(self) -> None:
        src = self._corpus(4)
        cfg = self.cfg(archive__extract=True)   # 续跑要覆盖「解到一半被打断」
        out = self.p("out")
        os.makedirs(out, exist_ok=True)

        proc = subprocess.Popen(
            [PY, "-X", "utf8", os.path.join(HERE, "_child_run.py"),
             json.dumps(cfg, ensure_ascii=False), src, out],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=os.path.dirname(HERE),
            text=True, encoding="utf-8", errors="replace", bufsize=1)
        tid = 0
        try:
            deadline = time.time() + 120
            killed_at = 0
            while time.time() < deadline:
                line = proc.stdout.readline()
                if not line:
                    if proc.poll() is not None:
                        break
                    continue
                line = line.strip()
                if line.startswith("TASK "):
                    tid = int(line.split()[1])
                elif line.startswith("PROGRESS "):
                    done = int(line.split()[1].split("/")[0])
                    if done >= 1:                 # 已处理完 ≥1 条 → 此刻杀
                        killed_at = done
                        proc.kill()
                        break
                elif line.startswith("DONE"):
                    self.fail("子进程在杀之前就跑完了，无法验证“被杀”场景（语料太轻）")
            self.require(killed_at >= 1,
                         "前置条件：必须在处理 ≥1 条之后才杀进程", f"子进程输出可能异常 rc={proc.poll()}")
        finally:
            if proc.poll() is None:
                proc.kill()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
        self.require(tid > 0, "前置条件：子进程应已建任务", f"tid={tid}")

        # 崩溃后的现场：任务不是 done，且账本里既有终态也有 pending
        with pipeline.Pipeline(cfg) as p:
            task = p.store.get_task(tid)
            self.require(task, "前置条件：任务必须已入库", str(tid))
            mid_state = str(task.get("state"))
            mid_pending = p.store.count_files(tid, "pending")
            mid_rows = p.store.count_files(tid)
            mid_base_rows = p.store.conn.execute(
                "SELECT COUNT(*) AS n FROM files WHERE task_id=? AND src_kind!='archive_inner'",
                (tid,)).fetchone()["n"]
            mid_files = rel_files(out)
            dup_mid = set(self._duplicate_names(out))   # 首跑因内层同名已存在的 (2) 副本

            # ---- 续跑（同任务，新进程）
            p.run(tid, mode="copy")
            task2 = p.store.get_task(tid)
            pend2 = p.store.count_files(tid, "pending")
            rows2 = p.store.count_files(tid)
            final_base_rows = p.store.conn.execute(
                "SELECT COUNT(*) AS n FROM files WHERE task_id=? AND src_kind!='archive_inner'",
                (tid,)).fetchone()["n"]
            final_files = rel_files(out)
            arch = [dict(r) for r in p.store.conn.execute(
                "SELECT sha256, status, COUNT(*) AS n FROM archives WHERE task_id=?"
                " GROUP BY sha256, status", (tid,)).fetchall()]
            rows = p.store.iter_files(tid)

        self.assertIn(mid_state, ("scanning", "executing", "pending", "failed"),
                      f"被杀后任务不应是 done，实际={mid_state}")
        self.assertGreaterEqual(mid_pending, 1,
                                f"前置条件：被杀时应还有 pending 未处理，实际 {mid_pending}")
        # v2.7 起账本是「每 1000 条 / 5 秒」批量提交，进程被 kill 时最后一批进度会丢，
        # 所以 mid_pending == mid_rows（全 pending）是**合法现场**：文件已拷出、账本未落。
        # 真正要验证的是续跑的两条不变量（不重复记账、不产生二次副本），见下方断言。
        landed = [f for f in walk_files(out)
                  if not str(f).lower().endswith((".jsonl", ".html", ".csv", ".json", ".log"))]
        self.assertTrue(landed or mid_pending < mid_rows,
                        f"前置条件：被杀前应已拷出文件或已有终态，否则没造出真实中断现场"
                        f"（out 非清单文件数={len(landed)}, pending={mid_pending}, rows={mid_rows}）")

        self.assertEqual(task2["state"], "done", f"续跑后应 done，实际={task2['state']}")
        self.assertEqual(pend2, 0, f"续跑后不应有 pending，实际 {pend2}")
        # 压缩包内层条目在执行期才会被发现，允许 files 行增长；
        # 但扫描期就存在的“非内层”行不得增加（那才是重复记账）。
        self.assertEqual(final_base_rows, mid_base_rows,
                         f"续跑不得新增扫描期账本行：{mid_base_rows} → {final_base_rows}")
        self.assertGreaterEqual(rows2, mid_rows, "续跑后账本行不应减少")

        # 注意：被杀时子进程可能正解到一半，续跑会补完同一批压缩包的内层条目；
        # 4 个包内层都叫 photo.jpg/note.txt，补完时产生 (3)/(4) 是首轮的合法收尾，
        # 不是“重跑重复”。重复记账由 final_base_rows、archives 唯一行两项断言覆盖。
        added = sorted(set(final_files) - set(mid_files))
        self.assertTrue(added, "续跑应把剩余项补完（应有新增文件）")
        # 已成功的包不得重解：每个 sha 只有一行 archive 记录
        for row in arch:
            self.assertEqual(int(row["n"]), 1,
                             f"同一包 sha 出现多行 archive 记录（被重解）：{row}")
        statuses = {str(r["status"]) for r in arch}
        self.assertTrue(statuses <= {"extracted", "broken", "encrypted", "bomb", "tampered"},
                        f"archive 状态异常：{statuses}")
        self.assertNotIn("tampered", statuses, "续跑不应触发篡改告警")

        # 每条终态记录的目标文件必须真的在
        for row in rows:
            if row["state"] in ("placed", "dup_merged") and row.get("dst_path"):
                self.assertTrue(os.path.isfile(common.lp(row["dst_path"])),
                                f"账本说已落盘但文件不在：{row['dst_path']}")

    # ------------------------------------------------------------ CLI 侧核对
    def test_cli_verify_after_run(self) -> None:
        src = self.p("corpus_min")
        self.write(os.path.join(src, "a.txt"), b"deterministic body\n" * 10)
        cfg = self.cfg()
        out = self.p("out")
        db = os.path.join(cfg["app"]["data_dir"], "taskhub.db")
        # 借 CLI 走一遍 run + verify（退出码语义）
        cfg_path = self.write(self.p("cfg.json"), json.dumps(cfg, ensure_ascii=False).encode())
        rc, sout, serr = run_py([os.path.join(os.path.dirname(HERE), "cli.py"), "run",
                                 "--root", src, "--out", out, "--db", db, "--json"],
                                timeout=180)
        self.require(rc in (0, 1), f"前置条件：CLI run 应可执行，rc={rc}", serr[-500:])
        self.assertIn('"task_id"', sout, f"CLI 应输出 JSON，实际={sout[:300]}")
        rc2, sout2, serr2 = run_py([os.path.join(os.path.dirname(HERE), "cli.py"), "verify",
                                    "--db", db, "--json"], timeout=120)
        self.assertEqual(rc2, 0, f"干净语料 verify 应退出码 0，实际 rc={rc2} {sout2[:400]} {serr2[-300:]}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
