# -*- coding: utf-8 -*-
"""core/common.py —— 全局共享约定的**唯一来源**。

唯一允许定义以下约定的地方，任何模块不得另立一套：

* :class:`Category` —— 15 个类别枚举，**枚举值即落盘目录名**，顺序即优先级。
* ``E_*`` 错误码常量 —— ``files.errcode`` / 报告聚合键的唯一取值集合。
* :func:`lp` —— 长路径前缀（所有 fs 调用都必须经过它）。
* :func:`logx` —— **唯一日志出口**，每条输出都过 :func:`_mask` 脱敏。
* :func:`redact` / :func:`redact_path` —— 脱敏函数。
* :func:`load_config` —— 读 ``config.yaml``（代码只读，用户可改）。

设计约束（DESIGN §5）：日志脱敏单入口；fs 调用一律经 :func:`lp`；类别优先级
``证件>图片>视频>音频>种子>安装包>凭证>加密待解>压缩包>加密压缩包>文档>文档其他>_failed``。

日志红线（主理人修正 3）：**任何日志行都不出现 key 值，连前后字符都不给**。
敏感字段一律输出 ``***``，调用方只允许记 ``key_len`` / ``key_src`` 这类元信息。
"""

from __future__ import annotations

import os
import queue
import re
import sys
import threading
import time
from enum import Enum
from typing import Any, Dict, List, Optional

__all__ = [
    "Category", "CATEGORY_PRIORITY", "CATEGORY_BY_NAME",
    "E_OK", "E_PERM", "E_LOCK", "E_IO", "E_PATHLONG", "E_CORRUPT", "E_DECRYPT",
    "E_PWD_FAIL", "E_BOMB", "E_DEPTH", "E_SLIP", "E_TAMPERED", "E_TOOL_MISSING",
    "E_ADB_UNAUTH", "E_ADB_OFFLINE", "E_DISK_FULL", "E_CRED_V20", "E_OCR_OFF",
    "E_SKIP_EDR", "E_SKIP_SYSDIR", "E_SELF_OUT", "E_NO_KEY", "E_NO_DEVICE", "E_DAT_UNKNOWN",
    "UNHANDLED_ERRCODES", "WAITING_ERRCODES", "DEGRADED_ERRCODES",
    "project_root", "lp", "unlp", "safe_name", "unique_name", "volume_name",
    "count_materialized", "human_size",
    "now_ts", "now_iso", "redact", "redact_path", "logx",
    "load_config", "load_categories", "cfg_get", "resolve_exe",
    "ensure_dirs", "DEFAULT_CONFIG", "APP_VERSION",
]

# ---------------------------------------------------------------- 版本号

#: **唯一版本号来源**。界面页头、``cli.py --version``、自检报告都读这里。
#: 以前的教训：版本号硬编码在 webui.py 的 HTML 常量里，迭代到 v2.12 时页头还写着
#: v2.9，用户按页头判断版本就会误判（源码 zip 里使用说明也停在 v2.9）。
#: 改版本只改这一行，别再散落在别处。
APP_VERSION = "2.17"

# ---------------------------------------------------------------- 类别枚举

class Category(str, Enum):
    """15 个归档类别；**值即落盘目录名**，声明顺序即分类优先级（自上而下）。"""

    IDCARD = "证件"
    IMAGE = "图片"
    VIDEO = "视频"
    AUDIO = "音频"
    TORRENT = "种子"
    APK = "安装包"
    CRED = "凭证"
    CHAT = "聊天记录"             # 消息库原件 / 导出的聊天记录 / 索引
    CHAT_THUMB = "聊天缩略图"     # 聊天目录里的缩略图/表情/头像（垃圾小图单列）
    ENC_PENDING = "加密待解"      # 微信 V2 无 key / key 不对（不是 _failed）
    ARCHIVE = "压缩包"
    ENC_ARCHIVE = "加密压缩包"     # 只用密码本失败**之后**的压缩包
    DOCUMENT = "文档"             # 电子书/办公文档/电子表格/演示稿（FR 补充）
    DOC = "文档其他"              # 零散文本/配置/日志/数据库等未归类的文本类
    FAILED = "_failed"            # 只放读不了/权限/损坏，不放“等人给 key”

    def __str__(self) -> str:  # pragma: no cover - 仅为了 f-string 好看
        return self.value

    @property
    def dirname(self) -> str:
        """落盘目录名（与枚举值一致，单独开属性是为了语义清晰）。"""
        return self.value


