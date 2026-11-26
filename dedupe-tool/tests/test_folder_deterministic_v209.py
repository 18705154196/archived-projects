# -*- coding: utf-8 -*-
"""v2.0.9 回归：整目录重复结果必须跨进程稳定。

旧版把 set 的遍历顺序带进了合并、倒排筛选和裁决（先到先得），受 Python
哈希随机化影响，同一份库每次运行报出的组都不同：
  真实库 5.9 万文件 → 45 / 55 / 96 / 110 组
  合成库 3600 文件 → 80 / 80 / 83 / 85 组
用户看到的"这次没列全、删完重扫又冒出来"有一部分就是这个原因。
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.abspath(os.path.join(HERE, "..", "src"))

SCRIPT = r'''
import sys, os, hashlib
sys.path.insert(0, sys.argv[1])
from dedupe.folders import build_folder_groups
records = []
base = "F:\\test"
for r in range(3):
    for i in range(60):
        d = os.path.join(base, "R%d" % r, "S%03d" % i)
        for j in range(20):
            h = "h%03d" % ((i * 7 + j * 3 + r * 11) % 80)
            records.append(dict(path=os.path.join(d, "f%02d.jpg" % j),
                                size=100, full=h, sample="", mtime=0))
gs = build_folder_groups(records)
sig = hashlib.md5("|".join(sorted(g["key"] for g in gs)).encode()).hexdigest()
drops = set(g["drop"] for g in gs)
bad = [g for g in gs if g["keep"] in drops]
print("SIG=%s GROUPS=%d BAD=%d" % (sig, len(gs), len(bad)))
'''


def run(seed):
    env = dict(os.environ, PYTHONHASHSEED=str(seed))
    out = subprocess.check_output(
        [sys.executable, "-c", SCRIPT, SRC], env=env, cwd=HERE, text=True)
    return out.strip()


sigs = []
for seed in (0, 1, 42, 777):
    out = run(seed)
    print("seed=%-4d %s" % (seed, out))
    assert "BAD=0" in out, "安全底线被破坏: " + out
    sigs.append(out.split()[0])

assert len(set(sigs)) == 1, "结果随哈希种子漂移: %s" % sigs
print("PASS 跨 4 个哈希种子结果完全一致")
print("全部通过")
