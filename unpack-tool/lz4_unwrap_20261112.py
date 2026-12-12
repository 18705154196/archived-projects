r"""把 .7z.lz4（LZ4 frame 容器包着 7z）剥出内层 7z。

标准库实现，不依赖 lz4 模块。支持：skippable frame、多 frame 串联、
stored block（raw）与 compressed block（LZ4 block 解码）、content checksum。
用法： python lz4_unwrap_20261112.py [stat|unwrap]
"""
from __future__ import annotations

import struct
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
NAME = "【ONS】【精翻】第一部：初音未来-将所有歌献于未来的你／未来のキミと、すべての歌に【解压码：云泥之别】.7z.lz4"
DST = BASE / "cache" / "ons_unwrap_20261112.7z"
FRAME_MAGIC = b"\x04\x22\x4d\x18"


def lz4_block(src: bytes, out: bytearray) -> None:
    """解压一个 LZ4 block（独立块，不跨块引用）。"""
    i, n = 0, len(src)
    while i < n:
        token = src[i]
        i += 1
        lit = token >> 4
        if lit == 15:
            while True:
                b = src[i]
                i += 1
                lit += b
                if b != 255:
                    break
        if lit:
            out.extend(src[i:i + lit])
            i += lit
        if i >= n:
            break
        off = src[i] | (src[i + 1] << 8)
        i += 2
        if off == 0 or off > len(out):
            raise ValueError(f"非法 LZ4 偏移 {off} / 已输出 {len(out)}")
        ml = token & 15
        if ml == 15:
            while True:
                b = src[i]
                i += 1
                ml += b
                if b != 255:
                    break
        ml += 4
        start = len(out) - off
        if start + ml <= len(out):
            out.extend(out[start:start + ml])
        else:  # 重叠匹配，逐字节追加
            for j in range(ml):
                out.append(out[start + j])


def parse(data: bytes, write: bool) -> tuple[bytes | None, dict]:
    out = bytearray()
    pos = 0
    frames = blocks = raw_blocks = comp_blocks = 0
    sizes: list[int] = []
    while pos < len(data):
        if pos + 4 > len(data):
            break
        magic = struct.unpack_from("<I", data, pos)[0]
        if 0x184D2A50 <= magic <= 0x184D2A5F:  # skippable frame
            sz = struct.unpack_from("<I", data, pos + 4)[0]
            pos += 8 + sz
            continue
        if data[pos:pos + 4] != FRAME_MAGIC:
            # 帧间可能有对齐/填充，尝试找下一个 magic
            j = data.find(FRAME_MAGIC, pos)
            k = data.find(b"\x50\x2a\x4d\x18", pos)
            nxt = min(x for x in (j, k) if x >= 0) if (j >= 0 or k >= 0) else -1
            if nxt < 0:
                break
            pos = nxt
            continue
        frames += 1
        p = pos + 4
        flg = data[p]
        bd = data[p + 1]
        p += 2
        version = flg >> 6
        if version != 1:
            raise ValueError(f"未知 LZ4 版本 {version}")
        block_checksum = bool(flg & 0x10)
        content_size_flag = bool(flg & 0x08)
        content_checksum = bool(flg & 0x04)
        dict_id = bool(flg & 0x01)
        if dict_id:
            p += 1
        if content_size_flag:
            p += 8
        p += 1  # header checksum
        while True:
            if p + 4 > len(data):
                raise ValueError("块头被截断")
            bh = struct.unpack_from("<I", data, p)[0]
            p += 4
            if bh == 0:  # end mark
                break
            size = bh & 0x7FFFFFFF
            raw = bool(bh & 0x80000000)
            if p + size > len(data):
                raise ValueError(f"块数据被截断 pos={p} size={size} len={len(data)}")
            chunk = data[p:p + size]
            p += size
            if raw:
                out.extend(chunk)
                raw_blocks += 1
            else:
                lz4_block(chunk, out)
                comp_blocks += 1
            blocks += 1
            if len(sizes) < 8:
                sizes.append(size)
            if block_checksum:
                p += 4
        if content_checksum:
            p += 4
        pos = p
    stat = {"frames": frames, "blocks": blocks, "raw": raw_blocks,
            "compressed": comp_blocks, "output": len(out), "first_sizes": sizes,
            "source": len(data), "tail": len(data) - pos}
    if write:
        DST.write_bytes(out)
    return (bytes(out) if not write else None), stat


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "stat"
    p = SRC / NAME
    if not p.exists():
        print("源文件不存在:", p)
        return
    data = p.read_bytes()
    _, st = parse(data, write=(mode == "unwrap"))
    print("结构:", st)
    print("内层开头 16 字节:", (DST.read_bytes()[:16].hex(" ") if mode == "unwrap" else ""))
    if mode == "unwrap":
        print("已写出:", DST, DST.stat().st_size)


if __name__ == "__main__":
    main()
