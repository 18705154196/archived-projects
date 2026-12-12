# -*- coding: utf-8 -*-
"""验证本轮改动：ZIP 快速校验、小包优先、停止回调、计数回调、文案。"""
from __future__ import annotations

import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

from core import engine as E          # noqa: E402
from core.passwords import Vault      # noqa: E402
from core.probe import order, scan    # noqa: E402
from core.runner import Config, Processor  # noqa: E402

T = BASE / "_t_run"
SZ = Path(r"D:/unpack-tool/发布包_20261113/批量解压器完整版_20261113/bin/7z/7z.exe")
fails: list[str] = []


def ensure_fixtures() -> None:
    """建沙盘：AES / ZipCrypto / 无密码 / 假密码 四个小 zip + 两三条密码本。"""
    import shutil
    import subprocess
    src = T / "src"
    stamp = src / ".stamp"
    if stamp.exists() and stamp.read_text("utf-8").strip() == "2":
        return
    if src.exists():
        shutil.rmtree(src, ignore_errors=True)
    src.mkdir(parents=True, exist_ok=True)
    (T / "pw").mkdir(parents=True, exist_ok=True)
    txt = T / "a.txt"
    # 必须有足够长度才会被 deflate：太小的文件 7z 会直接 store，走不到「首块明文」那条路
    txt.write_text("hello world\n" * 4000, "utf-8")

    def z(name: str, *extra: str) -> None:
        subprocess.run([str(SZ), "a", "-tzip", *extra, str(src / name), str(txt)],
                       capture_output=True)

    z("small_aes.zip", "-mem=AES256", "-pTest1234")
    z("small_zc.zip", "-mem=ZipCrypto", "-pTest1234")
    z("plain.zip")
    z("locked.zip", "-mem=AES256", "-pNoWayJose")
    (T / "pw" / "t.txt").write_text("Test1234\nnope\n", "utf-8")
    stamp.write_text("2", "utf-8")


def check(name: str, cond: bool, extra: str = "") -> None:
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"   {extra}" if extra else ""))
    if not cond:
        fails.append(name)


def make_vault() -> Vault:
    v = Vault(T / "cache")
    v.load_path(T / "pw")
    return v


def test_probe() -> None:
    print("\n[1] 快速校验探针")
    from core.zipcrack import FastZip
    a = FastZip.probe(T / "src" / "small_aes.zip")
    z = FastZip.probe(T / "src" / "small_zc.zip")
    p = FastZip.probe(T / "src" / "plain.zip")
    check("AES 包能识别", a is not None and a.mode == "aes")
    check("ZipCrypto 包能识别", z is not None and z.mode == "zipcrypto")
    check("未加密包返回 None", p is None)
    if a:
        check("AES 校验器能认出正确密码", a.check("Test1234"))
        check("AES 校验器能排除错误密码", not a.check("nope"))
    if z:
        check("ZipCrypto 校验器能认出正确密码", z.check("Test1234"))
        check("ZipCrypto 校验器能排除错误密码", not z.check("nope"))


def test_order() -> None:
    print("\n[2] 小包优先排序")
    tasks = scan([T / "src"])
    asc = order(tasks, small_first=True)
    desc = order(tasks, small_first=False)
    sizes = [t.size for t in asc]
    check("升序", sizes == sorted(sizes), str(sizes))
    check("降序", [t.size for t in desc] == sorted(sizes, reverse=True))


def test_run() -> None:
    print("\n[3] 跑一批（快速校验 + 计数回调）")
    vault = make_vault()
    calls = {"n": 0}

    def tick(n=1):
        calls["n"] += n

    cfg = Config(out_root=T / "out", variants=True, track_pending=False,
                 pw_budget_sec=60, on_pw=tick, overwrite=True)
    proc = Processor(cfg, E.Engine(), vault)
    tasks = order(scan([T / "src"]), small_first=True)
    got = {}
    t0 = time.time()
    for t in tasks:
        r = proc.run(t)
        got[r.name] = r
        print(f"    {r.name:<16} {r.status:<14} pw={r.password or '-':<10} tried={r.tried}")

    check("AES 小包解开", got["small_aes.zip"].status == E.OK)
    check("AES 密码正确", got["small_aes.zip"].password == "Test1234")
    check("ZipCrypto 小包解开", got["small_zc.zip"].status == E.OK)
    check("未加密包直接解", got["plain.zip"].status == E.OK)
    check("错密码包判为未命中", got["locked.zip"].status == E.BAD_PW)
    check("回调被调用", calls["n"] > 0, f"{calls['n']} 条 / {time.time()-t0:.1f}s")


def test_message() -> None:
    print("\n[4] 提示文案不再谎报「含变体」")
    vault = make_vault()
    cfg = Config(out_root=T / "out", variants=False, track_pending=False, pw_budget_sec=60)
    task = [t for t in scan([T / "src"]) if t.path.name == "locked.zip"][0]
    r = Processor(cfg, E.Engine(), vault).run(task)
    check("基础模式文案写明未开变体", "未开变体" in r.message, r.message)

    cfg2 = Config(out_root=T / "out", variants=True, track_pending=False, pw_budget_sec=60)
    r2 = Processor(cfg2, E.Engine(), vault).run(task)
    check("变体模式文案写明含变体", "密码本+变体" in r2.message, r2.message)


