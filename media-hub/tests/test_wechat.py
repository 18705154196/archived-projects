# -*- coding: utf-8 -*-
"""tests/test_wechat.py —— 必测清单 2：微信 ``.dat`` 三分支解密。

覆盖：
* V0 自造（jpg XOR 0x5A）→ 解出 jpg
* V1 固定 key 自造 → 解出
* V2 无 key → ``E_NO_KEY`` 且落 ``加密待解/``（**不是** ``_failed/``）
* V2 给错 key 不崩、V2 头截断不崩
* 真实 25 个 V2 样本无 key → 全部 ``enc_pending``
* 解密全程**源文件零改写**（sha256 前后一致）

直接运行：``python tests/test_wechat.py``
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from qa_util import (  # noqa: E402
    QACase, count_files, find_named, head_of, jpeg_bytes, sha256_file,
    v0_dat, v1_dat, v2_dat,
)

from core import common, pipeline, wechat  # noqa: E402

E2E = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "_tmp", "e2e", "input")


class TestWechatUnit(QACase):
    MODULE = "wechat"

    def test_v0_xor_roundtrip(self) -> None:
        raw = jpeg_bytes(320, 400)
        dat = self.write(self.p("v0.dat"), v0_dat(raw, 0x5A))
        self.require(head_of(dat, 3) != b"\xff\xd8\xff", "前置条件：V0 样本必须已 XOR",
                     head_of(dat, 3).hex())
        before = sha256_file(dat)

        res = wechat.decrypt_file(dat)

        self.assertTrue(res.ok, f"V0 应解出，实际 errcode={res.errcode} reason={res.reason}")
        self.assertEqual(res.kind, "jpeg", f"应解出 jpeg，实际={res.kind}")
        self.assertEqual(res.method, "v0_xor", f"方法应为 v0_xor，实际={res.method}")
        self.assertEqual(res.xor_key, 0x5A, f"反推 key 应为 0x5A，实际={res.xor_key:#x}")
        self.assertEqual(head_of_bytes(res.data, 3), b"\xff\xd8\xff", "解出内容必须是 JPEG 魔数")
        self.assertEqual(sha256_file(dat), before, "解密不得改写源文件")

    def test_v1_fixed_key(self) -> None:
        raw = jpeg_bytes(200, 260)
        dat = self.write(self.p("v1.dat"), v1_dat(raw))
        self.require(head_of(dat, 6) == wechat.V1_HEADER, "前置条件：V1 头", head_of(dat, 6).hex())
        before = sha256_file(dat)

        res = wechat.decrypt_file(dat)

        self.assertTrue(res.ok, f"V1 固定 key 应解出，实际 errcode={res.errcode} {res.reason}")
        self.assertEqual(res.kind, "jpeg", f"应解出 jpeg，实际={res.kind}")
        self.assertEqual(res.method, "v1_ecb", f"方法应为 v1_ecb，实际={res.method}")
        self.assertEqual(head_of_bytes(res.data, 3), b"\xff\xd8\xff", "解出内容必须是 JPEG 魔数")
        self.assertEqual(head_of_bytes(res.data, 2, tail=True), b"\xff\xd9",
                         "PKCS7 去填充后应以 JPEG EOI FF D9 结尾")
        self.assertEqual(res.data, raw, "PKCS7 去填充必须精确还原明文（不多不少字节）")
        self.assertEqual(sha256_file(dat), before, "解密不得改写源文件")

    def test_v2_no_key_is_no_key(self) -> None:
        key = bytes(range(16))
        dat = self.write(self.p("v2.dat"), v2_dat(jpeg_bytes(120, 160), key))
        res = wechat.decrypt_file(dat, key=None)

        self.assertFalse(res.ok, "无 key 不应解出")
        self.assertEqual(res.errcode, common.E_NO_KEY,
                         f"无 key 应 E_NO_KEY，实际={res.errcode} ({res.reason})")
        self.assertTrue(res.extra.get("needs_key"), f"应标记需人工给 key，extra={res.extra}")

    def test_v2_wrong_key_does_not_crash(self) -> None:
        key = bytes(range(16))
        dat = self.write(self.p("v2wrong.dat"), v2_dat(jpeg_bytes(120, 160), key))
        before = sha256_file(dat)

        res = wechat.decrypt_file(dat, key=b"0" * 16)

        self.assertFalse(res.ok, "错 key 不应解出")
        self.assertIn(res.errcode, (common.E_NO_KEY, common.E_DECRYPT),
                      f"错 key 应给 E_NO_KEY（等人给 key），实际={res.errcode}")
        self.assertEqual(head_of_bytes(res.data, 0), b"", "失败时不得返回半截数据")
        self.assertEqual(sha256_file(dat), before, "错 key 也不得改写源文件")

    def test_v2_truncated_header(self) -> None:
        dat = self.write(self.p("v2short.dat"), wechat.V2_HEADER + b"\x10\x00\x00")
        self.require(len(dat) > 0, "样本存在")
        res = wechat.decrypt_file(dat, key=b"1" * 16)
        self.assertFalse(res.ok, "截断的 V2 头不应解出")
        self.assertEqual(res.errcode, common.E_CORRUPT,
                         f"头不完整应 E_CORRUPT，实际={res.errcode} ({res.reason})")

    def test_v2_right_key(self) -> None:
        key = b"0123456789abcdef"
        dat = self.write(self.p("v2ok.dat"), v2_dat(jpeg_bytes(150, 200), key))
        res = wechat.decrypt_file(dat, key=key)
        self.assertTrue(res.ok, f"正确 key 应解出，实际 {res.errcode} {res.reason}")
        self.assertEqual(res.kind, "jpeg", f"应解出 jpeg，实际={res.kind}")

    def test_looks_like_dat(self) -> None:
        key = bytes(range(16))
        self.assertTrue(wechat.looks_like_dat(v2_dat(jpeg_bytes(64, 64), key)))
        self.assertTrue(wechat.looks_like_dat(v1_dat(jpeg_bytes(64, 64))))
        self.assertTrue(wechat.looks_like_dat(v0_dat(jpeg_bytes(64, 64), 0x33)))
        self.assertFalse(wechat.looks_like_dat(b"just plain text, not a dat file\n" * 4))


class TestWechatPipeline(QACase):
    """pipeline 级别：V2 无 key 必须落 ``加密待解/``，不是 ``_failed/``。"""

    MODULE = "wechat_pipeline"

    def test_v2_no_key_lands_in_enc_pending(self) -> None:
        src = self.p("src")
        dat = self.write(os.path.join(src, "wechat", "pic_001.dat"),
                         v2_dat(jpeg_bytes(100, 120), bytes(range(16))))
        self.require(os.path.isfile(dat), "前置条件：样本存在")
        self.require(head_of(dat, 6) == wechat.V2_HEADER, "前置条件：V2 头")

        cfg = self.cfg()  # 不设 wechat__aes_key_hex → 无 key
        with pipeline.Pipeline(cfg) as p:
            tid = p.create_task("run", [src], self.p("out"))
            p.scan(tid)
            rows = p.store.iter_files(tid)
            self.require(len(rows) == 1, "前置条件：应扫到 1 条", str(len(rows)))
            self.require(rows[0]["state"] == "pending", "扫描后应为 pending",
                         rows[0]["state"])
            p.run(tid, mode="copy")
            row = p.store.iter_files(tid)[0]
            eq = p.store.verify_equations(tid)

        self.assertEqual(row["state"], "enc_pending",
                         f"V2 无 key 应为 enc_pending，实际={row['state']} ({row.get('reason')})")
        self.assertEqual(row["category"], "加密待解",
                         f"类别应为 加密待解，实际={row['category']}")
        self.assertEqual(row["errcode"], common.E_NO_KEY,
                         f"错误码应 E_NO_KEY，实际={row['errcode']}")
        self.assertTrue(row["reason"], "必须给出可追溯的 reason")
        self.assertTrue(row["dst_path"], "原样归档必须落到磁盘")
        self.assertIn("加密待解", str(row["dst_path"]).replace("/", "\\"),
                      f"目标路径应在 加密待解/ 下，实际={row['dst_path']}")

        failed_dir = os.path.join(self.p("out"), "_failed")
        self.assertEqual(count_files(failed_dir) if os.path.isdir(failed_dir) else 0, 0,
                         "E_NO_KEY 绝不允许进 _failed/")
        self.assertTrue(find_named(self.p("out"), "pic_001.dat"),
                        "加密待解/ 下应保留原样 .dat")
        self.assertEqual(eq["by_state"].get("enc_pending"), 1, str(eq["by_state"]))

    def test_real_25_samples_all_enc_pending(self) -> None:
        corp = os.path.join(E2E, "wechat")
        if not os.path.isdir(corp):
            self.skipTest("真实 V2 语料未随离线包提供（隐私红线）；有语料时本用例照常全量校验")
        n = len([f for f in os.listdir(corp) if f.lower().endswith(".dat")])
        self.require(n == 25, f"前置条件：语料应含 25 个 .dat，实际 {n}", corp)

        cfg = self.cfg()
        with pipeline.Pipeline(cfg) as p:
            tid = p.create_task("run", [corp], self.p("out"))
            p.scan(tid)
            p.run(tid, mode="copy")
            eq = p.store.verify_equations(tid)
            audit = p.store.list_audit(tid, "decrypt")

        self.assertEqual(eq["by_state"].get("enc_pending"), 25,
                         f"25 个 V2 无 key 应全部 enc_pending，实际={eq['by_state']}")
        self.assertFalse(eq["by_state"].get("failed"),
                         f"不得有 failed，实际={eq['by_state']}")
        self.assertEqual(eq["unhandled"], 0,
                         f"E_NO_KEY 不计未处理，实际={eq['unhandled_by_code']}")
        enc_dir = os.path.join(self.p("out"), "加密待解")
        self.assertEqual(count_files(enc_dir), 25,
                         f"加密待解/ 应有 25 个文件，实际={count_files(enc_dir)}")
        failed_dir = os.path.join(self.p("out"), "_failed")
        self.assertEqual(count_files(failed_dir) if os.path.isdir(failed_dir) else 0, 0,
                         "_failed/ 必须为空")
        self.assertGreaterEqual(len(audit), 25,
                                f"每个待解文件都要写 audit(decrypt)，实际 {len(audit)} 条")


# ---------------------------------------------------------------- 小工具

def head_of_bytes(data: bytes, n: int, *, tail: bool = False) -> bytes:
    """内存数据的头/尾若干字节。"""
    if n <= 0:
        return b""
    return data[-n:] if tail else data[:n]


if __name__ == "__main__":
    unittest.main(verbosity=2)
