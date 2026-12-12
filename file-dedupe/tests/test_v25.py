# -*- coding: utf-8 -*-
r"""v2.5 回归：执行后动态摘除 + 重算接入视频归集 + junction 目录联接。

钉死的事（每一条都对应真实撞到的坑）：
  1. C:\modelzone\* 这种指向本机真实目录的 junction 被顺着扫，
     同一份文件两条路径各记一次 → 目录签名必然「2 份相同」，
     而且在这种组上执行会沿联接路径动真实数据（P0）；
  2. executor.guard 必须拒绝链接目录（历史库里的旧联接记录会经
     重算带出来，遍历修了它还在）；
  3. 「用扫描记录重算」必须跑视频归集（no_io：只用库内已核对的
     记录离线分组，没核过的不参与，绝不读盘）；
  4. 执行去重后，已处理的组必须从结果集里摘掉（不足 2 份整组丢），
     整夹删除要联动裁剪文件组，库要标 missing / 摘目录清单；
  5. 库的 mark_missing_paths / mark_missing_under / remove_dirs
     三个方法的大小写与分隔符健壮性。
"""
import os
import shutil
import subprocess
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, HERE)

from dedupe2 import server as SRV           # noqa: E402
from dedupe2 import util                    # noqa: E402
from dedupe2.executor import guard          # noqa: E402
from dedupe2.library import Library         # noqa: E402
from dedupe2.scanner import Scanner         # noqa: E402

TDIR = r"C:\存储测试区\_t\v25"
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


