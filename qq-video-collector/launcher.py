"""一键启动器：把三个进程按依赖顺序拉起，并做可用性检查。

为什么用 Python 而不是 .bat/.ps1：
  - 换机器是硬需求。PowerShell 5.1 对 UTF-8 无 BOM 的中文脚本会乱码解析失败，
    且 ExecutionPolicy 默认禁止执行 .ps1，跨机踩坑概率高。
  - Python 标准库读 UTF-8 天生正确，且本项目本来就依赖 Python。

启动顺序（关键：QQ 登录是抓取的前置条件）
  1. NapCat 内核 → 启动 QQ 登录窗口
  2. 等待 QQ 登录成功   ← 未登录就一直等，不会启动抓取
  3. 抓取机器人 bot.js（常驻守护，默认每 10 分钟回扫一次）
  4. Web 控制面板（8770，自动开浏览器）

设计要点：
  - 每步都做端口/进程探活，失败给「人话」提示 + 修复建议，不甩堆栈
  - 幂等：已经起来的组件不会被重复拉起
  - QQ 掉线时自动检测并暂停抓取，登录回来自动恢复
  - 产物一律走 D/F盘，C 盘只留代码与配置
"""
from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
ONEBOT_PORT = 3001
PANEL_PORT = int(os.environ.get("QQVC_PANEL_PORT", "8770"))
LOG_DIR = BASE_DIR / "logs"


def _pick_data_root() -> Path:
    """数据根：优先 D → F → 程序目录（与 qqvc.paths 共用同一套规则）。"""
    try:
        sys.path.insert(0, str(BASE_DIR / "src"))
        from qqvc.paths import pick_data_root
        return pick_data_root()
    except Exception:
        cands = [Path(r"D:\qq-video-collector"), Path(r"F:\qq-video-collector"),
                 BASE_DIR / "data"]
        for c in cands:
            try:
                if c.drive and not Path(c.drive + "\\").exists():
                    continue
                c.mkdir(parents=True, exist_ok=True)
                return c
            except OSError:
                continue
        return BASE_DIR / "data"


DATA_ROOT = _pick_data_root()
INBOX = Path(os.environ.get("QQVC_INBOX", str(DATA_ROOT / "inbox")))
NAPCAT_DIR = Path(os.environ.get("QQVC_NAPCAT_DIR", str(DATA_ROOT / "napcat")))
OUTPUT_DIR = Path(os.environ.get("QQVC_OUTPUT", str(DATA_ROOT / "output")))


def sync_config_paths() -> None:
    """把 config.json 里的输出目录对齐到当前机器的可用数据盘。

    换笔记本时 D 盘可能没了/换了用途，config.json 里写死的路径会失效。
    这里在启动时校正一次（不覆盖用户显式设置的环境变量）。
    """
    cfg_path = BASE_DIR / "config" / "config.json"
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return
    changed = False
    cur = str(raw.get("output_dir") or "").strip()
    # 空值（便携版出厂状态）或原路径所在盘不可用 / 与当前数据根不一致 → 改
    if not cur:
        raw["output_dir"] = str(OUTPUT_DIR)
        changed = True
    else:
        try:
            old_root = Path(cur).parent.parent
            if not Path(old_root.drive + "\\").exists() or old_root.parent != DATA_ROOT:
                raw["output_dir"] = str(OUTPUT_DIR)
                changed = True
        except Exception:
            pass
    if changed:
        try:
            cfg_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2),
                                encoding="utf-8")
            say(f"输出目录已对齐到本机：{OUTPUT_DIR}", "gray")
        except Exception:
            pass

# 等QQ 登录的最长时间（分钟）。超过则提示用户手动处理，但程序不退出。
LOGIN_WAIT_MIN = int(os.environ.get("QQVC_LOGIN_WAIT_MIN", "0"))  # 0 = 一直等

# 有界面模式下，等用户手动登录（扫码/选账号）的最长时间（分钟）。
# 超时会自动回滚到静默模式，避免后台抓取长期中断。
UI_LOGIN_WAIT_MIN = int(os.environ.get("QQVC_UI_LOGIN_WAIT_MIN", "10"))

