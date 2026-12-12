#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
stable-download PreToolUse 闸门 v3
==================================
作用：在 Bash / PowerShell 执行前，拦住「用单线程工具去下 GitHub/HF 文件」这种
注定卡死的走法，并直接把正确的替代命令塞回给模型。

v3 修复（重要）：
  v1/v2 对整条命令做字符串匹配，导致「讨论/测试/排查下载命令」也被自己拦死
  （典型：python - <<'PY' 里写了 curl -o ...github 字符串，命令根本没执行 curl，
   却因为文本里有 curl 和 github 而被拦——形成排查 hook 时 hook 拦自己的死锁）。
  v3 改为结构化判断：
    1. 先剥掉 heredoc 正文（<<'PY' ... PY），那里面是数据不是命令
    2. 按 shell/PowerShell 分隔符切成子命令
    3. 只看每个子命令的「第一个 token」是否真的是 curl/wget/iwr/Invoke-WebRequest
    4. 是慢速工具 + 该子命令同时含目标 URL 和写文件参数，才拦

设计原则（缺一不可）：
  1. 规则窄：只拦真正「执行下载动作」的子命令，探测/讨论/测试一律放行
  2. 永不添乱：任何异常、无法解析、超时，一律 exit 0 放行
  3. 可逃生：命令里带 STABLE_DOWNLOAD_BYPASS=1 直接放行

