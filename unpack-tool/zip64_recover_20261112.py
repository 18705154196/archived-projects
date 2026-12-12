r"""恢复「Zip64 磁盘号被伪造」的两个 .zi删p掉 包。

原理：EOCD / Zip64 EOCD 的「本磁盘号」被写成非 0，7-Zip 与 Python 都按
「跨盘分卷」拒绝打开。在内存里把三处磁盘号归零即可正常读目录。
ZipCrypto 加密的密码校验在 Python 进程内完成，无需每条起一次 7z。

命中密码后写出一份「已修补磁盘号」的临时 .zip，交给 7-Zip 原生解压，
再删除临时副本，不产生重复解压份。
"""
from __future__ import annotations

import io
import json
import os
import struct
import subprocess
import time
import zipfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
S7 = str((BASE / "bin" / "7z" / "7z.exe").resolve())
SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
OUT = SRC / "_unpacked_20261112"
LOG = BASE / "logs" / "zip64_20261112.jsonl"
NO_WINDOW = 0x08000000
NAMES = ["【洛pc】妖狐的深夜直播.zi删p掉",
         "【洛pc】甜蜜夏日～Perfect Edition ~  V1.0.zi删p掉"]


def safe(name: str) -> str:
    return "".join("_" if c in '<>:"/\\|?*' else c for c in name).strip(" .")


def stem_clean(name: str) -> str:
    s = name
    dis = {".zi删p掉", ".zip欧拉", ".tk", ".z968", ".ra", ".rar删除",
           ".tar删除", ".apk", ".tmp", ".lz4"}
    for _ in range(4):
        stem, ext = os.path.splitext(s)
        if ext.lower() in dis or ext.lower() in (".zip", ".rar", ".7z", ".tar"):
            s = stem
        else:
            break
    return safe(s)


def patch_disks(data: bytearray) -> None:
    i = data.rfind(b"PK\x05\x06")
    struct.pack_into("<HH", data, i + 4, 0, 0)          # 经典 EOCD 磁盘号
    j = data.rfind(b"PK\x06\x06")
    if j >= 0:
        struct.pack_into("<II", data, j + 16, 0, 0)     # Zip64 EOCD 磁盘号
    k = data.rfind(b"PK\x06\x07")
    if k >= 0:
        struct.pack_into("<I", data, k + 4, 0)          # locator 磁盘号
        struct.pack_into("<I", data, k + 16, 1)         # 总磁盘数


def all_candidates() -> list[str]:
    files = ["passwords/00_文件名线索.txt",
             "passwords/高命中密码本_20261112.txt",
             "dict_tiers/文件名派生_20261112.txt",
             "dict_tiers/定向变体_站点域名.txt",
             "dict_tiers/xlsx全表_纯增量.txt",
             "dict_tiers/大字典_合并去重.txt"]
    out: list[str] = []
    seen: set[str] = set()
    for f in files:
        p = BASE / f
        if not p.exists():
            continue
        for l in p.read_text("utf-8", "replace").splitlines():
            s = l.strip()
            if s and not s.startswith("#") and s not in seen:
                seen.add(s)
                out.append(s)
    return out


def find_password(z: zipfile.ZipFile, cands: list[str]) -> str | None:
    # 挑一个最小的加密文件做 12 字节解密头校验
    enc = [i for i in z.infolist() if i.flag_bits & 1 and i.file_size > 0]
    if not enc:
        return None
    t = min(enc, key=lambda x: x.compress_size)
    print(f"  测试条目: {t.filename[:60]} (压缩包内 {t.compress_size} 字节)", flush=True)
    for pw in cands:
        try:
            with z.open(t, pwd=pw.encode("utf-8")) as f:
                f.read(1)
            return pw
        except (RuntimeError, zipfile.BadZipFile, NotImplementedError, OSError):
            continue
    return None


def run7z(args: list[str], timeout: float) -> tuple[int, str]:
    try:
        r = subprocess.run([S7] + args, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           creationflags=NO_WINDOW, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return 124, "TIMEOUT"
    except OSError as e:
        return 1, f"OSERROR {e}"


def rec(r: dict) -> None:
    r["ts"] = time.strftime("%H:%M:%S")
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"[{r['ts']}] {r.get('status')} {r.get('name','')[:40]} "
          f"{r.get('password','') or r.get('detail','')}", flush=True)


def main() -> None:
    cands = all_candidates()
    print(f"候选合计 {len(cands)} 条（进程内校验，不起 7z）", flush=True)
    for name in NAMES:
        p = SRC / name
        od = OUT / stem_clean(name)
        if od.is_dir() and any(f.is_file() and f.stat().st_size > 0 for f in od.rglob("*")):
            rec({"name": name, "status": "skipped", "detail": "已有成果"})
            continue
        data = bytearray(p.read_bytes())
        patch_disks(data)
        t = time.time()
        try:
            z = zipfile.ZipFile(io.BytesIO(bytes(data)))
            infos = z.infolist()
        except Exception as e:
            rec({"name": name, "status": "error",
                 "detail": f"{type(e).__name__}: {e}"[:120]})
            continue
        print(f"\n{name[:44]}: {len(infos)} 条目 / "
              f"{sum(i.file_size for i in infos)/2**30:.1f} GiB 展开体积", flush=True)
        pw = find_password(z, cands)
        z.close()
        if not pw:
            rec({"name": name, "status": "nomatch", "tried": len(cands),
                 "sec": round(time.time() - t, 1)})
            continue
        rec({"name": name, "status": "password_found", "password": pw,
             "tried": cands.index(pw) + 1, "sec": round(time.time() - t, 1)})
        # 写修补副本 → 7-Zip 原生解压 → 删副本
        tmp = BASE / "cache" / (stem_clean(name)[:40] + "__patched.zip")
        tmp.write_bytes(bytes(data))
        od.mkdir(parents=True, exist_ok=True)
        rc, txt = run7z(["x", "-y", "-sccUTF-8", "-bd", "-p" + pw,
                         "-o" + str(od), str(tmp)], 1800)
        nfiles = sum(1 for f in od.rglob("*") if f.is_file())
        os.remove(tmp)
        if rc == 0 and nfiles:
            rec({"name": name, "status": "ok", "password": pw, "files": nfiles})
        else:
            rec({"name": name, "status": "error", "password": pw,
                 "detail": (txt.strip().splitlines() or [""])[-1][:120]})


if __name__ == "__main__":
    main()
