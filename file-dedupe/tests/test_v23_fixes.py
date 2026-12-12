# -*- coding: utf-8 -*-
"""v2.3 回归：移植「视频图片去重工具」v2.0.23 已验证的修复。

钉死四件事：
  1. 程序资源小图（图标/UI 贴图）不进「重复文件」，但仍进目录签名；
  2. 用户自己的小图目录（out\图片\239 这类）不被误伤；
  3. 非法 mtime 不再让结果接口抛异常；
  4. 指纹落库不会被空串覆盖（NULLIF）。
"""
import os
import sys

os.environ.setdefault("FDEDUPE_DATA", os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "_data_v23"))

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, HERE)

from dedupe2 import scanner as S          # noqa: E402
from dedupe2 import util as U             # noqa: E402
from dedupe2.library import Library       # noqa: E402
import tempfile                           # noqa: E402

ok = 0
bad = []


def chk(cond, msg):
    global ok
    if cond:
        ok += 1
        print("  [OK]   " + msg)
    else:
        bad.append(msg)
        print("  [FAIL] " + msg)


# ---- 1. is_app_resource 三条交集 ----
p_icon = r"C:\soft\App\_internal\resources\icons\logo.png"
p_photo = r"H:\手机图片、短视频\out\图片\239\scan_001.png"
p_lottie = r"C:\soft\App\resources\anim\frame_0001.png"

chk(bool(S.is_app_resource(p_icon, 2048, ".png")),
    "程序资源目录 + 2KB png → 判为图标")
chk(not S.is_app_resource(p_icon, 20000, ".png"),
    "同路径但 20KB → 不是图标（体积闸有效）")
chk(not S.is_app_resource(p_photo, 2048, ".png"),
    "用户 out\\图片\\239 的小图 → 不误伤")
chk(bool(S.is_app_resource(p_lottie, 1024, ".png")),
    "程序 resources 下的小图 → 判为资源（体积相同但路径命中）")
chk(not S.is_app_resource(p_icon, 2048, ".mp4"),
    "视频扩展名永不判为程序图标")

# ---- 2. 真实扫描：图标不进重复文件组，但仍计入目录文件数 ----
tmp = tempfile.mkdtemp(prefix="fd_v23_")
d_app = os.path.join(tmp, "App")
d_res = os.path.join(d_app, "resources", "icons")
d_user = os.path.join(tmp, "photos", "239")
for d in (d_res, d_user):
    os.makedirs(d, exist_ok=True)
payload = b"ICON" * 200                       # 800 bytes < 8KB
for d in (d_res, d_user):
    with open(os.path.join(d, "same.png"), "wb") as f:
        f.write(payload)
    with open(os.path.join(d, "same2.png"), "wb") as f:
        f.write(payload)

lib = Library(os.path.join(tmp, "t.db"))
sc = S.Scanner(lib, log=lambda *a, **k: None)
res = sc.scan([tmp], min_size=16, use_cache=False, full_verify=True,
              do_dirs=False, collect_programs=False, video_opts=None,
              skip_app_resources=True)
paths = [f.path for g in res.file_groups for f in g["files"]]
chk(not any("resources" in p.lower() for p in paths),
    "扫描结果里没有程序资源图标")
chk(any(os.path.join("photos", "239") in p for p in paths),
    "用户照片目录的同内容小图仍然成组")
chk(res.stats.get("app_skipped", 0) >= 2,
    "stats.app_skipped 记录了跳过的图标数")

res2 = sc.scan([tmp], min_size=16, use_cache=False, full_verify=True,
               do_dirs=False, collect_programs=False, video_opts=None,
               skip_app_resources=False)
paths2 = [f.path for g in res2.file_groups for f in g["files"]]
chk(any("resources" in p.lower() for p in paths2),
    "关闭过滤后图标重新出现（开关有效，不是无脑丢弃）")

# ---- 3. human_time 坏时间戳 ----
chk(U.human_time(-28800) == "-", "mtime=-28800 返回 '-' 而不是抛 OSError")
chk(U.human_time(10 ** 20) == "-", "超大时间戳同样安全降级")
chk(U.human_time(0) == "-", "0 时间戳返回 '-'")

# ---- 4. NULLIF：空串不能覆盖已有指纹 ----
lib2 = Library(os.path.join(tmp, "t2.db"))
lib2.upsert("S1", r"X:\a.jpg", "a.jpg", ".jpg", 10, 1, 0, 1,
            "SAMPLE", "FULL", "image")
lib2.upsert("S1", r"X:\a.jpg", "a.jpg", ".jpg", 10, 2, 0, 1,
            None, "", "image")
r = lib2.con.execute("SELECT sample_hash,full_hash FROM files "
                     "WHERE serial='S1' AND path=?", (r"X:\a.jpg",)).fetchone()
chk(tuple(r) == ("SAMPLE", "FULL"),
    "空串指纹不覆盖库内已有指纹（NULLIF 生效）")

# ---- 5. 父子扫描根归一化（防自删） ----
roots = U.normalize_roots(["D:\\photos", "D:\\", "D:\\photos", "E:\\x"])
chk(len(roots) == 2 and U.norm_key(roots[0]) == "d:",
    "父子根收敛为最上层（D:\\photos 被 D:\\ 吸收）")
chk(U.is_under("D:\\photos\\a.jpg", "D:\\"),
    "盘根作为 root 时 is_under 仍然成立（norm_key 归一修复）")

# ---- 6. 单实例辅助函数的纯逻辑 ----
from dedupe2 import instance             # noqa: E402
chk(instance._mutex_name("x").startswith("Local\\FileDedupe_"),
    "互斥名按数据目录哈希生成")

print("\n汇总：通过 %d / 失败 %d" % (ok, len(bad)))
if bad:
    print("失败项：", bad)
sys.exit(1 if bad else 0)
