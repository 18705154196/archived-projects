# -*- coding: utf-8 -*-
"""把 Win7 兼容包（x64/x86）与运行库兜底材料打成最终交付 zip。

为什么要有这个脚本
    交付物里除了 EXE，还必须带两样东西：
      1) ``运行库\\VC_redist.*.exe``：Python 3.8 的 ``python38.dll`` 依赖 UCRT
         （``api-ms-win-crt-*.dll`` + ``ucrtbase.dll``），Windows 7 不自带，
         必须由 VC++ 2015-2019 运行库补上（对应 KB2999226）。
      2) ``Win7使用说明.txt``：中文 Windows 7 记事本默认按 ANSI(GBK) 解码，
         所以这份说明**必须用 GBK 落盘**，用 UTF-8 存会乱码成天书。

用法
    python make_win7_zip.py
    python make_win7_zip.py --dist D:\\file-dedupe\\dist-win7 --out <zip 路径>

只读不写 C 盘；只读取 dist-win7 下已打好的 EXE，不改动它们。
"""
import argparse
import hashlib
import os
import sys
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
DIST_DEFAULT = os.path.join(ROOT, "dist-win7")
VCREDIST_DIR = os.path.join(ROOT, "_vcredist")
OUT_DEFAULT = os.path.join(DIST_DEFAULT, "文件去重工具-Win7-20261028.zip")

EXE_NAMES = ("文件去重工具-Win7-x64.exe", "文件去重工具-Win7-x86.exe")
VCREDIST_NAMES = ("VC_redist.x64.exe", "VC_redist.x86.exe")

