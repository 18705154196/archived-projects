# -*- coding: utf-8 -*-
"""tests/test_archive.py —— 必测清单 3：压缩包不可变 + 内层归类 + 四道防线。

覆盖：
* 原包 sha256 跑前跑后一致；落盘副本 sha256 == 原件
* zip 内层 jpg → ``图片/``、txt → ``文档其他``、mp3 → ``音频/``（manifest 带 inner_path）
* ``..\\`` 条目被拒 → ``E_SLIP``，且越界文件不落盘
* 条目数超限 → ``bomb``
* 嵌套 depth > 3 → ``depth_exceeded``
* 跑完 ``work/temp/<task>`` 不留解压产物

直接运行：``python tests/test_archive.py``
"""

from __future__ import annotations

import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_util import (  # noqa: E402
    QACase, find_named, jpeg_bytes, mp4_bytes, sha256_file, walk_files, zip_bytes,
)

from core import common, pipeline  # noqa: E402

_HEX8 = re.compile(r"^[0-9a-f]{8}$")


def _temp_leftovers(work_dir: str, task_id: int) -> list:
    """``work/temp/<task>`` 下残留的实体（8 位 hex 目录 = 解压临时区）。"""
    root = os.path.join(work_dir, "temp", str(task_id))
    left = []
    if not os.path.isdir(common.lp(root)):
        return left
    for name in os.listdir(common.lp(root)):
        full = os.path.join(root, name)
        if os.path.isdir(common.lp(full)):
            if _HEX8.match(name):
                left.append(f"临时解压目录未清理: {name}")
            elif any(True for _ in walk_files(full)):
                left.append(f"临时目录仍有文件: {name}")
        else:
            left.append(f"临时区残留文件: {name}")
    return left


