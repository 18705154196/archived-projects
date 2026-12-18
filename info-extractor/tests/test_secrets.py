# -*- coding: utf-8 -*-
"""tests/test_secrets.py —— 必测清单 7：密钥 / 密码 / 凭证明文不泄漏。

做法：**先制造“内存里确实有秘密”的事实**，再去 grep 全部产物。
如果秘密根本没被用过，“没泄漏”就是空话，所以每条用例都先断言前置条件：

* 微信 V2 用真 key 解出图片（key 进过内存）
* 压缩包密码本命中并展开（密码进过内存）
* 文本凭证被解析出密码（密码进过解析器）

然后扫描 ``logs/``、``report.html``、``manifest.jsonl``、``*.csv``：
分段判定（完整串 / 8 字符片段 / 剔除长 hex 后的 4 字符片段），避免 sha256 假阳性。

直接运行：``python tests/test_secrets.py``
"""

from __future__ import annotations

import hashlib
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_util import (  # noqa: E402
    QACase, collect_outputs, find_named, jpeg_bytes, leak_report, sha256_file, v2_dat,
    walk_files,
)

from core import common, pipeline, report  # noqa: E402

KEY_HEX = "a7f3c9e15b2d8046f1a3c5e7092b4d68"      # 32 hex = 16 字节
ZIP_PWD = "ZipPwd#7788"
TXT_PWD = "SecretPw!2026"


