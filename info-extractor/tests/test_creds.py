# -*- coding: utf-8 -*-
"""tests/test_creds.py —— 必测清单 8：浏览器密码库 / 凭证开关。

覆盖：
* Chrome / Edge 的 ``Login Data``：**先复制副本再解析**，解出条数 == 库内 v10 条数
  （只比数量，绝不打印明文）；原库 sha256 前后一致
* ``v20``（App-Bound）→ 标 ``E_CRED_V20``，不尝试解密，原库不改
* ``creds.enabled=false`` → 一行都不采集
* DPAPI 明文不得出现在 ``logs/``（解出来的密码只许留在本地库）

直接运行：``python tests/test_creds.py``
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_util import QACase, leak_report, sha256_file, walk_files  # noqa: E402

from core import common, creds, pipeline  # noqa: E402

LOCALAPPDATA = os.environ.get("LOCALAPPDATA", r"%LOCALAPPDATA%")
BROWSERS = {
    "Chrome": os.path.join(LOCALAPPDATA, "Google", "Chrome", "User Data"),
    "Edge": os.path.join(LOCALAPPDATA, "Microsoft", "Edge", "User Data"),
}


def _find_login_data(base: str) -> str:
    cand = os.path.join(base, "Default", "Login Data")
    return cand if os.path.isfile(common.lp(cand)) else ""


def _count_v10(db_path: str) -> tuple:
    """返回 ``(总行数, v10 行数, v20 行数, 列名)``（只读副本）。"""
    conn = sqlite3.connect(db_path)
    try:
        cols = [str(r[1]) for r in conn.execute("PRAGMA table_info(logins)")]
        col = "password_value" if "password_value" in cols else (
            "encrypted_value" if "encrypted_value" in cols else "")
        if not col:
            return (-1, -1, -1, "")
        total = conn.execute('SELECT COUNT(*) FROM logins').fetchone()[0]
        v10 = conn.execute(
            f'SELECT COUNT(*) FROM logins WHERE "{col}" LIKE "v10%"').fetchone()[0]
        v20 = conn.execute(
            f'SELECT COUNT(*) FROM logins WHERE "{col}" LIKE "v20%"').fetchone()[0]
        return (int(total), int(v10), int(v20), col)
    finally:
        conn.close()


class TestCreds(QACase):
    MODULE = "creds"

    def _logs(self) -> list:
        return [p for p in walk_files(os.path.join(common.project_root(), "logs"))
                if p.lower().endswith(".log")]

    # ------------------------------------------------------------ 真机库
    def test_real_browser_libs(self) -> None:
        present = {name: _find_login_data(base) for name, base in BROWSERS.items()}
        present = {k: v for k, v in present.items() if v}
        self.require(present, "前置条件：本机应存在 Chrome/Edge 的 Login Data",
                     str(BROWSERS))
        for name, src in present.items():
            with self.subTest(browser=name):
                self._check_one_browser(name, src)

    def _check_one_browser(self, name: str, src: str) -> None:
        before = sha256_file(src)
        self.require(before, f"{name} Login Data 应可读", src)

        # 只读复制（禁止直接打开原库）：Login Data + Local State 一起搬
        work = self.p("copy_" + name)
        os.makedirs(work, exist_ok=True)
        copy_db = os.path.join(work, "Login Data")
        shutil.copy2(common.lp(src), common.lp(copy_db))
        state_src = os.path.join(os.path.dirname(os.path.dirname(src)), "Local State")
        if not os.path.isfile(common.lp(state_src)):
            state_src = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(src))),
                                     "Local State")
        self.require(os.path.isfile(common.lp(state_src)),
                     f"{name} 前置条件：Local State 必须存在（主密钥来源）", state_src)
        shutil.copy2(common.lp(state_src), common.lp(os.path.join(work, "Local State")))

        total, n_v10, n_v20, col = _count_v10(copy_db)
        self.require(total >= 0, f"{name} 前置条件：logins 表与密码列必须存在", f"cols={col}")
        self.info(f"{name}: 总行数={total} v10={n_v10} v20={n_v20} 列={col}")

        recs, err = creds.parse_login_data(copy_db, temp_root=self.p("temp_" + name))
        ok_n = sum(1 for r in recs if r.secret_state == "ok")
        v20_n = sum(1 for r in recs if r.secret_state == "v20_unsupported")
        failed_n = sum(1 for r in recs if r.secret_state == "dpapi_failed")

        self.assertEqual(len(recs), total,
                         f"{name} 解析条数应等于库内总行数 {total}，实际 {len(recs)}")
        self.assertEqual(ok_n, n_v10,
                         f"{name} 解出条数应等于库内 v10 条数 {n_v10}，实际 {ok_n}"
                         f"（v20={v20_n} dpapi_failed={failed_n} err={err}）")
        self.assertEqual(v20_n, n_v20,
                         f"{name} v20 条数应等于库内 v20 条数 {n_v20}，实际 {v20_n}")
        if n_v20:
            self.assertEqual(err, common.E_CRED_V20,
                             f"{name} 存在 v20 时应报 E_CRED_V20，实际={err}")
        self.assertEqual(sha256_file(src), before, f"{name} 原库 sha256 必须一字未变")

        # DPAPI 明文不得进日志：自己解一条出来做金丝雀
        if n_v10:
            master = creds._master_key(os.path.join(work, "Local State"))
            self.require(master is not None,
                         f"{name} 前置条件：master key 应能经 DPAPI 解出（同用户）")
            plain = _first_v10_plain(copy_db, master)
            if plain:
                leaks = leak_report(self._logs(), plain)
                self.assertEqual(leaks["full"], [],
                                 f"DPAPI 解出的密码明文出现在 logs/：{leaks['full']}")
                self.assertEqual(leaks["chunk"], [],
                                 f"DPAPI 解出的密码 8 字符片段出现在 logs/：{leaks['chunk']}")

    # ------------------------------------------------------------ v20
    def test_v20_marked_unsupported(self) -> None:
        work = self.p("v20")
        os.makedirs(work, exist_ok=True)
        db = os.path.join(work, "Login Data")
        conn = sqlite3.connect(db)
        try:
            conn.execute("CREATE TABLE logins(origin_url TEXT, username_value TEXT,"
                         " password_value BLOB)")
            conn.execute("INSERT INTO logins VALUES(?,?,?)",
                         ("https://v20.example.test/login", "v20_user",
                          b"v20" + bytes(range(32))))
            conn.execute("INSERT INTO logins VALUES(?,?,?)",
                         ("https://empty.example.test/login", "empty_user", b""))
            conn.commit()
        finally:
            conn.close()
        before = sha256_file(db)
        self.require(before, "前置条件：样本库可读")

        recs, err = creds.parse_login_data(db, temp_root=self.p("temp"))

        self.assertEqual(len(recs), 2, f"应解析 2 条，实际 {len(recs)}")
        v20 = [r for r in recs if r.secret_state == "v20_unsupported"]
        self.assertEqual(len(v20), 1, f"应有 1 条 v20_unsupported，实际={[r.secret_state for r in recs]}")
        self.assertEqual(v20[0].secret, "", "v20 绝不允许给出任何明文（不解密、不绕过）")
        self.assertEqual(sha256_file(db), before, "原库不得被修改")

    # ------------------------------------------------------------ 默认关闭
    def test_disabled_by_default(self) -> None:
        src = self.p("corpus")
        self.write(os.path.join(src, "my_password.txt"),
                   "账号: nobody\n密码: whatever\n".encode("utf-8"))
        cfg = self.cfg()                       # creds.enabled 默认 false
        self.assertFalse(bool((cfg.get("creds") or {}).get("enabled")), "默认应为关闭")

        outcome = creds.collect([os.path.join(src, "my_password.txt")], cfg=cfg,
                                temp_root=self.p("temp"))
        self.assertTrue(outcome.disabled, "未开启时应 disabled=True")
        self.assertEqual(outcome.records, [], "未开启时一行都不许采集")

        out = self.p("out")
        with pipeline.Pipeline(cfg) as p:
            tid = p.create_task("run", [src], out)
            p.scan(tid)
            p.run(tid, mode="copy")
            info = p.collect_creds(tid)
            db_rows = p.store.list_creds(tid)

        self.assertTrue(info.get("disabled"), f"pipeline 层面也应 disabled，实际={info}")
        self.assertEqual(db_rows, [], "creds 表必须为空")
        self.assertFalse(os.path.isdir(self.p("work", "temp", str(tid), "cred"))
                         and any(True for _ in walk_files(self.p("work", "temp", str(tid), "cred"))),
                         "未开启时不得产生凭证副本")

    # ------------------------------------------------------------ 开启后入库 + 报告脱敏
    def test_enabled_collects_and_masks(self) -> None:
        src = self.p("corpus")
        pwd = "PlainPwd!2024"
        self.write(os.path.join(src, "my_password.txt"),
                   f"网站: https://a.example/login\n账号: qa_user\n密码: {pwd}\n".encode("utf-8"))
        cfg = self.cfg(creds__enabled=True)
        out = self.p("out")
        with pipeline.Pipeline(cfg) as p:
            tid = p.create_task("run", [src], out)
            p.scan(tid)
            p.run(tid, mode="copy")
            info = p.collect_creds(tid)
            rows = p.store.list_creds(tid)
            from core import report
            rep = report.build_report(tid, st=p.store, cfg=cfg)

        self.require(rows, f"前置条件：开启后应解析出记录，实际={info}")
        self.assertIn(pwd, [r.get("secret") for r in rows], "密码应只进本地库")
        with open(rep["html"], "r", encoding="utf-8") as fh:
            html = fh.read()
        self.assertNotIn(pwd, html, "report.html 不得含密码明文")
        self.assertIn("***", html, "报告里账号/密码列必须脱敏")


def _first_v10_plain(db_path: str, master: bytes) -> str:
    """从副本里取第一条 v10，解出明文（只用于“日志里有没有泄漏”的金丝雀）。"""
    conn = sqlite3.connect(db_path)
    try:
        cols = [str(r[1]) for r in conn.execute("PRAGMA table_info(logins)")]
        col = "password_value" if "password_value" in cols else "encrypted_value"
        row = conn.execute(
            f'SELECT "{col}" FROM logins WHERE "{col}" LIKE "v10%" LIMIT 1').fetchone()
    finally:
        conn.close()
    if not row or row[0] is None:
        return ""
    blob = bytes(row[0])
    plain, state = creds._decrypt_v10(master, blob)
    return plain if state == "ok" and plain else ""


if __name__ == "__main__":
    unittest.main(verbosity=2)
