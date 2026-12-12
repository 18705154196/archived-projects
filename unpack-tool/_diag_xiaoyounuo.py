"""定位：小尤诺包 0721 为何被判不匹配。

直接跑 Processor，但把 engine.test_password 包一层，打印每条通过快速校验的候选
及其 test 结果与耗时，看 0721 到底走到了哪一步。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import engine as E
from core.passwords import Vault
from core.probe import Task
from core.runner import Config, Processor

PKG = Path(r"D:\Documents\Tencent Files\753151208\FileRecv\小尤诺4k（作者fengyunmomo解压码0721）.zip")
REL = Path(__file__).resolve().parent / "发布包_20261113" / "批量解压器完整版_20261113"


class Loud:
    """包一层引擎：记录每条被 `7z t` 真正测过的候选。"""

    def __init__(self, inner):
        self.inner = inner
        self.log: list[tuple[str, str, float]] = []

    def __getattr__(self, k):
        return getattr(self.inner, k)

    def test_password(self, path, password, timeout=120):
        t0 = time.time()
        out = self.inner.test_password(path, password, timeout=timeout)
        dt = time.time() - t0
        self.log.append((str(password), out.status, dt))
        print(f"    [7z t] pw={password!r:<22} -> {out.status:<10} {dt:6.2f}s  {out.message[:60]}")
        return out


def main() -> None:
    vault = Vault(REL / "cache")
    vault.load_path(REL / "passwords")
    print(f"密码本 {len(vault.items)} 条，0721 在册: {'0721' in set(vault.items)}")

    eng = Loud(E.Engine())
    cfg = Config(out_root=Path(r"D:\unpack-tool\_t_xyn\out"), variants=False,
                 track_pending=False, check_space=False, pw_budget_sec=0, overwrite=True)
    task = Task(path=PKG, kind="zip", size=PKG.stat().st_size, members=[PKG], group_bytes=PKG.stat().st_size)

    t0 = time.time()
    res = Processor(cfg, eng, vault).run(task)
    print(f"\n结果: {res.status} / tried={res.tried} / {time.time()-t0:.1f}s / {res.message}")
    print(f"7z t 实际调用 {len(eng.log)} 次")
    hit = [x for x in eng.log if x[0] == "0721"]
    print("0721 的校验记录:", hit or "**从未被 7z 校验**")


if __name__ == "__main__":
    main()