class TestSecrets(QACase):
    MODULE = "secrets"

    def _logs(self) -> list:
        """只扫**本次运行写入**的日志。

        以前的写法扫整个 ``logs/``，把几个月前跑别的任务留下的历史日志也算进来，
        4 字符片段检查（``leak_report`` 的 short 层）在里面撞上一个普通数字
        （实测：``8046`` 出现在 2026-12-12 的旧日志里）就报「密钥泄漏」。
        历史日志与本次是否泄漏无关，按 mtime 卡掉。
        """
        logs_dir = os.path.join(common.project_root(), "logs")
        t0 = float(getattr(self, "_log_t0", 0.0))
        out = []
        for p in walk_files(logs_dir):
            if not p.lower().endswith(".log"):
                continue
            try:
                if t0 <= 0 or os.path.getmtime(p) >= t0 - 1.0:
                    out.append(p)
            except OSError:
                continue
        return out

    def _build_and_run(self) -> dict:
        self._log_t0 = time.time()   # 只扫这之后写入的日志（见 _logs）
        src = self.p("corpus")
        os.makedirs(src, exist_ok=True)

        # 1) 真 key 解 V2 → 证明 key 进过内存
        self.write(os.path.join(src, "wx_ok.dat"),
                   v2_dat(jpeg_bytes(120, 160), bytes.fromhex(KEY_HEX)))

        # 2) 文本凭证（文件名命中凭证关键词 → 归 凭证/）
        self.write(os.path.join(src, "site_password.txt"),
                   ("网址: https://example.test/login\n"
                    f"账号: qa_user_01\n密码: {TXT_PWD}\n").encode("utf-8"))

        # 3) 加密压缩包 + 密码本命中
        book = self.p("pwbook.txt")
        self.write(book, (ZIP_PWD + "\n").encode("utf-8"))
        stage = self.write(self.p("stage", "inner.txt"), b"inner-secret-body\n")
        enc = os.path.join(src, "locked.7z")
        rc, out, err = _run_7z(["a", "-t7z", f"-p{ZIP_PWD}", "-mhe=on", enc, stage])
        self.require(rc == 0 and os.path.isfile(enc),
                     "前置条件：7z 必须能造出加密包", f"rc={rc} {out[-200:]} {err[-200:]}")

        cfg = self.cfg(wechat__aes_key_hex=KEY_HEX, creds__enabled=True,
                       archive__extract=True,
                       archive__password_book=book)
        out_root = self.p("out")
        with pipeline.Pipeline(cfg) as p:
            tid = p.create_task("run", [src], out_root)
            p.scan(tid)
            p.run(tid, mode="copy")
            creds_info = p.collect_creds(tid)
            rows = p.store.iter_files(tid)
            arch = [dict(r) for r in p.store.conn.execute(
                "SELECT * FROM archives WHERE task_id=?", (tid,)).fetchall()]
            creds_rows = p.store.list_creds(tid)
            rep = report.build_report(tid, st=p.store, cfg=cfg)
        return {"tid": tid, "out": out_root, "rows": rows, "arch": arch,
                "creds": creds_rows, "creds_info": creds_info, "report": rep}

    # ------------------------------------------------------------ 主用例
    def test_no_secret_leaks_in_outputs(self) -> None:
        res = self._build_and_run()
        out, rows = res["out"], res["rows"]

        # ---- 前置条件：秘密真的被用过（否则“无泄漏”无意义）
        wx = [r for r in rows if str(r["rel_path"]).endswith("wx_ok.dat")]
        self.require(wx and wx[0]["state"] in ("placed", "dup_merged"),
                     "前置条件：真 key 应解出 V2 图片", str([(r["state"], r.get("reason")) for r in wx]))
        self.assertTrue(find_named(os.path.join(out, "图片"), "wx_ok.jpg")
                        or find_named(os.path.join(out, "图片"), "wx_ok.jpeg"),
                        "前置条件：解出的图片应落在 图片/")
        self.require(res["creds"], "前置条件：文本凭证应解析出至少 1 条")
        self.assertIn(TXT_PWD, [c.get("secret") for c in res["creds"]],
                      "前置条件：密码应只在本地 SQLite 里（creds.secret）")
        self.require(res["arch"] and int(res["arch"][0].get("pw_tried") or 0) >= 1,
                     "前置条件：密码本应被尝试/命中", str(res["arch"]))
        self.assertTrue(int(res["arch"][0].get("entries") or 0) > 0
                        or str(res["arch"][0].get("status")) == "extracted",
                        f"前置条件：命中密码后应能列出/展开，实际={res['arch']}")
        expect_hit = hashlib.sha1(ZIP_PWD.encode()).hexdigest()[:8]
        self.assertEqual(str(res["arch"][0].get("pw_hit_sha8")), expect_hit,
                         f"pw_hit_sha8 必须是 sha1(密码)[:8]，实际={res['arch'][0].get('pw_hit_sha8')}")
        self.assertTrue(find_named(out, "inner.txt"),
                        "前置条件：密码命中后应把内层文件展开出来")
        self.assertTrue(os.path.isfile(res["report"]["html"]),
                        f"前置条件：report.html 应已生成，实际={res['report']['html']}")

        # ---- 泄漏扫描目标
        targets = collect_outputs(out) + self._logs()
        self.require(len(targets) >= 3, "前置条件：应有报告/manifest/日志可扫", str(targets))

        # ---- 微信 key
        key_leak = leak_report(targets, KEY_HEX)
        self.assertEqual(key_leak["full"], [], f"日志/报告里出现完整微信 key：{key_leak['full']}")
        self.assertEqual(key_leak["chunk"], [],
                         f"日志/报告里出现 key 的 8 字符片段：{key_leak['chunk']}")
        self.assertEqual(key_leak["short"], [],
                         f"日志/报告里出现 key 的 4 字符片段（已剔除长 hex 上下文）：{key_leak['short']}")

        # ---- 压缩包密码
        self.assertEqual(leak_report(targets, ZIP_PWD)["full"], [],
                         "压缩包密码明文出现在日志/报告/清单里")
        # ---- 文本凭证密码
        plain = leak_report(targets, TXT_PWD)
        self.assertEqual(plain["full"], [],
                         f"凭证密码明文出现在日志/报告/清单里：{plain['full']}")
        self.assertEqual(plain["chunk"], [],
                         f"凭证密码的片段出现在日志/报告/清单里：{plain['chunk']}")

        # ---- 报告只许给数量与脱敏账号
        html = ""
        for path in targets:
            if path.lower().endswith(".html"):
                with open(path, "r", encoding="utf-8", errors="replace") as fh:
                    html += fh.read()
        self.assertTrue(html, "前置条件：应有 report.html")
        self.assertIn("***", html, "报告里凭证账号应脱敏为 ***")
        self.assertNotIn(TXT_PWD, html, "报告不得含凭证密码明文")

    def test_password_book_not_copied_plaintext_outside_book(self) -> None:
        """安全红线：密码只允许留在用户自己的密码本里，不得被工具复制一份明文。

        证据面：``data/``（本地库目录）下的任何文件都不得含有密码明文；
        口令命中记录只允许 ``sha1[:8]``。
        """
        res = self._build_and_run()
        data_dir = self.p("data")
        self.require(os.path.isdir(data_dir), "前置条件：data/ 应被创建", data_dir)
        files = list(walk_files(data_dir))
        self.require(files, "前置条件：data/ 下应有文件", data_dir)
        hits = {f: ZIP_PWD for f in files if ZIP_PWD.encode("utf-8") in _read_bytes(f)}
        for path in files:
            self.info(f"data 文件: {os.path.relpath(path, data_dir)}")
        self.assertEqual(hits, {},
                         f"压缩包密码明文被写进 data/ 下的文件：{list(hits)}"
                         f"（DESIGN §5.4 只允许 pw_hit_sha8）")
        self.assertTrue(res["arch"], "前置条件：archives 应有记录")


def _read_bytes(path: str) -> bytes:
    try:
        with open(common.lp(path), "rb") as fh:
            return fh.read()
    except OSError:
        return b""


def _run_7z(args) -> tuple:
    import subprocess

    exe = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "bin", "7z", "7z.exe")
    proc = subprocess.run([exe] + [str(a) for a in args], capture_output=True, timeout=120)
    return (proc.returncode,
            proc.stdout.decode("utf-8", "replace"),
            proc.stderr.decode("utf-8", "replace"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
