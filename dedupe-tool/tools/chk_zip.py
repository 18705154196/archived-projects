import hashlib, os

paths = [
    r"D:\dedupe-tool\dist-win7\视频图片去重工具-Win7-20261029.zip",
    r"D:\dedupe-tool\交付\视频图片去重工具-Win7-20261029.zip",
    r"F:\文件整理\视频图片去重工具-Win7-20261029.zip",
]
h0 = None
for p in paths:
    if not os.path.exists(p):
        print("MISSING", p)
        continue
    d = hashlib.md5(open(p, "rb").read()).hexdigest()
    print("%s  %10d  %s" % (d, os.path.getsize(p), p))
    if h0 is None:
        h0 = d
    elif d != h0:
        print("  !! MD5 不一致 !!")
print("全部一致" if all(
    os.path.exists(p) and hashlib.md5(open(p, "rb").read()).hexdigest() == h0
    for p in paths) else "存在不一致")
