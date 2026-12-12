"""并发标定（独立入口）：测本机「每秒能起几个 7z 进程」，顺带给出建议并发数。

为什么单独做入口：枚举链路的吞吐 ≈ min(并发数, 进程创建上限)。
本机实测单次 CreateProcess 约 44ms，线程/进程两种方式都突破不了 ~120 次/秒
（ctypes 直连 CreateProcess 也一样 → 是 OS 级，不是 Python GIL）。
但如果在「没被安全策略挂钩」的环境里跑（比如用户直接双击 .cmd），
这个上限会高得多，并发数就该往上调。所以让脚本自己现场测，别写死。

双击 并发标定.cmd 即可，结果写 logs/autotune_manual.log 并留在窗口里。
"""
from __future__ import annotations

import importlib.util
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
LOG = BASE / "logs" / "autotune_manual.log"


def main() -> int:
    spec = importlib.util.spec_from_file_location("be", BASE / "batch_enum_20261112.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # 只加载常量与函数，不会跑 main()

    lines = [f"=== 并发标定 {time.strftime('%F %T')} ==="]
    print(lines[0])
    for c in (2, 4, 8, 12, 16, 24, 32):
        r = mod._spawn_probe(c)
        s = f"  并发 {c:>2} → {r:>7.1f} 次/秒"
        print(s, flush=True)
        lines.append(s)
    pick = mod.autotune()
    s = f"建议并发：{pick}（跑枚举时脚本会自动采用，除非设置了 QQVC_ENUM_WORKERS）"
    print(s, flush=True)
    lines.append(s)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n\n")
    print(f"\n已追加写入 {LOG}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
