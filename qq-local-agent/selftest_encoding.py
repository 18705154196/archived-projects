# -*- coding: utf-8 -*-
"""回归测试：编码加固（2026-11-16 常驻进程两次被 UnicodeEncodeError 打死）

覆盖：
  A  procutil.harden_stdio() 让 GBK 流不再抛 UnicodeEncodeError
  B  auto.child_env() 强制子进程 UTF-8
  C  auto.read_child_log() 对 utf-8 / gbk / 坏字节 都能正确读回中文
  D  auto.log() 在 GBK 控制台下遇到编不出来的字符不抛异常，且 auto.log 内容无损
  E  源码层面：循环内异常不致死、崩溃原因落盘、switch 显示上次异常、各入口已兜底

不碰 QQ、不启服务、不改项目文件（只写 _tmp 下的临时文件，跑完删）。
"""
import io
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

PASS, FAIL = 0, []


def ck(name, cond, extra=""):
    global PASS
    if cond:
        PASS += 1
        print("  PASS  %s" % name)
    else:
        FAIL.append(name)
        print("  FAIL  %s   %s" % (name, extra))


# ---------------------------------------------------------------- A
print("\nA) harden_stdio 让 GBK 流不抛异常")
import procutil

sink = io.BytesIO()
shim = io.TextIOWrapper(sink, encoding="gbk", errors="strict", write_through=True)
old_out = sys.stdout
try:
    # 先证明这串字符在严格模式下真的会炸
    crashed = False
    try:
        shim.write("\u05f4")
    except UnicodeEncodeError:
        crashed = True
    ck("严格 GBK 流写 U+05F4 会抛异常（复现前提成立）", crashed)

    sink2 = io.BytesIO()
    shim2 = io.TextIOWrapper(sink2, encoding="gbk", errors="strict", write_through=True)
    sys.stdout = shim2
    procutil.harden_stdio()
    ok = True
    try:
        print("加固后：状/״/😀 混排", flush=True)
    except Exception as e:
        ok = False
        print("still raised:", e, file=old_out)
    sys.stdout = old_out
    ck("harden_stdio 之后写乱码字符不抛异常", ok)
    ck("harden_stdio 之后确实写进了流", len(sink2.getvalue()) > 0)
finally:
    sys.stdout = old_out

# ---------------------------------------------------------------- B
print("\nB) child_env 强制 UTF-8")
import auto

env = auto.child_env()
ck("PYTHONIOENCODING=utf-8", env.get("PYTHONIOENCODING") == "utf-8", env.get("PYTHONIOENCODING"))
ck("PYTHONUTF8=1", env.get("PYTHONUTF8") == "1", env.get("PYTHONUTF8"))
ck("其它环境变量没被清掉", len(env) >= len(os.environ))

# ---------------------------------------------------------------- C
print("\nC) read_child_log 三种来源都能读回中文")
tmpdir = os.path.join(BASE, "_tmp")
cases = [
    ("utf-8", "状态：进群 3 个 | 群名「测试😀」".encode("utf-8")),
    ("gbk", "状态：进群 3 个 | 群名「测试」".encode("gbk")),
]
for name, raw in cases:
    fd, p = tempfile.mkstemp(dir=tmpdir, suffix=".log")
    os.close(fd)
    with open(p, "wb") as f:
        f.write(raw)
    got = auto.read_child_log(p)
    ck("%s 内容读回无损" % name, "进群 3 个" in got, repr(got))
    os.remove(p)

fd, p = tempfile.mkstemp(dir=tmpdir, suffix=".log")
os.close(fd)
with open(p, "wb") as f:
    f.write(b"\xff\xfe\x00bad\n" + "中文".encode("gbk"))
got = auto.read_child_log(p)
ck("坏字节不抛异常且有内容", isinstance(got, str) and len(got) > 0, repr(got[:30]))
os.remove(p)
ck("空文件返回空字符串", auto.read_child_log(os.path.join(tmpdir, "不存在.log")) == "")

