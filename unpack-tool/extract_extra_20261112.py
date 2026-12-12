r"""补解压「被改过扩展名」的包（QQ 防屏蔽改名、伪装成其它格式）。

按文件头识别，不靠扩展名。只读源包、只写唯一输出目录 _unpacked_20261112。
无密码的直接解；加密/损坏的记入 cache/extra_pending_20261112.json 交给 T1。
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

BASE = Path(__file__).resolve().parent
S7 = str((BASE / "bin" / "7z" / "7z.exe").resolve())
SRC = Path(r"D:\Documents\Tencent Files\753151208\FileRecv")
OUT = SRC / "_unpacked_20261112"
LOG = BASE / "logs" / "extra_20261112.jsonl"
PENDING = BASE / "cache" / "extra_pending_20261112.json"
NO_WINDOW = 0x08000000
MAGIC = (b"PK\x03\x04", b"Rar!\x1a\x07", b"7z\xbc\xaf\x27\x1c", b"\x04\x22\x4d\x18")
DISGUISED = {".zi删p掉", ".zip欧拉", ".tk", ".z968", ".ra", ".rar删除", ".tar删除",
             ".apk", ".tmp", ".lz4", ".002", ".001", ".003", ".z", ".7z删除"}
# 明确不解压：文档/图片/视频/QQ 改名的 APK 安装包
KEEP = {".epub", ".docx", ".pptx", ".xlsx", ".pdf", ".txt", ".jpg", ".png",
        ".gif", ".mp4", ".exe", ".db", ".json", ".1", ".keys", ".url", ".mov",
        ".doc", ".xls", ".ppt", ".ini", ".log"}
ENC = ("wrong password", "encrypted archive", "password is incorrect")


def safe(name: str) -> str:
    return "".join("_" if c in '<>:"/\\|?*' else c for c in name).strip(" .")


def stem_clean(p: Path) -> str:
    s = p.name
    for _ in range(4):
        stem, ext = os.path.splitext(s)
        if ext.lower() in DISGUISED or ext.lower() in (".zip", ".rar", ".7z", ".tar", ".lz4"):
            s = stem
        else:
            break
    return safe(s)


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


def has_files(od: Path) -> bool:
    return od.is_dir() and any(f.is_file() and f.stat().st_size > 0 for f in od.rglob("*"))


def candidates() -> list[Path]:
    out = []
    for p in SRC.rglob("*"):
        if not p.is_file() or OUT in p.parents:
            continue
        ext = p.suffix.lower()
        if ext in (".7z", ".rar", ".zip") or ext in KEEP:
            continue
        try:
            h = p.open("rb").read(8)
        except OSError:
            continue
        if ext in DISGUISED or h.startswith(MAGIC):
            out.append(p)
    return sorted(out, key=lambda x: x.stat().st_size)


def process(p: Path) -> dict:
    od = OUT / stem_clean(p)
    if has_files(od):
        return {"name": p.name, "status": "skipped", "detail": "已有成果"}
    t = time.time()
    od.mkdir(parents=True, exist_ok=True)
    # 必须带一个占位 -p：加密包若不给密码，7z 会去读控制台要密码，
    # 而 stdin=DEVNULL 会让它报 "Break signaled"，看似坏包实为加密包。
    rc, txt = run7z(["x", "-y", "-sccUTF-8", "-bd", "-p_____",
                     "-o" + str(od), str(p)], 600)
    if rc == 0 and has_files(od):
        n = sum(1 for f in od.rglob("*") if f.is_file())
        return {"name": p.name, "status": "ok", "files": n,
                "sec": round(time.time() - t, 1), "dir": od.name}
    low = txt.lower()
    if any(k in low for k in ENC):
        return {"name": p.name, "status": "encrypted", "detail": "需密码，交 T1"}
    return {"name": p.name, "status": "unsupported",
            "detail": (txt.strip().splitlines() or [""])[-1][:110]}


def main() -> None:
    cs = candidates()
    print(f"改扩展名/伪装包 {len(cs)} 个", flush=True)
    rows = []
    with ThreadPoolExecutor(max_workers=3) as ex:
        futs = {ex.submit(process, p): p for p in cs}
        for fut in as_completed(futs):
            try:
                r = fut.result()
            except Exception as e:
                r = {"name": futs[fut].name, "status": "error",
                     "detail": f"{type(e).__name__}: {e}"[:110]}
            rows.append(r)
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
            print(f"[{time.strftime('%H:%M:%S')}] {r['status']:<12} "
                  f"{r['name'][:50]:<50} {r.get('detail', r.get('files',''))}", flush=True)
    from collections import Counter
    print("\n=== 补解压汇总 ===", dict(Counter(r["status"] for r in rows)), flush=True)
    pend = [r["name"] for r in rows if r["status"] in ("encrypted", "unsupported")]
    PENDING.write_text(json.dumps(pend, ensure_ascii=False, indent=2), encoding="utf-8")
    print("待 T1/人工处理:", len(pend), flush=True)


if __name__ == "__main__":
    main()
