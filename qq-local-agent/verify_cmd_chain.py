# -*- coding: utf-8 -*-
"""验证 展开转发并提链接.cmd 的两个分支（不点界面）。

做法：把它复制成 _tmp 下的替身，把 `call _python.cmd thread_expand.py ...` 换成
`exit /b <rc>`，然后看第二步（链接管道）是否按预期执行/跳过。
"""
import os
import subprocess

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(BASE, "展开转发并提链接.cmd")
TMP = os.path.join(BASE, "_tmp")


def make(rc):
    raw = open(SRC, "rb").read()
    # 注意：`exit /b` 会直接结束整个批处理，不能用来当替身；
    # `cmd /c exit N` 只把 ERRORLEVEL 留给父批处理，后面的行照常执行。
    stub = ("cmd /c exit %d" % rc).encode("ascii")
    for line in raw.split(b"\r\n"):
        if line.startswith(b'call "%~dp0_python.cmd" thread_expand.py'):
            raw = raw.replace(line, stub)
            break
    raw = raw.replace(b"pause >nul\r\n", b"rem pause\r\n")
    raw = raw.replace(b"\r\npause\r\n", b"\r\nrem pause\r\n")
    # 替身放在 _tmp 下，%~dp0 会指到 _tmp；把 threads 换成真实绝对路径，
    # 否则测的就变成「_tmp 下没有 threads」，测不到管道本身。
    raw = raw.replace(b'"%~dp0threads"',
                      ('"%s"' % os.path.join(BASE, "threads")).encode("ascii"))
    p = os.path.join(TMP, "chain_rc%d.cmd" % rc)
    with open(p, "wb") as f:
        f.write(raw)
    return p


def run(p):
    r = subprocess.run('"%s"' % p, shell=True, cwd=BASE,
                       capture_output=True, text=True, errors="replace", timeout=180)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def main():
    os.makedirs(TMP, exist_ok=True)
    ok = True
    for rc, want in ((1, "skip"), (0, "run")):
        p = make(rc)
        code, out = run(p)
        ran = "merging threads" in out and "[xlsx]" in out
        print("\n--- 替身 rc=%d ---" % rc)
        print(out.strip()[-600:])
        if want == "skip":
            good = not ran
            why = "第二步被跳过（正确：展开失败就不动链接库）"
        else:
            good = ran
            why = "第二步真的跑了（出现 xlsx 输出）"
        print("  =>", "PASS" if good else "FAIL", why)
        ok = ok and good
    print("\n总体:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