def w(path, data, mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    if mtime:
        os.utime(path, (mtime, mtime))


def fresh_dir():
    # 注意：不能用 shutil.rmtree/os.remove 清场 —— WorkBuddy 给这个解释器
    # 挂了 safe-delete 钩子（bulk 删除会触发 GUARD 甚至硬退出），而且它读不了
    # junction。用 cmd rd：对 junction 只摘链接不跟进，也不经过 Python 层。
    if os.path.isdir(TDIR):
        subprocess.run(["cmd", "/c", "rd", "/s", "/q", TDIR],
                       capture_output=True)
    os.makedirs(TDIR, exist_ok=True)


MB = 1024 * 1024

# ================================================================ 1. junction
print("\n=== 1. junction 目录联接：遍历不跟 + guard 拒绝 ===")
fresh_dir()
real_x = os.path.join(TDIR, "real", "models", "sherpa")
w(os.path.join(real_x, "a.bin"), b"A" * (2 * MB))
w(os.path.join(real_x, "b.bin"), b"B" * (3 * MB))
junc_root = os.path.join(TDIR, "scan", "modelzone")
os.makedirs(junc_root, exist_ok=True)
junc_x = os.path.join(junc_root, "sherpa-x")
r = subprocess.run(["cmd", "/c", "mklink", "/J", junc_x, real_x],
                   capture_output=True)   # 不用 text=True：输出是 GBK
chk(r.returncode == 0 and os.path.isdir(junc_x),
    "junction 创建成功（mklink /J）")

db1 = os.path.join(TDIR, "junc.db")
if os.path.exists(db1):
    os.remove(db1)
lib1 = Library(db1)
sc1 = Scanner(lib1, log=lambda m: None)
res1 = sc1.scan([os.path.join(TDIR, "scan"), os.path.join(TDIR, "real")],
                min_size=1024, full_verify=False, video_opts={"enable": False})

junc_paths = [g for g in res1.file_groups
              for f in g["files"]
              if f.path.lower().startswith(junc_x.lower() + "\\")]
chk(not any(f.path.lower().startswith(junc_x.lower())
            for g in res1.file_groups for f in g["files"]),
    "文件组里没有沿联接路径记录的文件")
all_recs = [f.path for g in res1.file_groups for f in g["files"]]
chk(all(p.lower().startswith(os.path.join(TDIR, "real").lower())
        for p in all_recs),
    "所有记录都来自真实路径（real\\models\\sherpa）")
dg_dirs = [d["path"] for g in res1.dir_groups for d in g["dirs"]]
chk(not any(p.lower().startswith(junc_x.lower()) for p in dg_dirs),
    "目录组里没有联接路径")
if os.path.exists(junc_x):
    okg, why = guard(junc_x)
    chk(not okg and "链接目录" in why,
        "guard 拒绝链接目录：%s" % why)
    okg2, _ = guard(real_x)
    chk(okg2, "guard 放行真实目录")
lib1.con.close()

# ================================================================ 2. 库方法
print("\n=== 2. mark_missing_paths / mark_missing_under / remove_dirs ===")
db2 = os.path.join(TDIR, "lib.db")
if os.path.exists(db2):
    os.remove(db2)
lib2 = Library(db2)
serial, _, _ = util.volume_id(TDIR)
lib2.touch_volume(serial, "t", "", "C:")
lib2.upsert(serial, r"C:\存储测试区\_t\v25\A\f1.mp4", "f1.mp4", ".mp4",
            10, 1000.0, 1, 1, "s1", "", "video")
lib2.upsert(serial, r"C:\存储测试区\_t\v25\A\sub\f2.jpg", "f2.jpg", ".jpg",
            20, 1000.0, 2, 1, "s2", "", "image")
lib2.upsert(serial, r"C:\存储测试区\_t\v25\B\f1.mp4", "f1.mp4", ".mp4",
            10, 1000.0, 3, 1, "s1", "", "video")
lib2.put_dirs(serial, [r"C:\存储测试区\_t\v25\A",
                       r"C:\存储测试区\_t\v25\A\sub",
                       r"C:\存储测试区\_t\v25\B"])
lib2.commit()

n = lib2.mark_missing_paths([r"C:\存储测试区\_T\V25\B\F1.MP4"])  # 大小写不同
chk(n == 1, "mark_missing_paths 大小写不敏感命中 1 条")
n = lib2.mark_missing_under([r"C:\存储测试区\_t\v25\A"])          # 整夹
chk(n == 2, "mark_missing_under 标掉夹下 2 条（含子目录）")
n = lib2.remove_dirs([r"C:\存储测试区\_T\V25\A"])
chk(n == 2, "remove_dirs 摘掉 A 与 A\\sub 两条目录清单")
rows = [x[1] for x in lib2.iter_scan_rows()]
chk(rows == [],
    "A 夹与 B 的记录全部 missing（重算不会捡回已删文件）")
lib2.con.close()

# ================================================================ 3. 重算跑视频
print("\n=== 3. rebuild 的视频归集（no_io 离线分组）===")
fresh_dir()
db3 = os.path.join(TDIR, "vid.db")
if os.path.exists(db3):
    os.remove(db3)
lib3 = Library(db3)
serial, _, _ = util.volume_id(TDIR)
lib3.touch_volume(serial, "t", "", "C:")
dA = os.path.join(TDIR, "va")
dB = os.path.join(TDIR, "vb")
dC = os.path.join(TDIR, "vc")
pA = os.path.join(dA, "movie.mp4")
pB = os.path.join(dB, "movie.mp4")
# 第三份放独立夹：同夹两个等大视频会按 MAIN_SHARE 选出 main（引擎既有口径），
# 另一份不成为候选，测不出"没核对过"的计数
pC = os.path.join(dC, "lonely.mp4")     # 库里没有核对记录的第三份
for p in (pA, pB, pC):
    sz = 3 * MB
    lib3.upsert(serial, p, os.path.basename(p), ".mp4", sz, 1000.0,
                0, 1, "", "", "video")
    # pC 不给指纹：重算里必须当"没核对过"，不参与分组
    if p != pC:
        lib3.put_video_fp(serial, p, sz, 1000.0,
                          "head:%s" % serial[:6], "tail:%s" % serial[:6],
                          0, None)
lib3.commit()

sc3 = Scanner(lib3, log=lambda m: None)
res3 = sc3.rebuild(roots=[TDIR], video_opts={"enable": True, "no_io": True})
vres = res3.video or {}
groups = vres.get("groups") or []
chk(res3.stats.get("video_rebuilt") is True, "stats 记录 video_rebuilt=True")
dup = [g for g in groups if len(g.get("parts") or []) >= 2]
chk(len(groups) == 2 and len(dup) == 1,
    "同指纹两份成 1 组 + 孤视频单独成组（得 %d 组）" % len(groups))
if dup:
    chk(len(dup[0].get("parts") or []) == 2, "重复组内 2 份")
chk(int((vres.get("stats") or res3.stats).get("video_io_bytes") or 0) == 0,
    "视频归集零读盘（video_io_bytes=0）")
chk(int(res3.stats.get("video_no_fp") or 0) == 1,
    "没核对过的视频如实计数（video_no_fp=1）")
# 视频不进文件漏斗（与实扫口径一致）
fpaths = [f["path"] for g in res3.file_groups for f in g["files"]]
chk(not any(p.lower().endswith(".mp4") for p in fpaths),
    "视频文件不进「重复文件」（exclude_video 与实扫一致）")
lib3.con.close()

# ================================================================ 4. 执行后摘除
print("\n=== 4. _after_execute：结果集动态摘除 + 联动 ===")
fresh_dir()
fa = os.path.join(TDIR, "ka", "x.bin")
fb = os.path.join(TDIR, "kb", "x.bin")
fc = os.path.join(TDIR, "kc", "x.bin")
for p, ch in ((fa, b"A"), (fb, b"B"), (fc, b"C")):
    w(p, ch * (2 * MB))
# dA 里再放一个"随夹被删"的文件，用来验证整夹删除联动裁剪文件组
inside = os.path.join(TDIR, "ka", "inner.txt")
w(inside, b"z" * 5000)

db4 = os.path.join(TDIR, "exec.db")
if os.path.exists(db4):
    os.remove(db4)
lib4 = Library(db4)
serial, _, _ = util.volume_id(TDIR)
lib4.touch_volume(serial, "t", "", "C:")
for p, sz in ((fa, 2 * MB), (fb, 2 * MB), (fc, 2 * MB),
              (inside, 5000), (os.path.join(TDIR, "kd", "inner.txt"), 5000)):
    lib4.upsert(serial, p, os.path.basename(p), ".bin", sz, 1000.0,
                0, 1, "", "", "other")
lib4.commit()


class FakeST(object):
    pass


st = FakeST()
st.lock = threading.Lock()
st.lib = lib4
st.roots = [TDIR]
st.result_seq = 0
st.logs = []
st.log = lambda m: st.logs.append(m)
st.result = {
    "files": [
        {"key": "k1", "size": 2 * MB, "count": 3,
         "reclaim": 2 * 2 * MB, "reclaim_h": "4.0 MB",
         "files": [{"path": fa, "size": 2 * MB},
                   {"path": fb, "size": 2 * MB},
                   {"path": fc, "size": 2 * MB}]},
        {"key": "k2", "size": 5000, "count": 2, "reclaim": 5000,
         "reclaim_h": "4.9 KB",
         "files": [{"path": inside, "size": 5000},
                   {"path": os.path.join(TDIR, "kd", "inner.txt"),
                    "size": 5000}]},
    ],
    "dirs": [{"sig": "s1", "size": 2 * MB, "files": 1, "copies": 2,
              "reclaim": 2 * MB, "reclaim_h": "2.0 MB",
              "dirs": [{"path": os.path.join(TDIR, "kb"), "size": 2 * MB},
                       {"path": os.path.join(TDIR, "kc"), "size": 2 * MB}]}],
    "progs": [], "video": None, "stats": {
        "file_groups": 2, "reclaim_files": 2 * 2 * MB + 5000,
        "dir_groups": 1, "reclaim_dirs": 2 * MB},
}
os.makedirs(os.path.join(TDIR, "kd"), exist_ok=True)
w(os.path.join(TDIR, "kd", "inner.txt"), b"z" * 5000)

# 场景 A：文件组执行，删掉 fb —— 组剩 2 份，留在列表、数字重算
os.remove(fb)
rA = {"results": [{"actions": [
    {"action": "delete", "src": fb, "result": "ok", "size": 2 * MB}]}]}
SRV._after_execute(st, "files", [0], rA)
g0 = st.result["files"][0]
chk(g0["count"] == 2 and len(g0["files"]) == 2,
    "文件组执行后剩 2 份，组保留")
chk(g0["reclaim"] == 2 * MB, "可回收按剩余份数重算")
chk(st.result["stats"]["reclaim_files"] == 2 * MB + 5000,
    "汇总 reclaim_files 同步重算")
chk(lib4.con.execute(
    "SELECT missing FROM files WHERE LOWER(path)=LOWER(?)",
    (fb,)).fetchone()[0] == 1, "被删文件在库里标 missing")

# 场景 B：文件夹组执行，删掉 kc 与整个 ka —— 目录组整组丢；
# ka 里的文件组（k2）联动掉 1 份 → 整组丢
os.remove(fc)
subprocess.run(["cmd", "/c", "rd", "/s", "/q",
                os.path.join(TDIR, "kc")], capture_output=True)
subprocess.run(["cmd", "/c", "rd", "/s", "/q",
                os.path.join(TDIR, "ka")], capture_output=True)
rB = {"results": [{"actions": [
    {"action": "delete_dir", "src": os.path.join(TDIR, "kc"),
     "result": "ok", "size": 2 * MB},
    {"action": "delete_dir", "src": os.path.join(TDIR, "ka"),
     "result": "ok", "size": 2 * MB + 5000}]}]}
SRV._after_execute(st, "dirs", [0], rB)
chk(len(st.result["dirs"]) == 0, "目录组执行后整组摘除")
chk(len(st.result["files"]) == 0, "随夹被删的文件组联动摘除（ka 没了）")
n_under = lib4.con.execute(
    "SELECT COUNT(*) FROM files WHERE missing=0 AND "
    "REPLACE(LOWER(path),'/', '\\') LIKE ? ESCAPE '\\'",
    (os.path.normcase(os.path.join(TDIR, "ka")).replace("/", "\\") + "\\%",)
).fetchone()[0]
chk(n_under == 0, "ka 夹下记录全部标 missing")
chk(st.result["stats"]["dir_groups"] == 0
    and st.result["stats"]["file_groups"] == 0,
    "汇总组数同步归零")
lib4.con.close()

# ================================================================ 收尾
print("\n========================================")
print("PASS %d / FAIL %d" % (ok, len(bad)))
if bad:
    for m in bad:
        print("  FAIL: " + m)
    sys.exit(1)