C = {
    "cyan": "\033[96m", "green": "\033[92m", "yellow": "\033[93m",
    "red": "\033[91m", "gray": "\033[90m", "reset": "\033[0m",
}


def say(msg: str, color: str = "gray") -> None:
    print(f"  {C.get(color, '')}{msg}{C['reset']}")


def step(n: str, msg: str) -> None:
    print()
    print(f"{C['cyan']}[{n}] {msg}{C['reset']}")


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.8) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        return s.connect_ex((host, port)) == 0


def find_python() -> str | None:
    """优先便携版自带的 Python。"""
    for c in (BASE_DIR / "runtime" / "python" / "python.exe",
              Path(sys.executable)):
        if c and Path(c).exists():
            return str(c)
    from shutil import which
    return which("python")


def find_node() -> str | None:
    for c in (BASE_DIR / "runtime" / "node" / "node.exe",
              BASE_DIR / "proto" / "node_modules" / ".bin" / "node.exe"):
        if c.exists():
            return str(c)
    from shutil import which
    return which("node")


def clean_proxy_env() -> dict:
    """必须清代理：否则 Node/QQNT 下载腾讯 CDN 会被劫持成 502。"""
    env = dict(os.environ)
    for k in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY",
              "https_proxy", "http_proxy", "all_proxy"):
        env.pop(k, None)
    return env


def _detach_flags() -> int:
    """让子进程脱离本控制台，父进程退出后继续存活。

    只给 CREATE_NO_WINDOW 会随父进程一起被回收（尤其 cmd 的 start 场景），
    必须叠加 DETACHED_PROCESS。注意 DETACHED_PROCESS 与 CREATE_NEW_CONSOLE
    互斥，这里两者都不用，只用「无窗口 + 脱离」。
    """
    return (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    )