CATEGORY_PRIORITY: tuple = tuple(Category)   # 声明顺序即优先级

CATEGORY_BY_NAME: Dict[str, Category] = {c.value: c for c in Category}


# ---------------------------------------------------------------- 错误码
# 只增不改：报告聚合键直接吃这些字符串，改一个就会让历史任务的聚合对不上。

E_OK = "E_OK"
E_PERM = "E_PERM"
E_LOCK = "E_LOCK"
E_IO = "E_IO"
E_PATHLONG = "E_PATHLONG"
E_CORRUPT = "E_CORRUPT"
E_DECRYPT = "E_DECRYPT"
E_PWD_FAIL = "E_PWD_FAIL"
E_BOMB = "E_BOMB"
E_DEPTH = "E_DEPTH"
E_SLIP = "E_SLIP"
E_TAMPERED = "E_TAMPERED"
E_TOOL_MISSING = "E_TOOL_MISSING"
E_ADB_UNAUTH = "E_ADB_UNAUTH"
E_ADB_OFFLINE = "E_ADB_OFFLINE"
E_DISK_FULL = "E_DISK_FULL"
E_CRED_V20 = "E_CRED_V20"
E_OCR_OFF = "E_OCR_OFF"
E_SKIP_EDR = "E_SKIP_EDR"
E_SKIP_SYSDIR = "E_SKIP_SYSDIR"
E_SELF_OUT = "E_SELF_OUT"
E_NO_KEY = "E_NO_KEY"          # 微信 V2 缺 key / key 不对：等人给 key，不算“处理失败”
E_DAT_UNKNOWN = "E_DAT_UNKNOWN"  # 微信新版 .dat 容器（4.0 起头部变了）：等解析/给 key，不算失败
E_DB_KEY = "E_DB_KEY"           # 聊天库缺 IMEI/uin/密钥：等人给，不算“处理失败”
E_NO_DEVICE = "E_NO_DEVICE"    # 没插手机：纯文件夹流程照跑，只做降级提示

#: Q4 最严格口径：这些错误一律计入「未处理」，出现任意一条即「不可格式化」。
UNHANDLED_ERRCODES: frozenset = frozenset({
    E_PERM, E_LOCK, E_IO, E_PATHLONG, E_CORRUPT,
    E_BOMB, E_DEPTH, E_DECRYPT,
})

#: 等待人工介入（报告里单列「加密待解」，不进「未处理」）
#: E_PWD_FAIL = 密码本没命中，但原包已完整归档，只是没解开，属于“等人给密码”，
#: 不能因为不改压缩包就永远判“不可格式化”。
WAITING_ERRCODES: frozenset = frozenset({E_NO_KEY, E_DB_KEY, E_PWD_FAIL, E_DAT_UNKNOWN})
#: 降级说明（报告里单列「降级提示」，不阻断流程、不影响可格式化结论）
DEGRADED_ERRCODES: frozenset = frozenset({E_NO_DEVICE, E_OCR_OFF, E_TOOL_MISSING})


# ---------------------------------------------------------------- 路径工具

def project_root() -> str:
    """项目根目录（``core/`` 的上一级）。可用环境变量 ``MEDIAHUB_ROOT`` 覆盖。"""
    env = os.environ.get("MEDIAHUB_ROOT", "").strip()
    if env:
        return os.path.abspath(env)
    # 打包成 exe 后：``__file__`` 落在 _internal 里，项目根应当是 **exe 所在目录**，
    # 这样 config.yaml / bin / out / data 都在 exe 旁边，拷到别的机器照样能用。
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.dirname(here)


def _bootstrap_path() -> None:
    """把**项目根**放进 ``sys.path``，让 ``vendor/`` 这类同级包可被 import。

    说明：``vendor/`` 与 ``core/`` 是**兄弟目录**（不在 core 里面），所以不可能用
    ``from ..vendor import x``（会越过顶层包）。这里只在项目根加一条路径，
    仍然不跨到别的工作目录，便携包换盘符后依旧成立。
    """
    root = project_root()
    if root and root not in sys.path:
        sys.path.insert(0, root)


_bootstrap_path()


