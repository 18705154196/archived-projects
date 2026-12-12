# -*- coding: utf-8 -*-
"""selftest_cmd -- .cmd 启动链路回归。

2026-11-15 故障：本机系统/用户 PATH 里没有任何真 Python，`python` 唯一命中
Microsoft Store 的 AppInstallerPythonRedirector.exe（应用执行别名占位符），
实跑 `-c` 退出码 49 且零输出。用户双击 .cmd 后 `python xxx.py` 静默失败，
只剩 `pause` 的「请按任意键继续」，等再久也不会有 QQ 界面或 [成功]。

修复：所有 .cmd 统一走 `_python.cmd`，按固定候选解析**绝对路径**解释器；
并把带 UIA 依赖的 Python 整套放进项目 runtime/python/，整目录可拷 U 盘。

本自测不启动 QQ、不做 UIA 探测、不写任何运行数据，只做静态检查 +
解释器实跑（import 检查与 -c 调用），可离线重复执行。
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import os
import re
import subprocess
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PYCMD = os.path.join(BASE, "_python.cmd")

# 2026-11-16 成品精简：根目录只留 4 个日常入口，其余历史入口移进 _备用\
# 根目录入口 -> (目标脚本, 期望参数)
ENTRYPOINTS = {
    "启动QQ-无障碍.cmd": ("launch_qq_accessible.py", ""),
    "自动收集-开关.cmd": ("switch.py", "%*"),
    "查看接收报告.cmd": ("report.py", ""),
    "体检.cmd": ("check_env.py", ""),
    # 2026-11-16 新增：新 QQ（QQNT）没有 Msg3.0.db，链接靠逐层展开界面文本
    "展开转发并提链接.cmd": ("thread_expand.py",
                       "--all --commit --i-allow-ui-clicks --max-chats 12 --max-cards 3"),
}

# 历史入口仍在 _备用\，只校验它们没被写坏（必须能回到根目录调解释器）
SPARE_ENTRYPOINTS = {
    "全自动.cmd": "auto.py",
    "开始自动归集.cmd": "serve.py",
    "一键归集.cmd": "run.py",
    "试运行-只报告.cmd": "run.py",
    "巡群收视频.cmd": "group_hunt.py",
    "盯着群收视频.cmd": "hunt_loop.py",
    "收转发里的图.cmd": "forward_images.py",
    "点视频-并归集.cmd": "video_click.py",
    "隐形点视频-并归集.cmd": "video_click.py",
    "验证-无障碍.cmd": "verify_ui.py",
}

# 根目录允许出现的 .cmd（防止以后又堆一堆测试入口）
ALLOWED_ROOT_CMDS = set(ENTRYPOINTS) | {"_python.cmd"}

PASS = 0
FAIL = []


def check(cond, label):
    global PASS
    if cond:
        PASS += 1
    else:
        FAIL.append(label)
    return bool(cond)


def raw(name):
    with open(os.path.join(BASE, name), "rb") as f:
        return f.read()


def clean_cmd(b):
    """无 BOM / 无 chcp 65001 / 纯 ASCII / CRLF 换行。"""
    return (not b.startswith(b"\xef\xbb\xbf"),
            b"chcp 65001" not in b.lower(),
            all(c < 128 for c in b),
            b"\r\n" in b and b.replace(b"\r\n", b"").find(b"\n") == -1)


def entry_target(text, name):
    """提取 `call "%~dp0_python.cmd" xxx.py [args]` 的目标与参数。"""
    m = re.search(r'call\s+"%~dp0_python\.cmd"\s+(\S+\.py)(.*)', text, re.I)
    if not m:
        return None, None
    return m.group(1), m.group(2).strip()


def has_bare_python(text):
    """主入口里不允许再出现裸 python 调用（会命中 Store 占位符）。"""
    return any(re.match(r"\s*python(w)?\s", ln, re.I) for ln in text.splitlines())


def candidates(text):
    return re.findall(r'if exist\s+"([^"]*python\.exe)"', text, re.I)


def run_print():
    """实跑 `_python.cmd --print`，走真正的 cmd.exe 解析链路。"""
    r = subprocess.run('"%s" --print' % PYCMD, shell=True,
                       capture_output=True, text=True, timeout=30)
    return r.returncode, (r.stdout or "").strip()


def main():
    # --- 8 个 cmd 的编码/换行基线 ---
    names = list(ENTRYPOINTS) + ["_python.cmd"]
    for n in names:
        b = raw(n)
        c = clean_cmd(b)
        check(c[0], n + " 无 BOM")
        check(c[1], n + " 不含 chcp 65001")
        check(c[2], n + " 纯 ASCII（GBK 兼容）")
        check(c[3], n + " CRLF 换行")

    # --- 7 个主入口都改走统一解析器 ---
    for n, (script, arg) in ENTRYPOINTS.items():
        text = raw(n).decode("ascii")
        target, got_arg = entry_target(text, n)
        check(target == script, n + " 目标脚本=" + script)
        check(got_arg == arg, n + " 参数=" + (arg or "(空)"))
        check(not has_bare_python(text), n + " 无裸 python 调用")
        check(os.path.isfile(os.path.join(BASE, script)), n + " 目标脚本存在")

    # --- 根目录不许再冒出测试入口（成品整洁度硬约束） ---
    root_cmds = {f for f in os.listdir(BASE) if f.lower().endswith(".cmd")}
    extra = sorted(root_cmds - ALLOWED_ROOT_CMDS)
    check(not extra, "根目录没有多余 .cmd：" + (",".join(extra) or "无"))
    missing = sorted(ALLOWED_ROOT_CMDS - root_cmds)
    check(not missing, "根目录入口齐全：" + (",".join(missing) or "齐全"))

    # --- _备用 下的历史入口：能回到根目录调解释器，目标脚本仍在 ---
    spare_dir = os.path.join(BASE, "_备用")
    check(os.path.isdir(spare_dir), "_备用 目录存在")
    if os.path.isdir(spare_dir):
        for n, script in SPARE_ENTRYPOINTS.items():
            p = os.path.join(spare_dir, n)
            if not check(os.path.isfile(p), "备用入口存在：" + n):
                continue
            b = open(p, "rb").read()
            c = clean_cmd(b)
            check(c[0], n + "(备用) 无 BOM")
            check(c[2], n + "(备用) 纯 ASCII")
            check(c[3], n + "(备用) CRLF 换行")
            text = b.decode("ascii")
            check('cd /d "%~dp0.."' in text, n + "(备用) 先切到根目录")
            check("%~dp0..\\_python.cmd" in text, n + "(备用) 用根目录解释器")
            check(not has_bare_python(text), n + "(备用) 无裸 python 调用")
            check(script in text, n + "(备用) 仍指向 " + script)
            check(os.path.isfile(os.path.join(BASE, script)),
                  n + "(备用) 目标脚本在根目录")

    # --- 解析器自身 ---
    ptext = raw("_python.cmd").decode("ascii")
    cands = candidates(ptext)
    check(len(cands) >= 4, "_python.cmd 至少 4 个候选路径")
    check(any("runtime\\python\\python.exe" in c for c in cands),
          "_python.cmd 首选项目自带 runtime")
    check("--print" in ptext, "_python.cmd 支持 --print 自检")
    check("exit /b 9009" in ptext, "_python.cmd 找不到解释器时明确报错")
    check("goto NOPYTHON" in ptext, "_python.cmd 有缺失分支")
    check('"%PYEXE%" %*' in ptext, "_python.cmd 透传全部参数")
    check("setlocal" in ptext, "_python.cmd 不污染调用者环境")

    # --- 真实链路：cmd.exe -> _python.cmd -> 解释器 ---
    rc, exe = run_print()
    check(rc == 0, "实跑 _python.cmd --print 退出码 0")
    check(os.path.isabs(exe) and os.path.isfile(exe),
          "解析到真实存在的绝对路径解释器")
    check(exe.lower().endswith("python.exe"), "解释器文件名正确")
    check("WindowsApps" not in exe, "没有回退到 Store 占位符")
    check(os.path.normcase(os.path.abspath(exe)).startswith(
        os.path.normcase(os.path.abspath(os.path.join(BASE, "runtime")))),
        "命中项目自带 runtime（U 盘离线可用）")

    if os.path.isfile(exe):
        r = subprocess.run([exe, "-c",
                            "import sys,win32gui,uiautomation; print(sys.executable)"],
                           capture_output=True, text=True, timeout=40)
        check(r.returncode == 0, "该解释器可正常执行 -c")
        check("win32gui" not in (r.stderr or "") and "uiautomation" not in (r.stderr or ""),
              "该解释器带 win32gui + uiautomation")

    total = PASS + len(FAIL)
    print("selftest_cmd: %d/%d PASS" % (PASS, total))
    for f in FAIL:
        print("  FAIL:", f)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
