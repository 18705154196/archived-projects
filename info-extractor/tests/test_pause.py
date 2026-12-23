# -*- coding: utf-8 -*-
"""tests/test_pause.py —— v2.15 暂停/继续必须当场生效。

回归的是实测踩到的真问题：并行落盘区一次把几万条 submit 进池、之后没有任何检查点，
点「暂停」看着毫无反应（31509 条跑到一万多条还在涨），必须等整批跑完。

修法是在途窗口限制为 ``workers+4`` 条、完成一条补一条，暂停时立刻停止补新任务。
本用例断言三件事：
1. 暂停后**确实停在中途**（还剩 pending，不是跑完了才停）；
2. 任务状态被标成 paused；
3. 点「继续」能把剩下的一次跑完，等式闭合、无未处理。

直接运行：``python tests/test_pause.py``
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core import common, pipeline  # noqa: E402

_N = 1200


class PauseResume(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="mhpause_")
        self.src = os.path.join(self.root, "src")
        os.makedirs(self.src)
        head = b"\xff\xd8\xff\xe0JFIF\x00"
        for i in range(_N):
            # 每个文件内容不同，避免被判重复（去重命中会让用例失去意义）
            body = ("%06d" % i).encode() * 3000
            with open(os.path.join(self.src, "p%04d.jpg" % i), "wb") as fh:
                fh.write(head + body + b"\xff\xd9")
        self.out = os.path.join(self.root, "out")
        cfg = common.load_config()
        cfg.setdefault("app", {})
        cfg["app"]["work_dir"] = os.path.join(self.root, "work")
        cfg["app"]["data_dir"] = os.path.join(self.root, "data")
        cfg["app"]["out_dir"] = self.out
        cfg.setdefault("select", {})
        cfg["select"]["min_size_kb"] = 0
        cfg["select"]["skip_categories"] = []
        self.cfg = cfg

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_pause_then_resume(self):
        with pipeline.Pipeline(self.cfg) as p:
            tid = p.create_task("run", [self.src], self.out)
            p.scan(tid)
            box = {}
            th = threading.Thread(target=lambda: box.update(p.run(tid, workers=2, mode="copy")))
            th.start()
            time.sleep(0.35)
            p.pause()
            th.join(120)
            self.assertFalse(th.is_alive(), "暂停后 run 没有在合理时间内返回")

            self.assertTrue(box.get("paused"), "任务应被标记为暂停")
            st = p.store.verify_equations(tid)
            pending = st["by_state"].get("pending", 0)
            self.assertGreater(pending, 0, "暂停后应还剩 pending —— 否则说明根本没停下来")

            p.resume()
            p.run(tid, workers=2, mode="copy")
            st2 = p.store.verify_equations(tid)
            self.assertEqual(st2["by_state"].get("pending", 0), 0, "继续后不应再有 pending")
            self.assertTrue(st2["closed"], "继续跑完应等式闭合")
            self.assertEqual(st2["unhandled"], 0, "不应有未处理错误")
            self.assertEqual(st2["by_state"].get("placed", 0) + st2["by_state"].get("dup_merged", 0), _N)


if __name__ == "__main__":
    unittest.main(verbosity=2)
