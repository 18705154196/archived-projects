# -*- coding: utf-8 -*-
"""core/creds.py —— 凭证整合（M9）。

覆盖范围（DESIGN Q2）：

======================  ==================================================
来源                     处理
======================  ==================================================
浏览器 ``Login Data``     **先复制副本再 sqlite3 打开**；``v10`` 走 DPAPI+AES-GCM；
                          ``v20`` 直接标 ``E_CRED_V20``（不解、不绕过），原库只复制归档
文本/CSV/JSON 凭证       正则抽「账号 / 密码 / URL」，只存本地库
``kdbx`` / ``1pux``      只归档，标注「未解析」
手机侧凭证（kind=phone）  只归档，标注「未解析」
======================  ==================================================

安全约束（PRD §7.5）：

* ``creds.enabled`` 默认 **false**：不打开开关，本模块一行都不解析。
* **绝不开原库**：先 ``copy2`` 到 ``work/temp/<task>/cred/`` 再打开副本。
* **绝不写明文日志**：``secret`` 只进本地 SQLite；日志只给数量与脱敏账号。
* ``v20``（Chrome 127+ App-Bound）不尝试解密——不允许“试一下”，试就是绕过。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import common, win_crypto

__all__ = [
    "CredRecord", "CredsOutcome", "is_login_data", "is_cred_file",
    "find_local_state", "collect", "parse_login_data", "parse_text_creds",
]

_LOGIN_DB_NAMES = frozenset({"login data", "login data for account", "logindata"})
_TEXT_EXTS = frozenset({".txt", ".csv", ".tsv", ".json", ".ini", ".cfg", ".conf", ".log", ".xml"})
_ARCHIVE_ONLY_EXTS = frozenset({".kdbx", ".kdb", ".1pux", ".1pif", ".wallet"})

_RE_URL = re.compile(r"https?://[^\s\"'<>,;]+", re.I)
_RE_USER = re.compile(r"(?:账号|帐号|用户名|登录名|user(?:name)?|login|account)\s*[:=：]\s*([^\s,;\"']{1,80})", re.I)
_RE_PASS = re.compile(r"(?:密码|口令|password|passwd|pwd|secret)\s*[:=：]\s*([^\s,;\"']{1,120})", re.I)


@dataclass
class CredRecord:
    """一条凭证解析结果（``secret`` 只入本地库）。"""

    source: str
    kind: str                       # browser | file | phone
    url: str = ""
    user: str = ""
    secret: str = ""
    secret_state: str = "ok"        # ok | v20_unsupported | dpapi_failed | unparsed
    file_path: str = ""
    line: int = 0
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source, "kind": self.kind, "url": self.url, "user": self.user,
            "secret": self.secret, "secret_state": self.secret_state,
            "file_path": self.file_path, "line": self.line, "note": self.note,
        }

    def masked_user(self) -> str:
        """报告/日志里用的脱敏账号。"""
        return common.redact(self.user) if self.user else ""


@dataclass
class CredsOutcome:
    """一次凭证收集的总体结果。"""

    disabled: bool = False
    records: List[CredRecord] = field(default_factory=list)
    archives: List[Tuple[str, str]] = field(default_factory=list)   # (源路径, 副本路径)
    errcodes: Dict[str, int] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)
    files_scanned: int = 0

    def add_code(self, code: str) -> None:
        self.errcodes[code] = self.errcodes.get(code, 0) + 1


# ---------------------------------------------------------------- 判定

def is_login_data(path: str) -> bool:
    """是不是浏览器密码库文件（``Login Data``）。"""
    base = os.path.basename(str(path)).lower()
    return base in _LOGIN_DB_NAMES


def is_cred_file(path: str, kind: str = "") -> bool:
    """凭“扩展名/文件名”粗判一个文件是否值得当凭证处理（不看内容）。"""
    name = os.path.basename(str(path)).lower()
    ext = os.path.splitext(name)[1]
    if is_login_data(path):
        return True
    if ext in _ARCHIVE_ONLY_EXTS:
        return True
    if ext == ".db" and "login" in name:
        return True
    if ext in _TEXT_EXTS:
        hints = ("password", "passwd", "pwd", "密码", "账号", "帐号", "cookie",
                 "login", "登录", "wallet", "钱包", "secret", "凭证")
        return any(h in name for h in hints)
    return False


def find_local_state(login_data_path: str) -> Optional[str]:
    """向上找浏览器 ``Local State``（master key 在里面），最多上溯 4 层。"""
    cur = os.path.dirname(os.path.abspath(common.unlp(login_data_path)))
    for _ in range(4):
        cand = os.path.join(cur, "Local State")
        if os.path.isfile(common.lp(cand)):
            return cand
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return None


# ---------------------------------------------------------------- 副本

def _copy_to_temp(src: str, temp_root: str) -> Optional[str]:
    """把源文件复制到临时区并返回副本路径（**绝不打开原库**）。"""
    try:
        os.makedirs(common.lp(temp_root), exist_ok=True)
        base = common.safe_name(os.path.basename(str(src)))
        tag = hashlib.sha1(str(src).lower().encode("utf-8", "replace")).hexdigest()[:8]
        dst = os.path.join(temp_root, f"{base}.{tag}.copy")
        shutil.copy2(common.lp(src), common.lp(dst))
        return dst
    except OSError as exc:
        common.logx("WARN", "凭证副本复制失败", src=common.redact_path(src),
                    errcode=common.E_IO, err=str(exc)[:80])
        return None


# ---------------------------------------------------------------- 浏览器密码库

def _master_key(local_state_path: str) -> Optional[bytes]:
    """从 ``Local State`` 取 DPAPI 保护的 AES-256 master key。"""
    try:
        with open(common.lp(local_state_path), "r", encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
        b64 = ((data.get("os_crypt") or {}).get("encrypted_key") or "").strip()
        if not b64:
            return None
        blob = base64.b64decode(b64)
        key = win_crypto.dpapi_unprotect(blob)
        if key and len(key) in (16, 32):
            return key
        return None
    except (OSError, ValueError, KeyError):
        return None


def _decrypt_v10(master: Optional[bytes], blob: bytes) -> Tuple[Optional[str], str]:
    """解 ``v10`` 前缀的 ``password_value``；返回 ``(明文, secret_state)``。"""
    payload = blob[3:] if blob[:3] == b"v10" else blob
    if master is None:
        return None, "dpapi_failed"
    if len(payload) < 12 + 16:
        return None, "dpapi_failed"
    nonce = payload[:12]
    tag = payload[-16:]
    ct = payload[12:-16]
    plain = win_crypto.aes_gcm_decrypt(master, nonce, ct, tag, b"")
    if plain is None:
        return None, "dpapi_failed"
    try:
        return plain.decode("utf-8", "replace"), "ok"
    except (UnicodeDecodeError, AttributeError):
        return None, "dpapi_failed"


def _open_copy(copy_path: str) -> Optional[sqlite3.Connection]:
    """只读打开**副本**（URI 形式，避免 SQLite 生成 -journal）。"""
    try:
        plain = common.unlp(copy_path).replace("\\", "/")
        if not plain.startswith("/"):
            plain = "/" + plain          # C:/x → /C:/x
        conn = sqlite3.connect("file://" + plain + "?mode=ro", uri=True, timeout=8)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def _probe_login_table(conn: sqlite3.Connection) -> Tuple[Optional[str], Optional[str]]:
    """探测 ``logins`` 表与密码列名。

    主理人真机实测（Chrome / Edge）：列名是 ``password_value``（旧文档写的
    ``encrypted_value`` 在现版本并不存在）。这里两者都支持，先 ``password_value``
    后 ``encrypted_value``；都不存在返回 ``(表名, None)`` 由上层标 ``E_CORRUPT``。
    """
    try:
        tables = [str(r[0]) for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
    except sqlite3.Error:
        return None, None
    table = next((t for t in tables if t.lower() in ("logins", "login data")), None)
    if table is None:
        return None, None
    try:
        cols = {str(r[1]).lower(): str(r[1])
                for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
    except sqlite3.Error:
        return table, None
    for cand in ("password_value", "encrypted_value"):
        if cand in cols:
            return table, cols[cand]
    return table, None


def parse_login_data(path: str, *, temp_root: str,
                     local_state: Optional[str] = None) -> Tuple[List[CredRecord], Optional[str]]:
    """解析浏览器 ``Login Data``。返回 ``(记录列表, 错误码 or None)``。

    流程：复制副本 → 在副本上探测列名（``password_value`` / ``encrypted_value``）→
    ``v10`` 走 DPAPI+AES-GCM，``v20`` 标 ``E_CRED_V20``；两列都没有 → ``E_CORRUPT``。
    原库只读、不打开。**日志与返回值都不含明文密码。**
    """
    records: List[CredRecord] = []
    copy_path = _copy_to_temp(path, temp_root)
    if copy_path is None:
        return records, common.E_IO
    state = local_state or find_local_state(path)
    master = _master_key(state) if state else None
    if master is None:
        common.logx("WARN", "未能取得浏览器 master key，v10 密码将标为 dpapi_failed",
                    src=common.redact_path(path))
    err: Optional[str] = None
    conn = _open_copy(copy_path)
    if conn is None:
        return records, common.E_CORRUPT
    try:
        table, pwd_col = _probe_login_table(conn)
        if table is None or pwd_col is None:
            common.logx("WARN", "Login Data 缺少密码列（password_value/encrypted_value）",
                        src=common.redact_path(path), table=table or "-")
            return records, common.E_CORRUPT
        rows = conn.execute(
            f'SELECT origin_url, username_value, "{pwd_col}" AS pwd FROM "{table}"').fetchall()
        v20 = 0
        for row in rows:
            url = str(row["origin_url"] or "")
            user = str(row["username_value"] or "")
            blob = row["pwd"]
            blob = bytes(blob) if isinstance(blob, (bytes, bytearray)) else bytes(str(blob or ""), "utf-8")
            if blob[:3] == b"v20":
                v20 += 1
                records.append(CredRecord(source="browser", kind="browser", url=url, user=user,
                                          secret="", secret_state="v20_unsupported",
                                          file_path=path, note=common.E_CRED_V20))
                continue
            if blob[:3] == b"v10":
                plain_pw, st = _decrypt_v10(master, blob)
                records.append(CredRecord(source="browser", kind="browser", url=url, user=user,
                                          secret=plain_pw or "", secret_state=st,
                                          file_path=path,
                                          note="" if st == "ok" else common.E_IO))
                if st != "ok":
                    err = err or common.E_CRED_V20
                continue
            # 更老的纯 DPAPI 形态
            plain_pw = win_crypto.dpapi_unprotect(blob)
            if plain_pw:
                records.append(CredRecord(source="browser", kind="browser", url=url, user=user,
                                          secret=plain_pw.decode("utf-8", "replace"),
                                          secret_state="ok", file_path=path))
            else:
                records.append(CredRecord(source="browser", kind="browser", url=url, user=user,
                                          secret="", secret_state="dpapi_failed", file_path=path,
                                          note=common.E_CRED_V20))
                err = err or common.E_CRED_V20
        if v20:
            err = err or common.E_CRED_V20
        common.logx("INFO", "浏览器密码库解析完成",
                    src=common.redact_path(path), rows=len(rows), v20=v20,
                    ok=sum(1 for r in records if r.secret_state == "ok"),
                    pwd_col=pwd_col)
        return records, err
    except sqlite3.Error:
        return records, common.E_CORRUPT
    finally:
        conn.close()


# ---------------------------------------------------------------- 文本凭证

def parse_text_creds(path: str, *, max_bytes: int = 2 * 1024 * 1024) -> List[CredRecord]:
    """从 txt/csv/tsv/json/ini 里用正则抽「账号 / 密码 / URL」。

    只按**行**抽，不构造“账号-密码配对”猜测；一行里同时出现账号与密码时算同一条。
    """
    out: List[CredRecord] = []
    try:
        with open(common.lp(path), "rb") as fh:
            raw = fh.read(max_bytes)
    except OSError:
        return out
    text = None
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw.decode("utf-8", "replace")
    cur_url = ""
    for i, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        m_url = _RE_URL.search(line)
        if m_url:
            cur_url = m_url.group(0)[:500]
        m_user = _RE_USER.search(line)
        m_pass = _RE_PASS.search(line)
        if m_user or m_pass:
            out.append(CredRecord(
                source="file", kind="file",
                url=cur_url, user=(m_user.group(1) if m_user else ""),
                secret=(m_pass.group(1) if m_pass else ""),
                secret_state="ok" if m_pass else "unparsed",
                file_path=path, line=i,
                note="" if m_pass else "只有账号，未找到密码字段",
            ))
        elif m_url and len(out) == 0:
            out.append(CredRecord(source="file", kind="file", url=cur_url,
                                  secret_state="unparsed", file_path=path, line=i,
                                  note="只有链接"))
    return out


# ---------------------------------------------------------------- 汇总入口

def collect(paths: Sequence[str], *, task_id: int = 0, cfg: Optional[Dict[str, Any]] = None,
            temp_root: str = "", kind_hint: str = "file") -> CredsOutcome:
    """凭证总入口。

    Args:
        paths: 待处理的凭证类文件（通常是 pipeline 从 files 表里筛出来的）。
        task_id: 任务号（只用于日志与 temp 子目录）。
        cfg: 配置；``creds.enabled`` 为 False 时**直接返回 disabled=True，什么都不做**。
        temp_root: 副本临时区（默认 ``work/temp/<task>/cred``）。
        kind_hint: ``file`` 或 ``phone``；``phone`` 一律只归档、标「未解析」。

    Returns:
        :class:`CredsOutcome`：记录 + 需要归档的原库副本 + 错误码计数。
    """
    cfg = cfg or common.load_config()
    outcome = CredsOutcome()
    cred_cfg = cfg.get("creds") or {}
    if kind_hint == "phone":
        for p in paths:
            outcome.records.append(CredRecord(source="phone", kind="phone", file_path=str(p),
                                              secret_state="unparsed", note="手机侧仅归档，未解析"))
            outcome.archives.append((str(p), ""))
        return outcome
    if not bool(cred_cfg.get("enabled", False)):
        outcome.disabled = True
        outcome.notes.append("凭证收集未开启（config.yaml: creds.enabled=false）")
        return outcome

    work = os.path.join(common.project_root(),
                        str((cfg.get("app") or {}).get("work_dir", "work")))
    temp_root = temp_root or os.path.join(work, "temp", str(task_id), "cred")
    allow_v20 = bool(cred_cfg.get("allow_v20", False))
    for p in paths:
        p = str(p)
        outcome.files_scanned += 1
        if not os.path.isfile(common.lp(p)):
            outcome.add_code(common.E_IO)
            continue
        name = os.path.basename(p).lower()
        ext = os.path.splitext(name)[1]
        if is_login_data(p):
            copy_path = _copy_to_temp(p, temp_root)
            if copy_path:
                outcome.archives.append((p, copy_path))
            recs, err = parse_login_data(p, temp_root=temp_root)
            outcome.records.extend(recs)
            if err:
                outcome.add_code(err)
            continue
        if ext in _ARCHIVE_ONLY_EXTS:
            outcome.records.append(CredRecord(source="file", kind="file", file_path=p,
                                              secret_state="unparsed",
                                              note="加密库/钱包文件：仅归档，未解析"))
            outcome.archives.append((p, ""))
            continue
        if ext in _TEXT_EXTS:
            recs = parse_text_creds(p)
            if not recs:
                outcome.records.append(CredRecord(source="file", kind="file", file_path=p,
                                                  secret_state="unparsed", note="未匹配到账号/密码/URL"))
            outcome.records.extend(recs)
            outcome.archives.append((p, ""))
            continue
        outcome.records.append(CredRecord(source="file", kind="file", file_path=p,
                                          secret_state="unparsed", note="未知凭证形态：仅归档"))
        outcome.archives.append((p, ""))

    if not allow_v20 and any(r.secret_state == "v20_unsupported" for r in outcome.records):
        outcome.notes.append("存在 v20（App-Bound）密码：本期不支持解密，原库已归档（E_CRED_V20）")
    common.logx("INFO", "凭证收集完成", task_id=task_id, files=outcome.files_scanned,
                records=len(outcome.records), codes=json.dumps(outcome.errcodes, ensure_ascii=False))
    return outcome
