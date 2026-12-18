# -*- coding: utf-8 -*-
"""v2.9 新功能定点测试（临时脚本，不入交付）。"""
import json, os, shutil, sys, tempfile, zipfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import common, pipeline, store, wechat, content_filter
from core import win_crypto

ok = 0
bad = []


def check(name, cond, extra=""):
    global ok
    if cond:
        ok += 1
        print("PASS ", name)
    else:
        bad.append(name)
        print("FAIL ", name, extra)


def mkpipe(root, out, workers=4, **app):
    cfg = common.load_config()
    cfg.setdefault("app", {})
    cfg["app"].update({"scan_workers": workers, **app})
    cfg.setdefault("select", {})["min_size_kb"] = 8
    pp = pipeline.Pipeline(cfg=cfg, db_path=os.path.join(root, "_t.db"))
    pp.out_root = out
    return pp


tmp = tempfile.mkdtemp(prefix="v29_")
src = os.path.join(tmp, "src"); out = os.path.join(tmp, "out")
os.makedirs(src); os.makedirs(out)

# 1) 小文件门槛：小 jpg 被跳；小 zip / 小 py 照收
jpg = os.path.join(src, "tiny.jpg")
with open(jpg, "wb") as f:
    f.write(b"\xff\xd8\xff\xe0" + b"\x00" * 400)          # 404B 假 JPEG
zp = os.path.join(src, "cfg.zip")
with zipfile.ZipFile(zp, "w") as z:
    z.writestr("readme.txt", "hello")
py = os.path.join(src, "tool.py")
with open(py, "w", encoding="utf-8") as f:
    f.write("print(1)\n")
m3u = os.path.join(src, "list.m3u8")
with open(m3u, "w", encoding="utf-8") as f:
    f.write("#EXTM3U\nseg1.ts\n")

p = mkpipe(tmp, out)
tid = p.create_task("dry-run", [{"root": src, "kind": "dir"}], out)
cnt = p.scan(tid)
check("扫描登记 4 个文件", cnt["scanned"] == 4, cnt["scanned"])
p.run(tid, mode="copy")
st = {r["src_path"]: r for r in p.store.iter_files(tid)}
check("小 jpg 被 8KB 门槛跳过", st[jpg]["state"] == "skipped", st[jpg]["state"])
check("小 zip 不受门槛限制", st[zp]["state"] in ("placed", "dup_merged"), st[zp]["state"])
check("小 py 不受门槛限制", st[py]["state"] in ("placed", "dup_merged"), st[py]["state"])
check("小 m3u8 不受门槛限制", st[m3u]["state"] in ("placed", "dup_merged"), st[m3u]["state"])

# 2) 未知 dat：新版容器无 key → 加密待解，不是 failed
raw = b"\x99\x88\x77\x66" + os.urandom(200)
with open(os.path.join(tmp, "x.dat"), "wb") as f:
    f.write(raw)
dr = wechat.decrypt_bytes(raw)
check("未知 dat 无 key → E_DAT_UNKNOWN", dr.errcode == common.E_DAT_UNKNOWN, dr.errcode)

# 3) 带 key 的兜底探测：造一个「头 15 字节 + ECB(JPEG)」的假容器
key = bytes(range(16))
from PIL import Image
import io as _io
_buf = _io.BytesIO(); Image.new("RGB", (48, 48), (200, 30, 30)).save(_buf, "JPEG")
plain = _buf.getvalue()
pad = (-len(plain)) % 16
body = win_crypto._decrypt_blocks  # noqa: F841  （仅确认模块可达）
import ctypes  # noqa: E401
# 用 Windows CNG 做 ECB 加密：借用解密函数的逆过程不方便，这里直接把密文造出来
from core import win_crypto as wc
# 用 cryptography（本机已装）生成密文，避免依赖 CNG 加密接口
try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    ct = enc.update(plain + b"\x00" * pad) + enc.finalize()
    fake = b"\x07\x08V9\x08\x07\x00\x00\x00" + ct          # 15 字节未知头
    dr2 = wechat.decrypt_bytes(fake, key)
    check("带 key 的兜底探测能解出 JPEG", dr2.ok and dr2.ext == ".jpg",
          f"{dr2.ok} {dr2.detail}")
except ImportError:
    print("SKIP  兜底探测（缺 cryptography）")

# 4) 空间预检：假装只剩 100MB
p2 = mkpipe(tmp, out)
p2.mode = "copy"
p2._free_bytes = lambda: 100 * 1024 * 1024          # type: ignore
try:
    p2._ensure_free_space(1, [{"size": 500 * 1024 * 1024}])
    check("空间不足会拦下", False)
except ValueError as exc:
    check("空间不足会拦下", "剩余空间不足" in str(exc), str(exc)[:60])
p2._free_bytes = lambda: 10 << 30                    # type: ignore
try:
    p2._ensure_free_space(1, [{"size": 500 * 1024 * 1024}])
    check("空间充足放行", True)
except ValueError:
    check("空间充足放行", False)

# 5) 扫描并行与串行结果一致
src2 = os.path.join(tmp, "src2"); os.makedirs(src2)
for i in range(60):
    ext = ".jpg" if i % 3 else ".txt"
    with open(os.path.join(src2, f"f{i}{ext}"), "wb") as f:
        f.write((b"\xff\xd8\xff\xe0" + b"\x11" * 900) if ext == ".jpg" else b"hello world " * 20)
out_s = os.path.join(tmp, "out_s"); out_p = os.path.join(tmp, "out_p")
ps = mkpipe(tmp, out_s, workers=1)
pp = mkpipe(tmp, out_p, workers=8)
ts = ps.create_task("dry-run", [{"root": src2, "kind": "dir"}], out_s); ps.scan(ts)
tp = pp.create_task("dry-run", [{"root": src2, "kind": "dir"}], out_p); pp.scan(tp)
a = sorted((os.path.basename(r["src_path"]), r["category"]) for r in ps.store.iter_files(ts))
b = sorted((os.path.basename(r["src_path"]), r["category"]) for r in pp.store.iter_files(tp))
check("并行扫描结果与串行一致", a == b, f"{len(a)} vs {len(b)}")

# 6) 人工纠错：改类别 / 整包保留 / 删任务
row = [r for r in p.store.iter_files(tid) if r["src_path"] == py][0]
res = p.move_category(row["id"], "文档")
moved = p.store.get_file(row["id"])
check("改类别真的挪了文件", res["changed"] and os.path.isfile(moved["dst_path"])
      and "手工纠错" in moved["dst_path"], moved["dst_path"])
res2 = p.mark_pack(row["id"], keep=True)
check("整包保留打标并复位", p.store.get_file(row["id"])["keep_pack"] == 1)
gone = p.store.purge_task(ts)
check("删任务只删台账", gone["files"] == 60 and ps.store.get_task(ts) is None, gone)

# 7) 内容筛查：候选收集（真跑模型另测）
cands = content_filter.collect_candidates(p.store, tid)
check("候选只含图片/视频", all(c["ext"] in content_filter.IMAGE_EXT | content_filter.VIDEO_EXT for c in cands),
      [c["path"] for c in cands])
rw = content_filter.load_rules("")
check("规则默认带乌龟/鱼", "乌龟" in rw["classes"] and "鱼" in rw["classes"])

print("\n==== 汇总 PASS %d / FAIL %d ====" % (ok, len(bad)))
for x in bad:
    print("  ✗", x)
shutil.rmtree(tmp, ignore_errors=True)
sys.exit(1 if bad else 0)
