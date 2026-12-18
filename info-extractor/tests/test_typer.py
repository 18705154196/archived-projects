# -*- coding: utf-8 -*-
"""tests/test_typer.py —— 必测清单 1：类型嗅探（以文件头魔数为准，扩展名仅兜底）。

覆盖：
* 伪装 ``.jpg`` 的 mp4 → 判视频 + ``ext_mismatch``
* 无扩展名 png
* 微信 ``.dat`` V1/V2 头、V0 单字节 XOR 反推
* ``sqlite`` 不被当 zip（含改名为 .zip 的情况）
* ``apk`` = zip + AndroidManifest.xml（纯 zip 不得判 apk）
* ``torrent`` bencode 结构校验

直接运行：``python tests/test_typer.py``
"""

from __future__ import annotations

import os
import sqlite3
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_util import (  # noqa: E402
    QACase, apk_bytes, head_of, jpeg_bytes, mp4_bytes, png_bytes, torrent_bytes,
    v0_dat, v1_dat, v2_dat, zip_bytes,
)

from core import typer  # noqa: E402

E2E = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "_tmp", "e2e", "input")


class TestTyper(QACase):
    MODULE = "typer"

    # ------------------------------------------------------------ 1. 伪装后缀
    def test_mp4_disguised_as_jpg(self) -> None:
        mp4 = mp4_bytes(2048)
        self.require(mp4[4:8] == b"ftyp", "样本必须是 ISO BMFF 头", mp4[:16].hex())
        path = self.write(self.p("movie.jpg"), mp4)
        self.require(os.path.isfile(path), "样本文件应存在")

        res = typer.sniff(path)
        self.assertEqual(typer.family_of(res.kind), "video",
                         f"内容为 mp4 应判视频，实际 kind={res.kind} detail={res.detail}")
        self.assertTrue(res.ext_mismatch,
                        f".jpg 扩展名与视频内容冲突应标 ext_mismatch，实际={res.ext_mismatch}")

    def test_png_without_extension(self) -> None:
        png = png_bytes()
        self.require(png[:8] == b"\x89PNG\r\n\x1a\n", "样本必须是 PNG 魔数")
        path = self.write(self.p("noext_file"), png)

        res = typer.sniff(path)
        self.assertEqual(res.kind, "png", f"无扩展名 png 应认出，实际={res.kind}")
        self.assertFalse(res.ext_mismatch, "无扩展名不构成冲突")
        self.assertEqual(res.ext, "", "无扩展名时 ext 应为空")

    # ------------------------------------------------------------ 2. 微信 .dat
    def test_dat_v2_header_from_real_corpus(self) -> None:
        corp = os.path.join(E2E, "wechat")
        if not os.path.isdir(corp):
            self.skipTest("真实 V2 语料未随离线包提供（隐私红线）；有语料时本用例照常校验")
        samples = sorted(os.listdir(corp))[:3]
        self.require(len(samples) == 3, "至少需要 3 个真实 .dat 样本", str(samples))
        for name in samples:
            path = os.path.join(corp, name)
            head = head_of(path, 16)
            self.require(head.startswith(b"\x07\x08V2\x08\x07"),
                         f"{name} 前置条件：应为 V2 头", head[:6].hex())
            res = typer.sniff(path)
            self.assertEqual(res.kind, "wechat_dat",
                             f"{name} 应判 wechat_dat，实际={res.kind} detail={res.detail}")

    def test_dat_v1_header(self) -> None:
        path = self.write(self.p("v1.dat"), v1_dat(jpeg_bytes(120, 150)))
        self.require(open(path, "rb").read(6) == b"\x07\x08V1\x08\x07", "V1 头前置条件")
        res = typer.sniff(path)
        self.assertEqual(res.kind, "wechat_dat", f"V1 头应判 wechat_dat，实际={res.kind}")

    def test_dat_v0_xor_detected(self) -> None:
        raw = jpeg_bytes(120, 150)
        dat = v0_dat(raw, 0x5A)
        self.require(dat[:3] != b"\xff\xd8\xff", "V0 样本必须已 XOR（不是明文 jpeg）")
        self.require(dat[0] ^ 0x5A == 0xFF, "XOR 反推前置条件：首字节应能还原 0xFF")
        path = self.write(self.p("v0.dat"), dat)

        res = typer.sniff(path)
        self.assertEqual(res.kind, "wechat_dat",
                         f"V0 XOR .dat 应判 wechat_dat，实际={res.kind} detail={res.detail}")

    def test_dat_v2_constructed(self) -> None:
        key = bytes(range(16))
        path = self.write(self.p("v2.dat"), v2_dat(jpeg_bytes(64, 80), key))
        self.require(open(path, "rb").read(6) == b"\x07\x08V2\x08\x07", "V2 头前置条件")
        res = typer.sniff(path)
        self.assertEqual(res.kind, "wechat_dat", f"V2 头应判 wechat_dat，实际={res.kind}")

    # ------------------------------------------------------------ 3. sqlite 优先于 zip
    def test_sqlite_not_zip(self) -> None:
        db = self.p("notes.db")
        os.makedirs(os.path.dirname(db), exist_ok=True)
        conn = sqlite3.connect(db)
        try:
            conn.execute("CREATE TABLE t(x)")
            conn.execute("INSERT INTO t VALUES(1)")
            conn.commit()
        finally:
            conn.close()
        with open(db, "rb") as fh:
            head = fh.read(16)
        self.require(head.startswith(b"SQLite format 3\x00"), "样本必须是 SQLite 头", head.hex())

        res = typer.sniff(db)
        self.assertEqual(res.kind, "sqlite", f"应判 sqlite，实际={res.kind}")
        self.assertNotEqual(typer.family_of(res.kind), "archive", "sqlite 不得归入压缩包家族")

    def test_sqlite_renamed_to_zip(self) -> None:
        db = self.p("renamed.zip")
        conn = sqlite3.connect(db)
        try:
            conn.execute("CREATE TABLE t(x)")
            conn.commit()
        finally:
            conn.close()
        res = typer.sniff(db)
        self.assertEqual(res.kind, "sqlite",
                         f"改名为 .zip 的 sqlite 仍应以内容为准，实际={res.kind}")
        self.assertTrue(res.ext_mismatch, "内容 sqlite + 扩展 .zip 应标 ext_mismatch")

    # ------------------------------------------------------------ 4. apk / zip
    def test_apk_requires_manifest(self) -> None:
        apk = self.write(self.p("app.apk"), apk_bytes())
        self.require(zipfile_is_zip(apk), "apk 样本必须是合法 zip")
        res = typer.sniff(apk)
        self.assertEqual(res.kind, "apk", f"zip+AndroidManifest 应判 apk，实际={res.kind}")
        self.assertFalse(res.ext_mismatch, "apk 扩展 + apk 内容不算冲突")

    def test_plain_zip_is_not_apk(self) -> None:
        path = self.write(self.p("plain.apk"), zip_bytes({"a.txt": b"hello"}))
        res = typer.sniff(path)
        self.assertNotEqual(res.kind, "apk", f"没有 AndroidManifest 不得判 apk，实际={res.kind}")
        self.assertEqual(typer.family_of(res.kind), "archive",
                         f"应归压缩包家族，实际={res.kind}")

    # ------------------------------------------------------------ 5. torrent bencode
    def test_torrent_bencode(self) -> None:
        blob = torrent_bytes()
        self.require(blob.startswith(b"d") and b"8:announce" in blob, "样本必须是 bencode 字典")
        path = self.write(self.p("linux.torrent"), blob)
        res = typer.sniff(path)
        self.assertEqual(res.kind, "torrent", f"bencode announce/info 应判种子，实际={res.kind}")

    def test_text_d_is_not_torrent(self) -> None:
        path = self.write(self.p("note.txt"), b"data dump: nothing here, plain text\n")
        res = typer.sniff(path)
        self.assertNotEqual(res.kind, "torrent", "纯文本不得误判种子")
        self.assertEqual(res.kind, "text", f"应判 text，实际={res.kind}")

    # ------------------------------------------------------------ 6. 真实语料全量核对
    def test_real_corpus_kinds(self) -> None:
        if not os.path.isdir(E2E):
            self.skipTest("真实语料未随离线包提供（隐私红线）；有语料时本用例照常全量校验")
        expect = {
            "clip.mp4": "video", "song.mp3": "audio", "app.apk": "apk",
            "ubuntu.torrent": "torrent", "pack.zip": "archive",
            "身份证正面.png": "image",
        }
        for name, family in expect.items():
            path = os.path.join(E2E, name)
            self.require(os.path.isfile(path), f"语料 {name} 必须存在（前置条件）")
            res = typer.sniff(path)
            self.assertEqual(typer.family_of(res.kind), family,
                             f"{name} 应归 {family}，实际 kind={res.kind} detail={res.detail}")


def zipfile_is_zip(path: str) -> bool:
    import zipfile

    return zipfile.is_zipfile(path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
