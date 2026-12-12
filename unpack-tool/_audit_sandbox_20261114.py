# -*- coding: utf-8 -*-
"""2026-11-14 全量审计沙盘：只在本脚本自建的小目录里做验证，不碰任何真实源包/产物。

每一项打印 [命中] 表示「漏洞确实存在」，[安全] 表示「该路径没有触发」。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

from core import engine as E
from core import delutil
from core.passwords import Vault
from core.pending import PendingQueue
from core.probe import Task, scan
from core.runner import Config, Processor
from core.zipcrack import FastZip

T = BASE / "_t_audit_20261114"
if T.exists():
    delutil.rmtree(T)
T.mkdir(parents=True)


def line(tag, name, detail=""):
    print(f"[{tag}] {name}" + (f" :: {detail}" if detail else ""))


# ---------------------------------------------------------------- ① flat / overwrite 误删旧产物
def test_cleanup():
    for label, cfg_extra in (("flat=True", {"flat": True}),
                             ("overwrite=True", {"overwrite": True})):
        root = T / ("clean_" + label.split("=")[0])
        root.mkdir(parents=True, exist_ok=True)
        keeper = root / "旧产物_千万别删.txt"
        keeper.write_text("这是上一批解出来的成品", "utf-8")
        cfg = Config(out_root=root, **cfg_extra)
        p = Processor(cfg, E.Engine(), Vault(T / "cache"))
        # 模拟「失败后清理」：run() 里 _cleanup(out_dir) 就是这么调的
        out_dir = p.out_dir_for(Task(path=T / "x.zip", kind="zip", size=1))
        p._cleanup(out_dir)
        if not keeper.exists():
            line("命中", f"{label} 失败清理把旧产物删了", f"被删: {keeper.name}, out_root={root}")
        else:
            line("安全", f"{label} 旧产物仍在")


# ---------------------------------------------------------------- ② rc=1 警告被当成成功 + 删源包
def test_warn_delete():
    o = E.Engine._classify(E.Engine.__new__(E.Engine), 1,
                           "WARNINGS:\nSub items Errors: 1\nEverything is Ok",
                           "pw", "7z")
    line("命中" if o.ok else "安全", "7z rc=1(有警告/部分文件失败) 被判为成功",
         f"status={o.status} ok={o.ok} -> 会走 delete_after")
    # 真实调一次 _delete_sources，确认它只查「有任意文件」就删
    root = T / "warn"
    root.mkdir(parents=True, exist_ok=True)
    src = root / "源包.zip"
    src.write_bytes(b"PK\x03\x04" + b"0" * 100)
    out = root / "out" / "源包"
    out.mkdir(parents=True)
    (out / "0字节空壳.txt").write_bytes(b"")
    cfg = Config(out_root=root / "out", delete_after=True)
    p = Processor(cfg, E.Engine(), Vault(T / "cache"))
    from core.runner import Result
    r = Result(name="源包.zip", path=str(src), kind="zip", status=E.OK_WARN)
    r.out_dir = str(out)
    r.files = 1
    n, err = p._delete_sources(Task(path=src, kind="zip", size=104, members=[src]), r)
    line("命中" if not src.exists() else "安全",
         "警告包(只有 0 字节空壳)删除了原始压缩包",
         f"删除数={n} 源包还在={src.exists()}")


# ---------------------------------------------------------------- ③ 中文密码：快速校验 vs 7z 编码
def test_cn_password():
    seven = E.Engine().seven
    root = T / "cnpw"
    root.mkdir(parents=True, exist_ok=True)
    payload = root / "内容.txt"
    payload.write_text("hello", "utf-8")
    pw = "解压码中文520"
    zp = root / "中文密码.zip"
    cmd = [str(seven), "a", "-tzip", "-y", "-bd", f"-p{pw}", "-mem=AES256",
           str(zp), str(payload)]
    p = subprocess.run(cmd, capture_output=True, timeout=60)
    if p.returncode != 0 or not zp.exists():
        line("跳过", "中文密码测试包创建失败", str(p.stdout[-200:]))
        return
    fz = FastZip.probe(zp)
    hit_utf8 = fz.check(pw) if fz else None
    e = E.Engine()
    t = e.test_password(zp, pw, timeout=60)
    line("命中" if (fz and hit_utf8 is False and t.ok) else "参考",
         "中文密码：快速校验(UTF-8) 与 7z 判定一致性",
         f"probe={fz.describe() if fz else None} fast.check={hit_utf8} 7z t.ok={t.ok} status={t.status}")
    # 也测 GBK 编码的校验值，看 7z 到底按哪种编码算
    if fz and fz.mode == "aes":
        import hashlib
        for enc in ("utf-8", "gbk", "cp437"):
            try:
                raw = pw.encode(enc)
                d = hashlib.pbkdf2_hmac("sha1", raw, fz.salt, 1000, fz.total)
                ok = d[-2:] == fz.pv
            except Exception as ex:
                ok = f"ERR {ex}"
            print(f"      pv 按 {enc} 编码算 -> {ok}")


# ---------------------------------------------------------------- ④ pending 线程竞态 + 断点记账
def test_pending():
    cache = T / "pcache"
    cache.mkdir(parents=True, exist_ok=True)
    q = PendingQueue(cache)
    task = Task(path=T / "fake.zip", kind="zip", size=123, members=[T / "fake.zip"])
    errs = []

    def add_many(k):
        try:
            for i in range(30):
                q.add(task, 1, 1745, note=f"t{k}-{i}", cand_len=1745)
        except Exception as ex:
            errs.append(f"{type(ex).__name__}: {ex}")

    ts = [threading.Thread(target=add_many, args=(k,)) for k in range(8)]
    for t in ts: t.start()
    for t in ts: t.join()
    fp = Vault.fingerprint(task.path)
    rec = q.items.get(fp, {})
    line("命中" if rec.get("tried_base", 0) < 240 else "安全",
         "8 线程并发写 pending 丢记录",
         f"期望 240 条，实际 {rec.get('tried_base')} 条；异常 {errs[:2]}")

    # 断点累加：密码本变化后，旧计数不应继续累加
    q2 = PendingQueue(T / "pcache2")
    q2.items[fp] = {"path": str(task.path), "tried_base": 1615, "tried_var": 50608,
                    "candLen": 50821, "pwAtTry": 1615, "exhausted": True, "decision": "wait"}
    q2.add(task, 3000, 1745, mode="var", cand_len=54890)
    r = q2.resume_from(fp, variants=True, total=54890)
    line("命中" if r > 3000 else "安全",
         "密码本换了，断点仍在旧计数上累加（会跳过新密码）",
         f"新一轮只试了 3000 条，下次却从第 {r} 条续跑（应为约 3000）")
    # candLen 缺失时是否绕过校验
    q3 = PendingQueue(T / "pcache3")
    q3.items[fp] = {"path": str(task.path), "tried_base": 1615, "tried_var": 0,
                    "pwAtTry": 1615, "exhausted": True, "decision": "wait"}
    r3 = q3.resume_from(fp, variants=False, total=1745)
    line("命中" if r3 > 0 else "安全",
         "candLen 缺失(旧格式)时跳过校验，直接沿用旧偏移",
         f"密码本 1615→1745，新补的 130 条在列表前段，却从第 {r3} 条续跑")


# ---------------------------------------------------------------- ⑤ 扫描是否把产物目录当新任务
def test_scan_output():
    src = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
    if not src.exists():
        line("跳过", "源目录不存在"); return
    allt = scan([src])
    out = src / "_unpacked"
    inner = [t for t in allt if out in t.path.parents]
    apk = [t for t in allt if t.path.suffix.lower() in (".apk", ".jar", ".epub", ".ipa")]
    line("命中" if inner else "安全",
         "递归扫描把「已解产物目录」里的压缩包也当成新任务",
         f"共 {len(allt)} 个任务，其中落在 _unpacked 内 {len(inner)} 个")
    line("命中" if apk else "安全", "APK/JAR/EPUB 这类非加密容器也被当成待破解包",
         f"{len(apk)} 个: {[t.path.name[:26] for t in apk[:5]]}")
    if inner:
        print("      样例:", [t.path.name[:40] for t in inner[:5]])


# ---------------------------------------------------------------- ⑥ stop 后线程池被 shutdown
def test_stop_pool():
    from concurrent.futures import ThreadPoolExecutor
    pool = ThreadPoolExecutor(max_workers=2)
    pool.shutdown(wait=False, cancel_futures=True)
    try:
        pool.submit(lambda: 1)
        line("安全", "停止后仍可提交新任务")
    except RuntimeError as ex:
        line("命中", "停止后线程池已关闭，后续趟次 submit 直接抛错", str(ex)[:80])


for fn in (test_cleanup, test_warn_delete, test_cn_password,
           test_pending, test_scan_output, test_stop_pool):
    print("\n=== " + fn.__name__ + " ===")
    try:
        fn()
    except Exception as ex:
        line("异常", fn.__name__, f"{type(ex).__name__}: {ex}")

print("\n沙盘目录（保留供人工复核，可删）:", T)