def abs_keep(path: Any) -> str:
    """绝对化路径，但**不让 Win32 参与**——结尾的点和空格会原样保留。

    为什么不能用 ``os.path.abspath``：它内部走 ``GetFullPathNameW``，会把
    ``名字.`` 规范成 ``名字``（结尾的点、空格一并吃掉）。于是磁盘上明明有这个
    文件，程序却认为它「不存在」：``os.stat`` 抛 FileNotFoundError、复制报
    「源文件不可读」、删除也删不到。K 盘 ``2026-04 - 副本(1)`` 里那两张图
    就是这么被漏掉的。

    绝对路径只做纯字符串 ``normpath``（折叠 ``..`` 和 ``/``，不碰文件名）；
    只有相对路径才退回 ``abspath`` 锚到当前目录。
    """
    p = os.fspath(path)
    if not isinstance(p, str):
        p = str(p)
    if p.startswith("\\\\?\\"):
        return p
    if os.path.isabs(p):
        return os.path.normpath(p)
    return os.path.abspath(p)


def lp(path: Any) -> str:
    """返回带 ``\\\\?\\`` 前缀的绝对路径（长路径安全）。

    非 Windows 平台原样返回 abspath；已经是前缀形式的不重复添加。
    UNC 路径 ``\\\\server\\share`` 转成 ``\\\\?\\UNC\\server\\share``。

    这里用 :func:`abs_keep` 而不是 ``os.path.abspath``：带 ``\\\\?\\`` 前缀的
    路径由 Win32 原样交给文件系统，结尾的点/空格就不会被规范化掉。
    """
    p = os.fspath(path)
    if not isinstance(p, str):
        p = str(p)
    p = abs_keep(p)
    if p.startswith("\\\\?\\"):
        return p
    if os.name != "nt":
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p.lstrip("\\")
    return "\\\\?\\" + p


def unlp(path: str) -> str:
    """剥掉 ``\\\\?\\`` / ``\\\\?\\UNC\\`` 前缀，得到“人间可读”的路径（入库、日志用）。"""
    p = str(path)
    if p.startswith("\\\\?\\UNC\\"):
        return "\\\\" + p[len("\\\\?\\UNC\\"):]
    if p.startswith("\\\\?\\"):
        return p[len("\\\\?\\"):]
    return p


_ILLEGAL_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_RESERVED_NAMES = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
MAX_SEGMENT = 255
SOFT_PATH_LIMIT = 240


def safe_name(name: str, *, maxlen: int = MAX_SEGMENT) -> str:
    """清洗单个文件名：非法字符 → ``_``，去尾空格与点，规避 Windows 保留名，限长。"""
    raw = str(name or "")
    name = _ILLEGAL_CHARS.sub("_", raw).strip()
    name = name.rstrip(" .")
    if not name:
        name = "_"
    stem, dot, ext = name.rpartition(".")
    if dot and stem.lower() in _RESERVED_NAMES:
        name = f"{stem}_{dot}{ext}"
    elif name.lower() in _RESERVED_NAMES:
        name = name + "_"
    if len(name) > maxlen:
        # 保留扩展名截断主体，避免把 .jpg 截掉导致类型误导
        keep = max(8, maxlen - len(ext) - 1) if ext else maxlen
        name = name[:keep] + (f".{ext}" if ext else "")
    return name


def unique_name(dir_abs: str, name: str, *, limit: int = 9999) -> str:
    """在 ``dir_abs`` 下找一个不冲突的名字：``a.jpg`` → ``a (2).jpg`` → ``a (3).jpg``。"""
    clean = safe_name(name)
    if not os.path.exists(lp(os.path.join(dir_abs, clean))):
        return clean
    stem, dot, ext = clean.rpartition(".")
    if not dot:
        stem, ext = clean, ""
    for i in range(2, limit + 2):
        cand = f"{stem} ({i})" + (f".{ext}" if ext else "")
        if not os.path.exists(lp(os.path.join(dir_abs, cand))):
            return cand
    return f"{stem} ({int(time.time())})" + (f".{ext}" if ext else "")


def volume_name(category: str, index_1based: int, limit: int) -> str:
    """``类别内序号 → 卷目录名``：``("图片", 1, 1000)`` → ``"图片/001"``。

    **卷路径格式化的唯一实现**（store / pipeline 都不得自己拼字符串）。
    ``index_1based`` < 1 或 ``limit`` < 1 一律钳到 1；序号超 999 不截断（自然变 4 位，绝不与既有卷重名）。
    """
    return f"{str(category)}/{((max(1, int(index_1based)) - 1) // max(1, int(limit))) + 1:03d}"


