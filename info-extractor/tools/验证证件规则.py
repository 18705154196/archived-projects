import re
import sqlite3
import time

import winocr
from PIL import Image

Image.MAX_IMAGE_PIXELS = 400000000
DB = r"C:\软件安装包\重要信息提取器\发布\重要信息提取器_便携版\data\taskhub.db"

STRONG = ["公民身份号码", "居民身份证", "签发机关", "有效期限", "身份证号",
          "护照号码", "驾驶证", "行驶证", "社会保障卡", "社会保障号码", "往来港澳通行证"]
WEAK = ["姓名", "性别", "民族", "出生", "住址", "有效期"]


def shrink(p, max_side=1600):
    img = Image.open(p)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    w, h = img.size
    k = max(w, h) / float(max_side)
    if k > 1:
        img = img.resize((int(w / k), int(h / k)), Image.LANCZOS)
    return img


def ocr_text(p):
    res = winocr.recognize_pil_sync(shrink(p), "zh-Hans")
    txt = res.get("text") or ""
    return re.sub(r"\s+", "", txt)


def judge(txt):
    s = sum(1 for k in STRONG if k in txt)
    w = sum(1 for k in WEAK if k in txt)
    return s > 0 or w >= 3, s, w


samples = [(r"C:\软件安装包\重要信息提取器\tools\_测试身份证.jpg", "合成身份证")]
c = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
for dst, rel in c.execute("select dst_path, rel_path from files where task_id=4 and category='证件'"):
    samples.append((dst, rel))

hit = 0
t0 = time.time()
for p, label in samples:
    try:
        txt = ocr_text(p)
    except Exception as exc:
        print("OCR 失败", label[-40:], repr(exc)[:60])
        continue
    ok, s, w = judge(txt)
    if ok:
        hit += 1
        print("[命中] strong=%d weak=%d  %s" % (s, w, label[-55:]))
        print("        ", txt[:110])
print("---- 共 %d 张，耗时 %.1fs，命中 %d" % (len(samples), time.time() - t0, hit))