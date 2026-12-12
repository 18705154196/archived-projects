# -*- coding: utf-8 -*-
"""v2.5.1 回归：/api/refresh 刷新核对（外部改动后的存在性核对）。"""
import os
import subprocess
import sys
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))

MB = 1024 * 1024
TDIR = r"C:\存储测试区\_t\v251"

from dedupe2.library import Library
from dedupe2 import server as SRV
from dedupe2 import util

ok, bad = 0, []


def chk(cond, msg):
    global ok
    if cond:
        ok += 1
        print("[OK] " + msg)
    else:
        bad.append(msg)
        print("[FAIL] " + msg)


def fresh_dir():
    subprocess.run(["cmd", "/c", "rd", "/s", "/q", TDIR],
                   capture_output=True)
    os.makedirs(TDIR, exist_ok=True)


def w(p, data):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data)


fresh_dir()

fa1 = os.path.join(TDIR, "ra", "doc.bin")
fa2 = os.path.join(TDIR, "rb", "doc.bin")     # 用户在工具外手删这份
fa3 = os.path.join(TDIR, "rc", "doc.bin")
fb1 = os.path.join(TDIR, "ra", "sub", "n.txt")
fb2 = os.path.join(TDIR, "rb", "sub", "n.txt")
for p, ch in ((fa1, b"A"), (fa2, b"A"), (fa3, b"A"),
              (fb1, b"N"), (fb2, b"N")):
    w(p, ch * (2 * MB if ch == b"A" else 3000))

db = os.path.join(TDIR, "rf.db")
if os.path.exists(db):
    os.remove(db)
lib = Library(db)
serial, _, _ = util.volume_id(TDIR)
lib.touch_volume(serial, "t", "", "C:")
for p, sz in ((fa1, 2 * MB), (fa2, 2 * MB), (fa3, 2 * MB),
              (fb1, 3000), (fb2, 3000)):
    lib.upsert(serial, p, os.path.basename(p), ".bin", sz, 1000.0,
               0, 1, "", "", "other")
lib.commit()

print("\n=== 1. busy / 空结果守卫（start_refresh） ===")


class FakeST(object):
    pass


st = FakeST()
st.lock = threading.Lock()
st.lib = lib
st.roots = [TDIR]
st.result_seq = 0
st.logs = []
st.log = lambda m: st.logs.append(m)
st.result = {}
st.busy = False
st.refresh_running = False
st.refresh_prog = {"done": 0, "total": 0}
st.refresh_last = None

okr, msg = SRV.start_refresh(st)
chk(not okr and "还没有" in msg, "没有核对结果时拒绝启动")

st.busy = True
st.result = {"files": [], "stats": {}}
okr, msg = SRV.start_refresh(st)
chk(not okr, "扫描/重算进行中拒绝启动")
st.busy = False

print("\n=== 2. 刷新核对：外部手删后的摘除 ===")
# 结果集：文件组 doc.bin x3、文件组 n.txt x2、目录组 ra/rb、
# 以及一个带"未插盘"成员的组（Q 盘不存在，不能被误标 missing）
st.result = {
    "files": [
        {"key": "doc", "size": 2 * MB, "count": 3,
         "reclaim": 2 * 2 * MB, "reclaim_h": "4.0 MB",
         "files": [{"path": fa1, "size": 2 * MB},
                   {"path": fa2, "size": 2 * MB},
                   {"path": fa3, "size": 2 * MB}]},
        {"key": "ntxt", "size": 3000, "count": 2,
         "reclaim": 3000, "reclaim_h": "2.9 KB",
         "files": [{"path": fb1, "size": 3000},
                   {"path": fb2, "size": 3000}]},
        {"key": "offline", "size": 4096, "count": 2,
         "reclaim": 4096, "reclaim_h": "4.0 KB",
         "files": [{"path": fa1, "size": 4096},
                   {"path": r"Q:\不存在的盘\ghost.bin", "size": 4096}]},
    ],
    "dirs": [{"sig": "s1", "size": 2 * MB + 3000, "files": 2, "copies": 2,
              "reclaim": 2 * MB + 3000, "reclaim_h": "2.0 MB",
              "dirs": [{"path": os.path.join(TDIR, "ra"), "size": 2 * MB},
                       {"path": os.path.join(TDIR, "rb"), "size": 2 * MB}]}],
    "progs": [], "video": None, "stats": {
        "file_groups": 3, "reclaim_files": 2 * 2 * MB + 3000 + 4096,
        "dir_groups": 1, "reclaim_dirs": 2 * MB + 3000},
}

