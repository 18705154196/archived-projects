# -*- coding: utf-8 -*-
"""tests/_child_run.py —— 断点续跑测试用的子进程（非测试文件）。

用法：``python tests/_child_run.py <cfg_json> <src_root> <out_root>``

行为：建任务 → 扫描 → 逐条执行；每处理完一条打印 ``PROGRESS n/total``，
父进程据此在“跑到一半”时 ``taskkill /F /PID`` 模拟进程被杀。
"""

from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core import pipeline  # noqa: E402


def main(argv: list) -> int:
    if len(argv) < 4:
        print("usage: _child_run.py <cfg_json> <src_root> <out_root>", flush=True)
        return 2
    cfg = json.loads(argv[1])
    src, out = argv[2], argv[3]
    p = pipeline.Pipeline(cfg)
    try:
        tid = p.create_task("run", [src], out)
        p.scan(tid)
        print(f"TASK {tid}", flush=True)

        def cb(info: dict) -> None:
            if info.get("phase") == "run":
                print(f"PROGRESS {info.get('processed')}/{info.get('total')}", flush=True)

        counters = p.run(tid, mode="copy", progress_cb=cb)
        print(f"DONE {json.dumps(counters, ensure_ascii=False)}", flush=True)
    finally:
        p.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