def _ws_probe_login(timeout: float = 4.0) -> tuple[bool, str]:
    """问 OneBot 要登录信息，判断 QQ 是否真的登录了。

    两个关键点：
    1. 3001 端口开着不代表登录了——NapCat 的 OneBot 服务未登录时也在跑，
       但 get_login_info 会失败。必须以「拿到 user_id」为准。
    2. OneBot v11 是 **WebSocket** 协议，不是裸 TCP。所以不能直接
       send(json)，必须先做 WebSocket 握手（RFC 6455）。
       这里手写最小实现，避免为了让启动器跑起来而多引入一个依赖
       （换机零安装是硬需求，启动器只用标准库）。

    返回 (是否已登录, 描述)。
    """
    key = base64.b64encode(os.urandom(16)).decode()
    try:
        with socket.create_connection(("127.0.0.1", ONEBOT_PORT), timeout=timeout) as s:
            s.settimeout(timeout)

            # 1) WebSocket 握手
            hs = (
                f"GET / HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{ONEBOT_PORT}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            )
            s.sendall(hs.encode())
            resp = b""
            while b"\r\n\r\n" not in resp:
                chunk = s.recv(1024)
                if not chunk:
                    return False, "WebSocket 握手失败"
                resp += chunk
            if b"101" not in resp.split(b"\r\n")[0]:
                return False, "OneBot 未提供 WebSocket 服务"

            # 2) 发文本帧（客户端必须掩码）
            payload = json.dumps({"action": "get_login_info", "params": {},
                                  "echo": "probe"}).encode("utf-8")
            mask = os.urandom(4)
            masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            n = len(payload)
            header = bytes([0x81])
            if n < 126:
                header += bytes([0x80 | n])
            else:
                header += bytes([0x80 | 126]) + n.to_bytes(2, "big")
            s.sendall(header + mask + masked)

            # 3) 读响应帧
            deadline = time.time() + timeout
            while time.time() < deadline:
                head = s.recv(2)
                if len(head) < 2:
                    return False, "OneBot 无响应"
                op = head[0] & 0x0F
                ln = head[1] & 0x7F
                if ln == 126:
                    ln = int.from_bytes(s.recv(2), "big")
                elif ln == 127:
                    ln = int.from_bytes(s.recv(8), "big")
                body = b""
                while len(body) < ln:
                    part = s.recv(ln - len(body))
                    if not part:
                        break
                    body += part
                if op == 0x8:  # close
                    return False, "OneBot 断开连接"
                if op not in (0x1, 0x2):
                    continue
                try:
                    d = json.loads(body.decode("utf-8", "replace"))
                except Exception:
                    continue
                if d.get("echo") != "probe":
                    # NapCat 连上后会先主动推 lifecycle 事件，必须跳过
                    # 这些、一直读到带我们 echo 的那帧为止
                    continue
                data = d.get("data") or {}
                uid = data.get("user_id") or data.get("qq")
                if uid:
                    nick = data.get("nickname")
                    return True, f"已登录（QQ {uid}{' · ' + nick if nick else ''}）"
                return False, "QQ 未登录"
            return False, "OneBot 无响应"
    except ConnectionRefusedError:
        return False, "内核未启动"
    except (socket.timeout, TimeoutError):
        return False, "OneBot 无响应"
    except OSError as e:
        return False, f"连接失败：{e}"
    except Exception as e:
        return False, f"探测异常：{e}"


# 兼容旧名
def _probe_login(timeout: float = 4.0) -> tuple[bool, str]:
    return _ws_probe_login(timeout)


def qq_logged_in() -> tuple[bool, str]:
    return _probe_login()


def wait_qq_login(force_wait: bool = False, timeout_min: int | None = None) -> tuple[bool, str]:
    """等QQ 登录成功。

    force_wait=False 时：已登录则立刻返回；未登录则短暂等一下，
        便于「用户刚扫码完就双击启动」的场景能直接续上。
    force_wait=True （启动流程里用）：一直等到登录成功为止，
        因为抓取必须有登录态才有意义。

    timeout_min：等待上限（分钟）。None 时用全局 LOGIN_WAIT_MIN
        （0 表示一直等）；0 也表示一直等。
        切「有界面模式」时用它兜底——用户不登录也不能永远占着。
    """
    ok, desc = _probe_login()
    if ok:
        return True, desc

    say(f"当前状态：{desc}", "yellow")
    if timeout_min is not None and timeout_min > 0:
        limit: float | None = timeout_min * 60
    elif LOGIN_WAIT_MIN > 0:
        limit = LOGIN_WAIT_MIN * 60
    else:
        limit = None
    begin = time.time()
    shown = False

    while True:
        elapsed = time.time() - begin
        if limit is not None and elapsed > limit:
            say(f"等待超过 {int(limit // 60)} 分钟仍未登录，放弃等待。", "red")
            return False, "超时未登录"
        if not shown and elapsed > 3:
            say("请在弹出的 QQ 窗口里扫码登录（首次必须人工扫码）…", "cyan")
            say("  登录成功后本程序会自动继续，无需手动操作。", "gray")
            shown = True
        time.sleep(2)
        ok, desc = _probe_login()
        if ok:
            say(f"✓ {desc}（等待 {int(elapsed)} 秒）", "green")
            return True, desc
        if not force_wait and elapsed > 8:
            return False, desc


def watch_qq_session(on_logout, target_qq: str | None = None) -> None:
    """后台守护：QQ 掉线时暂停抓取，登录回来自动恢复。

    这是「伴随 QQ 启动抓取」的持续部分——只在启动时检查一次不够，
    用户可能中途退出 QQ。

    同时兼做一件事：bot 意外死掉时自动拉起（守护进程自己不能既是
    被守护对象又是守护者，所以复活逻辑放在这里）。

    ★ 模式感知：切到「有界面模式」期间 QQ 会短暂重启，
      这时探测会报「未登录」。如果这时候傻乎乎地把 bot 停掉、
      再在用户还没登录时就急着拉起来，只会来回抖动。
      所以切模式期间由 qqmode 统一编排 bot 的停/起，
      这里检测到「正在切换模式」就跳过自动拉起，等切换完再说。
    """
    last = True

    def loop():
        nonlocal last
        while True:
            time.sleep(20)
            # ★ 切换模式期间完全不动 bot。
            #   切换流程（qqmode）会自己编排「停 bot → 换 QQ → 起 bot」，
            #   这里如果同时按「掉线/上线」去停/起，就会和它抢方向盘，
            #   出现 bot 被莫名停掉、或起了两个 bot 的情况。
            try:
                from qqvc import qqmode
                if qqmode.is_switching():
                    continue
            except Exception:
                pass
            try:
                ok, _desc = _probe_login(timeout=4)
            except Exception:
                continue
            if ok and not last:
                say("检测到 QQ 已重新登录，正在恢复抓取…", "green")
                on_logout(online=True)
                last = True
            elif not ok and last:
                say("检测到 QQ 已掉线，暂停抓取（登录回来会自动恢复）", "yellow")
                on_logout(online=False)
                last = False
            elif ok and last and not bot_running():
                # bot 自己崩了（OOM / 端口冲突 / 偶发异常）——拉起来
                say("检测到抓取进程意外退出，正在自动重启…", "yellow")
                try:
                    start_bot(target_qq)
                except Exception:
                    pass

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    return t


def _find_qrcode_png() -> "Path | None":
    """定位 NapCat 生成的登录二维码图片（路径随内核版本变，运行时找）。"""
    cands = [BASE_DIR / "napcat", Path(NAPCAT_DIR)]
    for base in cands:
        if not base:
            continue
        hits = sorted(
            base.glob("NapCat.*.Shell/versions/*/resources/app/napcat/cache/qrcode.png"),
            reverse=True,
        )
        for h in hits:
            if h.is_file():
                return h
    return None


def _find_qr_decode_url() -> "str | None":
    """从最近的 NapCat 日志里抓「二维码解码URL」，作为图片看不清时的备用。"""
    import re as _re
    bases = [BASE_DIR / "napcat", Path(NAPCAT_DIR), Path(r"D:\qq-video-collector\napcat-logs")]
    logs: list = []
    for base in bases:
        if not base or not base.exists():
            continue
        logs.extend(base.rglob("*.log"))
    logs = sorted(logs, key=lambda p: p.stat().st_mtime, reverse=True)[:5]
    for log in logs:
        try:
            txt = log.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        m = _re.search(r"二维码解码URL:\s*(\S+)", txt)
        if m:
            return m.group(1)
    return None


def _open_file(path: "Path") -> None:
    """用默认浏览器打开文件（浏览器渲染最稳，避开本机图片查看器/黑屏窗不显示的问题）。"""
    try:
        webbrowser.open(path.as_uri())  # 浏览器渲染可靠，不依赖系统图片查看器
        return
    except Exception:
        pass
    try:
        if sys.platform == "win32":
            os.startfile(str(path))  # type: ignore[attr-defined]
    except Exception:
        pass


def auto_show_login_qr(poll_interval: float = 5.0, stale_seconds: float = 600.0) -> None:
    """后台守护线程：NapCat 一生成登录二维码就自动弹出给扫码，刷新时重开。

    设计：
      - 静默登录成功（本机有凭证）时根本不会生成二维码 → 安静退出，绝不弹窗；
      - 只有真正需要手动扫码时才弹，且二维码刷新（约 2-3 分钟一次）自动重开，
        不用用户去 WebUI 输 token 找位置；
      - 登录成功后 NapCat 停止刷新二维码，mtime 不变 → 不再弹，几轮后自愈退出。
    """
    last_opened = 0.0
    seen = False
    while True:
        png = _find_qrcode_png()
        now = time.time()
        if png and png.is_file():
            try:
                age = now - png.stat().st_mtime
            except OSError:
                age = 1e9
            if age < stale_seconds and (not seen or png.stat().st_mtime > last_opened):
                seen = True
                last_opened = png.stat().st_mtime
                _open_file(png)
                say("已自动弹出登录二维码（图片查看器），请用手机 QQ 扫码授权。", "green")
                url = _find_qr_decode_url()
                if url:
                    say(f"图片看不清时，可用此链接生成二维码再扫：{url}", "gray")
        if seen and png and (now - last_opened) > stale_seconds:
            break
        time.sleep(poll_interval)


def start_napcat(uin: str | None = None, headless: bool = True) -> bool:
    """启动 QQ 内核（NapCat）。

    两种模式（**实测结论**，不是猜测）：

    - headless=True（**静默模式**，后台常驻抓取用）
      传 uin → NapCat 内部以 `--enable-logging -q <QQ号>` 拉起 QQ。
      `-q` = 免密静默登录（复用本机已保存的登录凭证），
      QQ 主界面**永远不显示**（窗口存在但不可见，强行 ShowWindow 也是黑壳），
      优点是干净不打扰用户；缺点是用户没法在 QQ 里手动转发聊天记录。

    - headless=False（**有界面模式**，用户手动转发用）
      **不传** uin → NapCat 内部以 `--enable-logging`（无 -q）拉起 QQ，
      QQ 客户端显示**正常的登录界面**，用户自己选号/扫码登录。
      注意：此时 OneBot 的 3001 端口要等登录成功后才开
      （NapCat 按登录的那个号加载 onebot11_<QQ号>.json）。

    ★ 同一个 QQ 号不能两个 PC 客户端同时登录（会互踢），
      所以切模式前必须先停掉旧的那个（见 stop_qq_clients）。

    真正的实现放在 qqvc.qqmode 里（面板与启动器是两个进程，共用同一套逻辑）。
    """
    from qqvc import qqmode
    res = qqmode.start_napcat(uin, headless=headless)
    if res.get("ok"):
        say(res.get("msg", "NapCat 已就绪"), "green")
        return True
    say(res.get("msg", "启动 NapCat 失败"), "red")
    if headless:
        say("新电脑首次使用，请先双击运行 install.bat（会自动下载内核）。", "yellow")
    return False


def stop_qq_clients() -> tuple[bool, str]:
    """停掉 NapCat 拉起的 QQ 客户端（切模式前必须做）。

    ★ 同一个 QQ 号不能两个 PC 客户端同时登录（会互踢），
      所以「静默 → 有界面」切换前必须先停掉静默那个。
    不会误杀用户自己双击打开的 QQ（只认 --enable-logging 特征）。
    """
    from qqvc import qqmode
    return qqmode.stop_qq_clients()


def _qq_client_pids() -> list[int]:
    """NapCat 拉起的 QQ 客户端 PID（供启动器内部判断）。"""
    try:
        from qqvc import qqmode
        return qqmode.qq_client_pids()
    except Exception:
        return []


def switch_to_qq_ui(target_qq: str = "") -> tuple[bool, str]:
    """切换到「有界面模式」，让用户能进 QQ 手动转发聊天记录。

    流程（由 qqvc.qqmode 编排）：
      停 bot → 停静默 QQ → 以有界面模式起 QQ（弹登录界面）
      → 等用户登录并校验账号 → 自动重启 bot
    数据（links.json / done.json / needs_link.json）全程不动。
    """
    from qqvc import qqmode
    return qqmode.switch_mode(
        target_qq,
        to_ui=True,
        stop_bot_cb=stop_bot_quiet,
        start_bot_cb=lambda: start_bot(target_qq),
    )


def switch_to_qq_silent(target_qq: str = "") -> tuple[bool, str]:
    """切回「静默模式」（QQ 界面不显示，纯后台抓取）。"""
    from qqvc import qqmode
    return qqmode.switch_mode(
        target_qq,
        to_ui=False,
        stop_bot_cb=stop_bot_quiet,
        start_bot_cb=lambda: start_bot(target_qq),
    )


def bot_running() -> int:
    """返回 bot.js 的 pid，未运行返回 0。

    首选 **心跳**：bot.js 每 15 秒刷新 inbox/status.json 的 heartbeat，
    60 秒不更新即视为已死。这个判据不依赖任何外部命令——
    wmic 已弃用、powershell 在受限环境会被拦、PEB 读取不可靠，
    只有心跳在所有环境下都稳。
    """
    try:
        st = json.loads((INBOX / "status.json").read_text(encoding="utf-8"))
        hb = int(st.get("heartbeat") or 0)
        pid = int(st.get("pid") or 0)
        # 心跳新鲜 且 PID 仍存活（被强杀时 status.json 不会被清理，
        # 只看心跳会误报「还在跑」）
        if hb and pid and (int(time.time() * 1000) - hb) < 60_000 and _pid_alive(pid):
            return pid
    except Exception:
        pass
    try:
        pid = int((LOG_DIR / "bot.pid").read_text(encoding="utf-8").strip())
        if _pid_alive(pid):
            return pid
    except Exception:
        pass
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" "
             "| Where-Object {$_.CommandLine -like '*bot.js*'} "
             "| Select-Object -ExpandProperty ProcessId)"],
            capture_output=True, text=True, timeout=25,
        ).stdout.strip()
        for line in reversed(out.splitlines()):
            line = line.strip()
            if line.isdigit():
                return int(line)
    except Exception:
        pass
    return 0