WIN7_README = u"""文件去重工具 Win7 兼容版 · 使用说明
======================================

零、浏览器要求（很重要，先看这条）
----------------------------------
本工具的界面是网页，需要**现代浏览器**之一：Chrome（谷歌）/ Edge / Firefox（火狐）
/ 360 浏览器 / QQ 浏览器 / 搜狗浏览器。

  **IE 打不开**。Win7 默认浏览器就是 IE，IE 不认识界面用到的那些新语法，
  打开只会满屏报错、白壳（什么都没有）。所以程序启动时会自动在常见安装位置
  里帮你找一个现代浏览器来打开。

  如果程序没找到（机器上只装了 IE），你会看到一个白底黑字的提示页，
  上面写着「请用 Chrome / Edge / Firefox / 360 / QQ 浏览器打开」，
  并把**本次的界面地址**原样显示在一个可以点选的输入框里。
  你把那个地址复制出来，粘到任意现代浏览器的地址栏回车即可。
  同一个地址也写在程序目录下的 data\\界面地址.txt 里。

  机器上确实一个现代浏览器都没有的话，先装一个再双击本程序。
  **注意版本**（Win7 能装的最后一个版本，装新版会提示"不支持此操作系统"）：
    · Chrome（谷歌）：请装 **109 版**（109 是最后一个支持 Win7 的版本）
    · Firefox（火狐）：请装 **115 ESR**（115 是 Win7 能用的最后一个 ESR 大版本）
    · Edge：Win7 上最后能装的是 **109 版**
    · 360 / QQ / 搜狗浏览器：官网当前版本即可（这几家仍支持 Win7）
  官网首页默认给的是最新版，Win7 上装不上；找不到旧版就换个浏览器，不必死磕。

一、为什么会有这个包
--------------------
原来的包在一台 Windows 7 电脑上打不开，报下面两种错：
  1) 无法启动此程序，因为计算机中丢失 api-ms-win-core-path-l1-1-0.dll
  2) Failed to load Python DLL ...\\python313.dll ... 找不到指定的模块

原因：原来的工具是用 Python 3.13 打包的，而 Python 从 3.9 版开始就不再支持
Windows 7 了（它的 python313.dll 依赖 Windows 8 以后才有的系统组件）。
本包改用最后一个支持 Win7 的 Python 3.8 重新打包，下面两件事分开说清楚：

  · 第 1 个错（api-ms-win-core-path-l1-1-0.dll）已经彻底消失 ——
    新包不再依赖 Windows 8 才有的那个系统组件，这个弹窗不会有第二次。

  · 第 2 个错（Failed to load Python DLL …）如果还弹，请先看清楚
    弹窗里写的是哪个 dll 名字，两种情况完全是两回事：

      - 里面写的是 python313.dll
        → 你打开的还是老包，用错文件了。请用本包里的
          文件去重工具-Win7-x64.exe（名字里带 -Win7-）。

      - 里面写的是 python38.dll
        → 说明包是对的，只是这台 Windows 7 缺微软的「通用 C 运行库(UCRT)」。
          按第二条装上运行库就好，装一次以后都不用再管。
          这不是"没修好"，是老系统本来就没预装这个组件。

程序功能与 v2.2 完全一致，只是换了打包用的运行时。

二、怎么运行（先直接试；报错再装运行库）
----------------------------------------
先说一句：放哪儿很关键。
    请把整个文件夹解压到有写权限的位置，例如：
        D:\工具\文件去重工具      （自己新建一个文件夹）
        桌面上的「文件去重工具」文件夹
    不要放在 C:\Program Files 或 C:\Program Files (x86) 下面。
    原因：程序要在这个文件夹里建 data 目录存数据（数据库 dedupe.db、
    界面地址.txt），而 C:\Program Files 受系统保护，普通程序写不进去 ——
    放那儿双击后只会弹「无法创建数据目录」，然后没法用。

第 1 步：先直接双击试
    双击  文件去重工具-Win7-x64.exe
    稍等几秒（单文件版首次启动要把运行环境解到临时目录，老机器可能要 5~10 秒），
    浏览器会自动打开操作界面。

      · 能打开界面 —— 成功，到此结束。**第 2 步不用做，什么都不用装。**

      · 如果弹出下面两种报错之一：
          「无法启动此程序，因为计算机中丢失 api-ms-win-crt-runtime-l1-1-0.dll」
          「Failed to load Python DLL …\\python38.dll. LoadLibrary: 找不到指定的模块」
        说明这台 Windows 7 缺少微软的「通用 C 运行库（UCRT）」组件 ——
        是系统没预装它，**不是本包的问题**（64 位包里没有自带这份组件）。
        按第 2 步装上运行库，再双击一次 exe 就好了。

      · 如果弹出「丢失 api-ms-win-core-path-l1-1-0.dll」——拿错包了，
        请见常见问题第 2 条。

第 2 步：（只有第 1 步报错才需要）装运行库
    双击本目录下的  运行库\\VC_redist.x64.exe  ，一路"下一步"装完。
    如果提示需要重启，就重启电脑，然后再双击  文件去重工具-Win7-x64.exe 。
    装一次就够，以后不用再装。

    如果浏览器没有自动打开：打开程序同目录下的 data\\界面地址.txt，
    把里面的地址（形如 http://127.0.0.1:8123/）复制到浏览器地址栏打开。

    32 位系统的用户：程序用  文件去重工具-Win7-x86.exe ，
    运行库用  运行库\\VC_redist.x86.exe 。
    （x86 包已经把这份运行库组件打包进去了，通常双击就能直接用，不必再装。）

三、常见问题
------------
1) 提示"丢失 api-ms-win-crt-xxx.dll"或"ucrtbase.dll"，或者
   提示"Failed to load Python DLL …\\python38.dll. LoadLibrary: 找不到指定的模块"
   这两种是同一个原因：系统缺微软「通用 C 运行库（UCRT）」组件。
   Python 本身要用它，Win7 没预装，所以缺了它就得装一次（不缺就不用装，
   先双击 exe 试，见第二条）。
   → 运行  运行库\\VC_redist.x64.exe  （32 位系统用 VC_redist.x86.exe），
     装完（必要时重启）再双击 exe。
   → 右键"计算机"→ 属性，确认"Windows 版本"里写着 Service Pack 1。
     没有 SP1 的机器 VC_redist 会装失败，先用 Windows Update 打上 SP1 再装。

2) 还是提示 api-ms-win-core-path-l1-1-0.dll 丢失
   说明用的不是本包里的程序：这个报错是 Python 3.9+ 打的老包才有的。
   → 认准文件名里的 "-Win7-"，用  文件去重工具-Win7-x64.exe，
     不要用以前的 文件去重工具.exe。

3) 双击后"没反应"
   本工具是无窗口程序，启动时不会弹黑框。单文件版第一次运行要先把约 20MB 的
   运行环境解到临时目录，老机器可能要 5~10 秒，请耐心等一会儿。
   浏览器会自动打开；也可以手动打开 data\\界面地址.txt 里那个地址。

4) 打开了，但只有一张白底黑字的提示页，写着
   "请用 Chrome / Edge / Firefox / 360 / QQ 浏览器打开"
   说明这台机器只找到了 IE。IE 不支持本界面，所以程序给你换成提示页了。
   → 把提示页输入框里的地址复制出来，粘到现代浏览器的地址栏打开；
   → 或者按最上面"零、浏览器要求"装一个 Chrome / Firefox，再重新双击程序。

5) 杀毒软件拦截 / 报可疑程序
   单文件绿色程序首次运行容易被启发式拦截，请添加信任后重试。
   工具只在你选定的目录里读文件，删除动作必须由你逐组确认后才会执行。

6) 提示端口被占用
   关掉刚才那个窗口，重新双击运行即可（程序会自动换空闲端口）。

7) 解压后文件名是乱码 / 程序打不开
   Win7 自带的"解压缩文件夹"对中文文件名支持不好，容易解出乱码名。
   → 建议用 7-Zip 或 WinRAR 解压（任选其一即可），别用系统自带的右键解压。

8) 万一还是报错：请把报错对话框**原样截图**再反馈（只说"打不开"没法定位），
   并先自己对一下号：
   → 报 api-ms-win-crt-xxx.dll 或 ucrtbase.dll：系统缺运行库，见第 2 步
   → 报 python38.dll 找不到：先按第 2 步装运行库；装完还报，多半是 zip 没解压完整，
     用 7-Zip 重新解压一次
   → 报"不是有效的 Win32 应用程序"：系统是 32 位却用了 x64 包，见第四条
   → 报 api-ms-win-core-path-l1-1-0.dll：拿的是老的 3.13 版包，见第 2 条

四、32 位系统怎么办
------------------
右键"计算机"→ 属性，看"系统类型"：
  64 位操作系统 → 程序用 文件去重工具-Win7-x64.exe，报错时装 运行库\\VC_redist.x64.exe
  32 位操作系统 → 程序用 文件去重工具-Win7-x86.exe，报错时装 运行库\\VC_redist.x86.exe
  （x86 包已把 UCRT 运行库打进包里，通常不用另装。）

五、数据放在哪
--------------
程序同目录下的 data 文件夹里（数据库 dedupe.db、界面地址.txt）。
整个文件夹（程序 + data）可以直接拷到别的电脑用，属于绿色便携版，不写注册表。
所以这个文件夹必须放在能写的位置：别放 C:\Program Files 下面（见第二条开头），
否则程序建不了 data 目录，会弹「无法创建数据目录」。

六、绿色使用提示
----------------
首次扫描建议先用"--只预览/不删除"的方式看结果；删除是不可撤销的，
重要资料请先备份。
"""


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


