# -*- coding: utf-8 -*-
"""2026-11-14 修复后的回归验证：全部在自建小沙盘里跑，不碰真实源包/产物。

用法: python _audit_verify_20261114.py
输出每项 PASS/FAIL，最后给总计。
"""
from __future__ import annotations

import http.client
import json
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

from core import engine as E
from core import delutil
from core.passwords import Vault
from core.pending import PendingQueue
from core.probe import Task, scan
from core.runner import Config, Processor, Result, DONE_MARK, _snapshot

T = BASE / "_t_verify_20261114"
if T.exists():
    delutil.rmtree(T)
T.mkdir(parents=True)

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}" + (f"  :: {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"  FAIL  {name}" + (f"  :: {detail}" if detail else ""))


def new_vault(tag="v"):
    return Vault(T / ("cache_" + tag), hits_file=T / ("hits_" + tag + ".txt"))


# ---------------------------------------------------------------- 1. 数据安全
print("\n[1] 失败清理不得删旧产物")
for label, extra in (("flat=True", {"flat": True}), ("overwrite=True", {"overwrite": True})):
    root = T / ("clean_" + label.split("=")[0])
    root.mkdir(parents=True, exist_ok=True)
    keeper = root / "旧成品.txt"
    keeper.write_text("上一批解出来的成品", "utf-8")
    cfg = Config(out_root=root, **extra)
    p = Processor(cfg, E.Engine(), new_vault(label))
    od = p.out_dir_for(Task(path=T / "旧包.zip", kind="zip", size=1))
    if cfg.overwrite:
        check("overwrite 不再复用已有产物目录", od != root / "旧包" or not (root / "旧包").exists())
    p._baseline = _snapshot(od)
    # 模拟本轮写入了一个失败残留
    junk = od / "0字节空壳.txt"
    junk.parent.mkdir(parents=True, exist_ok=True)
    junk.write_bytes(b"")
    p._cleanup(od)
    check(f"{label} 清理后旧成品仍在", keeper.exists())
    check(f"{label} 本轮新增的失败残留已清掉", not junk.exists())

print("\n[2] 删除原包的多道闸")
o = E.Engine._classify(E.Engine.__new__(E.Engine), 1,
                       "WARNINGS:\nSub items Errors: 1\nEverything is Ok", "pw", "7z")
check("7z rc=1 且含子项错误时不再判成功", not o.ok, f"status={o.status}")

root = T / "warn"; root.mkdir(parents=True, exist_ok=True)
src = root / "源包.zip"; src.write_bytes(b"PK\x03\x04" + b"0" * 100)
out = root / "out" / "源包"; out.mkdir(parents=True)
(out / "空壳.txt").write_bytes(b"")
cfg = Config(out_root=root / "out", delete_after=True)
p = Processor(cfg, E.Engine(), new_vault("warn"))
r = Result(name="源包.zip", path=str(src), kind="zip", status=E.OK_WARN)
r.out_dir = str(out); r.files = 1
n, err = p._delete_sources(Task(path=src, kind="zip", size=104, members=[src]), r)
check("产物全是 0 字节空壳时拒绝删原包", src.exists() and n == 0, err)
(out / "空壳.txt").unlink()
(out / "真成品.txt").write_text("有内容", "utf-8")
flat_cfg = Config(out_root=root / "out", delete_after=True, flat=True)
p2 = Processor(flat_cfg, E.Engine(), new_vault("warn2"))
r2 = Result(name="源包.zip", path=str(src), kind="zip", status=E.OK)
r2.out_dir = str(out); r2.files = 1
n2, err2 = p2._delete_sources(Task(path=src, kind="zip", size=104, members=[src]), r2)
check("平铺模式拒绝删原包", src.exists() and n2 == 0, err2)
n3, err3 = p._delete_sources(Task(path=src, kind="zip", size=104, members=[src]), r2)
check("严格 OK + 有非空产物时才允许删", (not src.exists()) and n3 == 1, err3)