def _pid_alive(pid: int) -> bool:
    """判断进程是否存活。"""
    if not pid:
        return False
    if os.name == "nt":
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(h)
        return bool(ok) and code.value == 259
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def start_bot(target_qq: str | None = None) -> bool:
    pid = bot_running()
    if pid:
        say(f"已在运行（PID {pid}）", "green")
        return True

    node = find_node()
    if not node:
        say("未找到 Node.js", "red")
        say("请先运行 install.bat，或安装 Node.js 18+", "yellow")
        return False
    say(f"Node: {node}")

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    INBOX.mkdir(parents=True, exist_ok=True)
    env = clean_proxy_env()
    env.update({
        "PYTHONPATH": str(BASE_DIR / "src"),
        "QQVC_INBOX": str(INBOX),
        "QQVC_ROUNDS": os.environ.get("QQVC_ROUNDS", "8"),   # 每轮内部重试次数
        "QQVC_GAP_MS": os.environ.get("QQVC_GAP_MS", "8000"),  # 重试间隔 ms
        "QQVC_SCAN_MIN": os.environ.get("QQVC_SCAN_MIN", "10"),  # 定时回扫分钟
    })
    # 把目标账号告诉 bot：bot 连上后校验登录的号是不是它，不符就拒绝抓取
    if target_qq:
        env["QQVC_TARGET_QQ"] = str(target_qq)
    logf = open(LOG_DIR / "bot.log", "a", encoding="utf-8")
    # ★ 跨进程互斥：面板进程也可能同时想起 bot（切模式后自动恢复），
    #   两个 bot 会同时抢 OneBot 和直链池（links.json / done.json 写冲突）。
    try:
        from qqvc import qqmode
    except Exception:
        qqmode = None
    lock = qqmode.spawn_lock() if qqmode else None
    if lock is not None and not lock.__enter__():
        logf.close()
        say("另一个进程正在启动机器人，稍后重试", "yellow")
        return False
    try:
        subprocess.Popen(
            [node, str(BASE_DIR / "proto" / "bot.js")],
            cwd=str(BASE_DIR), stdout=logf, stderr=subprocess.STDOUT, env=env,
            creationflags=_detach_flags(),
        )
    except Exception:
        if lock is not None:
            lock.__exit__()
        logf.close()
        raise
    # ★ 锁要一直持有到「确认 bot 真的起来了」为止：
    #   刚 Popen 完就放锁的话，bot 还没写第一拍心跳，
    #   另一个进程（面板）此刻判断「没在跑」就会再起一个 → 两个 bot 抢直链池。
    for _ in range(10):
        time.sleep(1)
        pid = bot_running()
        if pid:
            say(f"已启动（PID {pid}）", "green")
            try:
                (LOG_DIR / "bot.pid").write_text(str(pid), encoding="utf-8")
            except Exception:
                pass
            if lock is not None:
                lock.__exit__()
            return True
    if lock is not None:
        lock.__exit__()
    say(f"启动失败，请查看 {LOG_DIR / 'bot.log'}", "red")
    return False