退出码：0 = 放行；2 = 拦截（stderr 内容会回给模型看）
"""
import json
import os
import re
import sys

# ---------------------------------------------------------------- 常量
SCRIPT = r"F:\Aria下载器\download.py"

# 被视为「下载目标」的域名
TARGET_HOSTS = (
    "github.com",
    "raw.githubusercontent.com",
    "codeload.github.com",
    "objects.githubusercontent.com",
    "gist.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "huggingface.co",
)

# 明确放行的域名（API、网页、上传接口都属于正常调用，不是下文件）
EXCLUDE_HOSTS = (
    "api.github.com",
    "uploads.github.com",
    "gist.github.com",
    "docs.github.com",
)

# 慢速下载器（作为子命令第一个 token 时才算数）
SLOW_TOOLS = ("curl", "curl.exe", "wget", "wget.exe", "invoke-webrequest",
              "iwr", "start-bitstransfer", "bitsadmin")

# 写文件/下载动作的特征参数（必须和慢速工具出现在同一个子命令里）
DOWNLOAD_FLAGS = (
    "-o ", "-o\"", "--output", "-outfile", "--out-file",
    "-O ", "> ", ">> ",
)

# 探测类参数，命中即放行（这些是正当用法）
PROBE_FLAGS = (
    "-i ", "--head", "-i\"", "-s -o /dev/null", "-o /dev/null",
    "-o nul", "--silent --output /dev/null", " -I",
)


def allow() -> None:
    sys.exit(0)


def block(reason: str) -> None:
    # 宿主按 UTF-8 解析 hook 输出，Windows 控制台默认 GBK，必须写原始字节
    try:
        sys.stderr.buffer.write(reason.encode("utf-8"))
        sys.stderr.buffer.flush()
    except Exception:
        try:
            sys.stderr.write(reason)
        except Exception:
            pass
    sys.exit(2)


def extract_urls(cmd: str):
    return re.findall(r"https?://[^\s\"'`)>|;&]+", cmd)


def is_target(url: str) -> bool:
    m = re.match(r"https?://([^/:]+)", url)
    if m:
        host = m.group(1).lower()
        if host in EXCLUDE_HOSTS:
            return False
        if any(host == h or host.endswith("." + h) for h in TARGET_HOSTS):
            return True
    # 镜像前缀形式：https://ghfast.top/https://github.com/...
    # 注意 api.github.com 不会被这条命中（前面没有 //github.com/）
    if re.search(
        r"https?://(?:github\.com|raw\.githubusercontent\.com|codeload\.github\.com"
        r"|objects\.githubusercontent\.com|huggingface\.co)/",
        url,
    ):
        return True
    return False


def strip_heredocs(cmd: str) -> str:
    """剥掉 heredoc 正文：<<'PY' ... PY 之间是被喂给解释器的内容，不是命令。"""
    if "<<" not in cmd:
        return cmd
    out = []
    terminator = None
    for line in cmd.split("\n"):
        if terminator is not None:
            if line.strip() == terminator or line.strip().startswith(terminator + " "):
                terminator = None
            continue
        m = re.search(r"<<\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?", line)
        if m:
            terminator = m.group(1)
            out.append(line[:m.start()])   # 只保留 << 之前的部分
        else:
            out.append(line)
    return "\n".join(out)


def split_commands(cmd: str) -> list:
    """按 shell / PowerShell 分隔符切成子命令。"""
    return [s.strip() for s in re.split(r"&&|\|\||[;|\n]", cmd) if s.strip()]


def first_token(seg: str) -> str:
    """取子命令真正要执行的程序名（跳过环境变量赋值、sudo/time 等前缀）。"""
    s = seg.strip()
    for _ in range(8):
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*=[^\s]*)\s+", s)
        if m:
            s = s[m.end():]
            continue
        m = re.match(r"^(sudo|time|command|builtin|env)\s+", s, re.IGNORECASE)
        if m:
            s = s[m.end():]
            continue
        break
    m = re.match(r'^([A-Za-z0-9_.\-/\\:]+)', s)
    if not m:
        return ""
    return re.split(r"[\\/]", m.group(1))[-1].lower()


def guess_out_dir(cmd: str, url: str):
    """尽量猜出原命令的保存目录，好把替代命令写全。"""
    for pat in (
        r"-o\s+\"?([^\s\"']+)",
        r"--output\s+\"?([^\s\"']+)",
        r"-O\s+\"?([^\s\"']+)",
        r"-OutFile\s+\"?([^\s\"']+)",
    ):
        m = re.search(pat, cmd, re.IGNORECASE)
        if m:
            p = m.group(1)
            d = os.path.dirname(p.strip("\"'"))
            return d or "."
    return "."


def main() -> None:
    raw = sys.stdin.read()
    if not raw.strip():
        allow()

    try:
        data = json.loads(raw)
    except Exception:
        allow()

    tool = (data.get("tool_name") or "").lower()
    if "bash" not in tool and "powershell" not in tool:
        allow()

    ti = data.get("tool_input") or {}
    cmd = ti.get("command") or ""
    if not cmd:
        allow()

    low = cmd.lower()

    # 逃生门
    if "stable_download_bypass" in low:
        allow()

    # 已经在用下载器
    if "download.py" in low or "aria2c" in low:
        allow()

    # 剥掉 heredoc 正文后，逐子命令判断
    clean = strip_heredocs(cmd)
    hit = None  # (url, segment)

    for seg in split_commands(clean):
        if first_token(seg) not in SLOW_TOOLS:
            continue
        seg_low = seg.lower()
        # 探测类用法放行
        if any(p in seg_low for p in PROBE_FLAGS):
            continue
        urls = [u for u in extract_urls(seg) if is_target(u)]
        if not urls:
            continue
        # 没有下载动作特征（比如只是 curl 一下 API 看内容），放行
        if not any(f.lower() in seg_low for f in DOWNLOAD_FLAGS):
            continue
        hit = (urls[0], seg)
        break

    if hit is None:
        allow()

    url, seg = hit
    outdir = guess_out_dir(seg, url)
    alt = 'python "%s" "%s" -d "%s"' % (SCRIPT, url, outdir)

    block(
        "[稳定下载闸门] 已拦截本次下载。\n"
        "\n"
        "原因：用 curl/wget/Invoke-WebRequest 直连下载 GitHub 或 HuggingFace 文件，"
        "是单线程 TCP 单流，国内会被限速到几十 KB/s 甚至直接断在 0，这是必然结果不是偶发。\n"
        "\n"
        "请改用稳定下载器（自动并发探速选最快镜像 + 多线程分片 + 断点续传）：\n"
        "\n"
        "    " + alt + "\n"
        "\n"
        "文件大于 100MB 时再加 --multi-mirror 走多镜像分片并行：\n"
        "\n"
        '    python "%s" "%s" -d "%s" --multi-mirror\n'
        "\n"
        "只想先看看是不是源的问题，用 --probe 只测速不下载。\n"
        "确实需要绕过本次拦截（例如内网镜像、需要 curl 特有参数）：在命令最前面加 STABLE_DOWNLOAD_BYPASS=1\n"
        % (SCRIPT, url, outdir)
    )


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        # 任何意外都必须放行，绝不因为闸门自身报错卡住正常流程
        sys.exit(0)