# ---------------------------------------------------------------- D
print("\nD) log() 在 GBK 控制台下不崩，且 auto.log 无损")
real_log = auto.LOG
fd, tmplog = tempfile.mkstemp(dir=tmpdir, suffix=".log")
os.close(fd)
try:
    auto.LOG = tmplog
    sink3 = io.BytesIO()
    shim3 = io.TextIOWrapper(sink3, encoding="gbk", errors="strict", write_through=True)
    sys.stdout = shim3
    ok = True
    try:
        auto.log("进群 3 个，群名「测试😀」—— 希伯来 ״ 也要能活")
    except Exception as e:
        ok = False
        print("log raised:", type(e).__name__, e, file=old_out)
    finally:
        sys.stdout = old_out
    ck("log() 遇到 😀/״ 不抛异常", ok)
    body = open(tmplog, encoding="utf-8").read()
    ck("auto.log 里完整保留了原始字符（emoji + 中文）",
       "进群 3 个" in body and "😀" in body and "״" in body, repr(body[:60]))
    ck("控制台输出没有崩掉（有字节落地）", len(sink3.getvalue()) > 0)
finally:
    auto.LOG = real_log
    for pth in (tmplog,):
        try:
            os.remove(pth)
        except OSError:
            pass

# ---------------------------------------------------------------- E
print("\nE) 源码层面")
src = open(os.path.join(BASE, "auto.py"), encoding="utf-8").read()
ck("循环内有 KeyboardInterrupt/SystemExit 直接上抛", "except (KeyboardInterrupt, SystemExit):" in src)
ck("循环内有单轮异常继续跑", 'log("[异常] 本轮出错' in src)
ck("连续出错有上限（不会死循环刷日志）", "exc_streak >= 20" in src)
ck("崩溃原因写进状态文件", "last_exit=(CRASH[0] or \"\")" in src)
ck("崩溃时打一条 [崩溃] 日志", 'log("[崩溃] 未预期异常' in src)
ck("主入口已加固 stdout", "_pu.harden_stdio()" in src)

sw = open(os.path.join(BASE, "switch.py"), encoding="utf-8").read()
ck("switch 状态里显示「上次退出异常」", "上次退出" in sw and "last_exit" in sw)

for fn in ("group_hunt.py", "forward_images.py", "media_sink.py", "serve.py",
           "hunt_loop.py", "report.py", "watch_ui.py", "video_click.py", "switch.py"):
    t = open(os.path.join(BASE, fn), encoding="utf-8").read()
    ck("%s 入口已加固" % fn, "harden_stdio()" in t)

# ---------------------------------------------------------------- F
print("\nF) 模拟用户双击 .cmd 的环境（环境变量里没有 PYTHONIOENCODING）")
import subprocess

saved = {k: os.environ.pop(k, None) for k in ("PYTHONIOENCODING", "PYTHONUTF8")}
try:
    fd, pr = tempfile.mkstemp(dir=tmpdir, suffix=".log")
    os.close(fd)
    fh = open(pr, "wb")
    code = 'print("状态：进群 3 个 | 群名「测试 emoji 与怪字符」")'
    # 新写法：带 child_env（强制 utf-8）
    subprocess.run([sys.executable, "-c", code], stdout=fh, stderr=subprocess.STDOUT,
                   env=auto.child_env())
    fh.close()
    got = auto.read_child_log(pr)
    ck("子进程不再是 GBK、读回无损", "进群 3 个" in got and "Traceback" not in got, repr(got[:60]))
    os.remove(pr)

    fd, pr2 = tempfile.mkstemp(dir=tmpdir, suffix=".log")
    os.close(fd)
    fh2 = open(pr2, "wb")
    # 对照：不带 child_env（旧行为）—— 期望看到子进程自己就崩了 / 或写成 GBK
    subprocess.run([sys.executable, "-c", code.replace("emoji 与怪字符", "😀")],
                   stdout=fh2, stderr=subprocess.STDOUT)
    fh2.close()
    raw = open(pr2, "rb").read()
    as_utf8 = raw.decode("utf-8", "ignore")
    ck("对照：旧环境里子进程会因为 emoji 自己崩（证明这修复有必要）",
       ("Traceback" in as_utf8) or (b"\xef\xbf\xbd" in raw), repr(as_utf8[:50]))
    os.remove(pr2)
finally:
    for k, v in saved.items():
        if v is not None:
            os.environ[k] = v

# ---------------------------------------------------------------- 汇总
print("\n" + "=" * 60)
print("通过 %d 项，失败 %d 项" % (PASS, len(FAIL)))
if FAIL:
    print("失败项：")
    for f in FAIL:
        print("  -", f)
print("=" * 60)
sys.exit(1 if FAIL else 0)
