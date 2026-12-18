# -*- coding: utf-8 -*-
"""tools/restore_audio.py —— 批量还原音乐缓存壳（v2.11，可独立跑）。

用法::

    python tools/restore_audio.py <输入目录> [输出目录]

不传输出目录就在原地把 ``.uc!`` 换成还原后的 ``.m4a/.mp3``（**原文件保留**，
不删不改），方便先看一眼解出来对不对。酷狗/QQ 音乐的加密壳只统计不处理。
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from core import audiocache  # noqa: E402


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 2
    src_dir = os.path.abspath(argv[1])
    out_dir = os.path.abspath(argv[2]) if len(argv) > 2 else ""
    ok = enc = skip = 0
    for root, _dirs, files in os.walk(src_dir):
        for fn in files:
            if not audiocache.is_cache(fn):
                continue
            src = os.path.join(root, fn)
            target_dir = out_dir or root
            res = audiocache.restore(src, target_dir)
            if res.ok:
                ok += 1
                print(f"OK   {fn} → {os.path.basename(res.path)}")
            elif res.errcode == "E_AUDIO_ENC":
                enc += 1
                print(f"ENC  {fn}  ({res.reason})")
            else:
                skip += 1
                print(f"SKIP {fn}  ({res.reason})")
    print(f"\n还原 {ok} 个 / 加密待解 {enc} 个 / 跳过 {skip} 个")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))