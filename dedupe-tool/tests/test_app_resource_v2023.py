# -*- coding: utf-8 -*-
r"""v2.0.23 程序资源图标过滤回归测试。

钉死三件事：
1. 截图里那批软件/游戏 UI 图标（icon_third/img\new/static\imgs/gui\phone\bar）
   全部被判为程序资源、不参与去重；
2. 工作文档的小扫描图（现状图.jpg 14KB、签到表 123KB）不被误伤；
3. 开关能真正关闭过滤（避免"界面关了还在跳"）。
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "src"))

from dedupe.scanner import (Scanner, is_app_resource, is_target,
                            APP_ICON_MAX_BYTES)

PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS", name)
    else:
        FAIL += 1
        print("  FAIL", name, "::", extra)


def main():
    print("=" * 66)
    print("v2.0.23 程序资源图标过滤")
    print("=" * 66)

    # ---- 1. 截图里 5 组的真实路径，必须全部命中 ----
    cases = [
        (r"H:\软件\某L\Program\resources\app\plugins\ThunderXLogin\login\theme\xlx\img\icon_third\alipay.png", 1564, ".png"),
        (r"H:\某L\Program\resources\app\plugins\ThunderXLogin\login\theme\xlx\img\new\arrow.png", 968, ".png"),
        (r"H:\软件\Clash.for.Windows-0.20.16.3-ikuuu\resources\static\imgs\logo_64.png", 1514, ".png"),
        (r"H:\SLG动态 永恒世界游戏\电脑\yhsj电脑\Eternum V0.8.0-PC\game\gui\phone\bar\bottom.png", 838, ".png"),
        (r"H:\哔哩哔哩视频下载\bilidown_Windows_x86_64\static\favicon-32x32.png", 1613, ".png"),
        (r"F:\软件\QQPlayer\Resource\Lottie\main_frame_logo\images\img_0.png", 149, ".png"),
        (r"H:\novelai-webui（AI）\novelai-webui-aki-v3\repositories\CodeFormer\assets\CodeFormer_logo.png", 5259, ".png"),
    ]
    for path, size, ext in cases:
        hit = is_app_resource(path, size, ext)
        check("命中 %s" % os.path.basename(path), bool(hit), hit)

    # ---- 2. 不能误伤的：工作文档小图、个人照片、视频 ----
    safe = [
        (r"H:\手机图片、短视频\out\图片\239\现状图.jpg", 13998, ".jpg"),
        (r"H:\手机图片、短视频\out\图片\239\签到表1.jpg", 123201, ".jpg"),
        (r"H:\手机图片、短视频\QQ提取\图片\0001.jpg", 305954, ".jpg"),
        # 普通照片目录里碰巧叫 img 的文件，但不在"目录片段"里（文件名不算）
        (r"H:\照片\img_001.png", 1024, ".png"),
        # 视频不受限：就算在 resources 目录、就算小
        (r"H:\软件\x\resources\clip.mp4", 2048, ".mp4"),
        # 程序目录里的大图（用户收集的素材）不跳
        (r"H:\软件\x\resources\big_wallpaper.png", 900000, ".png"),
    ]
    for path, size, ext in safe:
        hit = is_app_resource(path, size, ext)
        check("不误伤 %s" % os.path.basename(path), not hit, hit)

    # 边界：正好 8KB 不跳（严格小于）
    check("8KB 边界不跳",
          not is_app_resource(r"H:\软件\x\img\x.png", APP_ICON_MAX_BYTES, ".png"))
    check("8KB-1 跳",
          bool(is_app_resource(r"H:\软件\x\img\x.png", APP_ICON_MAX_BYTES - 1, ".png")))

    # ---- 3. walk 开关真能生效 ----
    class FakeLib(object):
        def all_sizes(self, *a, **kw):
            return set()
    with tempfile.TemporaryDirectory() as d:
        # 造一个程序资源目录 + 一个普通照片目录
        appdir = os.path.join(d, "resources", "img")
        photdir = os.path.join(d, "photos")
        os.makedirs(appdir)
        os.makedirs(photdir)
        with open(os.path.join(appdir, "icon.png"), "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n" + b"x" * 900)
        with open(os.path.join(photdir, "photo.jpg"), "wb") as f:
            f.write(b"\xff\xd8\xff\xe0" + b"y" * 20000)

        sc = Scanner(FakeLib(), log=lambda m: None)
        on, _, _, _ = sc.walk(d, min_size=0, skip_app_resources=True)
        names_on = sorted(os.path.basename(r.path) for r in on)
        check("开过滤：只有 photo.jpg", names_on == ["photo.jpg"], names_on)
        check("开过滤：计数 1", sc._app_skipped == 1, sc._app_skipped)

        sc2 = Scanner(FakeLib(), log=lambda m: None)
        off, _, _, _ = sc2.walk(d, min_size=0, skip_app_resources=False)
        names_off = sorted(os.path.basename(r.path) for r in off)
        check("关过滤：两个都在", names_off == ["icon.png", "photo.jpg"], names_off)
        check("关过滤：计数 0", sc2._app_skipped == 0, sc2._app_skipped)

    print("-" * 66)
    print("结果: PASS %d  FAIL %d" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
