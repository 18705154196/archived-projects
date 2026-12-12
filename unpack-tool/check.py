# -*- coding: utf-8 -*-
"""环境自检：把依赖状况一次说清楚。"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

try:
    sys.stdout.reconfigure(errors="replace")
except (AttributeError, ValueError):
    pass

OK = "[OK]"
NO = "[--]"


def line(mark, text):
    print(f"  {mark} {text}")


def main() -> int:
    print("=" * 56)
    print("  批量解压器 - 环境自检")
    print("=" * 56)

    print("\n运行环境")
    line(OK, f"Python {sys.version.split()[0]}  ({sys.executable})")

    print("\n解压引擎")
    seven = BASE / "bin" / "7z" / "7z.exe"
    fallback = Path(r"C:\Program Files\7-Zip\7z.exe")
    if seven.exists():
        line(OK, f"内置 7-Zip: {seven}")
        engine_ok = True
    elif fallback.exists():
        line(OK, f"系统 7-Zip: {fallback}（建议把新版放进 bin/7z/）")
        engine_ok = True
    else:
        line(NO, "找不到 7z.exe —— 请把 7-Zip 解压到 bin/7z/ 下")
        engine_ok = False

    unrar = Path(r"C:\Program Files\WinRAR\UnRAR.exe")
    if unrar.exists():
        line(OK, f"UnRAR 备用: {unrar}")
    else:
        line(NO, "未找到 UnRAR（仅影响个别非标准 RAR，可忽略）")

    print("\n格式覆盖")
    if engine_ok:
        from core import engine as E
        try:
            eng = E.Engine()
            line(OK, f"7-Zip 版本 {eng.version()}")
            line(OK, "zip / 7z / rar / rar5 / tar / gz / bz2 / xz / zst / cab / iso / wim / msi 等")
        except Exception as exc:
            line(NO, f"引擎初始化失败: {exc}")

    print("\n密码本")
    pdir = BASE / "passwords"
    from core.passwords import Vault
    v = Vault(BASE / "cache", hits_file=BASE / "passwords" / "99_命中回灌.txt")
    if pdir.exists():
        v.load_path(pdir)
    if v.items:
        line(OK, f"已加载 {len(v.items)} 条密码  来源: {', '.join(v.sources)}")
    else:
        line(NO, f"空。把密码本放进 {pdir}（txt / csv / json 均可）")
    line(OK, f"命中缓存 {len(v.cache)} 条（cache/pwcache.json）")

    from core.pending import PendingQueue
    q = PendingQueue(BASE / "cache")
    due = q.paths_due(len(v.items), v.digest())
    if q.count():
        line(OK, f"待续试队列 {q.count()} 个包"
                 + (f"，其中 {len(due)} 个因密码本更新已可重试" if due else "，等密码本补充"))
    else:
        line(OK, "待续试队列为空")

    print("\n磁盘")
    for label, path in (("输出候选", Path("D:/unpack-tool")),
                        ("源盘 D:", Path("D:/")),
                        ("源盘 F:", Path("F:/"))):
        try:
            u = shutil.disk_usage(path)
            line(OK, f"{label:<8} 剩余 {u.free / 2**30:.1f} GB / 共 {u.total / 2**30:.1f} GB")
        except OSError:
            line(NO, f"{label:<8} 不可用")

    print("\n" + "=" * 56)
    print("  自检结束。双击「启动界面.bat」开始使用。" if engine_ok
          else "  请先补齐上面的缺失项。")
    print("=" * 56)
    return 0 if engine_ok else 1


if __name__ == "__main__":
    sys.exit(main())