def count_materialized(out_root: str) -> Dict[str, Any]:
    """``{类别: (最大卷号, 该卷已用数)}``：**分卷基线唯一产出点**（pipeline 调它）。

    扫 ``<out_root>/<类别>/<NNN>/``：只认**全数字**子目录（含 4 位以上的 1000+）、取最大号，并数该目录下
    **常规文件**（不递归、不数子目录）。该类别没有数字卷目录就**不出现**。
    两个分量缺一不可：只有文件总数会把「装满的卷」当空卷灌回去（唯一能超填的路径）。
    """
    def kids(p: str) -> List[str]:
        try:
            return os.listdir(unlp(p))
        except OSError:
            return []
    root, res = unlp(str(out_root or "")), {}
    for cat in kids(root):
        vols = sorted((int(v) for v in kids(os.path.join(root, cat))
                       if v.isdigit() and int(v) >= 1), reverse=True)
        if not vols:
            continue
        last = os.path.join(root, cat, f"{vols[0]:03d}")
        res[cat] = (vols[0], sum(1 for f in kids(last) if os.path.isfile(os.path.join(last, f))))
    return res


def ensure_dirs(cfg: Dict[str, Any]) -> Dict[str, str]:
    """创建并返回 out/work/data/logs 四个目录的绝对路径。"""
    root = project_root()
    app = cfg.get("app", {}) if isinstance(cfg, dict) else {}
    paths = {
        "out": os.path.join(root, str(app.get("out_dir", "out"))),
        "work": os.path.join(root, str(app.get("work_dir", "work"))),
        "data": os.path.join(root, str(app.get("data_dir", "data"))),
        "logs": os.path.join(root, str(app.get("logs_dir", "logs"))),
    }
    for p in paths.values():
        os.makedirs(lp(p), exist_ok=True)
    return paths


def resolve_exe(configured: str, fallback_abs: str = "") -> Optional[str]:
    """解析可执行文件路径：相对路径按**项目根**解析，找不到再回退绝对路径。

    返回真实存在的绝对路径；都不存在时返回 ``None``（调用方负责降级）。
    """
    cands: List[str] = []
    if configured:
        cands.append(configured)
    if fallback_abs:
        cands.append(fallback_abs)
    for c in cands:
        p = c if os.path.isabs(c) else os.path.join(project_root(), c)
        p = os.path.normpath(p)
        if os.path.isfile(lp(p)):
            return p
    return None


# ---------------------------------------------------------------- 小工具

def human_size(n: Any) -> str:
    """把字节数变成 ``1.2 GB`` 这种可读形式。"""
    try:
        v = float(n)
    except (TypeError, ValueError):
        return "0 B"
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    idx = 0
    while v >= 1024.0 and idx < len(units) - 1:
        v /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(v)} {units[idx]}"
    return f"{v:.1f} {units[idx]}"


def now_ts() -> float:
    """当前 Unix 时间戳（秒，浮点）。"""
    return time.time()


def now_iso() -> str:
    """当前本地时间的 ISO 字符串（秒精度，便于人读）。"""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


# ---------------------------------------------------------------- 脱敏

_SECRET_KEY_RE = re.compile(r"(key|pwd|pass|token|secret|value|plain|derived)", re.I)
_HEX_LONG_RE = re.compile(r"[0-9a-fA-F]{16,}")


def redact(value: Any) -> str:
    """脱敏单个敏感值：``<6`` 字符全 ``***``；否则 ``前2 + *** + 后2``。"""
    s = "" if value is None else str(value)
    if len(s) < 6:
        return "***"
    return f"{s[:2]}***{s[-2:]}"


def redact_path(path: Any) -> str:
    """路径脱敏：保留盘符与文件名，中段目录替换为 ``<*>``（用于日志）。"""
    p = unlp(str(path))
    name = os.path.basename(p) or p
    drive, _rest = os.path.splitdrive(p)
    if drive:
        return f"{drive}\\<*>\\{name}"
    return f"<*>\\{name}"


