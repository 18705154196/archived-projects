#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""download-guard.py 的规则覆盖测试。不碰真实网络。"""
import json
import subprocess
import sys

GUARD = r"C:\Users\Administrator\.workbuddy\hooks\download-guard.py"
PY = sys.executable

CASES = [
    ("curl 下 GitHub release（应拦=2）", "Bash",
     "curl -o pkg.zip https://github.com/a/b/releases/download/v1/pkg.zip", 2),
    ("wget 下 raw（应拦=2）", "Bash",
     "wget -O cfg.json https://raw.githubusercontent.com/a/b/main/cfg.json", 2),
    ("curl 探测 HEAD（应放行=0）", "Bash",
     "curl -I https://github.com/a/b", 0),
    ("curl 查 API（应放行=0）", "Bash",
     "curl -s https://api.github.com/repos/a/b", 0),
    ("已用 download.py（应放行=0）", "Bash",
     "python download.py https://github.com/a/b.zip", 0),
    ("普通站点下载（应放行=0）", "Bash",
     "curl -o x.zip https://example.com/x.zip", 0),
    ("PS IWR 下 HF（应拦=2）", "PowerShell",
     "Invoke-WebRequest -Uri https://huggingface.co/a/b/resolve/main/m.bin -OutFile m.bin", 2),
    ("逃生门（应放行=0）", "Bash",
     "STABLE_DOWNLOAD_BYPASS=1 curl -o p.zip https://github.com/a/b/releases/download/v1/p.zip", 0),
    ("git clone（应放行=0，交给技能判断）", "Bash",
     "git clone https://github.com/a/b.git", 0),
    ("非下载工具（应放行=0）", "Bash",
     "ls -la /d/Downloads", 0),
    ("镜像前缀绕过（应拦=2）", "Bash",
     "curl -o m.zip https://ghfast.top/https://github.com/a/b/releases/download/v1/m.zip", 2),
    ("api.github.com 不受影响（应放行=0）", "Bash",
     "curl -o /tmp/r.json https://api.github.com/repos/a/b/releases", 0),
    # ---- v3 新增：讨论/测试/排查时命令文本里带下载字样，必须放行 ----
    ("heredoc 里写 curl 字符串（应放行=0）", "Bash",
     "python - <<'PY'\ncmd = 'curl -o pkg.zip https://github.com/a/b/releases/download/v1/pkg.zip'\nprint(cmd)\nPY", 0),
    ("echo 打印 curl 命令（应放行=0）", "Bash",
     'echo "curl -o x.zip https://github.com/a/b/releases/download/v1/x.zip"', 0),
    ("grep 日志含下载字样（应放行=0）", "Bash",
     "grep -n 'curl -o' /tmp/log.txt | grep github.com", 0),
    ("python -c 里含下载字符串（应放行=0）", "Bash",
     "python -c \"print('curl -o x https://github.com/a/b')\"", 0),
    ("curl 后接 && echo（仍应拦=2）", "Bash",
     "curl -o x.zip https://github.com/a/b/releases/download/v1/x.zip && echo done", 2),
    ("管道里的 curl 下载（应拦=2）", "Bash",
     "curl -o x.zip https://github.com/a/b/releases/download/v1/x.zip | tee log", 2),
    ("赋值前缀后 curl（应拦=2）", "Bash",
     "FOO=bar curl -o x.zip https://github.com/a/b/releases/download/v1/x.zip", 2),
]

fails = 0
for desc, tool, cmd, expect in CASES:
    payload = json.dumps({"tool_name": tool, "tool_input": {"command": cmd}})
    p = subprocess.run([PY, GUARD], input=payload, capture_output=True, text=True, encoding="utf-8")
    ok = p.returncode == expect
    if not ok:
        fails += 1
    print("%s [%d] %s" % ("PASS" if ok else "FAIL", p.returncode, desc))

# 异常输入
for desc, raw in [("空输入", ""), ("非法JSON", "not json"), ("缺字段", "{}")]:
    p = subprocess.run([PY, GUARD], input=raw, capture_output=True, text=True, encoding="utf-8")
    ok = p.returncode == 0
    if not ok:
        fails += 1
    print("%s [%d] %s（应放行=0）" % ("PASS" if ok else "FAIL", p.returncode, desc))

print("\n结果：%d 项失败 / %d 项" % (fails, len(CASES) + 3))
sys.exit(0 if fails == 0 else 1)
