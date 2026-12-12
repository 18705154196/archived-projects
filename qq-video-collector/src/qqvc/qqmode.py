"""QQ 运行模式：静默抓取 <-> 有界面手动转发。

背景（**实测结论**，不是猜测，也不是文档上写的）：
  NapCat 的启动器 `NapCatWinBootMain.exe` 传 / 不传 QQ 号，行为完全不同：
    - 传 <QQ号>：内部让 QQ.exe 以 `--enable-logging -q <QQ号>` 启动。
      `-q` 是**免密静默登录**（复用本机已保存的登录凭证
      `Tencent Files/nt_qq/global/客户端本地数据目录/Login/.<uin>`），
      QQ 主界面**永远不显示**——窗口 `Chrome_WidgetWin_0` 存在但
      `IsWindowVisible=False`，强行 ShowWindow 出来是纯黑空壳
      （PrintWindow 抓到的图只有标题栏，内容区全黑）。
      -> 适合「后台常驻抓取」，但用户没法在 QQ 里手动转发聊天记录。
    - **不传** QQ 号：QQ.exe 以 `--enable-logging`（无 -q）启动，
      QQ 客户端显示**正常的登录界面**，用户自己选号 / 扫码登录。
      -> 适合「用户要进群把那条记录转发给自己」的场景。
      注意：此时 OneBot 的 3001 端口要等**登录成功之后**才开
      （NapCat 是按登录的那个号去加载 onebot11_<uin>.json 的）。

  ★ 同一个 QQ 号**不允许**两个 PC 客户端同时登录（会互踢），
    所以切换模式前必须先停掉旧的 QQ 实例。

模块职责（启动器 launcher.py 与面板 panel.py 是两个进程，靠本模块共享逻辑）：
  - 记录当前模式到 D 盘 inbox（`qq_mode.json`），两个进程都能读
  - 启动 NapCat（静默 / 有界面两种参数）
  - 停掉 NapCat 拉起的 QQ 客户端（只认 `--enable-logging` 特征，
    不会误杀用户自己双击打开的 QQ）
  - 探测 OneBot 登录态（手写最小 WebSocket 客户端，只用标准库）
  - 编排「切换模式」的全流程（停 bot -> 停 QQ -> 起 QQ -> 等登录 -> 恢复 bot）

磁盘原则：本模块只往 D 盘（inbox）写状态文件，C 盘不落产物。
"""
from __future__ import annotations

import base64
import json
import os
import re
import socket
import subprocess
import threading
import time
from pathlib import Path

# 路径统一由 qqvc.paths 解析（跨机自适应，禁止写死盘符）
try:
    from qqvc.paths import INBOX, NAPCAT_DIR
except ImportError:  # 独立运行
    import sys as _sys
    _sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from qqvc.paths import INBOX, NAPCAT_DIR

ONEBOT_PORT = int(os.environ.get("ONEBOT_PORT", "3001"))

# 模式取值
MODE_SILENT = "silent"   # 静默抓取（-q，QQ 界面不显示）
MODE_UI = "ui"           # 有界面（QQ 弹登录界面，用户可手动转发）

# 模式状态文件：放在 inbox（D 盘），启动器与面板是两个进程，靠它同步。
MODE_FILE = Path(INBOX) / "qq_mode.json"

# 切换到有界面模式后，等用户手动登录的最长时间（分钟）
UI_LOGIN_WAIT_MIN = int(os.environ.get("QQVC_UI_LOGIN_WAIT_MIN", "10"))

# 「正在切换」标记的存活上限（秒）。
# 用途：进程被强杀（断电 / 任务管理器结束）时，finally 来不及清标记，
#   qq_mode.json 里会残留 switching=true —— 那样看护线程会永远不再自动
#   拉起 bot（表现为「抓取莫名其妙再也不恢复了」）。
#   所以按时间戳给标记加上限：超过这个时间就算过期，直接当没在切换。
#   取值要大于「最长切换耗时」（UI_LOGIN_WAIT_MIN 分钟 + 起停开销），
#   切换过程中会定期刷新时间戳，所以这里留足余量即可。
SWITCHING_TTL_SEC = int(os.environ.get(
    "QQVC_SWITCHING_TTL_SEC", str(UI_LOGIN_WAIT_MIN * 60 + 600)))

# 登录成功后，等「看护线程把 bot 拉起来」的最长时间（秒）。
# 启动器里有个看护线程：QQ 一掉线就停 bot、登录回来就自动起 bot。
# 切模式时我们也会自己起 bot，所以先给它一点时间，避免起两个。
BOT_HANDOFF_WAIT_SEC = int(os.environ.get("QQVC_BOT_HANDOFF_WAIT_SEC", "20"))


# --------------------------------------------------------------------------
# 通用小工具
# --------------------------------------------------------------------------
def clean_proxy_env() -> dict:
    """必须清代理：否则 Node/QQNT 下载腾讯 CDN 会被劫持成 502。"""
    env = dict(os.environ)
    for k in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY",
              "https_proxy", "http_proxy", "all_proxy"):
        env.pop(k, None)
    return env


def port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.8) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        return s.connect_ex((host, port)) == 0


# 终端配色（与 launcher 保持一致，方便两个进程的输出长得一样）
C = {
    "cyan": "\033[96m", "green": "\033[92m", "yellow": "\033[93m",
    "red": "\033[91m", "gray": "\033[90m", "reset": "\033[0m",
}


def say(msg: str, color: str = "gray") -> None:
    """输出一行提示（color 缺省为灰色）。"""
    print(f"  {C.get(color, '')}{msg}{C['reset']}", flush=True)


