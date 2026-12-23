import time

import winocr
from PIL import Image

Image.MAX_IMAGE_PIXELS = 400000000

paths = [
    r"C:\微信4.0提取_20261206\证件\001\1(1).jpg",
    r"C:\微信4.0提取_20261206\证件\001\02320481113溧阳市昆仑街道班竹村村庄规划土地利用规划图.jpg",
    r"C:\微信4.0提取_20261206\文档\001\1.报名表填写参考.jpg",
]


def shrink(p, max_side=1600):
    img = Image.open(p)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    w, h = img.size
    k = max(w, h) / float(max_side)
    if k > 1:
        img = img.resize((int(w / k), int(h / k)), Image.LANCZOS)
    return img


for p in paths:
    try:
        t0 = time.time()
        res = winocr.recognize_pil_sync(shrink(p), "zh-Hans")
        txt = (res.get("text") or "").replace("\n", " ")
        print("%.2fs  %s" % (time.time() - t0, p[-45:]))
        print("   ", txt[:200])
    except Exception as exc:
        print("失败 %r  %s" % (exc, p[-40:]))