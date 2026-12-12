# -*- coding: utf-8 -*-
"""生成 Win10/11 正常版的 GBK 使用说明，并打成交付 zip。

为什么要有这个脚本
    1) 说明必须 **GBK(ANSI)** 落盘 —— 中文 Windows 记事本按 ANSI 解码，UTF-8
       存过去就是天书（与 Win7 包同口径，见 make_win7_zip.py 的 write_gbk）。
    2) 说明必须以 **dist\\使用说明.txt 全文**为基线，只做"插入新段落 + 换版本行"，
       保证 v2.2 原有功能说明一个字都不丢（用文本变换而不是重写，避免手抄漏段）。
    3) zip 内只放 2 个扁平条目（exe + 说明），中文名走 UTF-8 标志位 0x800。

用法
    python make_std_zip.py
    python make_std_zip.py --dist D:\\file-dedupe\\dist-std --out <zip 路径>

只读 dist\\使用说明.txt（v2.2 归档），不写、不改、不删 dist\\ 下任何文件。
"""
import argparse
import hashlib
import os
import sys
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))

BASE_README = os.path.join(ROOT, "dist", "使用说明.txt")

DIST_DEFAULT = os.environ.get("FD_DIST") or os.path.join(ROOT, "dist-std")
EXE_NAME = "文件去重工具.exe"
TXT_NAME = "使用说明.txt"
ZIP_NAME = "文件去重工具-Win10-11-20261029.zip"
OUT_DEFAULT = os.path.join(DIST_DEFAULT, ZIP_NAME)

# ---- 新增段落 1：放在最前面（与 Win7 说明的「零、浏览器要求」同构）
SECTION_ZERO = u"""零、打开界面用的浏览器（很重要，先看这条）
------------------------------------------
本工具的界面是一个网页，程序启动后会自动帮你打开浏览器。它会按顺序在常见
安装位置里找下面这些浏览器，找到哪个就用哪个打开：

  Chrome（谷歌） / Edge / Firefox（火狐） / 360极速浏览器 / 360安全浏览器 /
  QQ 浏览器 / 搜狗浏览器

  · 找到就直接用那个浏览器打开界面，不受系统"默认浏览器"设置影响 ——
    所以即使你把 IE 设成了默认浏览器，程序也会绕过它去用 Chrome。
  · 机器上确实一个现代浏览器都没有、只装了 IE，会看到一个白底黑字的提示页，
    上面写着「请用 Chrome / Edge / Firefox / 360 / QQ 浏览器打开」，并把本次的
    界面地址原样显示在一个可以点选的输入框里。
    把那个地址复制出来，粘到任意现代浏览器的地址栏回车即可。
    同一个地址也写在程序目录下的 data\\界面地址.txt 里。
  · 为什么不用 IE：本界面用到了现代浏览器的语法，IE 打不开，打开也只会白屏
    或者满屏脚本报错。所以程序宁可给你一张提示页，也不往 IE 里塞。

  建议：机器上至少装一个 Chrome 或 Edge，界面体验最稳。
"""

# ---- 新增段落 2：插在「二、怎么开始」的双击那一行后面
WAIT_NOTE = u"""如果双击后没反应，请耐心等 5~10 秒 —— 单文件版每次启动都要先把
运行环境解压到临时目录，第一次运行（或换了电脑）会更慢一点，不是卡死了。
等一会儿浏览器会自己弹出来；也可以手动打开 data\\界面地址.txt 里的地址。"""

VERSION_OLD = u"版本：v2.2（2026-10-27）"
VERSION_NEW = u"版本：v2.2（2026-10-27 功能基线）+ 2026-10-29 打包更新"