def _panel_pids() -> list[int]:
    """找出所有在跑的面板进程。"""
    pids = []
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" "
             "| Where-Object {$_.CommandLine -like '*qqvc*panel*'} "
             "| Select-Object -ExpandProperty ProcessId)"],
            capture_output=True, text=True, timeout=25,
        ).stdout.strip()
        for line in out.splitlines():
            line = line.strip()
            if line.isdigit():
                pids.append(int(line))
    except Exception:
        pass
    return pids


def start_panel(target_qq: str | None = None) -> bool:
    """启动面板。

    面板是给人看的 UI，一次只需要一个实例。这里直接 spawn 本进程
    （不做 detach）——由 启动.cmd 负责保活：它会等面板进程结束再提示关闭。
    这样行为最可预期，不会出现「启动器说成功了但面板其实没起来」。
    """
    if port_open(PANEL_PORT):
        say(f"已在运行 → http://127.0.0.1:{PANEL_PORT}/", "green")
        return True

    py = find_python()
    if not py:
        say("未找到 Python，面板无法启动", "red")
        say("仍可使用命令行查看状态：qqvc.cmd status", "yellow")
        return False

    env = clean_proxy_env()
    env.update({"PYTHONPATH": str(BASE_DIR / "src"), "QQVC_INBOX": str(INBOX)})
    if target_qq:
        env["QQVC_TARGET_QQ"] = str(target_qq)
    proc = subprocess.Popen(
        [py, "-m", "qqvc", "panel", "--no-browser", "--port", str(PANEL_PORT)],
        cwd=str(BASE_DIR), env=env,
    )
    for _ in range(15):
        time.sleep(1)
        if port_open(PANEL_PORT):
            say(f"已启动 → http://127.0.0.1:{PANEL_PORT}/", "green")
            globals()["_panel_proc"] = proc
            return True
        if proc.poll() is not None:
            say(f"面板进程已退出（返回码 {proc.returncode}），请查看 logs/panel.log", "red")
            return False
    say("面板启动超时", "red")
    return False