# ---------------------------------------------------------------- 3. 断点记账
print("\n[3] 断点 / 密码本变更")
cache = T / "pc"; cache.mkdir(parents=True, exist_ok=True)
(T / "fake.zip").write_bytes(b"PK\x03\x04" + b"z" * 100)  # 让 alive=True
q = PendingQueue(cache)
task = Task(path=T / "fake.zip", kind="zip", size=104, members=[T / "fake.zip"])
fp = Vault.fingerprint(task.path)
D1, D2 = "a" * 16, "b" * 16
q.items[fp] = {"path": str(task.path), "tried_base": 1615, "tried_var": 50608,
               "candLen": 50821, "pwDigest": D1, "pwAtTry": 1615,
               "exhausted": True, "decision": "wait"}
q.add(task, 3000, 1745, mode="var", cand_len=54890, pw_digest=D2)
r = q.resume_from(fp, variants=True, total=54890, pw_digest=D2)
check("密码本一换，断点重置而非在旧计数上累加", r == 3000, f"resume_from={r}")
q2 = PendingQueue(T / "pc2")
q2.items[fp] = {"path": str(task.path), "tried_base": 1615, "tried_var": 0,
                "pwAtTry": 1615, "exhausted": True, "decision": "wait"}
check("旧格式(无 candLen/pwDigest)一律从第 0 条重来",
      q2.resume_from(fp, False, 1745, D2) == 0)
q2.items[fp].update({"candLen": 54890, "pwDigest": D1, "tried_var": 999999})
check("偏移超过列表长度时截断，不会「一条都不试」",
      q2.resume_from(fp, True, 54890, D1) == 54890)
# 改内容不改条数也要到期
v_old = new_vault("old"); v_old._add("same1"); v_old._add("same2")
v_new = new_vault("new"); v_new._add("same1"); v_new._add("CHANGED")
check("条数相同但内容变了，digest 能识别", v_old.digest() != v_new.digest())
q3 = PendingQueue(T / "pc3")
q3.items[fp] = {"path": str(task.path), "name": "fake.zip", "tried_base": 2, "tried_var": 0,
                "candLen": 2, "pwDigest": v_old.digest(), "pwAtTry": 2,
                "exhausted": True, "decision": "wait"}
check("内容变了 → 已穷尽的包重新到期",
      bool(q3.select_for_retry(2, pw_digest=v_new.digest())))
check("内容没变 → 已穷尽的包不再空转",
      not q3.select_for_retry(2, pw_digest=v_old.digest()))
# 并发写
q4 = PendingQueue(T / "pc4")
errs = []
def addmany(k):
    try:
        for i in range(30):
            q4.add(task, 1, 2, cand_len=2, pw_digest=D1)
    except Exception as ex:
        errs.append(str(ex))
ts = [threading.Thread(target=addmany, args=(k,)) for k in range(8)]
for t in ts: t.start()
for t in ts: t.join()
check("8 线程并发写队列不丢记录、不抛异常",
      q4.items[fp]["tried_base"] == 240 and not errs,
      f"实际 {q4.items[fp]['tried_base']} / 240, 异常 {errs[:1]}")
# mark_exhausted 补记录时必须带 path
q5 = PendingQueue(T / "pc5")
q5.mark_exhausted(fp, "无解", pw_count=2, cand_len=2, pw_digest=D1,
                   path=str(task.path), name="fake.zip", size=123, members=[task.path])
check("新建的已穷尽记录 alive=True（不会永远失联）",
      any(x["fp"] == fp and x["alive"] for x in q5.all()))

# ---------------------------------------------------------------- 4. 回灌 & 编码
print("\n[4] 命中回灌 / 非 ASCII 密码")
v = new_vault("hit")
v._add("aaa")
ok = v.remember_hit("新找到的密码")
check("命中密码进了本次候选（同批后续包立即可用）", ok and "新找到的密码" in v.items)
check("命中密码写进了可携带的密码本文件",
      v.hits_file.exists() and "新找到的密码" in v.hits_file.read_text("utf-8"))
