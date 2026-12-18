# -*- coding: utf-8 -*-
"""launcher.py —— 打包成 exe 后的唯一入口。

做了什么：
1. 把工作目录切到 **exe 所在目录**（``config.yaml`` / ``bin`` / ``out`` / ``data`` 都在那儿）；
2. 起本地 Web 界面（只绑 127.0.0.1）并自动打开浏览器；
3. 控制台保留，方便看日志和「按 Ctrl+C 退出」。

命令行可选参数原样透传给 ``webui``：``--port 8765`` / ``--no-open`` 等。
"""

from __future__ import annotations

import os
import sys

#: 第一个参数是这些词时，走命令行模式而不是开网页界面（方便自检/排障）
CLI_CMDS = {"scan", "dry-run", "run", "verify", "decrypt", "creds", "chat", "report",
            "ocr-check", "fix-ts", "voice-fix", "content-scan"}


def main() -> int:
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
        os.chdir(base)
        if base not in sys.path:
            sys.path.insert(0, base)
    if len(sys.argv) > 1 and sys.argv[1] in CLI_CMDS:
        # 打包成 windowed exe 后没有控制台，把输出落到 logs\cli-out.txt 便于查看
        import cli
        logs = os.path.join(os.getcwd(), "logs")
        try:
            os.makedirs(logs, exist_ok=True)
            fh = open(os.path.join(logs, "cli-out.txt"), "w", encoding="utf-8")
        except OSError:
            fh = None
        old = sys.stdout
        if fh:
            sys.stdout = fh
        try:
            rc = cli.main(sys.argv[1:])
        finally:
            sys.stdout = old
            if fh:
                fh.close()
        return int(rc or 0)
    import webui

    argv = [a for a in sys.argv[1:] if a not in ("--no-open",)]
    if "--no-open" not in sys.argv[1:]:
        argv.append("--open")
    return int(webui.main(argv) or 0)


if __name__ == "__main__":
    raise SystemExit(main())