# -*- coding: utf-8 -*-
"""core/chatdb.py —— 聊天消息库（QQ / 微信）识别与解密。

先把话说清楚（这也是本工具报告里会打印的结论）：

1. **账号密码打不开消息库**。手机上的 ``EnMicroMsg.db``（微信）与
   ``<uin>.db``（QQ）都是 SQLCipher 加密，密钥来自 ``md5(IMEI + uin)`` 的**前 7 位**，
   与登录密码/支付密码毫无关系。拿账号密码去试，只会白跑。
2. **未 root 的手机根本拿不到这两个库**。它们躺在 ``/data/data/`` 下，普通 MTP/文件拷贝
   是看不到的。能拷出来的是 ``/sdcard/tencent/...`` 里的聊天**媒体**（图片/视频/语音），
   那些文件本身不加密（微信图片除外，那是 ``.dat`` 的活）。
3. 所以本模块的顺序是：**先识别** → **再用 IMEI+uin 派生候选密钥** → **有 SQLCipher 组件
   才解密**，解不开就原样归档并标 ``E_DB_KEY``（等人给密钥），绝不猜、绝不损坏原库。

解密依赖外部 ``sqlcipher.exe``（``config.yaml: chat.sqlcipher_exe``）。缺失时本模块只做
「识别 + 归档 + 标注」，不会假装成功。
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import chatdir, common

__all__ = [
    "DbOutcome", "derive_candidates", "find_sqlcipher", "decrypt_to_plain",
    "export_messages", "collect",
]

_CREATE_NO_WINDOW = 0x08000000

#: 微信/QQ 手机端常用参数（SQLCipher 1.x/2.x 的组合，按常见度排序）
_KDF_COMBOS: Sequence[Tuple[int, int]] = ((1024, 4000), (4096, 4000), (1024, 64000),
                                          (4096, 64000), (4096, 256000))


@dataclass
class DbOutcome:
    """一次聊天库处理的汇总（报告直接吃这个）。"""

    found: int = 0
    decrypted: int = 0
    waiting: int = 0                 # 等密钥（E_DB_KEY）
    tool_missing: int = 0            # 缺 sqlcipher.exe
    failed: int = 0
    messages: int = 0
    details: List[Dict[str, Any]] = field(default_factory=list)

    def note(self, **kw: Any) -> None:
        self.details.append(kw)

    def to_dict(self) -> Dict[str, Any]:
        return {"found": self.found, "decrypted": self.decrypted, "waiting": self.waiting,
                "tool_missing": self.tool_missing, "failed": self.failed,
                "messages": self.messages, "details": self.details[:200]}


# ---------------------------------------------------------------- 密钥派生

def derive_candidates(imei: str, uin: str) -> List[str]:
    """按已知规律派生候选密钥（**不联网、不暴力**）。

    微信/QQ 手机端的老规矩：``md5(IMEI + uin)`` 取前 7 位。IMEI 与 uin 的拼接顺序
    在不同版本里出现过两种，所以两种都试；另外把「用户直接给的串」也算一路候选
    （由调用方并入）。
    """
    out: List[str] = []
    i, u = str(imei or "").strip(), str(uin or "").strip()
    for a, b in ((i, u), (u, i)):
        if not a or not b:
            continue
        dig = hashlib.md5((a + b).encode("utf-8", "replace")).hexdigest()[:7]
        if dig and dig not in out:
            out.append(dig)
    return out


def find_sqlcipher(cfg: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """找外部 SQLCipher 可执行文件；找不到返回 ``None``（调用方标 E_TOOL_MISSING）。"""
    cfg = cfg or common.load_config()
    node = cfg.get("chat") or {}
    return common.resolve_exe(str(node.get("sqlcipher_exe", "") or ""), "")


# ---------------------------------------------------------------- 解密

def _run_sqlcipher(exe: str, db_path: str, plain_path: str, key: str,
                   page_size: int, kdf_iter: int) -> bool:
    """调 sqlcipher 把加密库导出成明文库（在**副本**上做，不碰原库）。"""
    # 先删掉可能的半成品，避免上一次失败留下的文件被当成功
    for p in (plain_path,):
        try:
            if os.path.exists(common.lp(p)):
                os.remove(common.lp(p))
        except OSError:
            pass
    sql = ("PRAGMA key='{k}';"
           "PRAGMA cipher_page_size={ps};"
           "PRAGMA kdf_iter={ki};"
           "ATTACH DATABASE '{out}' AS plaintext KEY '';"
           "SELECT sqlcipher_export('plaintext');"
           "DETACH DATABASE plaintext;").format(
        k=str(key).replace("'", "''"), ps=int(page_size), ki=int(kdf_iter),
        out=str(plain_path).replace("'", "''"))
    try:
        proc = subprocess.run([exe, db_path, sql], capture_output=True, timeout=600,
                              creationflags=_CREATE_NO_WINDOW, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    # 明文库必须以 SQLite 魔数开头且能被 sqlite3 打开，否则算失败（不写垃圾）
    try:
        with open(common.lp(plain_path), "rb") as fh:
            if fh.read(16) != b"SQLite format 3\x00":
                return False
        con = sqlite3.connect(common.lp(plain_path), timeout=10)
        con.execute("SELECT count(*) FROM sqlite_master").fetchone()
        con.close()
        return True
    except (OSError, sqlite3.Error):
        return False


def decrypt_to_plain(src: str, key: str, exe: str, out_plain: str) -> Tuple[bool, str]:
    """用一个候选密钥尝试解密；多组 KDF 参数逐个试，命中即返回。

    Returns:
        ``(ok, reason)``。失败原因只给类别，不回显密钥。
    """
    for page_size, kdf_iter in _KDF_COMBOS:
        if _run_sqlcipher(exe, src, out_plain, key, page_size, kdf_iter):
            return True, f"成功（page_size={page_size}, kdf_iter={kdf_iter}）"
    return False, "候选密钥/参数全部失败（密钥不对，或库不是标准 SQLCipher）"


# ---------------------------------------------------------------- 导出

#: 消息表里可能出现的列名（按常见度）
_TALKER_COLS = ("talker", "frienduin", "senderuin", "username", "conversation")
_CONTENT_COLS = ("content", "msg", "message", "text", "strcontent")
_TIME_COLS = ("createtime", "time", "msgtime", "timestamp", "sendtime")
_SEND_COLS = ("issend", "issender", "direction", "type")


def _pick(cols: Iterable[str], cands: Sequence[str]) -> Optional[str]:
    low = {str(c).lower(): str(c) for c in cols}
    for c in cands:
        if c in low:
            return low[c]
    return None


def export_messages(plain_db: str, out_dir: str, *, platform: str = "",
                    max_rows: int = 200000) -> Tuple[int, List[str]]:
    """把明文库里的消息表导成 ``messages.csv`` + ``messages.html``。

    表结构在不同版本差别很大，这里用**列名启发式**：认出 (会话, 内容, 时间) 三列的表就导。
    认不出就返回 0 行——那是「结构未知」，不是「没有消息」。
    """
    rows_out: List[Tuple[str, str, str, str]] = []
    try:
        con = sqlite3.connect(common.lp(plain_db), timeout=15)
    except sqlite3.Error:
        return 0, []
    try:
        tables = [str(r[0]) for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        for t in tables:
            if len(rows_out) >= max_rows:
                break
            try:
                cols = [str(r[1]) for r in con.execute(f'PRAGMA table_info("{t}")').fetchall()]
            except sqlite3.Error:
                continue
            c_talk = _pick(cols, _TALKER_COLS)
            c_text = _pick(cols, _CONTENT_COLS)
            c_time = _pick(cols, _TIME_COLS)
            if not (c_text and (c_talk or c_time)):
                continue
            sel = [f'"{c}"' if c else "''" for c in (c_talk, c_text, c_time)]
            send = _pick(cols, _SEND_COLS)
            sel.append(f'"{send}"' if send else "''")
            try:
                cur = con.execute(f'SELECT {",".join(sel)} FROM "{t}" LIMIT ?',
                                  (int(max_rows - len(rows_out)),))
                for r in cur:
                    talker = str(r[0] or "")
                    body = str(r[1] or "")
                    ts = str(r[2] or "")
                    direction = str(r[3] or "")
                    rows_out.append((t, talker, ts, f"[{direction}] {body}" if direction else body))
            except sqlite3.Error:
                continue
    finally:
        con.close()

    made: List[str] = []
    if not rows_out:
        return 0, made
    os.makedirs(common.lp(out_dir), exist_ok=True)
    csv_path = os.path.join(out_dir, "messages.csv")
    try:
        with open(common.lp(csv_path), "w", encoding="utf-8-sig", newline="") as fh:
            import csv as _csv
            w = _csv.writer(fh)
            w.writerow(["表", "会话/对方", "时间", "内容"])
            w.writerows(rows_out)
        made.append(csv_path)
    except OSError:
        pass
    html_path = os.path.join(out_dir, "messages.html")
    try:
        with open(common.lp(html_path), "w", encoding="utf-8") as fh:
            fh.write("<!DOCTYPE html><meta charset='utf-8'><title>聊天记录导出</title>")
            fh.write("<style>body{font-family:'Microsoft YaHei',sans-serif;font-size:13px}"
                     "td{border-bottom:1px solid #eee;padding:3px 6px;vertical-align:top}"
                     "th{position:sticky;top:0;background:#f6f8fa}</style>")
            fh.write(f"<h2>{platform or '聊天'} 消息导出（{len(rows_out)} 条）</h2>")
            fh.write("<table><tr><th>时间</th><th>会话</th><th>内容</th></tr>")
            for _t, talker, ts, body in rows_out[:max_rows]:
                fh.write("<tr><td>" + _esc(ts) + "</td><td>" + _esc(talker) + "</td><td>"
                         + _esc(body[:800]) + "</td></tr>")
            fh.write("</table>")
        made.append(html_path)
    except OSError:
        pass
    return len(rows_out), made


def _esc(s: str) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


# ---------------------------------------------------------------- 汇总入口

def collect(paths: Sequence[str], *, cfg: Optional[Dict[str, Any]] = None,
            temp_root: str = "", out_root: str = "", task_id: int = 0) -> DbOutcome:
    """处理一批「疑似聊天库」文件。

    Args:
        paths: 库里 category=聊天记录 且文件名像消息库的源文件。
        cfg: 配置；``chat.imei`` / ``chat.uin`` / ``chat.db_key`` 用来派生候选密钥。
        temp_root: 副本临时区（解密只在副本上做）。
        out_root: 归档根目录（导出结果写 ``聊天记录/<库名>/``）。
    """
    cfg = cfg or common.load_config()
    node = cfg.get("chat") or {}
    out = DbOutcome()
    exe = find_sqlcipher(cfg)
    cands: List[str] = []
    direct = str(node.get("db_key", "") or "").strip()
    if direct:
        cands.append(direct)
        cands.extend(derive_candidates("", direct) if len(direct) >= 32 else [])
    cands.extend(derive_candidates(str(node.get("imei", "") or ""), str(node.get("uin", "") or "")))
    # 去重保序
    seen: set = set()
    cands = [c for c in cands if c and not (c in seen or seen.add(c))]

    for p in paths:
        p = str(p)
        if not os.path.isfile(common.lp(p)):
            continue
        if not chatdir.is_chat_db_name(p):
            continue
        out.found += 1
        name = os.path.basename(p)
        plat = (chatdir.detect(p) or chatdir.ChatTag("", "", "db", "")).platform
        if not exe:
            out.tool_missing += 1
            out.note(file=common.redact_path(p), status="tool_missing",
                     reason="未找到 sqlcipher 组件（bin\\sqlcipher\\sqlcipher.exe）")
            common.logx("WARN", "聊天库未解密：缺少 SQLCipher 组件", src=common.redact_path(p))
            continue
        if not cands:
            out.waiting += 1
            out.note(file=common.redact_path(p), status="waiting",
                     reason="缺少 IMEI/uin 或密钥（config.yaml: chat.imei / chat.uin / chat.db_key）")
            continue
        os.makedirs(common.lp(temp_root), exist_ok=True)
        copy_path = os.path.join(temp_root, f"{common.safe_name(name)}.{hashlib.sha1(p.encode()).hexdigest()[:8]}.copy")
        plain_path = copy_path + ".plain.db"
        ok = False
        try:
            import shutil as _sh
            _sh.copy2(common.lp(p), common.lp(copy_path))     # 只在副本上解密，原库一个字节都不动
            for key in cands:
                ok, reason = decrypt_to_plain(copy_path, key, exe, plain_path)
                if ok:
                    break
            if ok:
                out.decrypted += 1
                stem = common.safe_name(os.path.splitext(name)[0])[:40]
                dest = os.path.join(out_root, common.Category.CHAT.value, f"{plat or 'DB'}_{stem}")
                n, made = export_messages(plain_path, dest, platform=plat)
                out.messages += n
                out.note(file=common.redact_path(p), status="ok", platform=plat,
                         messages=n, out=common.redact_path(dest), made=len(made))
                common.logx("INFO", "聊天库解密成功", src=common.redact_path(p),
                            platform=plat, messages=n, key_len=len(key))
            else:
                out.waiting += 1
                out.note(file=common.redact_path(p), status="waiting", reason=reason)
                common.logx("WARN", "聊天库解密未命中的密钥", src=common.redact_path(p),
                            platform=plat, reason=reason)
        except OSError as exc:
            out.failed += 1
            out.note(file=common.redact_path(p), status="failed",
                     reason=f"{exc.__class__.__name__}")
        finally:
            for tmp in (copy_path, plain_path):
                try:
                    if os.path.exists(common.lp(tmp)):
                        os.remove(common.lp(tmp))
                except OSError:
                    pass
    common.logx("INFO", "聊天库处理完成", task_id=int(task_id), found=out.found,
                decrypted=out.decrypted, waiting=out.waiting,
                tool_missing=out.tool_missing, failed=out.failed, messages=out.messages)
    return out