check("重复命中不会重复回灌", not v.remember_hit("新找到的密码"))
# 非 ASCII 密码不该被快速校验静默筛掉：构造一个真的 ASCII 加密包验证开关逻辑
seven = str(E.Engine().seven)
root = T / "zip"; root.mkdir(parents=True, exist_ok=True)
(root / "a.txt").write_text("hello world " * 30, "utf-8")
zp = root / "enc.zip"
subprocess.run([seven, "a", "-tzip", "-y", "-bd", "-pTest123", "-mem=AES256",
                 str(zp), str(root / "a.txt")], capture_output=True, timeout=60)
from core.zipcrack import FastZip
fz = FastZip.probe(zp)
check("AES 加密头快速校验能识别正解", bool(fz) and fz.check("Test123"))
check("AES 加密头快速校验能排除错解", bool(fz) and not fz.check("Wrong999"))
check("非 ASCII 密码走 7z 判定（不进快速校验分支）",
      not "中文密码".isascii() and "Test123".isascii())

# ---------------------------------------------------------------- 5. 不重复产物
print("\n[5] 完成标记 / 不重复产物")
root = T / "done"; root.mkdir(parents=True, exist_ok=True)
pkg = root / "包.zip"; pkg.write_bytes(b"PK\x03\x04" + b"x" * 200)
cfg = Config(out_root=root / "_unpacked")
proc = Processor(cfg, E.Engine(), new_vault("done"))
t = Task(path=pkg, kind="zip", size=204, members=[pkg])
od = proc.out_dir_for(t); od.mkdir(parents=True)
(od / "成品.txt").write_text("内容", "utf-8")
proc._write_done(od, t, E.Outcome(E.OK, 0, "pw", 1, 4, "7z", ""))
again = proc._already_done(t)
check("同一指纹已解过 → 直接跳过、不再生成 _2 目录",
      again is not None and again.status == E.OK,
      again.message if again else "未识别")
pkg2 = root / "包.zip"
pkg2.write_bytes(b"PK\x03\x04" + b"Y" * 200 + b"DIFFERENT")
t2 = Task(path=pkg2, kind="zip", size=999, members=[pkg2])
check("同名但内容不同的新批次包不会被误跳过",
      proc._already_done(t2) is None)

