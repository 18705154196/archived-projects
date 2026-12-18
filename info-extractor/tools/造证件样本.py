import os

from PIL import Image, ImageDraw, ImageFont

FONTS = [
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simsun.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
]
font_path = next((f for f in FONTS if os.path.isfile(f)), None)
print("字体:", font_path)

W, H = 856, 540
img = Image.new("RGB", (W, H), (238, 240, 236))
d = ImageDraw.Draw(img)
f_big = ImageFont.truetype(font_path, 34)
f = ImageFont.truetype(font_path, 26)
f_small = ImageFont.truetype(font_path, 22)

d.text((60, 40), "中华人民共和国", font=f_big, fill=(30, 30, 30))
d.text((60, 90), "居民身份证", font=f_big, fill=(30, 30, 30))
rows = [
    ("姓  名", "张三"),
    ("性  别", "男    民族  汉"),
    ("出  生", "1990 年 1 月 1 日"),
    ("住  址", "江苏省常州市溧阳市某某街道 1 号"),
]
y = 170
for k, v in rows:
    d.text((60, y), k, font=f, fill=(60, 60, 60))
    d.text((180, y), v, font=f, fill=(20, 20, 20))
    y += 50
d.text((60, y), "公民身份号码", font=f, fill=(60, 60, 60))
d.text((230, y), "320481199001011234", font=f_small, fill=(20, 20, 20))
d.text((60, y + 60), "签发机关  溧阳市公安局", font=f_small, fill=(40, 40, 40))
d.text((60, y + 95), "有效期限  2020.01.01-2040.01.01", font=f_small, fill=(40, 40, 40))
# 右侧人像占位
d.rectangle([610, 150, 790, 400], fill=(200, 205, 210))

out = r"<测试样本>"
img.save(out, quality=92)
print("已生成", out)