# -*- coding: utf-8 -*-
"""v2.10 回归：安装包按内容认、tbs 归压缩包、HLS 合并命名与容错。"""
import os, sys, tempfile, zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import classify, common, tsfix, archiver  # noqa: E402

ok = fail = 0


def chk(name, cond, extra=""):
    global ok, fail
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        fail += 1
        print("FAIL ", name, extra)


# 1) 被改后缀的 apk 一律进安装包
for n in ("base.apk (1).1", "base.apk.1", "base.apk.1 (1).1", "weixin_amy.apk"):
    chk("改后缀 apk → 安装包 [%s]" % n, classify.decide("archive", name=n) == common.Category.APK,
        str(classify.decide("archive", name=n)))

# 2) X5 内核 .tbs 不混进安装包
chk(".tbs → 压缩包", classify.decide("archive", name="45130.tbs") == common.Category.ARCHIVE)

# 3) 按包内构成识别 apk
tmp = tempfile.mkdtemp()
apk = os.path.join(tmp, "fake.apk")
with zipfile.ZipFile(apk, "w") as z:
    z.writestr("AndroidManifest.xml", "x")
    z.writestr("classes.dex", "x")
    z.writestr("resources.arsc", "x")
plain = os.path.join(tmp, "plain.zip")
with zipfile.ZipFile(plain, "w") as z:
    z.writestr("a.txt", "x")
ar = archiver.Archiver() if hasattr(archiver, "Archiver") else None
lst_apk = ar.list_entries_safe(apk) if ar else None
lst_zip = ar.list_entries_safe(plain) if ar else None
from core.pipeline import Pipeline  # noqa: E402
chk("包内构成认 apk", bool(lst_apk and Pipeline._looks_like_apk(lst_apk)))
chk("普通 zip 不误判", not (lst_zip and Pipeline._looks_like_apk(lst_zip)))

# 4) HLS 隐藏名 → 可读名
chk("点号 hex 目录改名", tsfix._group_name(r"X:\.78c3128e6830a527efbd38132c6ccfcc") == "HLS_78c3128e",
    tsfix._group_name(r"X:\.78c3128e6830a527efbd38132c6ccfcc"))
chk("普通目录名保留", tsfix._group_name(r"<示例目录>\QQ") == "QQ", tsfix._group_name(r"<示例目录>\QQ"))

print("\n==== 汇总 PASS %d / FAIL %d ====" % (ok, fail))
sys.exit(0 if fail == 0 else 1)