# --------------------------------------------------------------------------
# 模式状态（两个进程共享，写在 D 盘 inbox）
# --------------------------------------------------------------------------
def read_mode() -> dict:
    """读取当前模式状态。

    返回 {"mode": "silent"|"ui", "uin": str, "updatedAt": float,
          "note": str, "switching": bool}
    读不到就按静默模式算（默认行为最安全：不动用户的 QQ）。

    ★ switching 标记会按时间自动过期（SWITCHING_TTL_SEC）：
      进程被强杀时 finally 来不及清标记，会残留 switching=true，
      让看护线程永远不再自动拉起 bot。过期即视为「没在切换」。
    """
    try:
        raw = json.loads(MODE_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw.setdefault("mode", MODE_SILENT)
            raw.setdefault("uin", "")
            raw.setdefault("updatedAt", 0)
            raw.setdefault("note", "")
            switching = bool(raw.get("switching"))
            if switching:
                age = time.time() - float(raw.get("updatedAt") or 0)
                if age > SWITCHING_TTL_SEC:
                    switching = False
            raw["switching"] = switching
            return raw
    except Exception:
        pass
    return {"mode": MODE_SILENT, "uin": "", "updatedAt": 0,
            "note": "", "switching": False}


def write_mode(mode: str, uin: str = "", note: str = "",
               switching: bool | None = None) -> dict:
    """写入模式状态。返回写入后的字典。

    switching=True 表示「正在切换中」——看护线程看到这个标记会
    暂停自动拉起 bot，避免和切换流程抢方向盘（起两个 bot）。
    switching=None 表示「保持当前值不变」（调用方不关心这个标记时用）。
    """
    if switching is None:
        switching = bool(read_mode().get("switching"))
    data = {
        "mode": MODE_UI if mode == MODE_UI else MODE_SILENT,
        "uin": str(uin or ""),
        "updatedAt": time.time(),
        "note": str(note or ""),
        "switching": bool(switching),
    }
    try:
        MODE_FILE.parent.mkdir(parents=True, exist_ok=True)
        MODE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                             encoding="utf-8")
    except Exception:
        pass
    return data


def is_switching() -> bool:
    """当前是否正在切换模式（切换期间不要自动起 bot）。"""
    return bool(read_mode().get("switching"))


def _refresh_switching() -> None:
    """刷新「正在切换」标记的时间戳（切换过程中定期调用）。

    只在**确实处于切换中**时才写盘，避免无谓的磁盘写。
    """
    try:
        st = read_mode()
        if not st.get("switching"):
            return
        write_mode(st.get("mode", MODE_SILENT), st.get("uin", ""),
                   st.get("note", ""), switching=True)
    except Exception:
        pass


def is_ui_mode() -> bool:
    """当前是否处于「有界面模式」。"""
    return read_mode().get("mode") == MODE_UI


