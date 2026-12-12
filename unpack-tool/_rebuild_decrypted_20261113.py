r"""把「加密的 epub / Office 容器」重建成可直接打开的解密文件。

背景：这批 epub/pptx/xlsx/docx 本身是 ZIP 容器，密码命中后 7z 能把内容解出来，
但解出来是一堆 XHTML/XML，不能直接阅读。这里按原格式重新打包：
  - epub：`mimetype` 必须是第一个条目且不压缩（EPUB 规范硬要求）
  - Office：普通 deflate 打包即可
产出 `原名【密码xxx】.原后缀` 放回源目录，随后清掉中间解压目录（只清本脚本自己刚建的那批）。
"""
from __future__ import annotations

import json
import os
import re
import sys
import zipfile
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
from core.delutil import rmtree  # noqa: E402

SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
OUT = SRC / "_unpacked_20261112"
HITS = BASE / "logs/probe_hits_20261113.json"
DIS = {".zip", ".rar", ".7z", ".tar", ".lz4", ".zi删p掉", ".zip欧拉", ".tk", ".z968",
       ".ra", ".rar删除", ".tar删除", ".apk", ".tmp", ".002", ".001", ".003", ".z", ".1"}
OFFICE = {".docx", ".xlsx", ".pptx"}


def safe(n: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", n).strip(" .")[:110]


def stem_of(name: str) -> str:
    s = name
    for _ in range(4):
        st, ex = os.path.splitext(s)
        if ex.lower() in DIS:
            s = st
        else:
            break
    return safe(s)


def build(work: Path, dest: Path) -> tuple[bool, str]:
    ext = dest.suffix.lower()
    files: list[Path] = []
    for r, _, fs in os.walk(work):
        for f in fs:
            files.append(Path(r) / f)
    if not files:
        return False, "目录为空"
    order = sorted(files, key=lambda p: (p.relative_to(work).as_posix() != "mimetype",))
    try:
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for p in order:
                arc = p.relative_to(work).as_posix()
                if ext == ".epub" and arc == "mimetype":
                    z.write(p, arc, compress_type=zipfile.ZIP_STORED)
                else:
                    z.write(p, arc)
    except OSError as exc:
        return False, f"写入失败 {exc}"
    with zipfile.ZipFile(dest) as z:
        if z.testzip() is not None:
            return False, "重打包校验失败"
        names = z.namelist()
    if ext == ".epub":
        with zipfile.ZipFile(dest) as z:
            info = z.getinfo("mimetype")
            if info.compress_type != zipfile.ZIP_STORED or names[0] != "mimetype":
                return False, "epub mimetype 位置/压缩方式不合格"
            if z.read("mimetype").strip() != b"application/epub+zip":
                return False, "epub mimetype 内容不合格"
    return True, f"{len(names)} 条目"


def main() -> int:
    hits = json.loads(HITS.read_text("utf-8"))
    ok, skip, bad = [], [], []
    for h in hits:
        name, pw = h["name"], h["password"]
        src_file = SRC / name
        # 这批容器没有可去的后缀，目录名就是完整文件名（个别字符会被 safe() 替换）
        work = OUT / name
        if not work.is_dir():
            work = OUT / safe(name)
        ext = Path(name).suffix.lower()
        if not work.is_dir():
            skip.append((name, "中间目录不存在"))
            continue
        dest = SRC / f"{stem_of(name)}【密码{pw}】{ext}"
        if dest.exists():
            skip.append((name, "目标已存在"))
        else:
            good, detail = build(work, dest)
            if not good:
                bad.append((name, detail))
                print(f"× {name}: {detail}", flush=True)
                continue
            mb = dest.stat().st_size / 1048576
            ok.append({"name": name, "password": pw, "dest": dest.name,
                       "size": dest.stat().st_size, "detail": detail})
            print(f"✓ {dest.name}  {mb:.1f} MB  ({detail})", flush=True)
        # 重建成功（或目标已存在）后清中间目录
        size = sum(f.stat().st_size for f in work.rglob("*") if f.is_file())
        n = sum(1 for f in work.rglob("*") if f.is_file())
        if rmtree(str(work)):
            print(f"    清掉中间目录 {work.name}（{n} 文件 {size/1048576:.1f} MB）", flush=True)
    Path("logs/rebuild_decrypted_20261113.json").write_text(
        json.dumps({"ok": ok, "skip": skip, "bad": bad}, ensure_ascii=False, indent=1), "utf-8")
    print(f"\n重建 {len(ok)} 个，跳过 {len(skip)}，失败 {len(bad)}", flush=True)
    return 0 if not bad else 1


if __name__ == "__main__":
    raise SystemExit(main())