def test_stop() -> None:
    print("\n[5] 停止回调能在试密码循环内生效")
    task = [t for t in scan([T / "src"]) if t.path.name == "locked.zip"][0]
    vault = make_vault()

    # 5a：一开始就要求停 → 一条都不该试
    cfg = Config(out_root=T / "out", variants=True, track_pending=False, pw_budget_sec=0,
                 stop_check=lambda: True)
    r = Processor(cfg, E.Engine(), vault).run(task)
    check("立即停止：文案正确", "已手动停止" in r.message, r.message)
    check("立即停止：试了 0 条", r.tried == 0, f"tried={r.tried}")

    # 5b：先用大密码本拖住循环，0.4 秒后叫停 → 必须在列表跑完前退出
    big = T / "pw_big"
    big.mkdir(exist_ok=True)
    (big / "big.txt").write_text("\n".join(f"pw{i:05d}" for i in range(4000)), "utf-8")
    vb = Vault(T / "cache_big")
    vb.load_path(big)
    total = len(list(vb.candidates(variants=False)))
    deadline = time.time() + 0.4
    cfg2 = Config(out_root=T / "out", variants=False, track_pending=False, pw_budget_sec=0,
                  stop_check=lambda: time.time() > deadline, overwrite=True)
    r2 = Processor(cfg2, E.Engine(), vb).run(task)
    check("延时停止：文案正确", "已手动停止" in r2.message, r2.message)
    check(f"延时停止：提前退出（{r2.tried}/{total}）", 0 < r2.tried < total)


def test_unsure() -> None:
    """复核超时/无法判定，绝不能等同于「密码不对」。

    这是真事故：2.7GB 的 ZipCrypto 包，正确密码 0721 就在密码本第 39 条，
    但 `7z t` 校验正确密码要读完整个包（单跑 23 秒），多包并发抢盘时超 60 秒旧超时，
    结果被当成「错密码」丢掉，最后还报「1615 条已全部试完，均不匹配」。
    """
    print("\n[6] 复核超时不能当成「密码不对」")
    vault = make_vault()
    task = [t for t in scan([T / "src"]) if t.path.name == "small_aes.zip"][0]

    class AlwaysTimeout:
        """模拟「7z t 永远超时」，但真解压是好的。"""

        def __init__(self):
            self.inner = E.Engine()
            self.t_ok = 0.

        def __getattr__(self, k):
            return getattr(self.inner, k)

        def test_password(self, path, password, timeout=120):
            return E.Outcome(E.TIMEOUT, 124, password, engine="fake", message="模拟超时")

    eng = AlwaysTimeout()
    # 关掉快速校验，专门验「7z 复核超时」这条路径（ZIP 走快速校验时根本不调 7z t）
    cfg = Config(out_root=T / "out_unsure", variants=False, track_pending=False,
                 pw_budget_sec=0, overwrite=True, fast_zip=False)
    r = Processor(cfg, eng, vault).run(task)
    check("校验超时后靠真解压兜底命中", r.status == E.OK and r.password == "Test1234",
          f"{r.status} pw={r.password}")

    # 密码本里没有正确密码、但每条候选都「通过了廉价校验」且 7z 复核全部超时：
    # 这时必须报「无法判定」，绝不能谎报「全试完不匹配」，也不能把断点记满。
    import core.runner as R

    class AllPass:
        def __init__(self, real):
            self.real = real
            self.mode = real.mode if real else "zipcrypto"
            self.csize = 0

        def check(self, pw):
            return True

        def describe(self):
            return "模拟：全部通过"

    real_probe = R.zipcrack.FastZip.probe
    R.zipcrack.FastZip.probe = staticmethod(lambda p: AllPass(real_probe(p)))
    try:
        task2 = [t for t in scan([T / "src"]) if t.path.name == "locked.zip"][0]
        r2 = Processor(cfg, eng, vault).run(task2)
    finally:
        R.zipcrack.FastZip.probe = real_probe
    check("无法判定时不宣称已穷尽", r2.status == "paused" and not r2.exhausted,
          f"{r2.status} exhausted={r2.exhausted}")
    check("无法判定时文案说清楚", "没能判完" in r2.message, r2.message)


def test_zipcrypto_plaintext() -> None:
    """ZipCrypto 头校验只有 1 字节（1/256 假阳性），要靠首块明文再压一层。"""
    print("\n[7] ZipCrypto 二次校验（首块明文可否解压）")
    from core.zipcrack import FastZip
    z = FastZip.probe(T / "src" / "small_zc.zip")
    check("记录了解压方法/密文长度", z is not None and z.method == 8 and z.csize > 0,
          f"method={getattr(z, 'method', None)} csize={getattr(z, 'csize', None)}")
    check("正确密码能解出合法明文", z is not None and z._plaintext_ok("Test1234"))
    check("错误密码解不出合法明文", z is not None and not z._plaintext_ok("nope"))


def main() -> int:
    ensure_fixtures()
    test_probe()
    test_order()
    test_run()
    test_message()
    test_stop()
    test_unsure()
    test_zipcrypto_plaintext()
    print("\n" + ("全部通过" if not fails else f"失败 {len(fails)} 项: {fails}"))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