def write_gbk(path, text):
    """按 GBK(ANSI) 写文本，中文记事本打开不乱码。"""
    # 说明是纯文本，Markdown 的 ** 会原样显示成星号（读起来像乱码），去掉
    text = text.replace("**", "")
    data = text.replace("\r\n", "\n").replace("\n", "\r\n").encode(
        "gbk", "replace")
    with open(path, "wb") as f:
        f.write(data)
    return len(data)


def convert_to_gbk(src, dst):
    """把 UTF-8 的说明转成 GBK 落盘（内容不动，只换编码+CRLF）。"""
    with open(src, "rb") as f:
        text = f.read().decode("utf-8")
    return write_gbk(dst, text)


def main(argv=None):
    ap = argparse.ArgumentParser(description="打 Win7 兼容包交付 zip")
    ap.add_argument("--dist", default=DIST_DEFAULT)
    ap.add_argument("--out", default=OUT_DEFAULT)
    args = ap.parse_args(argv)

    dist = os.path.abspath(args.dist)
    out = os.path.abspath(args.out)

    exes = [os.path.join(dist, n) for n in EXE_NAMES]
    vcs = [os.path.join(VCREDIST_DIR, n) for n in VCREDIST_NAMES]
    missing = [p for p in exes + vcs if not os.path.exists(p)]
    if missing:
        raise SystemExit("缺少文件，先打包/下载：\n  " + "\n  ".join(missing))

    # 说明文件先落到 dist 目录（GBK），再从那里进 zip
    readme_gbk = os.path.join(dist, "Win7使用说明.txt")
    write_gbk(readme_gbk, WIN7_README)
    print("GBK 说明：%s（%d 字节）" % (readme_gbk, os.path.getsize(readme_gbk)))

    # 原有功能说明（UTF-8）也转 GBK 一起放，避免记事本乱码
    old_readme = os.path.join(ROOT, "dist", "使用说明.txt")
    entries = []
    if os.path.exists(old_readme):
        old_gbk = os.path.join(dist, "使用说明.txt")
        convert_to_gbk(old_readme, old_gbk)
        entries.append((old_gbk, "使用说明.txt"))
    else:
        print("提示：没找到 %s，跳过功能说明" % old_readme)

    entries.append((readme_gbk, "Win7使用说明.txt"))
    for p in exes:
        entries.append((p, os.path.basename(p)))
    for p in vcs:
        entries.append((p, "运行库/" + os.path.basename(p)))

    if os.path.exists(out):
        os.remove(out)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as z:
        for src, arcname in entries:
            z.write(src, arcname)
    print("已生成：%s" % out)

    print("\n==== zip 内容 ====")
    with zipfile.ZipFile(out) as z:
        for info in z.infolist():
            print("  %-32s %10d -> %10d" % (info.filename, info.file_size,
                                            info.compress_size))
    size = os.path.getsize(out)
    print("\nzip 大小：%d 字节（%.2f MB）" % (size, size / 1048576.0))
    print("zip sha256：%s" % sha256_of(out))
    print("\n==== 包内 EXE ====")
    for p in exes:
        print("  %s\n    %d 字节  sha256=%s"
              % (os.path.basename(p), os.path.getsize(p), sha256_of(p)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
