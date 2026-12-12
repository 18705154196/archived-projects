"""本地 Web 控制面板（零第三方依赖，只用 Python 标准库）。

为什么要自己写而不用 FastAPI/Flask：
 换笔记本零安装成本是硬需求（用户明确要求「打包成可复制去别的电脑上也能操作」）。
  标准库 http.server 足够支撑单页控制台，还省掉了一整层依赖与版本坑。

提供的能力：
  GET  /                     控制台页面
  GET  /api/status           机器人状态 + 统计 + 待重试数
  GET  /api/logs?n=200最近 N 行日志
  GET  /api/videos           已归档视频列表
  POST /api/scan             立即触发一次全量抓取
  POST /api/retry            清空失败黑名单并立即重试
  POST /api/bot/start|stop   启停抓取进程
  POST /api/qq-ui            切到「有界面模式」-> 弹 QQ 登录界面，供手动转发
  POST /api/qq-silent        切回「静默模式」-> QQ 界面不显示，纯后台抓
  POST /api/open-output      在文件管理器打开输出目录
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

BASE_DIR = Path(__file__).resolve().parents[2]
PROTO_DIR = BASE_DIR / "proto"
LOGS_DIR = BASE_DIR / "logs"
CONFIG_DIR = BASE_DIR / "config"
ONE_BOT_PORT = int(os.environ.get("ONEBOT_PORT", "3001"))

# inbox 统一由 qqvc.paths 解析（跨机自适应，与 bot.js 保持一致）
try:
    from qqvc.paths import INBOX
except ImportError:  # 独立运行
    import sys as _sys
    _sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from qqvc.paths import INBOX
LOG_FILE = LOGS_DIR / "bot.log"

# QQ 运行模式（静默 / 有界面）——与启动器共用 qqvc.qqmode，
# 状态落在 D 盘 inbox/qq_mode.json，两个进程都能读。
try:
    from qqvc import qqmode as QQMODE
except ImportError:  # 独立运行
    QQMODE = None


# --------------------------------------------------------------------------
def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def read_jsonl(path: Path) -> list[dict]:
    out: list[dict] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    except Exception:
        pass
    return out


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"


_PID_FILE = LOGS_DIR / "bot.pid"


def _pid_alive(pid: int) -> bool:
    """跨平台判断进程是否存活。"""
    if not pid:
        return False
    if os.name == "nt":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(h)
        return bool(ok) and code.value == STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False

def bot_status() -> dict:
    """判断 bot 是否在运行。

    判据 = **心跳新鲜 且 PID 仍存活**：
      - 心跳：bot.js 每 15 秒刷新 inbox/status.json 里的 heartbeat，
        60 秒不更新 = 进程已经不在了；
      - PID 存活：进程被强杀（taskkill /F）时status.json 不会被清理，
        心跳会短暂"看起来还新鲜"，必须用 PID 存活做二次确认。

    为什么不用枚举进程：wmic 已弃用、powershell 在受限环境会被拦、
    走 PEB 读命令行不可靠。只有心跳 + PID 是全环境都稳的方案。

    返回 {"running": bool, "pid": int, "stale": bool, "status": dict}
    """
    status = read_json(INBOX / "status.json", {}) or {}
    hb = int(status.get("heartbeat") or 0)
    now = int(time.time() * 1000)
    fresh = bool(hb) and (now - hb) < 60_000
    pid = int(status.get("pid") or 0)
    alive = bool(pid) and _pid_alive(pid)

    if fresh and alive:
        return {"running": True, "pid": pid, "stale": False, "status": status}
    if alive:
        # 进程在，但心跳没更新——刚启动还没写第一拍，或写文件的间隔里
        return {"running": True, "pid": pid, "stale": True, "status": status}

    # pid 不在：可能刚启动还没写 status.json，用 pid 文件再确认一次
    try:
        fpid = int(_PID_FILE.read_text().strip())
        if _pid_alive(fpid):
            return {"running": True, "pid": fpid, "stale": True, "status": status}
    except Exception:
        pass

    # 最后兜底：扫系统进程（需要 powershell，可能被拦/较慢）
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" "
             "| Where-Object {$_.CommandLine -like '*bot.js*'} "
             "| Select-Object -First 1 -ExpandProperty ProcessId)"],
            capture_output=True, text=True, timeout=15,
        ).stdout.strip()
        if out and out.splitlines():
            spid = int(out.splitlines()[-1].strip())
            if _pid_alive(spid):
                return {"running": True, "pid": spid, "stale": True, "status": status}
    except Exception:
        pass
    return {"running": False, "pid": 0, "stale": False, "status": status}


def find_bot_pid() -> int:
    """bot.js 的进程号；未运行返回 0。"""
    return bot_status()["pid"]


def target_qq() -> str:
    """当前用于抓取的 QQ 号。

    优先级：环境变量 QQVC_TARGET_QQ -> config/config.json 的 target_qq。
    面板和启动器是兄弟进程，各自有环境变量，所以这个函数要两处都查。
    """
    t = os.environ.get("QQVC_TARGET_QQ", "").strip()
    if t:
        return t
    try:
        from qqvc.account import read_target_qq
        return read_target_qq()
    except Exception:
        return ""


def start_bot() -> tuple[bool, str]:
    if find_bot_pid():
        return False, "机器人已在运行"
    node = find_node()
    if not node:
        return False, "未找到 Node.js，请先运行 install.bat"
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items()
           if k.lower() not in ("https_proxy", "http_proxy", "all_proxy")}
    env["PYTHONPATH"] = str(BASE_DIR / "src")
    env.setdefault("QQVC_ROUNDS", "8")
    env.setdefault("QQVC_GAP_MS", "8000")
    env.setdefault("QQVC_SCAN_MIN", "10")
    env["QQVC_INBOX"] = str(INBOX)
    # 目标账号要透传给 bot：bot 连上后会校验登录的号 == 目标号，不符就退出。
    target = target_qq()
    if target:
        env["QQVC_TARGET_QQ"] = target
    logf = open(LOG_FILE, "a", encoding="utf-8")
    # 脱离面板进程自身的控制台，否则面板一关 bot 就被连带回收
    flags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    )
    # ★ 跨进程互斥：启动器里的看护线程也可能同时想起 bot，
    #   两个 bot 会同时抢 OneBot 和直链池（links.json / done.json 写冲突）。
    lock = QQMODE.spawn_lock() if QQMODE else None
    if lock is not None:
        if not lock.__enter__():
            logf.close()
            return False, "另一个进程正在启动机器人，稍后再试"
    try:
        proc = subprocess.Popen(
            [node, str(PROTO_DIR / "bot.js")],
            cwd=str(BASE_DIR), stdout=logf, stderr=subprocess.STDOUT, env=env,
            creationflags=flags,
        )
    except Exception:
        if lock is not None:
            lock.__exit__()
        logf.close()
        raise
    _PID_FILE.write_text(str(proc.pid), encoding="utf-8")
    # ★ 锁要一直持有到「确认 bot 真的起来了」为止。
    #   刚 Popen 完就放锁的话，bot 还没写第一拍心跳，
    #   启动器的看护线程此刻判断「没在跑」就会再起一个 -> 两个 bot 抢直链池。
    #   （bot 起来后会写 status.json + logs/bot.pid）
    for _ in range(12):
        time.sleep(1)
        if bot_status()["running"]:
            if lock is not None:
                lock.__exit__()
            return True, f"已启动（PID {proc.pid}）"
    if lock is not None:
        lock.__exit__()
    return True, f"已启动（PID {proc.pid}，正在等待首次心跳）"


def stop_bot() -> tuple[bool, str]:
    pid = find_bot_pid()
    if not pid:
        # 没进程也要顺手清掉残留状态文件
        for f in (_PID_FILE, INBOX / "status.json"):
            try:
                f.unlink()
            except Exception:
                pass
        return False, "机器人未在运行"
    subprocess.run(["taskkill", "/F", "/PID", str(pid), "/T"], capture_output=True)
    time.sleep(1)
    for f in (_PID_FILE, INBOX / "status.json"):
        try:
            f.unlink()
        except Exception:
            pass
    return True, f"已停止（PID {pid}）"


def find_node() -> str:
    """找 Node.js：优先 node_modules 自带的，其次 PATH。"""
    for name in ("node.exe",):
        local = PROTO_DIR / "node_modules" / ".bin" / name
        if local.exists():
            return str(local)
    from shutil import which
    hit = which("node")
    if hit:
        return hit
    # WorkBuddy 自带运行时（便携版会拷进来）
    bundled = BASE_DIR / "runtime" / "node" / "node.exe"
    if bundled.exists():
        return str(bundled)
    return ""


def trigger_scan() -> tuple[bool, str]:
    """触发一次立即抓取：重启 bot 让它走一遍启动补抓。"""
    running = find_bot_pid()
    if running:
        return False, "机器人正在运行，等它下一轮定时回扫即可（默认 10 分钟）"
    ok, msg = start_bot()
    return ok, msg if ok else msg


def clear_badlist() -> tuple[bool, str]:
    """清空失败黑名单，让下次扫描全部重试。"""
    p = INBOX / "unfetchable.jsonl"
    try:
        n = len(read_jsonl(p))
        if p.exists():
            p.unlink()
        return True, f"已清空 {n} 条失败记录，下次扫描将全部重试"
    except Exception as e:
        return False, f"清空失败：{e}"


# --------------------------------------------------------------------------
# QQ 运行模式：静默抓取 <-> 有界面手动转发
# --------------------------------------------------------------------------
# 切换流程（qqmode 统一编排，两个进程共用同一套逻辑）：
#   停 bot -> 停当前 QQ 实例 -> 以目标模式重启 QQ -> 等登录 -> 自动恢复 bot
#
# 关键约束：切换要**异步**跑——有界面模式要等用户扫码登录，
# 可能要好几分钟，HTTP 请求不能被阻塞住（否则浏览器一直转圈、
# 甚至超时断开，前端拿不到结果）。所以这里开后台线程跑，
# 前端靠 /api/status 里的 qqMode / qqSwitchMsg 轮询进度。

_switch_lock = threading.Lock()
_switch_state = {"running": False, "msg": "", "phase": ""}


def _switch_progress(phase: str, message: str) -> None:
    """qqmode 的阶段回调：把进度记到内存，供 /api/status 读取。"""
    _switch_state["phase"] = phase
    _switch_state["msg"] = message


def _run_switch(to_ui: bool) -> None:
    """后台线程：真正执行模式切换。"""
    try:
        qqmode = QQMODE
        if qqmode is None:
            raise RuntimeError("qqmode 模块不可用")
        tq = target_qq()
        qqmode.switch_mode(
            tq,
            to_ui=to_ui,
            stop_bot_cb=lambda: stop_bot(),
            start_bot_cb=lambda: start_bot(),
            on_phase=_switch_progress,
        )
    except Exception as e:
        _switch_state["phase"] = "error"
        _switch_state["msg"] = f"切换失败：{e}"
    finally:
        _switch_state["running"] = False


def start_switch(to_ui: bool) -> tuple[bool, str]:
    """发起一次模式切换（立即返回，实际工作在后台线程）。

    to_ui=True  -> 切到有界面模式（弹 QQ 登录界面，用户可手动转发）
    to_ui=False -> 切回静默模式（QQ 界面不显示，纯后台抓）
    """
    with _switch_lock:
        # ★ 除了本进程的状态，还要看**磁盘上的** switching 标记：
        #   启动器（另一个进程）也可能正在切换（命令行 qqvc mode ui）。
        #   只看内存状态的话，两个进程会同时切 -> 互相把对方的 QQ 停掉。
        if _switch_state["running"] or (QQMODE and QQMODE.is_switching()):
            return False, "正在切换中，请稍候…"
        _switch_state["running"] = True
        _switch_state["phase"] = "start"
        _switch_state["msg"] = "正在切换…"
    t = threading.Thread(target=_run_switch, args=(to_ui,), daemon=True)
    t.start()
    if to_ui:
        return True, "正在切到有界面模式：QQ 登录界面会弹出来，登录后抓取会自动恢复"
    return True, "正在切回静默模式"


def qq_mode_status() -> dict:
    """当前 QQ 运行模式 + 切换进度（供面板显示）。"""
    mode = "silent"
    note = ""
    switching = bool(_switch_state["running"])
    if QQMODE:
        try:
            st = QQMODE.read_mode()
            mode = st.get("mode", "silent")
            note = st.get("note", "")
            # 磁盘上的标记也算数：启动器进程在切换时，面板这边也要显示进度
            switching = switching or bool(st.get("switching"))
        except Exception:
            pass
    return {
        "mode": mode,
        "isUi": mode == "ui",
        "note": note,
        "switching": switching,
        "switchPhase": _switch_state["phase"],
        "switchMsg": _switch_state["msg"],
    }


# --------------------------------------------------------------------------
def probe_qq_login(timeout: float = 4.0) -> dict:
    """问 OneBot 要登录信息，判断 QQ 是否登录。

    与 launcher._ws_probe_login 同源（手写最小 WebSocket 客户端，
    只用标准库，保证换机零安装）。面板用它显示真实登录态，
    避免用户看到「机器人已停止」却不知道是没登录。
    """
    import base64

    key = base64.b64encode(os.urandom(16)).decode()
    try:
        with socket.create_connection(("127.0.0.1", ONE_BOT_PORT), timeout=timeout) as s:
            s.settimeout(timeout)
            hs = (f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{ONE_BOT_PORT}\r\n"
                  f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
                  f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
            s.sendall(hs.encode())
            resp = b""
            while b"\r\n\r\n" not in resp:
                c = s.recv(1024)
                if not c:
                    return {"loggedIn": False, "detail": "内核未启动"}
                resp += c
            if b"101" not in resp.split(b"\r\n")[0]:
                return {"loggedIn": False, "detail": "OneBot 未提供 WebSocket 服务"}

            payload = json.dumps({"action": "get_login_info", "params": {},
                                  "echo": "p"}).encode()
            mask = os.urandom(4)
            masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            n = len(payload)
            hdr = bytes([0x81, 0x80 | n]) if n < 126 else bytes([0x81, 0x80 | 126]) + n.to_bytes(2, "big")
            s.sendall(hdr + mask + masked)

            # 3) 读响应帧。**注意**：连上后 NapCat 会先主动推 lifecycle 事件，
            #    所以必须循环读到带我们 echo 的那帧，不能只读第一帧。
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
                if op == 0x8:
                    return {"loggedIn": False, "detail": "OneBot 断开连接"}
                if op not in (0x1, 0x2):
                    continue
                try:
                    d = json.loads(body.decode("utf-8", "replace"))
                except Exception:
                    continue
                if d.get("echo") != "p":
                    continue  # lifecycle 等其他事件，跳过
                data = d.get("data") or {}
                uid = data.get("user_id")
                if uid:
                    return {"loggedIn": True, "qq": str(uid),
                            "nickname": data.get("nickname") or ""}
                return {"loggedIn": False, "detail": "QQ 未登录"}
            return {"loggedIn": False, "detail": "OneBot 无响应"}
    except ConnectionRefusedError:
        return {"loggedIn": False, "detail": "内核未启动"}
    except Exception as e:
        return {"loggedIn": False, "detail": str(e)[:60]}


def gather_status() -> dict:
    status = read_json(INBOX / "status.json", {})
    done = read_json(INBOX / "done.json", {})
    bad = read_jsonl(INBOX / "unfetchable.jsonl")
    bs = bot_status()
    pid = bs["pid"]
    qq = probe_qq_login()
    # 目标账号 vs 实际登录账号：必须一致，否则可能抓到别的账号的数据
    target_qq = os.environ.get("QQVC_TARGET_QQ", "").strip()
    if not target_qq:
        try:
            from qqvc.account import read_target_qq
            target_qq = read_target_qq()
        except Exception:
            target_qq = ""
    actual_qq = str(qq.get("qq") or "") if qq.get("loggedIn") else ""
    account_match = (not target_qq) or (bool(actual_qq) and actual_qq == target_qq)
    # QQ 运行模式：静默抓取 / 有界面（可手动转发）
    mode = qq_mode_status()
    st = {
        "running": bs["running"],
        "pid": pid,
        "qq": qq,
        "targetQQ": target_qq,
        "actualQQ": actual_qq,
        "accountMatch": account_match,
        "qqUiMode": mode["isUi"],
        "qqMode": mode["mode"],
        "qqModeNote": mode["note"],
        "qqSwitching": mode["switching"],
        "qqSwitchMsg": mode["switchMsg"],
        "status": status,
        "doneCount": len(done),
        "pendingCount": len(bad),
        "pending": bad[-15:],
        # 待补直链的群转发：这些 fid 从未被转发到私聊过，程序借不到直链，
        # 需要用户手动在群里把那条转发"转发给自己"，程序随即就能抓到。
        "needsLink": read_json(INBOX / "needs_link.json", []),
        "linkPool": len(read_json(INBOX / "links.json", {})),
        "inbox": str(INBOX),
        "outputDir": output_dir(),
        "serverTime": datetime.now().isoformat(timespec="seconds"),
    }
    # 索引统计
    db = CONFIG_DIR / "index.db"
    if db.exists():
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
            cur = con.cursor()
            cur.execute(
                "SELECT status, COUNT(*), COALESCE(SUM(size),0) FROM collected GROUP BY status"
            )
            rows = cur.fetchall()
            con.close()
            st["index"] = [{"status": r[0], "count": r[1], "size": r[2]} for r in rows]
            st["totalSize"] = sum(r[2] for r in rows)
            st["totalSizeText"] = human_size(st["totalSize"])
        except Exception as e:
            st["index"] = []
            st["indexError"] = str(e)
    return st


def output_dir() -> str:
    """当前输出目录。

    便携版出厂时 config.json 的 output_dir 是空的（不写死本机盘符），
    此时按统一规则取可用磁盘（D -> F -> 程序目录/data）。
    """
    cfg = read_json(CONFIG_DIR / "config.json", {})
    p = str(cfg.get("output_dir") or "").strip()
    if p:
        return p
    try:
        from qqvc.paths import OUTPUT_DIR
        return str(OUTPUT_DIR)
    except Exception:
        return str(BASE_DIR / "data" / "output")


def list_videos(limit: int = 100) -> list[dict]:
    out_dir = Path(output_dir())
    proto = out_dir / "协议端"
    base = proto if proto.is_dir() else out_dir
    items: list[dict] = []
    try:
        for f in base.rglob("*.mp4"):
            try:
                st = f.stat()
            except OSError:
                continue
            items.append({
                "name": f.name,
                "rel": str(f.relative_to(base)),
                "size": st.st_size,
                "sizeText": human_size(st.st_size),
                "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
            })
    except Exception:
        pass
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return items[:limit]


def tail_log(n: int = 200) -> list[str]:
    try:
        lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-n:]
    except Exception:
        return []


# --------------------------------------------------------------------------
PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>QQ 视频归集器</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;background:#f5f6f8;color:#1a1a1a;padding:20px}
h1{font-size:20px;margin-bottom:4px}
.sub{color:#888;font-size:12px;margin-bottom:18px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-bottom:18px}
.card{background:#fff;border:1px solid #e6e6e6;border-radius:10px;padding:16px}
.card .label{font-size:12px;color:#888;margin-bottom:6px}
.card .value{font-size:22px;font-weight:600}
.card .hint{font-size:11px;color:#aaa;margin-top:4px}
.ok{color:#0a8f4d}.bad{color:#d33}.warn{color:#e08a00}
.bar{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:18px}
button{background:#4a7cf7;color:#fff;border:0;padding:10px 18px;border-radius:8px;font-size:13px;cursor:pointer;font-family:inherit}
button:hover{background:#3b6ae0}button:disabled{background:#ccc;cursor:not-allowed}
button.ghost{background:#fff;color:#333;border:1px solid #ddd}
.panel{background:#fff;border:1px solid #e6e6e6;border-radius:10px;padding:16px;margin-bottom:18px}
.panel h2{font-size:14px;margin-bottom:12px}
#log{background:#1e1e1e;color:#d4d4d4;font-family:Consolas,Monaco,monospace;font-size:12px;
     padding:14px;border-radius:8px;max-height:420px;overflow:auto;white-space:pre-wrap;line-height:1.6}
table{width:100%;border-collapse:collapse;font-size:12px}
th,td{text-align:left;padding:7px 8px;border-bottom:1px solid #f0f0f0}
th{color:#888;font-weight:500}
#msg{position:fixed;top:16px;right:16px;background:#1a1a1a;color:#fff;padding:10px 18px;
     border-radius:8px;font-size:13px;opacity:0;transition:.25s;pointer-events:none;z-index:99}
#msg.show{opacity:1}
</style></head><body>
<h1>QQ 视频归集器</h1>
<div class="sub" id="sub">加载中…</div>

<div class="panel" style="padding:10px 16px;background:#eef4ff;border-color:#cfe0ff;font-size:12px;color:#33518a">
  抓取<b>伴随 QQ 运行</b>：QQ 未登录时不抓取；退出 QQ 会自动暂停，重新登录自动恢复。<br>
  抓取账号<b>由你选择</b>：启动时先选 QQ 号，再手动登录授权；程序只从这个账号读取，不会碰其它账号。
</div>
<div class="panel" id="acctBar" style="padding:10px 16px;font-size:12px;display:none"></div>

<div class="grid" id="cards"></div>

<div class="bar">
  <button onclick="act('bot/start')">启动抓取</button>
  <button onclick="act('bot/stop')">停止抓取</button>
  <button class="ghost" onclick="act('scan')">立即抓取一轮</button>
  <button class="ghost" onclick="act('retry')">重试全部失败项</button>
  <button class="ghost" onclick="refresh()">刷新</button>
</div>

<div class="panel" id="modeBar" style="padding:12px 16px;font-size:12px;display:none"></div>

<div class="panel" id="qrPanel" style="padding:12px 16px;font-size:12px;display:none;background:#f0f8ff;border-color:#91d5ff">
  <b>📱 用手机 QQ 扫下面这个码登录</b>
  <span style="color:#888">（电脑上的 QQ 窗口如果没弹出来或显示异常，就用这个码；扫完抓取会自动恢复）</span>
  <div style="margin-top:10px;display:flex;gap:16px;align-items:flex-start;flex-wrap:wrap">
    <img id="qrImg" alt="QQ 登录二维码" style="width:180px;height:180px;image-rendering:pixelated;border:1px solid #d9d9d9;border-radius:4px;background:#fff">
    <div style="flex:1;min-width:220px">
      <div id="qrTip" style="color:#555">正在获取二维码…</div>
      <div id="qrUrl" style="margin-top:8px;word-break:break-all;color:#096dd9"></div>
      <div style="margin-top:8px">
        <button class="ghost" onclick="loadQr(true)">刷新二维码</button>
      </div>
    </div>
  </div>
</div>

<div class="panel" style="padding:12px 16px;background:#fff8e6;border-color:#ffe1a8;font-size:12px;color:#7a5200">
  <b>需要手动转发群里的视频？请用「手机 QQ」操作</b>（电脑端转发已停用，不再需要）：
  <br>在手机 QQ 打开对应群 -> 找到下方列出的那条记录 -> <b>转发 -> 发给本程序用的 QQ 号</b>（就是"转发给自己"）。
  <br>发完后程序会立刻抓到并归到群名下，这条提示也会<b>自动消失</b>。
</div>
<div class="bar" style="display:none">
  <button id="btnQQui" onclick="act('qq-ui')">打开 QQ 界面手动转发</button>
  <button id="btnQQsilent" class="ghost" onclick="act('qq-silent')">切回静默模式</button>
</div>

<div class="panel"><h2>待重试的视频（服务端还没给直链，会持续重试直到成功）</h2>
<div id="pending" style="font-size:12px;color:#888">—</div></div>

<div class="panel"><h2>需要你手动转发一下的群聊天记录
<span style="font-weight:400;font-size:11px;color:#999">
（这些记录里的视频，QQ 服务端暂时没给直链，程序借不到。
你在群里把那条记录<b>转发给自己</b>，程序就能立刻抓到并归到群名下）</span></h2>
<div id="needsLink" style="font-size:12px;color:#888">—</div></div>

<div class="panel"><h2>最近抓取的视频</h2>
<table><thead><tr><th>文件</th><th>大小</th><th>时间</th></tr></thead>
<tbody id="videos"></tbody></table></div>

<div class="panel"><h2>运行日志</h2><div id="log">加载中…</div></div>

<div id="msg"></div>
<script>
function toast(t){const m=document.getElementById('msg');m.textContent=t;m.classList.add('show');
  setTimeout(()=>m.classList.remove('show'),2600)}
async function api(p,o){const r=await fetch('/api/'+p,o);return r.json()}
async function act(a){
  const r=await api(a,{method:'POST'});
  toast(r.message||'ok');setTimeout(refresh,1200);
  // 模式切换是异步的（要等用户登录），多刷几次让进度可见
  if(a==='qq-ui'||a==='qq-silent'){
    for(let i=0;i<10;i++){await new Promise(r=>setTimeout(r,2000));await refresh();}
  }
}
// ★ 登录二维码：NapCat 有界面模式启动后会把二维码写到 cache/qrcode.png，
//   这里直接把它内嵌显示出来。电脑上的 QQ 窗口渲染不出来时，这是唯一靠谱的登录方式。
let qrTimer=null;
async function loadQr(force){
  const pn=document.getElementById('qrPanel');
  if(!pn) return;
  const st=await api('status');
  const need=st.qqUiMode && !(st.qq&&st.qq.loggedIn);
  if(!need){ pn.style.display='none'; if(qrTimer){clearInterval(qrTimer);qrTimer=null;} return; }
  pn.style.display='block';
  const info=await api('qrcode/info');
  const img=document.getElementById('qrImg');
  const tip=document.getElementById('qrTip');
  const u=document.getElementById('qrUrl');
  if(info&&info.url){
    u.innerHTML='或直接点这个链接登录：<a href="'+info.url+'" target="_blank">'+info.url+'</a>';
  }else{ u.textContent=''; }
  // 强制刷新时加时间戳破缓存
  const url='/api/qrcode'+(force?('?t='+Date.now()):'');
  img.onload=function(){ tip.textContent='[OK] 二维码已就绪，请用手机 QQ 扫码'; };
  img.onerror=function(){ tip.textContent='二维码还没生成，稍等几秒再点「刷新二维码」'; };
  img.src=url;
  // 每 5 秒自动换一次（二维码有时效）
  if(!qrTimer){ qrTimer=setInterval(function(){ if(document.getElementById('qrPanel').style.display!=='none') loadQr(true); },5000); }
}

async function refresh(){
  const s=await api('status');
  document.getElementById('sub').textContent =
    `输出目录 ${s.outputDir} ｜ inbox ${s.inbox} ｜ 服务器时间 ${s.serverTime.replace('T',' ')}`;

  const st=s.status||{}, qq=s.qq||{};
  const botTxt = s.running ? '运行中' : (qq.loggedIn ? '未启动' : '待登录');
  const botCls = s.running ? 'ok' : (qq.loggedIn ? 'warn' : 'bad');
  const botHint= s.running ? ('PID '+s.pid) : (qq.loggedIn ? '点上方按钮启动' : '扫码登录后自动开始');
  // 账号一致性提示条：目标号 vs 实际登录号
  const ab=document.getElementById('acctBar');
  if(s.targetQQ){
    if(!s.accountMatch){
      ab.style.display='block';
      ab.style.background='#fff1f0';ab.style.border='1px solid #ffccc7';ab.style.color='#a8071a';
      ab.innerHTML=`<b>[!] 账号不一致，抓取已停用</b>　目标账号 <b>${s.targetQQ}</b>，`
        +`当前登录 <b>${s.actualQQ||'（未登录）'}</b>。`
        +`请退出 QQ 客户端后重新运行「启动.cmd」，在第一步选择 ${s.targetQQ} 并登录该号。`;
    }else{
      ab.style.display='block';
      ab.style.background='#f6ffed';ab.style.border='1px solid #b7eb8f';ab.style.color='#237804';
      ab.innerHTML=`<b>[OK] 账号一致</b>　抓取账号 <b>${s.targetQQ}</b>`
        +(qq.nickname?`（${qq.nickname}）`:'')+`，只会从这个账号读取。`;
    }
  }else{ab.style.display='none';}
  const cards=[
    {l:'抓取账号',v:s.targetQQ||'未指定',c:s.targetQQ?'ok':'warn',
     h:s.targetQQ?('本次仅抓取此账号'):'请用「启动.cmd」选择账号'},
    {l:'QQ 登录',v:qq.loggedIn?('已登录'):'未登录',c:qq.loggedIn?'ok':'bad',
     h:qq.loggedIn?(qq.qq+(qq.nickname?' · '+qq.nickname:'')):(qq.detail||'请手动登录授权')},
    {l:'运行模式',v:s.qqUiMode?'有界面模式':'静默抓取中',
     c:s.qqUiMode?'warn':'ok',
     h:s.qqUiMode?'可打开 QQ 手动转发':'(QQ 界面不显示，纯后台抓)'},
    {l:'抓取机器人',v:botTxt,c:botCls,h:botHint},
    {l:'已归档',v:s.doneCount||0,c:'',h:'本次运行抓取'},
    {l:'待重试',v:s.pendingCount||0,c:s.pendingCount?'warn':'ok',h:'等待服务端下发直链'},
    {l:'直链池',v:s.linkPool||0,c:'',h:'已知的直链，可跨消息复用'},
    {l:'累计完成',v:st.downloaded||0,c:'',h:'本次运行下载数'},
    {l:'扫描轮次',v:st.scans||0,c:'',h:'定时回扫次数'},
    {l:'已归集总量',v:s.totalSizeText||'0 B',c:'',h:(s.index||[]).map(i=>i.status+' '+i.count).join(' / ')},
    {l:'回扫间隔',v:(st.intervalMin||10)+' 分钟',c:'',h:'每轮内部再重试 '+(st.rounds||6)+' 次'},
  ];
  document.getElementById('cards').innerHTML=cards.map(c=>
    `<div class="card"><div class="label">${c.l}</div><div class="value ${c.c}">${c.v}</div><div class="hint">${c.h||''}</div></div>`).join('');

  // ★ 模式提示条：当前是静默抓取还是有界面（可手动转发）
  const mb=document.getElementById('modeBar');
  if(s.qqSwitching){
    mb.style.display='block';
    mb.style.background='#e6f7ff';mb.style.border='1px solid #91d5ff';mb.style.color='#096dd9';
    mb.innerHTML=`<b>[...] 正在切换 QQ 运行模式…</b>　${s.qqSwitchMsg||''}`
      +`<br><span style="color:#888">切换期间后台抓取会短暂中断，登录成功后会自动恢复。</span>`;
  }else if(s.qqUiMode){
    mb.style.display='block';
    mb.style.background='#fffbe6';mb.style.border='1px solid #ffe58f';mb.style.color='#874d00';
    mb.innerHTML=`<b>🖥 有界面模式</b>　QQ 客户端界面已打开，可进群找到那条记录 -> 右键转发给自己。`
      +`<br><span style="color:#888">程序会持续在后台抓取，转发完点「切回静默模式」即可收起 QQ 界面。</span>`;
  }else{
    mb.style.display='block';
    mb.style.background='#f6ffed';mb.style.border='1px solid #b7eb8f';mb.style.color='#237804';
    mb.innerHTML=`<b>🔇 静默抓取中</b>　QQ 界面不显示（不会打扰你），程序在后台自动抓。`
      +`<br><span style="color:#888">需要手动转发群里的视频时，用<b>手机 QQ</b> 把下方列出的记录转发给本号即可（电脑端转发已停用）。</span>`;
  }
  // 切换中禁用两个模式按钮，避免重复触发
  document.getElementById('btnQQui').disabled=!!s.qqSwitching;
  document.getElementById('btnQQsilent').disabled=!!s.qqSwitching;

  // ★ 登录二维码：只在「有界面模式」且还没登录时显示
  loadQr(false);

  document.getElementById('pending').innerHTML = (s.pending&&s.pending.length)
    ? s.pending.map(p=>`${(p.fid||'').slice(0,24)} <span style="color:#bbb">${(p.reason||'')} ${(p.ts||'').slice(0,19).replace('T',' ')}</span>`).join('<br>')
    : '（空）全部视频均已抓取成功 [OK]';

  const nl=s.needsLink||[];
  document.getElementById('needsLink').innerHTML = nl.length
    ? nl.map(x=>{
        const t=x.time?new Date(x.time*1000).toLocaleString('zh-CN',{hour12:false}):'—';
        const miss=x.missing||0, tot=x.total||0, mc=x.msgCount||0;
        // ★ PC 端 QQ 转发聊天记录有条数上限（实测超 100 条转不出去），手机端不受限
        const how = '<span style="color:#888">这条 '+mc+' 条消息，请用<b>手机QQ</b> 转发（手机端不限条数）</span>';
        return `📌 <b>${x.groupName||'未知群'}</b> · ${t} · 缺 ${miss}/${tot} 个视频`
          +`<br>${how}`
          +`<br><span style="color:#bbb">操作：手机 QQ 打开该群 -> 找到这条记录 -> 转发 -> 发给本程序用的 QQ 号（"转发给自己"，做完这里会自动消失）</span>`;
      }).join('<br><br>')
    : '（空）所有群聊记录的视频都已抓到 [OK]';

  const v=await api('videos');
  document.getElementById('videos').innerHTML=(v.videos||[]).slice(0,30).map(x=>
    `<tr><td title="${x.rel}">${x.name}</td><td>${x.sizeText}</td><td>${x.mtime.replace('T',' ')}</td></tr>`).join('')
    ||'<tr><td colspan=3 style="color:#aaa">暂无</td></tr>';

  const l=await api('logs?n=300');
  const el=document.getElementById('log');
  const atBottom=el.scrollTop+el.clientHeight>=el.scrollHeight-30;
  el.textContent=(l.lines||[]).join('\n')||'（暂无日志，机器人可能未启动）';
  if(atBottom)el.scrollTop=el.scrollHeight;
}
refresh();setInterval(refresh,5000);
</script></body></html>"""


# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_a):  # 静音默认访问日志
        pass

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj):
        self._send(200, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def do_GET(self):
        u = urlparse(self.path)
        p, q = u.path, parse_qs(u.query)
        try:
            if p == "/":
                return self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            if p == "/api/status":
                return self._json(gather_status())
            if p == "/api/logs":
                n = int((q.get("n") or ["200"])[0])
                return self._json({"lines": tail_log(n)})
            if p == "/api/videos":
                return self._json({"videos": list_videos(int((q.get("limit") or ["100"])[0]))})
            if p == "/api/qrcode":
                # 登录二维码（PNG）。有界面模式启动后 NapCat 会把二维码写到
                # cache/qrcode.png —— 这是在「电脑界面渲染不出来」时
                # 最可靠的登录方式：面板直接显示，用户用手机 QQ 扫。
                png = QQMODE.qrcode_png_bytes() if QQMODE else None
                if not png:
                    return self._json({"ok": False,
                                       "message": "还没有二维码（可能正在生成，或已是登录态）"})
                return self._send(200, png, "image/png")
            if p == "/api/qrcode/info":
                url = QQMODE.qrcode_text() if QQMODE else ""
                pth = QQMODE.qrcode_png_path() if QQMODE else None
                return self._json({
                    "ok": bool(url or pth),
                    "url": url,
                    "pngPath": str(pth) if pth else "",
                })
            return self._json({"error": "not found"})
        except Exception as e:
            return self._json({"error": str(e)})

    def do_POST(self):
        p = urlparse(self.path).path
        try:
            if p == "/api/bot/start":
                ok, msg = start_bot()
            elif p == "/api/bot/stop":
                ok, msg = stop_bot()
            elif p == "/api/scan":
                ok, msg = trigger_scan()
            elif p == "/api/retry":
                ok, msg = clear_badlist()
            elif p == "/api/qq-ui":
                # 切到有界面模式：弹 QQ 登录界面，用户登录后自动恢复抓取
                ok, msg = start_switch(True)
            elif p == "/api/qq-silent":
                # 切回静默模式：QQ 界面不显示，纯后台抓
                ok, msg = start_switch(False)
            else:
                return self._json({"error": "not found"})
            return self._json({"ok": ok, "message": msg})
        except Exception as e:
            return self._json({"ok": False, "message": f"操作失败：{e}"})


def serve(host: str = "127.0.0.1", port: int = 8770, open_browser: bool = True):
    srv = ThreadingHTTPServer((host, port), Handler)
    url = f"http://{host}:{port}/"
    print(f"控制面板已启动： {url}")
    print("关闭面板：Ctrl+C")
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n面板已关闭。")
    finally:
        srv.server_close()


if __name__ == "__main__":
    h = os.environ.get("QQVC_PANEL_HOST", "127.0.0.1")
    pt = int(os.environ.get("QQVC_PANEL_PORT", "8770"))
    serve(h, pt)