def _mask_value(key: str, value: Any) -> str:
    """按字段名判断是否需要脱敏。

    **敏感字段一律整体替换为 ``***``**：主理人实测要求日志里连 key 的前后
    字符都不能出现（旧实现 ``cf***ef`` 仍泄漏 4 个字符）。需要排障时只记
    ``key_len`` / ``key_src`` 这类元信息。
    """
    low = str(key or "").lower()
    # 元信息字段（key_len / key_src / secret_state 之类）不是密钥本身，允许原样记录
    if low.endswith(("_len", "_src", "_state", "_count", "_kind", "_type")):
        return "" if value is None else str(value)
    if _SECRET_KEY_RE.search(key or ""):
        s = "" if value is None else str(value)
        # 空值/短布尔值不敏感，原样保留（false/0/"" 之类不会被打码成 ***）
        if not s or s.lower() in ("false", "true", "0", "1", "none", "null"):
            return s
        return "***"
    return "" if value is None else str(value)


def _mask_message(msg: str) -> str:
    """兜底：把消息正文里“长得像密钥”的超长十六进制串整体抹掉。

    只保留长度信息（``<hex:32>``），不保留任何字符——避免 ``ab***ef`` 这种
    “以为打码了其实泄漏 4 个字符”的假安全。
    """
    text = str(msg)

    def _sub(m: "re.Match[str]") -> str:
        return f"<hex:{len(m.group(0))}>"

    return _HEX_LONG_RE.sub(_sub, text)


# ---------------------------------------------------------------- 日志（唯一出口）

_LOG_LOCK = threading.Lock()
_LOG_MAX_BYTES = 5 * 1024 * 1024


def _log_dir() -> str:
    d = os.path.join(project_root(), "logs")
    try:
        os.makedirs(lp(d), exist_ok=True)
    except OSError:
        pass
    return d


_CQ: "queue.Queue[Optional[str]]" = queue.Queue(maxsize=6000)
_CQ_THREAD: Optional[threading.Thread] = None
_CQ_LOCK = threading.Lock()
_CQ_DROPPED = 0


def _console_worker() -> None:
    while True:
        text = _CQ.get()
        if text is None:
            return
        try:
            print(text, flush=False)
        except UnicodeEncodeError:
            enc = getattr(sys.stdout, "encoding", None) or "gbk"
            try:
                print(text.encode(enc, "replace").decode(enc, "replace"), flush=False)
            except Exception:      # noqa: BLE001
                pass
        except Exception:          # noqa: BLE001 - 控制台写失败绝不影响主流程
            pass


def _console(text: str) -> None:
    """控制台输出（**异步**）：UTF-8 优先、遇 GBK 控制台降级，绝不阻塞工作线程。

    为什么要异步：控制台是慢设备，Windows 下每行 print 要几毫秒；更致命的是 stdout 被
    重定向到管道/被上游不读时，写满缓冲区会**永久阻塞**（本次现场抓到 4 个落盘线程全部
    卡在 print）。改成有界队列 + 独立写线程后：队列满就丢弃控制台显示（文件日志照旧完整），
    工作线程永远不会被控制台拖住。
    """
    global _CQ_THREAD, _CQ_DROPPED
    try:
        if _CQ_THREAD is None:
            with _CQ_LOCK:
                if _CQ_THREAD is None:
                    t = threading.Thread(target=_console_worker, name="console-out", daemon=True)
                    t.start()
                    _CQ_THREAD = t
        _CQ.put_nowait(text)
    except queue.Full:
        _CQ_DROPPED += 1
    except Exception:              # noqa: BLE001
        pass