class TestArchive(QACase):
    MODULE = "archive"

    # ------------------------------------------------------------ 正常展开
    def test_source_immutable_and_inner_routed(self) -> None:
        src = self.p("corpus")
        inner = {
            "photo.jpg": jpeg_bytes(300, 300, tag=b"\x0a"),
            "readme.txt": "这是一个中文说明文件\n".encode("utf-8"),
            "song.mp3": b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\x00" * 256,
        }
        pack = self.write(os.path.join(src, "pack.zip"), zip_bytes(inner))
        sha0 = sha256_file(pack)
        self.require(sha0, "前置条件：源包可读", pack)

        cfg = self.cfg(archive__extract=True)   # 本节专测解压，显式打开
        with pipeline.Pipeline(cfg) as p:
            tid = p.create_task("run", [src], self.p("out"))
            p.scan(tid)
            p.run(tid, mode="copy")
            rows = p.store.iter_files(tid)
            archives = [dict(r) for r in p.store.conn.execute(
                "SELECT * FROM archives WHERE task_id=?", (tid,)).fetchall()]
            leftovers = _temp_leftovers(self.p("work"), tid)

        # 1) 原包不可变
        self.assertEqual(sha256_file(pack), sha0, "运行结束后源包 sha256 必须不变")
        copies = find_named(os.path.join(self.p("out"), "压缩包"), "pack.zip")
        self.assertEqual(len(copies), 1, f"压缩包/ 下应有且仅有 1 份副本，实际={copies}")
        self.assertEqual(sha256_file(copies[0]), sha0,
                         "落盘副本 sha256 必须等于原件（字节级一致）")

        # 2) 内层按真实类型归类
        self.assertTrue(find_named(os.path.join(self.p("out"), "图片"), "photo.jpg"),
                        "zip 内层 jpg 应落 图片/")
        # v2.12 起 .txt/.md 归「文档」（老电子小说就是 txt），不再进「文档其他」
        self.assertTrue(find_named(os.path.join(self.p("out"), "文档"), "readme.txt"),
                        "zip 内层 txt 应落 文档/")
        self.assertTrue(find_named(os.path.join(self.p("out"), "音频"), "song.mp3"),
                        "zip 内层 mp3 应落 音频/")

        inners = [r for r in rows if int(r.get("from_archive") or 0) == 1]
        self.assertEqual(len(inners), 3, f"内层应有 3 行账本，实际={len(inners)}")
        for row in inners:
            self.assertTrue(row["inner_path"], f"内层行必须记 inner_path，实际={row}")
            self.assertEqual(row["archive_sha256"], sha0,
                             "内层行必须记父包 sha256")
            self.assertIn(row["state"], ("placed", "dup_merged"),
                          f"内层行应为终态，实际={row['state']} ({row.get('reason')})")

        # 3) archives 状态
        self.assertEqual(len(archives), 1, f"archives 表应 1 行，实际={archives}")
        self.assertEqual(archives[0]["status"], "extracted",
                         f"status 应为 extracted，实际={archives[0]['status']}")
        self.assertEqual(int(archives[0]["entries"]), 3,
                         f"条目数应 3，实际={archives[0]['entries']}")

        # 4) temp 清空
        self.assertEqual(leftovers, [], f"temp 未清空：{leftovers}")

    # ------------------------------------------------------------ Zip Slip
    def test_zip_slip_rejected(self) -> None:
        src = self.p("corpus")
        payload = {"ok.txt": b"fine", "..\\evil.txt": b"pwned"}
        pack = self.write(os.path.join(src, "slip.zip"), zip_bytes(payload))
        sha0 = sha256_file(pack)
        self.require(sha0, "前置条件：源包可读")

        cfg = self.cfg(archive__extract=True)   # 本节专测解压，显式打开
        with pipeline.Pipeline(cfg) as p:
            tid = p.create_task("run", [src], self.p("out"))
            p.scan(tid)
            p.run(tid, mode="copy")
            rows = p.store.iter_files(tid)
            arch = [dict(r) for r in p.store.conn.execute(
                "SELECT * FROM archives WHERE task_id=?", (tid,)).fetchall()]

        self.assertEqual(sha256_file(pack), sha0, "拒解也必须保持原包不可变")
        self.assertEqual(len(rows), 1, f"只应有父包 1 行，实际={len(rows)}")
        row = rows[0]
        self.assertEqual(row["errcode"], common.E_SLIP,
                         f"越界条目应报 E_SLIP，实际={row['errcode']} ({row.get('reason')})")
        self.assertTrue(row["dst_path"], "拒解时原包仍应落盘归档")
        self.assertFalse(([r for r in arch if str(r.get("status")) == "extracted"]),
                         f"越界包不得标记 extracted，实际={arch}")
        outside = os.path.join(self.p("evil.txt"))
        self.assertFalse(os.path.exists(outside), "越界文件绝不允许写到 out 之外")
        self.assertEqual(find_named(self.p("out"), "evil.txt"), [],
                         "越界文件不得出现在任何输出目录")

    # ------------------------------------------------------------ 炸弹闸
    def test_entry_count_limit_keeps_pack(self) -> None:
        """v2.10 起：仅「条目太多」不再判失败，改为整包保留（手机下载目录常见）。"""
        src = self.p("corpus")
        payload = {f"f{i}.txt": f"payload-{i}".encode() for i in range(5)}
        pack = self.write(os.path.join(src, "many.zip"), zip_bytes(payload))
        sha0 = sha256_file(pack)
        self.require(len(payload) == 5, "前置条件：5 个条目")

        cfg = self.cfg(archive__extract=True, archive__max_entries=3)
        with pipeline.Pipeline(cfg) as p:
            tid = p.create_task("run", [src], self.p("out"))
            p.scan(tid)
            p.run(tid, mode="copy")
            rows = p.store.iter_files(tid)
            arch = [dict(r) for r in p.store.conn.execute(
                "SELECT * FROM archives WHERE task_id=?", (tid,)).fetchall()]

        self.assertEqual(sha256_file(pack), sha0, "整包保留也不得改动原包")
        self.assertEqual(len(rows), 1, f"不应展开任何内层，实际账本 {len(rows)} 行")
        self.assertFalse(rows[0]["errcode"],
                         f"条目过多不算失败，errcode 应为空，实际={rows[0]['errcode']}")
        self.assertIn(rows[0]["state"], ("placed", "dup_merged"),
                      f"条目过多应正常落盘，实际={rows[0]['state']}")
        self.assertTrue(rows[0]["dst_path"], "原包必须已落盘")
        self.assertEqual([a["status"] for a in arch], ["kept"],
                         f"archives.status 应为 kept，实际={arch}")

    # ------------------------------------------------------------ depth > 3
    def test_depth_exceeded(self) -> None:
        src = self.p("corpus")
        os.makedirs(os.path.join(src), exist_ok=True)
        d4 = zip_bytes({"deep.txt": b"level-4"})
        d3 = zip_bytes({"d4.zip": d4})
        d2 = zip_bytes({"d3.zip": d3})
        d1 = zip_bytes({"d2.zip": d2})
        root = self.write(os.path.join(src, "root.zip"), zip_bytes({"d1.zip": d1}))
        sha0 = sha256_file(root)
        max_depth = 3
        self.require(max_depth == 3, "前置条件：默认 app.max_depth = 3")

        cfg = self.cfg(archive__extract=True, app__max_depth=max_depth)
        with pipeline.Pipeline(cfg) as p:
            tid = p.create_task("run", [src], self.p("out"))
            p.scan(tid)
            p.run(tid, mode="copy")
            rows = p.store.iter_files(tid)

        self.assertEqual(sha256_file(root), sha0, "深度截断也不得改动原包")
        depths = {int(r.get("depth") or 0) for r in rows}
        self.assertLessEqual(max(depths), max_depth + 1,
                             f"最深行应停在 depth={max_depth + 1}，实际 depths={sorted(depths)}")
        at_limit = [r for r in rows if int(r.get("depth") or 0) == max_depth + 1]
        self.assertTrue(at_limit, f"应有 depth={max_depth + 1} 的行，实际 depths={sorted(depths)}")
        for row in at_limit:
            self.assertEqual(row["state"], "skipped",
                             f"超深条目应 skipped，实际={row['state']} ({row.get('reason')})")
            self.assertEqual(row["errcode"], common.E_DEPTH,
                             f"超深条目应 E_DEPTH，实际={row['errcode']}")
            self.assertIn("depth", str(row.get("reason") or ""),
                          f"reason 应可追溯，实际={row.get('reason')}")
        self.assertTrue(find_named(os.path.join(self.p("out"), "压缩包"), "d4.zip"),
                        "超深的内层包应按原样收进 压缩包/")

    # ------------------------------------------------------------ 密码本失败 → 加密压缩包
    def test_encrypted_archive_goes_to_enc_archive(self) -> None:
        src = self.p("corpus")
        payload_path = self.write(self.p("stage", "secret.txt"), b"top-secret-body")
        enc = os.path.join(src, "locked.7z")
        os.makedirs(os.path.join(src), exist_ok=True)
        rc, out, err = _run_7z(["a", "-t7z", "-pNOMATCHPWD", "-mhe=on", enc,
                                payload_path])
        self.require(rc == 0 and os.path.isfile(enc),
                     "前置条件：7z 必须能造出加密包", f"rc={rc} {out[-300:]} {err[-300:]}")
        sha0 = sha256_file(enc)

        cfg = self.cfg(archive__extract=True, archive__password_book=os.path.join(self.p("empty_book.txt")))
        self.write(os.path.join(self.p("empty_book.txt")), b"wrong-one\nwrong-two\n")
        with pipeline.Pipeline(cfg) as p:
            tid = p.create_task("run", [src], self.p("out"))
            p.scan(tid)
            p.run(tid, mode="copy")
            rows = p.store.iter_files(tid)
            arch = [dict(r) for r in p.store.conn.execute(
                "SELECT * FROM archives WHERE task_id=?", (tid,)).fetchall()]

        self.assertEqual(sha256_file(enc), sha0, "加密包必须原样保留")
        self.assertEqual(len(rows), 1, f"应只 1 行，实际 {len(rows)}")
        row = rows[0]
        self.assertEqual(row["category"], "加密压缩包",
                         f"密码本失败应归 加密压缩包/，实际={row['category']}")
        self.assertEqual(row["errcode"], common.E_PWD_FAIL,
                         f"应报 E_PWD_FAIL，实际={row['errcode']} ({row.get('reason')})")
        self.assertEqual([a["status"] for a in arch], ["encrypted"],
                         f"archives.status 应为 encrypted，实际={arch}")
        self.assertGreaterEqual(int(arch[0]["pw_tried"]), 1,
                                f"必须记录已试密码数，实际={arch[0]['pw_tried']}")
        self.assertTrue(find_named(os.path.join(self.p("out"), "加密压缩包"), "locked.7z"),
                        "原件应落 加密压缩包/")


def _run_7z(args) -> tuple:
    """调项目自带 7z（造加密包用）。"""
    import subprocess

    exe = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "bin", "7z", "7z.exe")
    proc = subprocess.run([exe] + [str(a) for a in args], capture_output=True, timeout=120)
    return (proc.returncode,
            proc.stdout.decode("utf-8", "replace"),
            proc.stderr.decode("utf-8", "replace"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
