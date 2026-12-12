"""账号选择与授权（换机 / 多账号场景的核心）。

用户的诉求（原文）：
> "后期封装的可复制版不需要开自动登陆，如果搬运到新的笔记本上，本来就没有旧的登陆状态，
>  你也检测不到啊，是不是这个问题卡着的？那可以改成用户手动登陆授权。
>  而且这样才更安全些，可以让我（用户）自己选择登陆哪个QQ账号，然后用这个插件抓取。
>  而不是随便什么账号都去提取"

背景（实测得出，不是猜测）：
  1. NapCat 的 OneBot 配置**按 QQ 号命名**：`config/onebot11_<uin>.json`。
     换一个 QQ 号登录，这个号的 OneBot 配置不存在 → **3001 端口根本不会开**
     （连 OneBot 服务都连不上，谈不上抓取）。所以"换账号"不是换个参数那么简单，
     必须为新账号生成对应的 OneBot 配置。
  2. NapCat 支持 `NapCatWinBootMain.exe <QQ号>` 指定账号启动；
     带 `-q` 则是**免密快速登录**（复用本机登录态）。
     我们**不用 -q**，也不要 autoLoginAccount——那正是用户不要的"自动登录"。
  3. QQ 的登录凭证存在 `Tencent Files/nt_qq/global/客户端本地数据目录/Login/.<uin>`。
     换新电脑没有这个文件 → 不可能自动登录 → 必须人工扫码。
     这个目录同时也是**本机有哪些账号可用的清单**。

本模块职责：
  - list_local_accounts()  列出本机留有登录态的账号（= 可选账号清单）
  - choose_account()       交互式让用户选账号（也支持非交互：配置文件 / 环境变量）
  - ensure_onebot_config() 为选定账号生成 OneBot 配置（否则 3001 端口不开）
  - verify_account()       校验实际登录的号 == 用户选的号
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

# 路径统一由 qqvc.paths 解析（跨机自适应，禁止写死盘符）
try:
    from qqvc.paths import NAPCAT_DIR, QQ_DATA_ROOT
except ImportError:  # 直接以脚本方式运行时
    import sys as _sys
    _sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from qqvc.paths import NAPCAT_DIR, QQ_DATA_ROOT

# OneBot 服务端配置模板——必须与 NapCat WebUI 里手配的一致，
# 否则 WS 服务端不会启动，bot 连不上。
ONEBOT_TEMPLATE = {
    "network": {
        "httpServers": [],
        "httpSseServers": [],
        "httpClients": [],
        "websocketServers": [
            {
                "name": "qqvc-ws",
                "enable": True,
                "host": "0.0.0.0",
                "port": 3001,
                "token": "",
                "enableForcePushEvent": True,
                "messagePostFormat": "array",
                "reportSelfMessage": False,
                "debug": False,
                "heartInterval": 30000,
                "reconnectInterval": 5000,
            }
        ],
        "websocketClients": [],
        "plugins": [],
    },
    "musicSignUrl": "",
    "enableLocalFile2Url": False,
    "parseMultMsg": False,
    "imageDownloadProxy": "",
    "timeout": {
        "baseTimeout": 10000,
        "uploadSpeedKBps": 256,
        "downloadSpeedKBps": 256,
        "maxTimeout": 1800000,
    },
}

NAPCAT_OTHER_TEMPLATE = {
    "fileLog": False,
    "consoleLog": True,
    "fileLogLevel": "debug",
    "consoleLogLevel": "info",
    "packetBackend": "auto",
    "packetServer": "",
    "o3HookMode": 1,
    "bypass": {
        "hook": False,
        "window": False,
        "module": False,
        "process": False,
        "container": False,
        "js": False,
    },
    "autoTimeSync": True,
}

PROTOCOL_TEMPLATE = {
    "enable": False,
    "network": {
        "httpServers": [],
        "websocketServers": [],
        "websocketClients": [],
    },
}


def napcat_config_dir() -> Path:
    """NapCat 的 config 目录（按版本号，路径带版本）。

    NapCat 结构：
      napcat/NapCat.<ver>.Shell/versions/<build>/resources/app/napcat/config/
    版本会随内核升级变，所以运行时找，不能写死。
    """
    base = NAPCAT_DIR
    # 优先找已安装的版本目录
    cands = sorted(base.glob("NapCat.*.Shell/versions/*/resources/app/napcat/config"),
                   reverse=True)
    for c in cands:
        if c.is_dir():
            return c
    # 兜底：bootmain 同级的 NapCat.*.Shell
    for c in sorted(base.glob("NapCat.*.Shell/versions/*/resources/app/napcat"),
                     reverse=True):
        if c.is_dir():
            return c / "config"
    return base / "config"


def find_napcat_boot() -> Path | None:
    """找到 NapCat 的启动器可执行文件。

    路径随版本变，实测有 3 种可能位置：
      napcat/NapCatWinBootMain.exe                       （顶层，最少见）
      napcat/bootmain/NapCatWinBootMain.exe              （bootmain 子目录）
      napcat/NapCat.<ver>.Shell/versions/<build>/resources/app/napcat/NapCatWinBootMain.exe
      napcat/NapCat.<ver>.Shell/NapCatWinBootMain.exe    （★ 实际可用的是这个）
    换机后 install.bat 解压出来的结构不一定一样，所以都要找。

    ★ 关键判据（实测踩过的坑）：
      启动器会调用**同目录**下的 QQ.exe 来拉起客户端
      （日志："Boot Command: "<同目录>\\QQ.exe" --enable-logging -q <QQ号>"）。
      `napcat/bootmain/` 目录里**没有 QQ.exe**（只有 NapCat 启动器和 DLL），
      用它启动会直接 `Error Code: 2`（找不到文件），表现为
      "未检测到 QQ 进程，请检查是否被安全软件拦截"。
      而 `napcat/NapCat.<ver>.Shell/` 目录里 QQ.exe 与启动器**同在**，
      才是能正常拉起 QQ 的那一份。

      所以选启动器时，**优先选「同目录存在 QQ.exe」的候选**；
      同目录下没有 QQ.exe 的只作为兜底（并给出明确错误提示）。
    """
    base = NAPCAT_DIR
    cands = [base / "NapCatWinBootMain.exe",
             base / "bootmain" / "NapCatWinBootMain.exe"]
    cands += sorted(base.glob(
        "NapCat.*.Shell/versions/*/resources/app/napcat/NapCatWinBootMain.exe"),
        reverse=True)
    cands += sorted(base.glob(
        "NapCat.*.Shell/NapCatWinBootMain.exe"), reverse=True)

    existing = [c for c in cands if c.is_file()]
    if not existing:
        return None
    # 第一优先：同目录有 QQ.exe
    for c in existing:
        if (c.parent / "QQ.exe").is_file():
            return c
    # 兜底：同目录没有 QQ.exe 的（可能由调用方另行处理）
    return existing[0]


def list_local_accounts() -> list[dict]:
    """列出本机留有登录态的 QQ 账号（= 用户可以选的账号清单）。

    依据：`Tencent Files/nt_qq/global/客户端本地数据目录/Login/.<uin>` 是 QQ 的登录凭证文件。
    有这个文件 = 这个号在本机登录过（凭证还在），可以被 NapCat 复用/免密；
    没有 = 只能扫码。

    同时把「有账号数据目录但没登录态」的号也列出来（标记 needs_scan），
    这样用户能看出哪些号需要扫码、哪些能直接进。
    """
    out: list[dict] = []
    login_dir = QQ_DATA_ROOT / "nt_qq" / "global" / "客户端本地数据目录" / "Login"
    have_token: set[str] = set()
    if login_dir.is_dir():
        for f in login_dir.iterdir():
            if f.name.startswith(".") and f.name[1:].isdigit():
                have_token.add(f.name[1:])

    # 有账号数据目录的号
    if QQ_DATA_ROOT.is_dir():
        for child in QQ_DATA_ROOT.iterdir():
            if not child.is_dir() or not child.name.isdigit():
                continue
            uin = child.name
            if uin == "0":
                continue   # "0" 是 QQ 的默认/占位目录，不是账号
            out.append({
                "uin": uin,
                "has_token": uin in have_token,
                "data_dir": str(child),
            })

    # 有登录态但没有数据目录的号（少见但存在）
    for uin in have_token:
        if not any(a["uin"] == uin for a in out):
            out.append({"uin": uin, "has_token": True,
                        "data_dir": str(QQ_DATA_ROOT / uin)})

    out.sort(key=lambda a: (not a["has_token"], a["uin"]))
    return out


def choose_account(interactive: bool = True,
                   preset: str | None = None) -> str | None:
    """确定要使用哪个 QQ 账号。

    优先级：
      1. 显式 preset（命令行/环境变量传入）
      2. 配置文件 config/config.json 的 target_qq
      3. 交互式选择（仅本机确实有多个候选时）
      4. 本机只有一个候选 → 直接用它
      5. 都没有 → 让用户手动输入

    返回 QQ 号字符串；用户放弃返回 None。
    """
    if preset:
        return str(preset).strip()

    # 配置文件
    cfg_path = Path(__file__).resolve().parents[2] / "config" / "config.json"
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        t = str(raw.get("target_qq") or "").strip()
        if t:
            return t
    except Exception:
        pass

    accounts = list_local_accounts()
    if not accounts:
        if not interactive:
            return None
        print("  本机没有检测到任何 QQ 账号记录。")
        raw = input("  请输入要使用的 QQ 号（留空取消）: ").strip()
        return raw or None

    if not interactive:
        # 非交互模式：取第一个有登录态的，没有就取第一个
        pick = next((a for a in accounts if a["has_token"]), accounts[0])
        return pick["uin"]

    # 单账号且有登录态 → 直接用，不打扰用户
    if len(accounts) == 1 and accounts[0]["has_token"]:
        return accounts[0]["uin"]

    print()
    print("  请选择要用于抓取的 QQ 账号：")
    for i, a in enumerate(accounts, 1):
        tag = "可直接登录" if a["has_token"] else "需扫码登录"
        print(f"    {i}. {a['uin']}   ({tag})")
    print(f"    {len(accounts) + 1}. 手动输入其它 QQ 号")
    print()
    while True:
        s = input("  输入序号（直接回车 = 取消）: ").strip()
        if not s:
            return None
        if s.isdigit() and 1 <= int(s) <= len(accounts):
            return accounts[int(s) - 1]["uin"]
        if s.isdigit() and int(s) == len(accounts) + 1:
            v = input("  请输入 QQ 号: ").strip()
            if v.isdigit():
                return v
            print("  QQ 号必须是数字，请重试。", )
            continue
        if s.isdigit():
            print("  序号超出范围，请重试。")
            continue
        if s.isdigit() or s:
            print("  输入无效，请重试。")


def ensure_onebot_config(uin: str, port: int = 3001) -> tuple[bool, str]:
    """确保选定账号的 OneBot 配置存在且正确。

    这是"换账号"能否工作的**关键**：
    NapCat 的配置按账号命名，登录 A 号只有 onebot11_A.json。
    换到 B 号后若没有 onebot11_B.json，B 号登录成功后 OneBot 服务根本不起，
    3001 端口不开 → 表现为"程序卡住/连不上"。

    返回 (是否就绪, 说明)
    """
    cfg_dir = napcat_config_dir()
    if not cfg_dir.is_dir():
        return False, f"未找到 NapCat 配置目录：{cfg_dir}"

    onebot_file = cfg_dir / f"onebot11_{uin}.json"
    try:
        cfg = json.loads(onebot_file.read_text(encoding="utf-8")) if onebot_file.is_file() else None
    except Exception:
        cfg = None

    if cfg is None:
        cfg = json.loads(json.dumps(ONEBOT_TEMPLATE))
        onebot_file.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                               encoding="utf-8")
        created = True
    else:
        created = False

    # 校正端口与启用状态（用户可能改过）
    servers = (cfg.get("network") or {}).get("websocketServers") or []
    if not servers:
        servers = [json.loads(json.dumps(ONEBOT_TEMPLATE["network"]["websocketServers"][0]))]
    s0 = servers[0]
    s0["enable"] = True
    s0["port"] = port
    s0["host"] = "0.0.0.0"
    s0["token"] = ""
    cfg.setdefault("network", {})["websocketServers"] = servers
    onebot_file.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                           encoding="utf-8")

    # 账号级的基础配置（NapCat 读不到也会用默认值，但写上更稳）
    for name, tmpl in (("napcat", NAPCAT_OTHER_TEMPLATE),
                       ("napcat_protocol", PROTOCOL_TEMPLATE)):
        f = cfg_dir / f"{name}_{uin}.json"
        if not f.is_file():
            f.write_text(json.dumps(tmpl, ensure_ascii=False, indent=2),
                         encoding="utf-8")

    return True, ("已生成 OneBot 配置" if created else "OneBot 配置已就绪")


def disable_auto_login(uin: str | None = None) -> tuple[bool, str]:
    """关掉 NapCat 的自动登录（用户明确要求"不要自动登录"）。

    `webui.json` 的 `autoLoginAccount` 非空 = 启动时自动登录该账号。
    清空它 → 每次都要人工扫码/授权，符合用户诉求，也避免抓错账号。
    """
    cfg_dir = napcat_config_dir()
    webui = cfg_dir / "webui.json"
    if not webui.is_file():
        return False, "未找到 webui.json（可能还没运行过 NapCat）"
    try:
        d = json.loads(webui.read_text(encoding="utf-8"))
    except Exception as e:
        return False, f"webui.json 解析失败：{e}"

    if d.get("autoLoginAccount"):
        d["autoLoginAccount"] = ""
        webui.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        return True, "已关闭自动登录（autoLoginAccount 已清空）"
    return True, "自动登录本就是关闭的"


def napcat_launch_args(uin: str) -> list[str]:
    """NapCat 指定账号启动的参数。

    `NapCatWinBootMain.exe <QQ号>` = 启动该账号。
    **不加 -q**：-q 是免密快速登录（复用本机凭证），那属于"自动登录"，
    用户要的是手动授权，所以只传号、不传 -q。
    """
    return [str(uin)]


def write_target_qq(uin: str) -> bool:
    """把选定的账号记到 config/config.json，下次启动默认用它。"""
    cfg_path = Path(__file__).resolve().parents[2] / "config" / "config.json"
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        raw = {}
    raw["target_qq"] = str(uin)
    cfg_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    return True


def read_target_qq() -> str:
    cfg_path = Path(__file__).resolve().parents[2] / "config" / "config.json"
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        return str(raw.get("target_qq") or "").strip()
    except Exception:
        return ""


def verify_account(expected: str, timeout: float = 5.0) -> tuple[bool, str]:
    """校验 OneBot 实际登录的账号 == 用户选定的账号。

    这是"不随便什么账号都去提取"的最后一道闸：
    内核可能因为各种原因登上了别的号（上次残留、用户登错、
    QQ 客户端多开），这里必须拦住，否则会抓到别的账号的群消息。

    返回 (是否一致, 说明)
    """
    expected = str(expected).strip()
    if not expected:
        return True, "未指定目标账号，跳过校验"
    try:
        from qqvc.panel import probe_qq_login
    except Exception as e:
        return False, f"无法探测登录状态：{e}"
    try:
        info = probe_qq_login(timeout=timeout)
    except Exception as e:
        return False, f"探测异常：{e}"
    if not info.get("loggedIn"):
        return False, "QQ 未登录"
    actual = str(info.get("qq") or "")
    nick = info.get("nickname") or ""
    if actual == expected:
        return True, f"QQ {actual}{' · ' + nick if nick else ''} 与所选账号一致"
    return False, (f"实际登录的是 QQ {actual}{' · ' + nick if nick else ''}，"
                   f"与你选择的 {expected} 不一致")