def logx(level: str, msg: str, quiet: bool = False, **fields: Any) -> str:
    """**唯一**日志出口：格式化 + 脱敏 + 落盘（按天滚动、单文件 5MB）+ 控制台输出。

    Args:
        level: ``DEBUG`` / ``INFO`` / ``WARN`` / ``ERROR``。
        msg: 正文（正文里的超长 hex 也会被兜底打码）。
        quiet: ``True`` 时只写文件、不打印到控制台（逐文件级别的日志用，避免几十万行刷屏拖慢）。
        **fields: 键名命中 ``key|pwd|pass|token|secret|value|plain|derived`` 且值长度 ≥4
            时自动脱敏。

    Returns:
        实际写入的单行文本（单测断言“日志里没有明文”用）。
    """
    lv = str(level or "INFO").upper()[:5]
    parts: List[str] = []
    for k in sorted(fields):
        v = _mask_value(k, fields[k])
        parts.append(f"{k}={v}")
    body = _mask_message(str(msg))
    tail = (" | " + " ".join(parts)) if parts else ""
    line = f"[{now_iso()}][{lv:5s}] {body}{tail}"

    with _LOG_LOCK:
        if not quiet:
            _console(line)
        try:
            day = time.strftime("%Y-%m-%d", time.localtime())
            path = os.path.join(_log_dir(), f"mh-{day}.log")
            if os.path.exists(path) and os.path.getsize(path) > _LOG_MAX_BYTES:
                os.replace(path, path + ".1")
            with open(path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
        except OSError:
            pass  # 日志写不进去也绝不影响主流程
    return line


# ---------------------------------------------------------------- 配置

#: ``config.yaml`` 的默认值（文件缺失或字段缺省时兜底；结构见 DESIGN §3.3）。
DEFAULT_CONFIG: Dict[str, Any] = {
    "app": {"out_dir": "out", "work_dir": "work", "data_dir": "data", "logs_dir": "logs",
            "max_depth": 3, "workers": 2, "copy_chunk_kb": 1024,
            "idle_exit_min": 5,
            "retry": {"count": 3, "delay_ms": 300}},
    "limits": {"video": 300, "image": 1000, "idcard": 1000, "audio": 1000, "torrent": 1000,
               "apk": 1000, "cred": 1000, "chat": 300, "chat_thumb": 5000,
               "enc_pending": 1000, "archive": 1000,
               "enc_archive": 1000, "document": 1000, "doc": 1000,
               "failed": 1000000, "volume_size_gb": 0},
    "archive": {"extract": True, "password_book": "passwords", "max_entries": 5000,
                "max_total_bytes": 21474836480, "max_file_bytes": 4294967296,
                "max_ratio": 200, "min_total_floor": 2147483648,
                "list_args": ["l", "-slt", "-sccUTF-8"],
                "exe": "bin\\7z\\7z.exe", "exe_fallback": ""},
    # 视频分片整理：跑完自动把 .ts 合并成 mp4（含 AES-128 加密分片的解密）
    "video": {"ffmpeg_exe": "bin\\ffmpeg.exe", "tsfix_auto": True},
    "wechat": {"xor_auto": True, "aes_key_hex": "", "aes_key_file": "", "header_bytes": 15},
    "chat": {"enabled": True,          # 识别 QQ/微信 应用数据树（关掉则按普通目录处理）
             "split_thumb": True,      # 缩略图/表情/头像 单列到「聊天缩略图」
             "imei": "",               # 旧手机的 IMEI（用于派生聊天库 key，可选）
             "uin": "",                # 账号 UIN/QQ号（派生 key 用，可选）
             "db_key": "",             # 直接给聊天库密钥（7 位派生串或 SQLCipher 口令）
             "sqlcipher_exe": "bin\\sqlcipher\\sqlcipher.exe",   # 外部解密组件（缺失则只归档）
             "export_html": True},     # 解密成功后导出 HTML 索引
    "creds": {"enabled": False, "allow_v20": False, "copy_only": True},
    "idcard": {"mode": "ocr",
               "keywords": ["身份证", "证件", "idcard", "护照", "驾照", "驾驶证", "行驶证",
                            "户口", "社保", "营业执照", "银行卡", "通行证", "居住证"],
               "ocr_max_side": 1200, "ocr_lang": "zh-Hans", "ocr_white_gate": 0.12,
               "ocr_hook": {"enabled": False, "cmd": ""}},
    "cut": {"enabled": False},
    "adb": {"exe": "bin\\adb\\adb.exe", "exe_fallback": "", "timeout_s": 120},
    "scanner": {"skip_dirs": ["windows", "system32", "syswow64", "winsxs", "$recycle.bin",
                              "system volume information", "recovery", "$windows.~bt",
                              "$windows.~ws", "perflogs", "config.msi"],
                "skip_names": ["desktop.ini", "thumbs.db", "ehthumbs.db", ".ds_store"]},
}

_CONFIG_CACHE: Dict[str, Any] = {}
_CONFIG_MTIME: Dict[str, float] = {}
_YAML_WARNED = {"done": False}


def _deep_merge(base: Dict[str, Any], over: Dict[str, Any]) -> Dict[str, Any]:
    """递归合并（``over`` 覆盖 ``base``，列表整体替换）。"""
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: Optional[str] = None) -> Dict[str, Any]:
    """读取 ``config.yaml`` 并合并默认值；文件不存在时纯用默认值。

    代码只读配置，绝不回写；返回的是**深拷贝**，调用方随便改。
    带 mtime 缓存：同一个文件被用户改动后会自动重读。
    """
    p = path or os.path.join(project_root(), "config.yaml")
    try:
        mtime = os.path.getmtime(p)
    except OSError:
        return _deep_merge(DEFAULT_CONFIG, {})
    cached = _CONFIG_CACHE.get(p)
    if cached is not None and _CONFIG_MTIME.get(p) == mtime:
        return _deep_merge(cached, {})
    data: Dict[str, Any] = {}
    try:
        import yaml  # 局部 import：没有 PyYAML 时仍能用默认值跑起来

        with open(p, "r", encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh) or {}
        if isinstance(loaded, dict):
            data = loaded
    except Exception as exc:  # noqa: BLE001 - 配置坏了不能拖死整个工具
        data = {}
        if not _YAML_WARNED["done"]:
            _YAML_WARNED["done"] = True
            logx("WARN", "config.yaml 未生效，已全部使用内置默认值",
                 err=exc.__class__.__name__, hint="安装 PyYAML 或检查缩进")
    merged = _deep_merge(DEFAULT_CONFIG, data)
    _CONFIG_CACHE[p] = merged
    _CONFIG_MTIME[p] = mtime
    return _deep_merge(merged, {})


