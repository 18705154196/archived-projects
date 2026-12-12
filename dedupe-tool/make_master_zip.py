# -*- coding: utf-8 -*-
r"""把 Win10/11 版与 Win7 兼容版合并成一个总交付包，并附带「版本选择指南」。

为什么要合并
    用户手里有两台机器：一台 Win10/11、一台老 Win7。以前是两个独立 zip，
    拷来拷去容易搞混用哪个。本脚本把两者打进同一个总包：
      - 根目录直接放 Win10/11 版 EXE（大多数机器双击即用）
      - ``Win7版\`` 子目录放 Win7 专用 EXE + 运行库 + Win7 说明
      - 根目录放 ``README.txt``（版本选择指南，GBK 落盘，Win7 记事本不乱码）

用法
    python make_master_zip.py
    python make_master_zip.py --out <zip 路径>

只读不写 C 盘：只读取已有的交付物（Win10/11 zip、Win7 zip），
不改动它们，新总包直接生成到 D 盘工作区。
"""
import argparse
import os
import sys
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
DELIVERY = os.path.join(ROOT, "交付")
DIST_WIN7 = os.path.join(ROOT, "dist-win7")

WIN10_ZIP = os.path.join(DELIVERY, "视频图片去重工具_v1.4_20261023.zip")
WIN7_ZIP = os.path.join(DIST_WIN7, "视频图片去重工具-Win7-20261029.zip")
WIN10_README = os.path.join(DELIVERY, "使用说明.txt")

OUT_DEFAULT = os.path.join(DELIVERY, "视频图片去重工具-总包-Win10+Win7-20261029.zip")

# 版本选择指南：GBK 落盘，中文 Windows 记事本默认 ANSI 解码才不乱码。
README_TXT = """视频图片去重工具 · 版本选择指南
================================

本总包同时包含「Win10/11 版」和「Win7 兼容版」两个版本。
请根据你的电脑系统选一个来用，两个功能完全一样，只是适配的系统不同。


一、先判断你的电脑是哪种系统
--------------------------------
  · 在桌面右键「此电脑 / 计算机」→「属性」，看「Windows 版本」。
  · 或者按键盘的 Win + Pause 键，也能直接打开系统属性。


二、该用哪个版本（照着选，不要两个都试）
----------------------------------------
  1) Windows 10 / Windows 11（大多数电脑）
     --------------------------------------------------
     → 用总包根目录的：「视频图片去重工具.exe」
     双击即可，不用安装任何运行库，什么都不用配。

  2) Windows 7（老电脑）
     --------------------------------------------------
     → 进「Win7版」文件夹，按系统位数选：
         · 64 位系统：视频图片去重工具-Win7-x64.exe
         · 32 位系统：视频图片去重工具-Win7-x86.exe
       怎么看位数：系统属性里的「系统类型」会写明
         「64 位操作系统」或「32 位操作系统」。
     → 如果双击报「丢失 python38.dll / ucrtbase」之类的错，
       先装「Win7版\\运行库」里的 VC_redist
       （x64 程序配 x64 运行库，x86 程序配 x86 运行库），
       装完一次，再双击程序就能用。
     → 更详细的 Win7 注意事项见「Win7版\\Win7使用说明.txt」。


三、为什么分两个版本
----------------------------------------
  原来的 Win10/11 版是用新版 Python 打的包，而 Python 从 3.9 起
  不再支持 Windows 7（它的运行库依赖 Windows 8 以后才有的系统组件，
  在 Win7 上会报「丢失 api-ms-win-core-path-l1-1-0.dll」或
  「Failed to load Python DLL」）。
  所以专门用最后一个仍支持 Win7 的 Python 3.8 重新打了一份 Win7 版。
  两个版本功能完全一致，只是打包用的 Python 版本不同。


四、怎么用（通用说明）
----------------------------------------
  见同目录的「使用说明.txt」。
  工具的界面是一个网页，需要 Chrome / Edge / Firefox 等现代浏览器才能打开
  （IE 浏览器打不开，会白屏报错）。如果机器只有 IE，程序会提示你
  把界面地址复制到现代浏览器里打开。
"""


def build(out_path):
    if not os.path.isfile(WIN10_ZIP):
        sys.exit("缺少 Win10/11 版 zip: " + WIN10_ZIP)
    if not os.path.isfile(WIN7_ZIP):
        sys.exit("缺少 Win7 版 zip: " + WIN7_ZIP)

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    # 先建好目标父目录，避免同名的 .zip 正在被占用导致写失败
    if os.path.exists(out_path):
        os.remove(out_path)

    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as z:
        # 1) Win10/11 版 EXE 平铺到根目录
        with zipfile.ZipFile(WIN10_ZIP) as z10:
            for name in z10.namelist():
                if name.endswith("/"):
                    continue
                base = os.path.basename(name)
                if base.lower() == "视频图片去重工具.exe":
                    data = z10.read(name)
                    z.writestr("视频图片去重工具.exe", data)
                    print("  加入 Win10/11 版 EXE: 视频图片去重工具.exe (%d 字节)" % len(data))

        # 2) Win7 版整包塞进 Win7版\ 子目录（保留其内部结构）
        with zipfile.ZipFile(WIN7_ZIP) as z7:
            for name in z7.namelist():
                if name.endswith("/"):
                    continue
                arc = "Win7版/" + name
                z.writestr(arc, z7.read(name))
                print("  加入 Win7 版: " + arc)

        # 3) 通用使用说明（直接用交付目录里已写好的那份）
        if os.path.isfile(WIN10_README):
            with open(WIN10_README, "rb") as f:
                z.writestr("使用说明.txt", f.read())
            print("  加入 使用说明.txt（通用）")

        # 4) 版本选择指南（GBK 编码）
        z.writestr("README.txt", README_TXT.encode("gbk"))
        print("  加入 README.txt（版本选择指南，GBK）")

    print("\n总包已生成: " + out_path)
    print("大小: %d 字节 (%.1f MB)" % (os.path.getsize(out_path), os.path.getsize(out_path) / 1024 / 1024))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=OUT_DEFAULT, help="输出总包 zip 路径")
    args = ap.parse_args()
    build(args.out)


if __name__ == "__main__":
    main()