# --------------------------------------------------------------------------
# OneBot 登录态探测（手写最小 WebSocket 客户端，只用标准库）
# --------------------------------------------------------------------------
def probe_qq_login(timeout: float = 4.0) -> dict:
    """问 OneBot 要登录信息，判断 QQ 是否真的登录了。

    两个关键点：
      1. 3001 端口开着不代表登录了——NapCat 的 OneBot 服务未登录时也在跑，
         但 get_login_info 会失败。必须以「拿到 user_id」为准。
      2. OneBot v11 是 **WebSocket** 协议，不是裸 TCP，必须先做
         RFC 6455 握手（自己实现，避免为了启动器多引入一个依赖）。

    返回 {"loggedIn": bool, "qq": str, "nickname": str, "detail": str}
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
                    return {"loggedIn": False, "detail": "WebSocket 握手失败"}
                resp += chunk
            if b"101" not in resp.split(b"\r\n")[0]:
                return {"loggedIn": False, "detail": "OneBot 未提供 WebSocket 服务"}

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
                    return {"loggedIn": False, "detail": "OneBot 无响应"}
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
                    return {"loggedIn": False, "detail": "OneBot 断开连接"}
                if op not in (0x1, 0x2):
                    continue
                try:
                    d = json.loads(body.decode("utf-8", "replace"))
                except Exception:
                    continue
                if d.get("echo") != "probe":
                    # NapCat 连上后会先主动推 lifecycle 事件，必须跳过
                    continue
                data = d.get("data") or {}
                uid = data.get("user_id") or data.get("qq")
                if uid:
                    return {"loggedIn": True, "qq": str(uid),
                            "nickname": data.get("nickname") or "", "detail": ""}
                return {"loggedIn": False, "detail": "QQ 未登录"}
            return {"loggedIn": False, "detail": "OneBot 无响应"}
    except ConnectionRefusedError:
        return {"loggedIn": False, "detail": "内核未启动"}
    except (socket.timeout, TimeoutError):
        return {"loggedIn": False, "detail": "OneBot 无响应"}
    except OSError as e:
        return {"loggedIn": False, "detail": f"连接失败：{e}"}
    except Exception as e:
        return {"loggedIn": False, "detail": f"探测异常：{e}"}


# --------------------------------------------------------------------------
# 进程管理（Windows：taskkill / subprocess，不用 psutil）
# --------------------------------------------------------------------------
def qq_alive() -> bool:
    """「NapCat 拉起的 QQ 实例」是否还活着（启动器或 QQ.exe 任一在即可）。

    ★ 性能：这里**一次 PowerShell 调用**同时查两个进程名，
      而不分别调 qq_client_pids() + napcat_pids()（那是两次调用，
      实测每次约 1.2 秒，等待登录的轮询里会明显拖慢节奏）。

    返回 False 时也可能只是 PowerShell 被安全策略拦了——
    所以调用方要配合「OneBot 端口是否开着」一起判断，
    不能单看这一个信号。
    """
    try:
        script = (
            "(Get-CimInstance Win32_Process -Filter "
            "\"Name='QQ.exe' OR Name='NapCatWinBootMain.exe' OR Name='NapCat.exe'\" "
            "| Where-Object {$_.Name -ne 'QQ.exe' -or $_.CommandLine -like "
            "'*--enable-logging*'} "
            "| Select-Object -ExpandProperty ProcessId)"
        )
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True, text=True, timeout=25,
        ).stdout.strip()
    except Exception:
        return False
    for line in out.splitlines():
        if line.strip().isdigit():
            return True
    return False


def _list_pids(image_name: str, cmdline_like: str = "") -> list[int]:
    """按进程名（可选命令行特征）列出 PID。

    用 PowerShell 的 Win32_Process 查询——wmic 已弃用，
    而这里只是「找进程」，被拦了就退化成空列表（不影响主流程）。
    cmdline_like 非空时，只返回命令行里含该片段的进程。
    """
    try:
        script = (
            "(Get-CimInstance Win32_Process -Filter "
            f"\"Name='{image_name}'\" "
            "| Where-Object {$_.CommandLine -like "
            f"'*{cmdline_like}*'}} "
            "| Select-Object -ExpandProperty ProcessId)"
        )
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True, text=True, timeout=25,
        ).stdout.strip()
    except Exception:
        return []
    pids = []
    for line in out.splitlines():
        line = line.strip()
        if line.isdigit():
            pids.append(int(line))
    return pids


def qq_client_pids() -> list[int]:
    """NapCat 拉起的 QQ 客户端进程 PID。

    判据 = 命令行里含 `--enable-logging`：
      - NapCat 启动的 QQ 一定有这个参数（静默模式还多一个 -q）；
      - 用户自己双击打开的 QQ **没有**这个参数 -> 不会被误杀。
    """
    return _list_pids("QQ.exe", "--enable-logging")


def _napcat_cache_dir() -> Path | None:
    """NapCat 的 cache 目录（二维码图片存在这里）。路径带版本号，运行时找。"""
    cands = sorted(NAPCAT_DIR.glob(
        "NapCat.*.Shell/versions/*/resources/app/napcat/cache"), reverse=True)
    for c in cands:
        if c.is_dir():
            return c
    return None


def qrcode_png_path() -> Path | None:
    """当前 NapCat 生成的登录二维码图片路径（没有则 None）。"""
    cache = _napcat_cache_dir()
    if not cache:
        return None
    p = cache / "qrcode.png"
    return p if p.is_file() else None


def qrcode_png_bytes(max_age: float = 180.0) -> bytes | None:
    """读二维码图片（PNG 字节），供面板直接内嵌显示。

    max_age：二维码有时效（一般 1~3 分钟），太旧的不要，
    否则用户扫了会提示"二维码已失效"。
    """
    p = qrcode_png_path()
    if not p:
        return None
    try:
        if max_age > 0 and (time.time() - p.stat().st_mtime) > max_age:
            return None
        return p.read_bytes()
    except OSError:
        return None


def qrcode_text() -> str:
    """从 NapCat 日志里抠出「二维码解码 URL」。

    NapCat 在有界面模式启动时会把二维码写到 stdout，日志形如：
        二维码解码URL: https://txz.qq.com/p?k=...&f=[QQ号已脱敏]
    手机 QQ 里直接打开这个链接也能登录（不用扫码），
    在「电脑界面渲染不出来」的情况下是很实用的备选。
    """
    logs = sorted(NAPCAT_DIR.glob("NapCat.*.Shell/versions/*/resources/app/"
                                  "napcat/logs/*.log"), reverse=True)
    logs += sorted(NAPCAT_DIR.glob("NapCat.*.Shell/versions/*/resources/app/"
                                   "napcat/*.log"), reverse=True)
    # ★ 我们自己落盘的 NapCat 运行日志（最新在后）
    try:
        idx = INBOX / "napcat_log.txt"
        if idx.is_file():
            p = Path(idx.read_text(encoding="utf-8").strip())
            if p.is_file():
                logs.append(p)
    except OSError:
        pass
    # 兜底：napcat-logs 目录下最近几个
    try:
        for p in sorted((INBOX.parent / "napcat-logs").glob("*.log"),
                        reverse=True)[:3]:
            logs.append(p)
    except OSError:
        pass
    pat = re.compile(r"https://txz\.qq\.com/p\?[^\s\"']+")
    for lg in reversed(logs):
        try:
            if not lg.is_file():
                continue
            data = lg.read_bytes().decode("utf-8", "replace")
        except OSError:
            continue
        m = pat.findall(data)
        if m:
            return m[-1]
    return ""


def show_qq_window(timeout: float = 20.0) -> bool:
    """把 QQ 主窗口唤出并置于前台。

    ★ 这是「有界面模式」能不能用的关键。
      QQ（Electron 架构）启动后主窗口 `Chrome_WidgetWin_0` 一开始是
      **隐藏**状态（`IsWindowVisible=False`），只缩在托盘里。
      不主动 ShowWindow 的话，用户在屏幕上什么都看不到——
      之前"QQ 界面找不到了"就是这么来的。

    ★★ 千万别用 `SetForegroundWindow` / `BringWindowToTop` / `SetWindowPos`：
      实测在本机上**会直接把 QQ 弄崩**（进程瞬间消失，3001 也不开）。
      只用温和的 `ShowWindow(SW_SHOW)` 就够了——
      实测有界面模式下 QQ 启动约 1 分钟后窗口会**自己**变成
      visible=True（`MainWindowHandle` 非零），用户屏幕上就能看到登录框。

    返回 True = 找到窗口并已请求显示。
    """
    try:
        import ctypes
        import ctypes.wintypes as wt
    except Exception:
        return False

    u = ctypes.windll.user32
    pids = set(qq_client_pids())
    if not pids:
        return False

    found: list[int] = []
    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

    def _cb(hwnd, _l):
        pid = wt.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids:
            cn = ctypes.create_unicode_buffer(256)
            u.GetClassNameW(hwnd, cn, 256)
            if "Chrome_WidgetWin" in cn.value:
                found.append(hwnd)
        return True

    deadline = time.time() + max(1.0, timeout)
    while time.time() < deadline:
        found.clear()
        try:
            u.EnumWindows(enum_proc(_cb), 0)
        except Exception:
            return False
        if found:
            break
        time.sleep(1)

    if not found:
        return False

    ok = False
    for hwnd in found:
        try:
            if not u.IsWindowVisible(hwnd):
                u.ShowWindow(hwnd, 5)      # SW_SHOW（温和，不会崩）
            # 只提升 Z 序到最前，**不改位置和尺寸**
            #（SetWindowPos 带 SWP_NOMOVE|SWP_NOSIZE 实测安全；
            #   带坐标/尺寸反而会让这个 Electron QQ 崩掉）
            u.SetWindowPos(ctypes.c_void_p(hwnd), ctypes.c_void_p(0),
                           0, 0, 0, 0, 0x0003)   # SWP_NOSIZE|SWP_NOMOVE
            ok = True
        except Exception:
            continue
    return ok


def napcat_pids() -> list[int]:
    """NapCat 启动器进程 PID。"""
    pids = _list_pids("NapCatWinBootMain.exe")
    if not pids:
        pids = _list_pids("NapCat.exe")
    return pids


def qq_clients_clean() -> tuple[bool, str]:
    """判断「NapCat 拉起的 QQ 实例」是否已彻底清空。

    三个判据必须同时满足：
      1. 没有 NapCat 启动器进程
      2. 没有带 `--enable-logging` 的 QQ.exe
      3. OneBot 端口已关闭

    ★ 第 3 条最容易漏：QQ 进程退出后 3001 端口还会**滞留一小段时间**
      （内核线程收尾），这段时间里旧实例的 OneBot 仍能应答
      `get_login_info`。如果此时起第二个 QQ，就会出现
      「旧实例假成功 -> 新实例同号互踢 -> 两个都退出」的诡异现象。
    """
    nap = napcat_pids()
    qq = qq_client_pids()
    port = port_open(ONEBOT_PORT)
    if nap or qq or port:
        return False, (f"残留：启动器 {nap or '无'} / QQ {qq or '无'} / "
                       f"{ONEBOT_PORT} 端口 {'仍开' if port else '已关'}")
    return True, "QQ 实例与 OneBot 端口均已清空"


def stop_qq_clients(timeout: float = 25.0, retries: int = 3) -> tuple[bool, str]:
    """停掉 NapCat 拉起的 QQ 客户端（切模式前必须做）。

    ★ 同一个 QQ 号不能两个 PC 客户端同时登录，否则会互踢，
      所以「静默 -> 有界面」切换前必须先停掉静默那个。

    ★ 「停干净」在这里是**可验证的契约**，不是「taskkill 没报错就算成功」：
      杀掉之后反复复查 `qq_clients_clean()`，确认进程树和 3001 端口
      都真的空了才算成功；多轮重试仍不干净就返回 ok=False，
      由调用方中止切换——绝不在「半死状态」上再起第二个 QQ。
      （实测踩过：旧实例 OneBot 残留导致假登录成功，
        新起的 UI 实例随后同号互踢整体退出。）

    只杀带 `--enable-logging` 的 QQ.exe 与 NapCat 启动器，
    不会误伤用户自己打开的 QQ 客户端。

    返回 (ok, msg)：ok=False 表示仍有残留，**调用方必须中止切换**。
    """
    killed = 0
    detail = "未知"
    for attempt in range(max(1, retries)):
        for pid in napcat_pids():
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True)
            killed += 1
        for pid in qq_client_pids():
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True)
            killed += 1

        # 等进程树消失 + 3001 端口释放（QQ 退出后端口才关）
        deadline = time.time() + timeout / max(1, retries)
        while time.time() < deadline:
            clean, detail = qq_clients_clean()
            if clean:
                return True, f"已停止 {killed} 个 QQ/内核进程，端口已释放"
            time.sleep(0.5)

        if attempt + 1 < retries:
            say(f"QQ 实例尚未清干净（{detail}），重试停止…", "yellow")
            time.sleep(1.5)

    clean, detail = qq_clients_clean()
    if clean:
        return True, f"已停止 {killed} 个 QQ/内核进程，端口已释放"
    return False, (f"未能彻底停止 QQ 实例（{detail}）。"
                   f"为避免同号互踢，已中止切换；"
                   f"请手动结束 QQ 进程后重试")


# --------------------------------------------------------------------------
# 启动 NapCat
# --------------------------------------------------------------------------
def _find_boot() -> Path | None:
    """找 NapCat 启动器（路径随版本变，运行时找，不能写死）。

    ★ 判据：**启动器必须和 QQ.exe 在同一个目录**。
      启动器是这么拉起 QQ 的：`<同目录>\\QQ.exe --enable-logging [-q <QQ号>]`。
      `napcat/bootmain/` 里没有 QQ.exe，用它启动会 `Error Code: 2`，
      表现为「未检测到 QQ 进程」。真正可用的是 `napcat/NapCat.<ver>.Shell/`。
    """
    cands: list[Path] = []
    try:
        from qqvc import account as ACC
        boot = ACC.find_napcat_boot()
        if boot:
            cands.append(boot)
    except Exception:
        pass
    cands += [NAPCAT_DIR / "NapCatWinBootMain.exe",
              NAPCAT_DIR / "bootmain" / "NapCatWinBootMain.exe"]
    cands += sorted(NAPCAT_DIR.glob("NapCat.*.Shell/NapCatWinBootMain.exe"),
                    reverse=True)
    cands += sorted(NAPCAT_DIR.glob(
        "NapCat.*.Shell/versions/*/resources/app/napcat/NapCatWinBootMain.exe"),
        reverse=True)

    existing = [c for c in cands if c.is_file()]
    # 优先：同目录有 QQ.exe
    for c in existing:
        if (c.parent / "QQ.exe").is_file():
            return c
    return existing[0] if existing else None


def start_napcat(uin: str | None = None, headless: bool = True,
                 allow_ui_fallback: bool = True) -> dict:
    """启动 QQ 内核（NapCat）。

    headless=True （**静默模式**，后台常驻抓取）
        传 uin -> 内部变成 `--enable-logging -q <uin>`，
        复用本机登录凭证静默登录，QQ 主界面不显示。
    headless=False（**有界面模式**，用户手动转发）
        **不传** uin -> QQ 显示正常登录界面，用户自己登录。

    allow_ui_fallback：静默模式起不来时，是否自动退回有界面模式。
        首次使用（新电脑没凭证）需要这个兜底；但「回滚」场景不能开——
        否则回滚又弹回有界面模式，等于没回滚。

    返回 {"ok": bool, "msg": str, "mode": "silent"|"ui"}
    """
    if headless and port_open(ONEBOT_PORT):
        # 已经在跑了（可能是用户手动开的有界面 QQ）——不要重复起，
        # 更不要覆盖当前的模式标记。
        return {"ok": True, "msg": f"OneBot 已在运行（{ONEBOT_PORT} 端口正常）",
                "mode": read_mode().get("mode", MODE_SILENT)}

    boot = _find_boot()
    if not boot:
        return {"ok": False, "msg": f"未找到 NapCat 启动器：{NAPCAT_DIR}",
                "mode": MODE_SILENT}

    if uin:
        # 换账号时必须先备好该账号的 OneBot 配置——
        # NapCat 的配置按 QQ 号命名，没配置就不会开 3001 端口。
        # ★ 有界面模式也要备：用户是在界面上登录的，但 NapCat 登录成功后
        #   只会按「登录的那个号」加载 onebot11_<QQ号>.json，缺了就永远连不上。
        try:
            from qqvc import account as ACC
            ok, msg = ACC.ensure_onebot_config(uin, ONEBOT_PORT)
            say(f"OneBot 配置：{msg}" if ok else f"OneBot 配置异常：{msg}")
            ACC.disable_auto_login(uin)
        except Exception as e:
            say(f"OneBot 配置准备失败：{e}")

    args = [str(boot)]
    if headless:
        if not uin:
            return {"ok": False, "msg": "静默模式必须指定 QQ 号（-q 需要账号）",
                    "mode": MODE_SILENT}
        args.append(str(uin))   # -> 内部变成 `--enable-logging -q <uin>`
    # ★ 脱离当前控制台（CREATE_NO_WINDOW | DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP）。
    #   不用 CREATE_NEW_CONSOLE：那会在桌面上弹一个黑漆漆的控制台窗口，
    #   干扰「有界面模式」的用户体验（用户以为那是 QQ 界面）。
    #   DETACHED_PROCESS 只影响控制台，不影响 QQ 的 GUI 窗口照常显示。
    # ★ 只用 CREATE_NO_WINDOW（隐藏控制台）+ CREATE_NEW_PROCESS_GROUP，
    #   **不要** DETACHED_PROCESS（10-22 实测教训）：
    #   DETACHED_PROCESS 让 bootmain 完全没有控制台 → QQ.exe 拿着
    #   --enable-logging 找不到可继承的控制台，就自己 AllocConsole
    #   → 桌面/任务栏多出一个黑日志窗口（乱码、还关不掉内核）。
    #   CREATE_NO_WINDOW 给 bootmain 一个**隐藏**控制台，QQ 继承它写日志，
    #   不再弹可见窗口。GUI 窗口显示不受影响（那只跟 -q 与否有关）。
    flags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    )
    # ★ 把 NapCat 的 stdout/stderr 落到 D 盘日志文件。
    #   原因（实测）：NapCat 配置文件里 fileLog=false，**日志不落盘**，
    #   只往 stdout 打。而有界面模式下 stdout 里有关键信息：
    #     - 登录二维码的「解码 URL」（手机 QQ 直接打开就能登录）
    #     - 快速登录候选账号列表
    #     - 启动失败的报错
    #   不落盘就全丢了，用户只能对着黑屏发呆。
    log_dir = INBOX.parent / "napcat-logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"napcat_{int(time.time())}.log"
        log_fh = open(log_path, "ab", buffering=0)
    except OSError:
        log_fh = None
        log_path = None

    try:
        subprocess.Popen(args, cwd=str(boot.parent),
                         env=clean_proxy_env(), creationflags=flags,
                         stdout=log_fh, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL)
    except Exception as e:
        if log_fh:
            try:
                log_fh.close()
            except OSError:
                pass
        return {"ok": False, "msg": f"启动 NapCat 失败：{e}", "mode": MODE_UI}
    finally:
        # 父进程这边可以关掉句柄，子进程已继承
        if log_fh:
            try:
                log_fh.close()
            except OSError:
                pass
    # 记录最新日志路径，供 qrcode_text() 去找
    if log_path:
        try:
            (INBOX / "napcat_log.txt").write_text(str(log_path),
                                                  encoding="utf-8")
        except OSError:
            pass

    if headless:
        # 静默模式：等 OneBot 端口起来（说明已复用凭证登录成功）
        for _ in range(30):
            time.sleep(2)
            if port_open(ONEBOT_PORT):
                write_mode(MODE_SILENT, uin or "", "静默抓取中",
                           switching=read_mode().get("switching", False))
                return {"ok": True, "msg": "NapCat 已就绪（静默模式）",
                        "mode": MODE_SILENT}
        # 静默起不来（多半是本机没有该号的登录凭证）-> 退回有界面模式
        if not allow_ui_fallback:
            return {"ok": False,
                    "msg": "静默登录未成功（可能本机没有该号的登录凭证）",
                    "mode": MODE_SILENT}
        say("静默登录未成功（可能本机没有该号的登录凭证），切换到有界面模式…")
        stop_qq_clients()
        res = start_napcat(uin, headless=False)
        return res

    # 有界面模式：3001 端口要等用户登录成功才开，只确认 QQ 进程起来了
    for _ in range(15):
        time.sleep(2)
        if qq_client_pids():
            write_mode(MODE_UI, uin or "", "有界面模式，等待用户登录",
                       switching=read_mode().get("switching", False))
            # ★ 必须主动把窗口唤出来：QQ（Electron 架构）启动后主窗口
            #   是**隐藏**状态（Chrome_WidgetWin_0, vis=False），
            #   只跑到托盘里。不 ShowWindow 的话用户看不到任何东西，
            #   就会以为"界面又丢了"——这正是之前踩的坑。
            shown = show_qq_window()
            if shown:
                say("QQ 窗口已唤出并置于前台", "green")
            else:
                say("QQ 已启动，但没能自动唤出窗口——请看托盘里的 QQ 图标，"
                    "双击打开", "yellow")
            return {"ok": True, "msg": "QQ 已启动（登录界面已弹出）",
                    "mode": MODE_UI}
    return {"ok": False, "msg": "未检测到 QQ 进程，请检查是否被安全软件拦截",
            "mode": MODE_UI}


# --------------------------------------------------------------------------
# 切换编排
# --------------------------------------------------------------------------
def bot_running() -> bool:
    """bot 是否在跑。

    判据与 launcher.bot_running / panel.bot_status 一致：
      1. inbox/status.json 里的 heartbeat 60 秒内更新过
         且记录的 PID 仍存活；
      2. 兜底：logs/bot.pid 里的 PID 仍存活
         （bot 刚起来还没写第一拍心跳时的窗口）。

    为什么要两份判据：切换流程要在「停 bot -> 换 QQ -> 起 bot」之后
    确认 bot 真的回来了，只看心跳会在这 1~2 秒的窗口里误判为「没跑」，
    于是起第二个 bot。
    """
    try:
        st = json.loads((Path(INBOX) / "status.json").read_text(encoding="utf-8"))
        hb = int(st.get("heartbeat") or 0)
        pid = int(st.get("pid") or 0)
        if hb and pid and (int(time.time() * 1000) - hb) < 60_000 and _pid_alive(pid):
            return True
    except Exception:
        pass
    # 兜底：pid 文件
    try:
        from qqvc.paths import BASE_DIR
        fpid = int((Path(BASE_DIR) / "logs" / "bot.pid").read_text(encoding="utf-8").strip())
        if _pid_alive(fpid):
            return True
    except Exception:
        pass
    return False


def _pid_alive(pid: int) -> bool:
    """判断进程是否存活（Windows 用 OpenProcess，非 Windows 用 os.kill）。"""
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


def _wait_login(wait_min: int, target_qq: str = "",
                cred_snapshot: dict | None = None,
                stable_sec: float = 6.0) -> tuple[bool, str]:
    """等用户完成登录，并校验登录的号 == 目标号。

    校验很重要：用户可能在界面上登了别的号，
    那样抓到的就是别人账号的群消息——宁可不做。

    ★ 为什么不能只等 OneBot 端口：
      有界面模式下，NapCat 是按**登录的那个号**去加载 onebot11_<uin>.json 的。
      如果用户登了别的号、而那个号没有 OneBot 配置 -> 3001 端口永远不开，
      只能干等到超时。所以这里同时盯 QQ 的登录凭证目录
      （`Tencent Files/nt_qq/global/客户端本地数据目录/Login/.<uin>`，
      登录后会出现对应文件），一旦发现登的不是目标号就立刻报错，
      不让用户白等。

    ★ 抗「旧实例假成功」：
      调用方（_do_switch）已经用 `stop_qq_clients()` 保证切换前
      QQ 进程树与 3001 端口**都是空的**，所以这里一旦看到
      `loggedIn=True`，那个 OneBot 必然属于本次新起的实例。
      再加一道 `stable_sec` 稳定性确认：登录后继续观察若干秒，
      要求 QQ 进程仍在、端口仍开——实测过「登录成功后 QQ 整体退出」
      的情况，这一步能把它变成失败并走回滚，而不是留下一个
      带 stale `connected: True` 的僵尸 bot。

    cred_snapshot：切换开始时的凭证目录快照（uin -> mtime）。
      只有「快照之后才出现/更新」的账号才算本次登录的号，
      否则本机残留的其它账号凭证会造成误报。
    """
    deadline = time.time() + max(1, wait_min) * 60
    hit: tuple[float, dict] | None = None
    gone_rounds = 0
    while time.time() < deadline:
        # 刷新 switching 标记的时间戳——
        # 「正在切换」标记有 TTL（防止进程被强杀后残留），
        # 但一次切换可能等用户扫码好几分钟，
        # 不刷新的话会在切换还没结束时就过期，
        # 看护线程就会以为「没在切换」，跟切换流程抢方向盘。
        _refresh_switching()

        # ★ 便宜的检查先做：
        #   端口没开 -> OneBot 一定没登录成功，**不要**去跑 WebSocket 探测
        #   （探测一个没监听的端口要等满 timeout，4 秒一轮太慢）。
        if not port_open(ONEBOT_PORT, timeout=0.4):
            if hit is not None:
                return False, f"QQ 登录后又掉线（{hit[1].get('qq') or '未知'}）"
            # 端口没开时，进程还在不在决定是不是「QQ 整个退出了」
            if not qq_alive():
                gone_rounds += 1
                if gone_rounds >= 3:
                    return False, ("QQ 客户端已退出（未完成登录）。"
                                   "请重新点「打开 QQ 界面手动转发」再试一次")
            else:
                gone_rounds = 0
            # 端口还没开，但凭证目录里出现了「新登录」的其它账号 -> 大概率登错号了
            if target_qq:
                recent = _newly_logged_uin(cred_snapshot)
                if recent and recent != target_qq:
                    return False, (f"检测到你登录的是 QQ {recent}，与目标 {target_qq} 不一致。"
                                   f"请退出 QQ 客户端后重新点「打开 QQ 界面手动转发」，"
                                   f"用 {target_qq} 登录")
            # 每 10 秒把 QQ 窗口重新提到最前一次（见下方注释）
            _ensure_window_ticks = getattr(_wait_login, "_ticks", 0) + 1
            _wait_login._ticks = _ensure_window_ticks
            if _ensure_window_ticks % 5 == 1:
                try:
                    show_qq_window(timeout=3)
                except Exception:
                    pass
            time.sleep(2)
            continue

        # 端口开了 -> 认真探测登录信息
        info = probe_qq_login(timeout=2.0)
        if info.get("loggedIn"):
            actual = str(info.get("qq") or "")
            if target_qq and actual != target_qq:
                return False, (f"登录的是 QQ {actual}，与目标 {target_qq} 不一致，"
                               f"已停止恢复抓取")
            hit = (time.time(), dict(info))
        elif hit is not None:
            # 曾经登录成功，现在又掉线了 -> 视为失败（实例可能被踢/退出）
            return False, f"QQ 登录后又掉线（{hit[1].get('qq') or '未知'}）"
        else:
            # 端口开着但还没登录（OneBot 服务已起，QQ 未登录）——继续等
            hit = None

        if hit is not None:
            # 稳定期：QQ 进程还在 + OneBot 端口仍开 + 登录信息不变，才算真成功
            ok_stable = True
            for _ in range(int(max(1, stable_sec))):
                time.sleep(1)
                if not port_open(ONEBOT_PORT, timeout=0.4):
                    ok_stable = False
                    break
                probe = probe_qq_login(timeout=2.0)
                if not probe.get("loggedIn") or \
                        str(probe.get("qq") or "") != str(hit[1].get("qq") or ""):
                    ok_stable = False
                    break
            if ok_stable:
                uin = hit[1].get("qq") or ""
                nick = hit[1].get("nickname") or ""
                return True, f"QQ {uin}{' · ' + nick if nick else ''} 登录成功"
            return False, "QQ 登录后未保持在线（内核或客户端已退出）"

        time.sleep(2)
    return False, f"等待登录超过 {wait_min} 分钟仍未完成"
    return False, f"等待登录超过 {wait_min} 分钟仍未完成"


def _login_cred_snapshot() -> dict:
    """QQ 登录凭证目录的快照：{uin: mtime}。

    目录：`Tencent Files/nt_qq/global/客户端本地数据目录/Login/.<uin>`
    QQ 登录成功后会出现对应文件。
    """
    out: dict = {}
    try:
        from qqvc.paths import QQ_DATA_ROOT
    except Exception:
        return out
    login_dir = Path(QQ_DATA_ROOT) / "nt_qq" / "global" / "客户端本地数据目录" / "Login"
    try:
        for f in login_dir.iterdir():
            if f.name.startswith(".") and f.name[1:].isdigit():
                try:
                    out[f.name[1:]] = f.stat().st_mtime
                except OSError:
                    pass
    except OSError:
        pass
    return out


def _newly_logged_uin(snapshot: dict | None) -> str:
    """相对快照，**新出现或被更新**的账号 = 本次登录的号。找不到返回空。"""
    if snapshot is None:
        return ""
    cur = _login_cred_snapshot()
    changed = [uin for uin, mt in cur.items()
               if uin not in snapshot or mt > snapshot.get(uin, 0) + 1]
    if not changed:
        return ""
    return max(changed, key=lambda u: cur.get(u, 0))


def switch_mode(target_qq: str, to_ui: bool = True,
                stop_bot_cb=None, start_bot_cb=None,
                wait_min: int = UI_LOGIN_WAIT_MIN,
                on_phase=None) -> tuple[bool, str]:
    """在「静默抓取」与「有界面手动转发」之间切换。

    to_ui=True （切到有界面）：
        1. 停 bot（links.json / done.json / needs_link.json 等数据一律不动）
        2. 停掉静默模式的 QQ 实例（同一号不能两个客户端同时登录）
        3. 以有界面模式启动 QQ（不传 uin -> 弹登录界面）
        4. 等用户登录，并校验登录的号 == target_qq
        5. 自动重启 bot（这样新下发的直链能被抓回来）

    to_ui=False（切回静默）：
        1. 停 bot
        2. 停掉有界面的 QQ 实例
        3. 以静默模式启动 QQ（传 uin -> -q）
        4. 等 OneBot 端口就绪
        5. 重启 bot

    stop_bot_cb / start_bot_cb：调用方注入的「停/起 bot」回调
    （启动器与面板各有一套 bot 进程管理，不能在这里写死）。
    on_phase(phase, message)：阶段回调，用于把进度回显到面板。
    """
    def phase(name: str, message: str) -> None:
        say(message)
        if on_phase:
            try:
                on_phase(name, message)
            except Exception:
                pass

    target_qq = str(target_qq or "").strip()

    # ★ 跨进程互斥：启动器和面板是两个进程，都可能发起切换。
    #   两个切换同时跑会互相把对方的 QQ 停掉，QQ 会反复重启。
    #   判据 = 磁盘上的 switching 标记（另一个进程设的）。
    #   注意本进程刚设的标记不算，所以要在设标记**之前**判断。
    if is_switching():
        return False, "另一个进程正在切换 QQ 运行模式，请稍候…"

    # ★ 标记「正在切换」：看护线程看到这个标记会暂停自动起 bot，
    #   避免和下面的编排抢方向盘（起两个 bot 抢同一个 OneBot）。
    cur = read_mode()
    write_mode(cur.get("mode", MODE_SILENT), target_qq or cur.get("uin", ""),
               "正在切换模式…", switching=True)
    try:
        return _do_switch(target_qq, to_ui, stop_bot_cb, start_bot_cb,
                          wait_min, phase)
    finally:
        # 无论成功失败都要清掉标记，否则看护线程会永远不自动拉起 bot
        st = read_mode()
        write_mode(st.get("mode", MODE_SILENT), target_qq or st.get("uin", ""),
                   st.get("note", ""), switching=False)


def _do_switch(target_qq: str, to_ui: bool, stop_bot_cb, start_bot_cb,
               wait_min: int, phase) -> tuple[bool, str]:
    """切换模式的实际流程（由 switch_mode 包裹，负责开关 switching 标记）。"""

    phase("stop_bot", "正在停止后台抓取…")
    if stop_bot_cb:
        try:
            stop_bot_cb()
        except Exception as e:
            phase("error", f"停止抓取失败：{e}")
            return False, f"停止抓取失败：{e}"

    phase("stop_qq", "正在停止当前 QQ 实例…")
    ok, msg = stop_qq_clients()
    phase("stop_qq", msg)

    # ★ 停不干净就绝不起第二个 QQ。
    #   旧实例的 OneBot 还在应答 get_login_info 时，
    #   新实例一登录就会同号互踢，两个一起退出，
    #   表现为「面板说登录成功，但端口关了、QQ 进程没了」。
    if not ok:
        phase("error", msg)
        phase("rollback", "正在尝试恢复后台抓取…")
        try:
            res0 = start_napcat(target_qq or None, headless=True,
                                allow_ui_fallback=False)
            if res0.get("ok"):
                _handoff_bot(start_bot_cb)
                phase("done", "已恢复原静默抓取")
        except Exception as e:
            phase("rollback", f"恢复失败：{e}")
        return False, msg

    if to_ui:
        phase("start_qq", "正在以有界面模式启动 QQ（会弹出登录界面）…")
        res = start_napcat(target_qq or None, headless=False)
        if not res.get("ok"):
            phase("error", f"启动 QQ 失败：{res.get('msg')}")
            return False, res.get("msg", "启动 QQ 失败")
        write_mode(MODE_UI, target_qq, "有界面模式，等待用户登录",
                   switching=True)

        # 快照登录凭证目录：之后新出现/更新的账号 = 本次登录的号
        cred_snapshot = _login_cred_snapshot()
        phase("wait_login", "请在 QQ 界面里完成登录（可扫码）…")
        ok, detail = _wait_login(wait_min, target_qq, cred_snapshot)
        if not ok:
            phase("error", detail)
            # ★ 回滚：不能让后台抓取因为用户没登录而长期停摆。
            #   停掉有界面的 QQ -> 静默模式重起（-q 复用凭证，一般直接就绪）
            #   -> 恢复 bot。这样即使用户放弃扫码，抓取也照常。
            phase("rollback", "正在回滚到静默模式…")
            try:
                stop_qq_clients()
                res2 = start_napcat(target_qq or None, headless=True,
                                    allow_ui_fallback=False)
                if res2.get("ok"):
                    write_mode(MODE_SILENT, target_qq,
                               "已回滚到静默抓取中", switching=True)
                    _handoff_bot(start_bot_cb)
                    phase("done", "已回滚到静默模式，抓取已恢复")
                    return False, f"{detail}（已自动回滚到静默模式，抓取已恢复）"
                phase("rollback", f"回滚未能启动静默内核：{res2.get('msg')}")
            except Exception as e:
                phase("rollback", f"回滚失败：{e}")
            return False, detail
        phase("wait_login", f"[OK] {detail}")

        # 登录成功后 QQ 主界面可能还在托盘里（Electron 窗口默认隐藏），
        # 再唤一次，保证用户马上能看到群列表。
        if show_qq_window():
            phase("wait_login", "[OK] QQ 主界面已置于前台")

        phase("start_bot", "登录成功，正在恢复后台抓取…")
        _handoff_bot(start_bot_cb)
        phase("done", "已恢复抓取，现在可以在 QQ 界面里手动转发群消息了")
        return True, "已切换到有界面模式，登录成功并恢复抓取"

    # 切回静默
    phase("start_qq", "正在以静默模式启动 QQ…")
    res = start_napcat(target_qq or None, headless=True)
    if not res.get("ok"):
        phase("error", f"启动 QQ 失败：{res.get('msg')}")
        return False, res.get("msg", "启动 QQ 失败")
    # ★ 模式标记要跟实际启动结果一致：
    #   静默起不来时 start_napcat 会自动兜底成「有界面模式」，
    #   这时若还硬写 MODE_SILENT，面板会显示「静默抓取中」，
    #   而实际上 QQ 界面是开着的——用户看着面板会懵。
    actual_mode = res.get("mode") or MODE_SILENT
    write_mode(actual_mode, target_qq,
               "静默抓取中" if actual_mode == MODE_SILENT
               else "静默启动未成功，已退回有界面模式", switching=True)

    phase("start_bot", "正在恢复后台抓取…")
    _handoff_bot(start_bot_cb)
    phase("done", "已切回静默抓取模式")
    return True, "已切回静默抓取模式"


def _handoff_bot(start_bot_cb) -> None:
    """恢复 bot：先给看护线程一点时间自己拉起，避免起两个。

    启动器里有个看护线程（QQ 登录回来自动起 bot），
    面板和启动器是两个进程，都会想「起 bot」——必须防重。

    防重手段（两道）：
      1. 交叉锁文件（放在 D 盘 inbox，跨进程互斥）
      2. 起之前再确认一次 bot 是否已经在跑
    """
    if start_bot_cb is None:
        return
    deadline = time.time() + BOT_HANDOFF_WAIT_SEC
    while time.time() < deadline:
        if bot_running():
            return
        time.sleep(1)
    if bot_running():
        return
    # 交叉锁：面板与启动器是两个进程，同一时刻只允许一个去起 bot
    if not _acquire_spawn_lock():
        return
    try:
        # 拿到锁后再确认一次（可能刚被别人起了）
        if bot_running():
            return
        start_bot_cb()
    except Exception:
        pass
    finally:
        _release_spawn_lock()


# 起 bot 的交叉锁（跨进程）。放 D 盘 inbox，不占 C 盘。
_LOCK_DIR = Path(INBOX) / ".bot_spawn.lock"

# ★ 进程内可重入计数（按线程计）。
#   原因：切换流程 qqmode._handoff_bot 会先拿锁，再调用调用方的
#   start_bot_cb；而调用方的 start_bot（panel.start_bot /
#   launcher.start_bot）内部**也会**再拿一次同一把锁。
#   如果锁不可重入，这里就会自己等自己（30 秒超时），
#   结果 bot 永远起不来——而且日志上很难看出原因。
#   用可重入计数：同线程内嵌套拿锁直接放行，跨进程才真正互斥。
_LOCK_LOCAL = threading.local()


def _lock_depth() -> int:
    """当前线程持有的锁层数。"""
    return int(getattr(_LOCK_LOCAL, "depth", 0))


def _acquire_spawn_lock(timeout: float = 30.0) -> bool:
    """拿不到锁就返回 False（说明别的进程正在起 bot）。"""
    depth = _lock_depth()
    if depth > 0:
        # 同线程内重入：直接放行（外层负责最终释放）
        _LOCK_LOCAL.depth = depth + 1
        return True
    deadline = time.time() + timeout
    while True:
        try:
            # ★ exist_ok 必须是 False！
            #   exist_ok=True 时目录已存在也不报错，锁就形同虚设
            #   （两个进程会同时拿到"锁"，一起起 bot）。
            #   父目录用 parents=True 保证能建，
            #   但叶子目录必须靠 FileExistsError 来判断"别人已经拿走了"。
            _LOCK_DIR.mkdir(parents=True, exist_ok=False)
            _LOCK_LOCAL.depth = 1
            return True
        except FileExistsError:
            # 可能是上次的残留锁（进程被强杀留下的）-> 超过 2 分钟就当过期
            try:
                age = time.time() - _LOCK_DIR.stat().st_mtime
                if age > 120:
                    _force_release_stale_lock()
                    continue
            except OSError:
                pass
            if time.time() > deadline:
                return False
            time.sleep(0.5)
        except OSError:
            return False


def _release_spawn_lock() -> None:
    """释放起 bot 的交叉锁（支持进程内重入计数）。

    ★ 只有**自己持有**时才去删目录——
      否则会把别的进程正在持有的锁删掉，互斥就失效了。
    """
    depth = _lock_depth()
    if depth <= 0:
        # 本线程没持有：什么都不做（不能删别人的锁）
        return
    if depth > 1:
        _LOCK_LOCAL.depth = depth - 1
        return
    _LOCK_LOCAL.depth = 0
    try:
        _LOCK_DIR.rmdir()
    except OSError:
        pass


def _force_release_stale_lock() -> None:
    """强制删掉残留的锁目录（只在确认过期时调用）。"""
    try:
        _LOCK_DIR.rmdir()
    except OSError:
        pass


class spawn_lock:
    """起 bot 的跨进程互斥锁（上下文管理器）。

    面板和启动器是两个进程，谁都可能想「起 bot」——
    静态资源（直链池 / 进度）被两个 bot 同时写会打架，
    所以用 D 盘上的目录锁做互斥。

    用法：
        with qqmode.spawn_lock():
            subprocess.Popen(...)
    """

    def __init__(self, timeout: float = 30.0):
        self.timeout = timeout
        self.acquired = False

    def __enter__(self) -> bool:
        self.acquired = _acquire_spawn_lock(self.timeout)
        return self.acquired

    def __exit__(self, *_exc) -> None:
        if self.acquired:
            _release_spawn_lock()