_CATEGORIES_CACHE: Dict[str, Any] = {}


def _simple_two_level_map(text: str) -> Dict[str, Dict[str, str]]:
    """**没有 PyYAML 时的兜底解析**：只认 ``顶层键:`` + 缩进的 ``子键: 值`` 两层结构。

    为什么必须有：打包用的解释器若漏了 PyYAML，``import yaml`` 抛异常后旧代码
    **静默**返回空表 —— 表现就是 ``.docx`` 不再判「文档」、证件关键词全失效，
    而且一句报错都没有。宁可解析得粗糙，也不能悄悄降级。
    """
    out: Dict[str, Dict[str, str]] = {}
    cur = ""
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 0 and line.rstrip().endswith(":"):
            cur = line.strip().rstrip(":")
            out.setdefault(cur, {})
            continue
        if ":" in line and cur:
            k, v = line.split(":", 1)
            k, v = k.strip().strip("'\""), v.strip().strip("'\"")
            if k and v:
                out[cur][k] = v
    return out


def load_categories(path: Optional[str] = None) -> Dict[str, Any]:
    """读取 ``categories.yaml``（扩展名 → 类别的用户可编辑映射）。"""
    p = path or os.path.join(project_root(), "categories.yaml")
    if p in _CATEGORIES_CACHE:
        return dict(_CATEGORIES_CACHE[p])
    data: Dict[str, Any] = {"ext": {}, "keywords": {}}
    try:
        import yaml

        with open(p, "r", encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh) or {}
        if isinstance(loaded, dict):
            ext = loaded.get("ext") or {}
            kw = loaded.get("keywords") or {}
            data = {"ext": dict(ext), "keywords": dict(kw)}
    except Exception as exc:  # noqa: BLE001 - 解析不了也要尽量救回来
        fallback: Dict[str, Any] = {}
        try:
            with open(p, "r", encoding="utf-8") as fh:
                fallback = _simple_two_level_map(fh.read())
        except OSError:
            fallback = {}
        data = {"ext": dict(fallback.get("ext") or {}),
                "keywords": dict(fallback.get("keywords") or {})}
        if not _YAML_WARNED["done"]:
            _YAML_WARNED["done"] = True
            logx("WARN", "categories.yaml 未按标准 YAML 解析，已用内置简易解析兜底",
                 err=exc.__class__.__name__, ext_items=len(data["ext"]))
    _CATEGORIES_CACHE[p] = data
    return dict(data)


def cfg_get(cfg: Dict[str, Any], dotted: str, default: Any = None) -> Any:
    """按 ``a.b.c`` 取配置项，缺失返回 default。"""
    node: Any = cfg or {}
    for part in str(dotted).split("."):
        if not isinstance(node, dict) or part not in node:
            return default
        node = node[part]
    return node