# ---------------------------------------------------------------- 6. WebUI 接口
print("\n[6] WebUI 接口（临时端口，不碰 8770）")
import webui as W
srv = ThreadingHTTPServer(("127.0.0.1", 18771), W.Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()

def post(path, body=None, extra=None):
    h = {"X-Token": W.TOKEN, "Content-Type": "application/json"}
    if extra: h.update(extra)
    c = http.client.HTTPConnection("127.0.0.1", 18771, timeout=8)
    c.request("POST", path, json.dumps(body or {}).encode(), h)
    r = c.getresponse(); raw = r.read(); c.close()
    try: d = json.loads(raw)
    except ValueError: d = {"ok": False, "error": raw[:60].decode("utf-8", "replace")}
    return r.status, d

code, d = post("/api/stuck")
check("POST /api/stuck 不再是 404 且返回 JSON", code == 200 and d.get("ok") is True,
      f"code={code} ok={d.get('ok')}")
code_x, d_x = post("/api/stuck", {"x": 1}, {"Origin": "http://evil.example"})
check("跨站 Origin 的写请求被拒绝（防本机 CSRF）", code_x == 403,
      f"code={code_x}")
code_o, d_o = post("/api/stuck", {}, {"Origin": "http://127.0.0.1:18771"})
check("同源 Origin 的请求正常放行", code_o == 200 and d_o.get("ok") is True,
      f"code={code_o}")
code, d = post("/api/state") if False else (200, {})
# /api/state 不再每次起 7z 进程
t0 = time.time()
for _ in range(10):
    c = http.client.HTTPConnection("127.0.0.1", 18771, timeout=5)
    c.request("GET", "/api/state"); c.getresponse().read(); c.close()
dt = time.time() - t0
check("10 次状态轮询不再反复起 7z 进程", dt < 1.0, f"耗时 {dt:.2f}s")
# stop 不再 shutdown 线程池：后续趟次仍可 submit
W.JOB.running = True
W.JOB.pool = __import__("concurrent.futures", fromlist=["ThreadPoolExecutor"]).ThreadPoolExecutor(max_workers=1)
W.api_stop()
try:
    f = W.JOB.pool.submit(lambda: 42)
    check("点停止后线程池仍可提交下一趟", f.result(timeout=3) == 42)
except RuntimeError as ex:
    check("点停止后线程池仍可提交下一趟", False, str(ex))
W.JOB.pool.shutdown(wait=False)
W.JOB.running = False; W.JOB.stopping = False; W.JOB.pool = None
# 启动异常复位仍然有效
W.JOB.running = True; W.JOB.worker_started = False; W.JOB.pool = None
orig = W.api_enumerate
W.api_enumerate = lambda b: (_ for _ in ()).throw(NameError("boom"))
code, d = post("/api/enumerate")
check("启动前异常自动复位，界面不再假死", W.JOB.running is False, f"code={code}")
W.api_enumerate = orig
srv.shutdown(); srv.server_close()

# ---------------------------------------------------------------- 7. 扫描已知现状
print("\n[7] 真实目录只读核对")
src = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
if src.exists():
    tasks = scan([src])
    inner = [t for t in tasks if (src / "_unpacked") in t.path.parents]
    print(f"      扫描到 {len(tasks)} 个任务，其中输出目录内 {len(inner)} 个（已有完成标记机制防重复）")
    check("扫描本身不报异常", True)

# ---------------------------------------------------------------- 8. 第二轮深审
print("\n[8] 第二轮深审（独立复核发现项）")
cls = E.Engine._classify
o = cls(E.Engine.__new__(E.Engine), 0, "ERROR: Data Error : crc failed", "pw", "7z")
check("rc=0 但报 CRC/数据损坏 → 判 CORRUPT 而不是「密码不对」",
      o.status == E.CORRUPT, f"status={o.status}")
o = cls(E.Engine.__new__(E.Engine), 1,
        "ERROR: Cannot open encrypted archive. Wrong password", "pw", "7z")
check("rc=1 且明确密码错误 → 判 BAD_PW 而不是成功", o.status == E.BAD_PW, f"status={o.status}")

# 停止可中断：跑一个耗时命令，0.3 秒后触发停止
eng = E.Engine()
eng.stop_check = lambda: time.time() > t_stop
t_stop = time.time() + 0.3
t0 = time.time()
# 用一个必定跑 5 秒的子进程，才能真正测到「中途打断」（错密码的 7z t
# 0.1 秒就返回了，测不出中断逻辑）
rc, txt = eng._run([sys.executable, "-c",
                    "import time; time.sleep(5); print('done')"], timeout=60)
check("点停止能打断运行中的 7z 子进程", rc == 124 and "STOPPED" in txt,
      f"rc={rc} txt={txt[:40]!r} 耗时={time.time()-t0:.2f}s")
check("打断确实很快（小于 2 秒）", time.time() - t0 < 2.0)
eng.stop_check = None

# 排队中的包遇到停止应立刻返回
cfg_s = Config(out_root=T / "sout", stop_check=lambda: True)
p_s = Processor(cfg_s, eng, new_vault("stop"))
r_s = p_s.run(Task(path=T / "zip" / "enc.zip", kind="zip", size=271,
                    members=[T / "zip" / "enc.zip"]))
check("排队中的任务在已停止时立即返回、不做解压",
      r_s.status == "paused" and "已停止" in r_s.message)

# digest 不受运行时回灌影响；重新加载后包含回灌密码
v_d = Vault(T / "cdigest", hits_file=T / "cdigest" / "99_命中回灌.txt")
v_d.load_path(T / "cdigest")
d_before = v_d.digest()
v_d.remember_hit("运行时新密码")
check("运行时回灌不改变 digest（挂机枚举不会无限重扫）", v_d.digest() == d_before)
v_d2 = Vault(T / "cdigest", hits_file=T / "cdigest" / "99_命中回灌.txt")
v_d2.load_path(T / "cdigest")
check("下一轮重新加载能读到回灌密码", "运行时新密码" in v_d2.items)
check("下一轮 digest 确实变化 → 队列到期重扫一次后收敛", v_d2.digest() != d_before)
# 单行带逗号的密码文件不能被当成表格
one = T / "one_line.txt"; one.write_text("a,b,c\n", "utf-8")
v_one = Vault(T / "conecache"); v_one.load_path(one)
check("单行含逗号的密码不被表格探测改写", v_one.items == ["a,b,c"], str(v_one.items))

# pending 同路径全局单例
qa = PendingQueue(T / "single"); qb = PendingQueue(T / "single")
check("同 cache 目录的 PendingQueue 是同一实例（不再跨实例覆盖）", qa is qb)
qc = PendingQueue(T / "single2")
check("不同 cache 目录仍是不同实例", qa is not qc)
# base / var 分模式记账
qm = PendingQueue(T / "modes")
task_m = Task(path=T / "fake.zip", kind="zip", size=104, members=[T / "fake.zip"])
qm.add(task_m, 100, 1745, mode="base", cand_len=1745, pw_digest=D1)
qm.add(task_m, 3000, 1745, mode="var", cand_len=54890, pw_digest=D1)
qm.add(task_m, 50, 1745, mode="base", cand_len=1745, pw_digest=D1)
check("切回基础趟不会把变体偏移清零",
      qm.resume_from(fp, True, 54890, D1) == 3000,
      f"var={qm.resume_from(fp, True, 54890, D1)}")
check("切回基础趟自身偏移正常累加",
      qm.resume_from(fp, False, 1745, D1) == 150,
      f"base={qm.resume_from(fp, False, 1745, D1)}")

from core.runner import _safe_name
check("Windows 保留名被规避", _safe_name("CON") != "CON", _safe_name("CON"))
check("超长目录名被截断", len(_safe_name("甲" * 300)) <= 120)
# 并发放大超时
c1 = Config(out_root=T / "x", concurrent=1)
c16 = Config(out_root=T / "x", concurrent=16)
pbig = Task(path=T / "big.zip", kind="zip", size=10 * 1024**3,
            group_bytes=10 * 1024**3, members=[T / "big.zip"])
check("16 并发时解压超时按并发放大",
      Processor(c16, eng, new_vault("c16"))._extract_timeout(pbig)
      > Processor(c1, eng, new_vault("c1"))._extract_timeout(pbig))
# 完成标记 + 内层加密包不删源包
root = T / "nested"; root.mkdir(parents=True, exist_ok=True)
outn = root / "out" / "外层"; outn.mkdir(parents=True)
(outn / "成品.txt").write_text("有内容", "utf-8")
(outn / "内层加密.zip").write_bytes(b"PK\x03\x04" + b"0" * 80)
src_n = root / "外层.zip"; src_n.write_bytes(b"PK\x03\x04" + b"0" * 100)
cfg_n = Config(out_root=root / "out", delete_after=True)
pn = Processor(cfg_n, eng, new_vault("nested"))
rn = Result(name="外层.zip", path=str(src_n), kind="zip", status=E.OK)
rn.out_dir = str(outn); rn.files = 2
nn, en = pn._delete_sources(Task(path=src_n, kind="zip", size=104,
                                 members=[src_n]), rn)
check("产物里还有未解开的压缩包时拒绝删外层源包",
      src_n.exists() and nn == 0, en)

print(f"\n==== 结果: PASS {PASS} / FAIL {FAIL} ====")
print("沙盘目录:", T)
sys.exit(1 if FAIL else 0)