def stop_bot_quiet() -> None:
    """静默停止 bot（QQ 掉线时用，不打印任何东西）。"""
    pid = bot_running()
    if pid:
        subprocess.run(["taskkill", "/F", "/PID", str(pid), "/T"], capture_output=True)
        time.sleep(1)
    # 清掉状态文件，避免下次判断时拿到已死进程的残留心跳
    for f in (LOG_DIR / "bot.pid", INBOX / "status.json"):
        try:
            f.unlink()
        except Exception:
            pass


def main() -> int:
    print()
    print(f"{C['cyan']}  ================================================")
    print(f"{C['cyan']}     QQ 群视频自动归集器 · 一键启动")
    print(f"{C['cyan']}  ================================================{C['reset']}")
    say(f"数据目录：{DATA_ROOT}", "gray")

    # 换机后校正 config 里的路径（原来写死的盘可能没了）
    sync_config_paths()

    # ---- 第 0 步：选择要用的 QQ 账号（用户手动授权，不由程序擅自决定）----
    step("1/5", "选择用于抓取的 QQ 账号")
    target_qq = ""
    try:
        sys.path.insert(0, str(BASE_DIR / "src"))
        from qqvc import account as ACC
        preset = os.environ.get("QQVC_TARGET_QQ") or ACC.read_target_qq() or None
        target_qq = ACC.choose_account(interactive=True, preset=preset) or ""
        if target_qq:
            ACC.write_target_qq(target_qq)
            say(f"本次使用账号：{target_qq}", "green")
            say("  抓取只会从这个账号读取，不会碰其它账号。", "gray")
        else:
            say("未选择账号，退出。", "yellow")
            return 1
    except Exception as e:
        say(f"账号选择失败：{e}", "red")
        return 1

    step("2/5", "启动 QQ 内核（NapCat）")
    # 静默模式：传 QQ 号 → NapCat 内部加 -q → 复用本机登录凭证，
    # QQ 主界面不显示，后台安静地抓。
    # 如果本机没有该号的登录凭证，start_napcat 会自动退回有界面模式
    # （弹登录界面让用户手动登录一次）。
    kernel_ok = start_napcat(target_qq, headless=True)
    if not kernel_ok:
        say("内核没起来，无法继续。请先解决内核问题（见上方提示）。", "red")
        print()
        return 1

    # 后台守护：需要手动扫码时自动弹出二维码图片
    # （本机 Electron 登录窗渲染全黑，看不见二维码，必须主动展示）
    threading.Thread(target=auto_show_login_qr, daemon=True).start()

    step("3/5", "等待 QQ 登录（手动授权）")
    logged_in, login_desc = wait_qq_login(force_wait=True)

    # 校验登录的号 == 选的号。不一致说明用户登错了/内核用了别的号，
    # 这时绝不能开抓——否则就变成"随便什么账号都去提取"了。
    if logged_in and target_qq:
        try:
            from qqvc import account as ACC
            ok, detail = ACC.verify_account(target_qq)
            if not ok:
                say(f"账号校验未通过：{detail}", "red")
                say("已停止抓取，避免抓到其它账号的数据。", "red")
                logged_in = False
            else:
                say(f"账号校验通过：{detail}", "green")
        except Exception as e:
            say(f"账号校验异常：{e}", "yellow")

    step("4/5", "启动抓取机器人（伴随 QQ 运行）")
    bot_ok = False
    if logged_in:
        bot_ok = start_bot(target_qq)
    else:
        say("QQ 未登录（或账号不匹配），暂不启动抓取。", "yellow")
        say("  请在 QQ 窗口里登录上面选的账号，然后重新运行「启动.cmd」。", "gray")

    step("5/5", "启动 Web 控制面板")
    panel_ok = start_panel(target_qq)
    if panel_ok:
        webbrowser.open(f"http://127.0.0.1:{PANEL_PORT}/")

    print()
    print(f"{C['cyan']}  ================================================{C['reset']}")
    if bot_ok:
        say(f"全部就绪，正在用 QQ {target_qq} 抓取。", "cyan")
    elif not logged_in:
        say("等待 QQ 登录中…请登录上面选的账号，之后重新运行本程序即会自动抓取。", "yellow")
    else:
        say("抓取未启动，请查看上方提示。", "yellow")
    say(f"控制面板： http://127.0.0.1:{PANEL_PORT}/", "cyan")
    say("命令行查状态：qqvc.cmd status", "gray")
    say(f"日志位置：{LOG_DIR / 'bot.log'}", "gray")
    say(f"视频输出：{OUTPUT_DIR}", "gray")
    print(f"{C['cyan']}  ================================================{C['reset']}")
    print()

    # 持续看护：QQ 掉线 → 停bot；QQ 回来 → 自动重启 bot。
    # 这样抓取真正「伴随 QQ 生命周期」，而不是各跑各的。
    say("已开启 QQ 状态看护：退出 QQ 会暂停抓取，重新登录自动恢复。", "gray")
    watch_qq_session(lambda online: start_bot(target_qq) if online else stop_bot_quiet(),
                     target_qq=target_qq)

    # 面板是这个窗口的生命周期：关窗口 = 关面板。
    # bot 与内核是 detach 的，会继续在后台常驻。
    panel_proc = globals().get("_panel_proc")
    if panel_ok and panel_proc is not None:
        say("（关闭此窗口即关闭控制面板；机器人仍会继续在后台抓取）", "gray")
        try:
            panel_proc.wait()
        except KeyboardInterrupt:
            pass
    return 0 if bot_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())