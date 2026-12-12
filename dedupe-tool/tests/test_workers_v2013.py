# -*- coding: utf-8 -*-
"""v2.0.13 回归：哈希并发按「最弱的那块盘」取，不再各盘相加。

背景（实测）：5 块盘相加算出 16，但哈希是一条全局队列、同目录文件连着，
16 个线程全压在同一块 USB 机械盘上 —— 活动时间 100%、读取 725KB/s、
队列 15、延迟 25ms，另外几块盘闲着。

这里不依赖本机硬件：把 disk_kind / disk_number 打桩，验证算法本身。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))

from dedupe import util                                     # noqa: E402

FAIL = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAIL.append(msg)


def with_stub(kinds, fn):
    """kinds: {'G':'usb', ...}；disk_number 按盘符顺序编号。"""
    old_kind, old_dn, old_cpus = util.disk_kind, util.disk_number, os.cpu_count
    util.disk_kind = lambda ch: kinds.get((ch or "C").upper(), "?")

    def _dn(ch):
        ch = (ch or "C").upper()
        return sorted(kinds).index(ch) if ch in kinds else 0

    util.disk_number = _dn
    os.cpu_count = lambda: 16
    try:
        return fn()
    finally:
        util.disk_kind, util.disk_number, os.cpu_count = old_kind, old_dn, old_cpus


def main():
    print("[1] 只有固态盘 → 8")
    check(with_stub({"C": "ssd"},
                    lambda: util.recommend_workers(["C:\\"])) == 8,
          "C(ssd) => 8")

    print("[2] 只有机械盘 → 6")
    check(with_stub({"E": "hdd"},
                    lambda: util.recommend_workers(["E:\\"])) == 6,
          "E(hdd) => 6")

    print("[3] 含 USB 盘 → 3（关键修复：不再被各盘相加抬到 16）")
    mixed = {"C": "ssd", "E": "hdd", "F": "hdd",
             "G": "usb", "H": "usb", "I": "usb", "J": "usb", "K": "usb"}
    check(with_stub(mixed, lambda: util.recommend_workers(
        ["C:\\", "E:\\", "F:\\", "G:\\", "H:\\", "I:\\", "J:\\", "K:\\"])) == 3,
        "混合盘含 USB => 3")

    print("[4] USB 不在扫描范围内就不该拖累线程数")
    check(with_stub(mixed, lambda: util.recommend_workers(["C:\\", "E:\\"])) == 6,
          "只扫 C+E => 6")

    print("[5] 同一块物理盘的多个分区只算一次")
    old_kind, old_dn = util.disk_kind, util.disk_number
    util.disk_kind = lambda ch: "usb"
    util.disk_number = lambda ch: 3          # G/H/I 同一块盘
    try:
        check(util.recommend_workers(["G:\\", "H:\\", "I:\\"]) == 3,
              "同盘三分区 => 3（不是 9）")
    finally:
        util.disk_kind, util.disk_number = old_kind, old_dn

    print("[6] 判断不出介质时保守取 4")
    check(with_stub({"Z": "?"}, lambda: util.recommend_workers(["Z:\\"])) == 4,
          "未知介质 => 4")

    print("[7] 空 roots 不能崩")
    check(with_stub({}, lambda: util.recommend_workers([])) == 4,
          "空 roots => 4（默认 C 未知）")

    print("[8] 真机自检：USB 盘要被识别成 usb")
    if os.name == "nt":
        real = {}
        for ch in "CDEFGHIJK":
            if os.path.exists(ch + ":\\"):
                real[ch] = util.disk_kind(ch)
        usb = [k for k, v in real.items() if v == "usb"]
        print("    本机介质：%s" % real)
        check(not usb or util.recommend_workers(
            [k + ":\\" for k in real]) <= 3,
            "含 USB 时建议值 <= 3（实际 %d）" % util.recommend_workers(
                [k + ":\\" for k in real]))

    print("[9] 界面下拉必须能选到建议值（含 3）")
    ui = open(os.path.join(os.path.dirname(HERE), "src", "dedupe", "ui.html"),
              encoding="utf-8").read()
    # 以前只有 1/2/4/6/8/12/16：建议 3 判断不中，选择框静悄悄留在默认的 1，
    # 界面写着"建议 3"、实际按 1 个线程跑。
    check('<option value="3">3</option>' in ui, "下拉里有 3")
    check("insertBefore(o" in ui or "insertBefore(o," in ui,
          "建议值不在列表里时会自动补一个选项")

    print("\nRESULT:", "PASS" if not FAIL else "FAIL(%d)" % len(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