def sha256_of(path):
    """文件 sha256（大写十六进制）。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().upper()


def build_readme_text():
    """以 v2.2 原文为基线，插入新段落并替换版本行，返回 (text, 统计信息)。"""
    if not os.path.exists(BASE_README):
        raise SystemExit("缺少基线说明：%s" % BASE_README)
    with open(BASE_README, "rb") as f:
        text = f.read().decode("utf-8")
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    stats = {"base_chars": len(text)}

    # 1) 在最前面的标题下划线之后插入「零、」段落
    title_underline = u"==============================\n\n"
    idx = text.find(title_underline)
    if idx < 0:
        raise SystemExit("基线说明格式变了，找不到标题下划线，拒绝盲插")
    cut = idx + len(title_underline)
    text = text[:cut] + SECTION_ZERO + u"\n" + text[cut:]

    # 2) 在「二、怎么开始」的双击那一行后面补"等 5~10 秒"
    anchor = (u"双击「文件去重工具.exe」，浏览器会自动打开界面"
              u"（只监听本机，局域网看不到）。")
    if anchor not in text:
        raise SystemExit("基线说明格式变了，找不到「二、怎么开始」的双击说明行")
    text = text.replace(anchor, anchor + u"\n\n" + WAIT_NOTE, 1)

    # 3) 版本行
    if VERSION_OLD not in text:
        raise SystemExit("基线说明里找不到版本行：%s" % VERSION_OLD)
    text = text.replace(VERSION_OLD, VERSION_NEW, 1)

    stats["final_chars"] = len(text)
    return text, stats


def write_gbk(path, text):
    """按 GBK(ANSI) 写文本，中文记事本打开不乱码。

    与 make_win7_zip.py 的 write_gbk 同款口径：去掉 Markdown 的 ** 星号
    （记事本里会原样显示成星号，很难看），统一 CRLF。
    """
    text = text.replace("**", "")
    text = text.replace("\r\n", "\n")
    data_crlf = text.replace("\n", "\r\n")
    try:
        blob = data_crlf.encode("gbk")
    except UnicodeEncodeError as e:
        bad = data_crlf[e.start:e.end]
        raise SystemExit(
            "有字符无法用 GBK 编码（会变成问号）：%r（位置 %d）。"
            "请改成 GBK 里存在的字符后重跑。" % (bad, e.start))
    with open(path, "wb") as f:
        f.write(blob)
    return blob, text


def verify_gbk(path, expect_text):
    """落盘后回读校验：GBK 能解开、问号 0 个、星号 0 个、字符不丢。"""
    with open(path, "rb") as f:
        blob = f.read()
    text = blob.decode("gbk")
    # 编码侧已用 strict，不会产生 '?'；再核一遍防上游意外
    q_ascii = text.count(u"?")
    q_wide = text.count(u"\uff1f")
    stars = text.count(u"*")
    # 回读内容（换行还原成 \n）必须与待写内容逐字符一致 —— 证明确实没丢字
    round_trip = text.replace("\r\n", "\n")
    lossless = (round_trip == expect_text)
    if not lossless:
        # 给出第一处差异，方便定位
        a, b = round_trip, expect_text
        pos = next((i for i in range(min(len(a), len(b))) if a[i] != b[i]),
                   min(len(a), len(b)))
        raise SystemExit(
            "回读校验失败：内容与期望不一致（第 %d 字符，实际 %r / 期望 %r）"
            % (pos, a[pos:pos + 20], b[pos:pos + 20]))
    if q_ascii != 0 or stars != 0:
        raise SystemExit(
            "回读校验失败：ASCII 问号 %d 个 / 星号 %d 个（都应为 0）"
            % (q_ascii, stars))
    return {
        "bytes": len(blob),
        "chars": len(text),
        "q_ascii": q_ascii,
        "q_wide": q_wide,
        "stars": stars,
        "lossless": lossless,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="生成 GBK 使用说明并打 Win10/11 交付 zip")
    ap.add_argument("--dist", default=DIST_DEFAULT)
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)

    dist = os.path.abspath(args.dist)
    # 红线：产物目录必须是我们自己的 dist-std，绝不能是 dist\ 或 dist-win7\
    for prot in (os.path.join(ROOT, "dist"), os.path.join(ROOT, "dist-win7")):
        pr = os.path.normcase(os.path.abspath(prot))
        tgt = os.path.normcase(dist)
        if tgt == pr or tgt.startswith(pr + os.sep):
            raise SystemExit("[拒绝执行] --dist 指向受保护目录：%s" % dist)

    out = os.path.abspath(args.out or os.path.join(dist, ZIP_NAME))
    exe = os.path.join(dist, EXE_NAME)
    if not os.path.exists(exe):
        raise SystemExit("缺少 EXE，先跑 build_std.py：%s" % exe)

    text, stats = build_readme_text()
    txt_path = os.path.join(dist, TXT_NAME)
    expect_text = text.replace("**", "").replace("\r\n", "\n")
    blob, written_text = write_gbk(txt_path, text)
    chk = verify_gbk(txt_path, expect_text)

    print("说明文件：%s" % txt_path)
    print("  基线字符数 %d -> 成品字符数 %d"
          % (stats["base_chars"], stats["final_chars"]))
    print("  字节数 %d / 字符数 %d" % (chk["bytes"], chk["chars"]))
    print("  ASCII 问号 %d / 全角问号 %d / 星号 %d"
          % (chk["q_ascii"], chk["q_wide"], chk["stars"]))
    print("  GBK 回读逐字符一致：%s" % chk["lossless"])

    # ---- 封 zip：2 个扁平条目，中文名 UTF-8 标志位
    if os.path.exists(out):
        os.remove(out)
    entries = [(exe, EXE_NAME), (txt_path, TXT_NAME)]
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as z:
        for src, arcname in entries:
            z.write(src, arcname)

    print("\n已生成：%s" % out)
    with zipfile.ZipFile(out) as z:
        bad = z.testzip()
        infos = z.infolist()
        print("\n==== zip 内容 ====")
        for info in infos:
            print("  %-24s %10d -> %10d  flag=0x%03x"
                  % (info.filename, info.file_size, info.compress_size,
                     info.flag_bits))
        if bad is not None:
            raise SystemExit("zip CRC 校验失败：%s" % bad)
        print("\n  testzip()：全部条目 CRC 通过（返回 None）")
        print("  条目数：%d" % len(infos))

    size = os.path.getsize(out)
    print("\n==== 交付 ====")
    print("  zip    %s" % out)
    print("  字节   %d（%.2f MB）" % (size, size / 1048576.0))
    print("  sha256 %s" % sha256_of(out))
    print("  exe    %d 字节  sha256=%s"
          % (os.path.getsize(exe), sha256_of(exe)))
    print("  txt    %d 字节  sha256=%s" % (chk["bytes"], sha256_of(txt_path)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