# 用户在工具外手删：fa2 单文件 + rb 整夹（顺带 n.txt 的另一份）
os.remove(fa2)
subprocess.run(["cmd", "/c", "rd", "/s", "/q",
                os.path.join(TDIR, "rb")], capture_output=True)

r = SRV._do_refresh(st)
chk(isinstance(r, dict) and r.get("ok"), "刷新核对返回 ok")
chk(r.get("gone_files") == 2 and r.get("gone_dirs") == 1,
    "消失 2 文件（fa2/fb2）+1 目录（rb）——得 %s/%s"
    % (r.get("gone_files"), r.get("gone_dirs")))
chk(r.get("checked", 0) >= 6, "核对了 %d 条唯一路径" % r.get("checked", 0))

files = st.result["files"]
doc = [g for g in files if g["key"] == "doc"]
chk(len(doc) == 1 and doc[0]["count"] == 2,
    "doc 组手删 1 份后剩 2 份，组保留")
chk(doc and doc[0]["reclaim"] == 2 * MB, "doc 组可回收重算为 2MB")
ntxt = [g for g in files if g["key"] == "ntxt"]
chk(len(ntxt) == 0, "n.txt 两组都被外部删除，整组剔除")
offl = [g for g in files if g["key"] == "offline"]
chk(len(offl) == 1 and len(offl[0]["files"]) == 2,
    "未插盘成员不参与核对，组原样保留（不误标 missing）")
chk(len(st.result["dirs"]) == 0, "目录组 rb 消失后不足 2 份，整组剔除")
chk(st.result["stats"]["file_groups"] == 2
    and st.result["stats"]["dir_groups"] == 0, "汇总组数同步重算")
chk(st.result["stats"]["reclaim_files"] == 2 * MB + 4096,
    "汇总 reclaim_files 同步重算（2MB doc + 4KB offline）")
chk(st.result_seq >= 1, "result_seq 递增（前端会自动重拉）")

chk(lib.con.execute(
    "SELECT missing FROM files WHERE LOWER(path)=LOWER(?)",
    (fa2,)).fetchone()[0] == 1, "手删文件 fa2 在库里标 missing")
chk(lib.con.execute(
    "SELECT missing FROM files WHERE LOWER(path)=LOWER(?)",
    (fb2,)).fetchone()[0] == 1, "随夹删除的 fb2 也标 missing")
chk(lib.con.execute(
    "SELECT missing FROM files WHERE LOWER(path)=LOWER(?)",
    (fa1,)).fetchone()[0] == 0, "存活文件不标 missing")
chk(lib.con.execute(
    "SELECT missing FROM files WHERE LOWER(path)=LOWER(?)",
    (r"Q:\不存在的盘\ghost.bin",)).fetchone() is None
    or lib.con.execute(
        "SELECT missing FROM files WHERE LOWER(path)=LOWER(?)",
        (r"Q:\不存在的盘\ghost.bin",)).fetchone()[0] == 0,
    "未插盘路径不进库（库里本来就没有这条）")
ndirs = lib.con.execute(
    "SELECT COUNT(*) FROM dirs WHERE LOWER(path)=LOWER(?)",
    (os.path.join(TDIR, "rb"),)).fetchone()[0]
chk(ndirs == 0, "目录清单里摘掉 rb（下次重算不会捡回来）")

print("\n=== 3. 再刷一次：幂等（没有新消失，不再剔除） ===")
r2 = SRV._do_refresh(st)
chk(isinstance(r2, dict) and r2.get("ok") and r2.get("gone_files") == 0
    and r2.get("gone_dirs") == 0 and r2.get("dropped") == 0,
    "第二次刷新零变化（幂等）")
chk(st.result["stats"]["file_groups"] == 2, "组数不变")

lib.con.close()

# ================================================================ 收尾
print("\n========================================")
print("PASS %d / FAIL %d" % (ok, len(bad)))
if bad:
    for m in bad:
        print("  FAIL: " + m)
    sys.exit(1)
