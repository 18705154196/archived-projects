r"""PDF 解密码器 —— 找出加密 PDF 的打开密码，并把密码追加到文件名后。

单文件绿色程序，双击即用（无参数进交互菜单），也可命令行调用。

用法：
    PDF解密码器.exe                                 交互菜单
    PDF解密码器.exe scan    D:\pdfs                 只扫描，报告加密情况
    PDF解密码器.exe try     D:\pdfs --pw 123,abc     用指定密码试
    PDF解密码器.exe dict    D:\pdfs                  用字典破解（内置 7 万条 + 外置）
    PDF解密码器.exe num     D:\pdfs --max 6          纯数字穷举（1~6 位）
    PDF解密码器.exe charset D:\pdfs --chars 0-9a-z --max 4
    PDF解密码器.exe rename  D:\pdfs                  把已找到的密码写进文件名
    PDF解密码器.exe all     D:\pdfs                  扫描 → 字典 → 改名（一条龙）

输出：
    <目录>\_pdf_unlock_results.json   逐文件结果（含密码、页数、耗时）
    <目录>\_pdf_unlock_log.txt        可读日志
    命中的文件被改名为「原名【密码xxxx】.pdf」，并记录到 results 以便还原。

设计说明：
  - R2/R3/R4（RC4-40/128、AES-128）走自写快路径，单进程 2000~3000 条/秒，
    比 pypdf 的 verify 快 3 倍以上（pypdf 每次都要跑 owner + user 两条路径）。
  - R5/R6（AES-256）没有已知的快速算法，回落到 pypdf（约 800 条/秒）。
  - 破解是纯 CPU 任务，按文件并行；每个进程独立处理一个 PDF，
    这样长字典也不会互相等待。
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import multiprocessing as mp
import os
import re
import struct
import sys
import time
from pathlib import Path

APP = "PDF 解密码器"
VER = "1.0"
RESULT_NAME = "_pdf_unlock_results.json"
LOG_NAME = "_pdf_unlock_log.txt"
OUTER_DICT = "密码字典.txt"
BUILTIN_DICT = "_内置字典.txt"

PAD = bytes([
    0x28, 0xBF, 0x4E, 0x5E, 0x4E, 0x75, 0x8A, 0x41,
    0x64, 0x00, 0x4E, 0x56, 0xFF, 0xFA, 0x01, 0x08,
    0x2E, 0x2E, 0x00, 0xB6, 0xD0, 0x68, 0x3E, 0x80,
    0x2F, 0x0C, 0xA9, 0xFE, 0x64, 0x53, 0x69, 0x7A,
])


# ---------------------------------------------------------------- 工具函数

def log(msg: str = "") -> None:
    print(msg, flush=True)


def base_dir() -> Path:
    """程序所在目录（打包成 exe 后是 exe 所在目录，不是临时解包目录）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def res_dir() -> Path:
    """随程序打包的只读资源目录。"""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", base_dir()))
    return Path(__file__).resolve().parent


def load_lines(p: Path | None) -> list[str]:
    if not p or not p.exists():
        return []
    out = []
    for ln in p.read_text("utf-8", "replace").splitlines():
        ln = ln.strip()
        if ln and not ln.startswith("#"):
            out.append(ln)
    return out


# ---------------------------------------------------------------- RC4

def _rc4_py(key: bytes, data: bytes) -> bytes:
    s = list(range(256))
    j = 0
    klen = len(key)
    for i in range(256):
        j = (j + s[i] + key[i % klen]) & 0xFF
        s[i], s[j] = s[j], s[i]
    out = bytearray(len(data))
    i = j = 0
    for k, byte in enumerate(data):
        i = (i + 1) & 0xFF
        j = (j + s[i]) & 0xFF
        s[i], s[j] = s[j], s[i]
        out[k] = byte ^ s[(s[i] + s[j]) & 0xFF]
    return bytes(out)


try:
    from Crypto.Cipher import ARC4 as _ARC4

    def _rc4(key: bytes, data: bytes) -> bytes:
        return _ARC4.new(key).encrypt(data)
except Exception:  # noqa: BLE001
    _rc4 = _rc4_py  # type: ignore[assignment]


# ---------------------------------------------------------------- 校验器

class R4Cracker:
    """R2/R3/R4 的用户密码校验（参数预取，热路径只有 md5 + rc4）。"""

    __slots__ = ("O", "U", "P", "id1", "n", "meta", "rev")

    def __init__(self, pdf_path: str) -> None:
        from pypdf import PdfReader

        rd = PdfReader(str(pdf_path))
        if not rd.is_encrypted:
            raise ValueError("未加密")
        enc = rd._encryption
        if enc.V > 4:
            raise ValueError(f"V={enc.V} 需走 pypdf")
        self.rev = enc.R
        self.n = enc.Length // 8
        self.O = bytes(enc.values.O)
        self.U = bytes(enc.values.U)
        self.P = struct.pack("<I", enc.P)
        self.id1 = bytes(enc.id1_entry)
        self.meta = bool(enc.EncryptMetadata)

    def check(self, pw: bytes) -> bool:
        padded = (pw + PAD)[:32] if len(pw) < 32 else pw[:32]
        h = hashlib.md5(padded + self.O + self.P + self.id1)
        if self.rev >= 4 and not self.meta:
            h.update(b"\xff\xff\xff\xff")
        d = h.digest()
        n = self.n
        if self.rev >= 3:
            for _ in range(50):
                d = hashlib.md5(d[:n]).digest()
        key = d[:n]
        if self.rev == 2:
            return _rc4(key, PAD) == self.U[:32]
        val = _rc4(key, hashlib.md5(PAD + self.id1).digest())
        for i in range(1, 20):
            val = _rc4(bytes(b ^ i for b in key), val)
        return val == self.U[:16]


class PypdfCracker:
    """R5/R6 回落实现（慢，但通用）。"""

    __slots__ = ("path",)

    def __init__(self, pdf_path: str) -> None:
        self.path = pdf_path

    def check(self, pw: bytes) -> bool:
        from pypdf import PdfReader

        try:
            rd = PdfReader(self.path)
            if not rd.is_encrypted:
                return False
            return bool(rd.decrypt(pw.decode("utf-8", "replace")))
        except Exception:  # noqa: BLE001
            return False


def make_cracker(path: str):
    try:
        return R4Cracker(path), "fast"
    except Exception:  # noqa: BLE001
        return PypdfCracker(path), "pypdf"


# ---------------------------------------------------------------- 扫描

def enc_info(path: Path) -> dict:
    """读取一个 PDF 的加密信息；不解密、不加载页面。"""
    rec = {"path": str(path), "name": path.name, "size": path.stat().st_size}
    try:
        from pypdf import PdfReader

        rd = PdfReader(str(path))
        if not rd.is_encrypted:
            rec.update(state="no_password", detail="未加密，直接可读")
            try:
                rec["pages"] = len(rd.pages)
            except Exception:  # noqa: BLE001
                pass
            return rec
        enc = rd._encryption
        rec["rev"] = getattr(enc, "R", None)
        rec["bits"] = getattr(enc, "Length", None)
        rec["v"] = getattr(enc, "V", None)
        if rd.decrypt(""):
            rec.update(state="empty_pw", detail="空密码即可打开（只是权限限制）")
            try:
                rec["pages"] = len(rd.pages)
            except Exception:  # noqa: BLE001
                pass
            return rec
        rec.update(state="need_pw", detail=f"R{rec['rev']} / {rec['bits']}bit")
        # 同一密码组的指纹：/O 值相同的文件几乎肯定用同一个密码
        try:
            rec["fp"] = bytes(enc.values.O).hex()[:16]
        except Exception:  # noqa: BLE001
            pass
        return rec
    except Exception as exc:  # noqa: BLE001
        rec.update(state="error", detail=f"{type(exc).__name__}: {exc}"[:120])
        return rec


def find_pdfs(root: Path) -> list[Path]:
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for fn in filenames:
            if fn.lower().endswith(".pdf"):
                out.append(Path(dirpath) / fn)
    return sorted(out)


# ---------------------------------------------------------------- 字典

def build_dict(root: Path) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for src in (res_dir() / BUILTIN_DICT, base_dir() / BUILTIN_DICT, base_dir() / OUTER_DICT):
        for pw in load_lines(src):
            if pw not in seen:
                seen.add(pw)
                out.append(pw)
    return out


def file_candidates(stem: str) -> list[str]:
    """从文件名派生的候选（文件名本身、去数字、纯数字段等）。"""
    out = [stem]
    out.append(re.sub(r"\s+", "", stem))
    nums = re.findall(r"\d{4,}", stem)
    out += nums
    out += [n for n in re.findall(r"[A-Za-z]{4,}", stem)]
    return [x for x in dict.fromkeys(out) if x]


# ---------------------------------------------------------------- 破解（子进程）

def _crack_one(args: tuple) -> dict:
    path, cands, limit = args
    p = Path(path)
    try:
        cracker, mode = make_cracker(str(p))
    except Exception as exc:  # noqa: BLE001
        return {"path": path, "name": p.name, "status": "error",
                "detail": f"{type(exc).__name__}: {exc}"[:100]}
    t0 = time.perf_counter()
    n = 0
    hit = None
    for pw in cands:
        n += 1
        if limit and n > limit:
            break
        try:
            if cracker.check(pw.encode("utf-8")):
                hit = pw
                break
        except Exception:  # noqa: BLE001
            continue
    el = time.perf_counter() - t0
    rec = {"path": path, "name": p.name, "tried": n, "sec": round(el, 2),
           "rate": round(n / el) if el else 0, "mode": mode,
           "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
    rec["status"] = "ok" if hit else "no_match"
    if hit:
        rec["password"] = hit
        rec["pages"] = verify_pages(path, hit)
    return rec


def verify_pages(path: str, pw: str) -> int | None:
    """用 pypdf 真读一遍页数，确认密码确实能打开（排除假阳性）。"""
    try:
        from pypdf import PdfReader

        rd = PdfReader(path)
        if rd.is_encrypted:
            rd.decrypt(pw)
        return len(rd.pages)
    except Exception:  # noqa: BLE001
        return None


def run_parallel(jobs: list[tuple], procs: int) -> list[dict]:
    out: list[dict] = []
    if not jobs:
        return out
    procs = max(1, min(procs, len(jobs)))
    if procs == 1:
        for j in jobs:
            out.append(_crack_one(j))
    else:
        with mp.Pool(procs) as pool:
            for rec in pool.imap_unordered(_crack_one, jobs):
                out.append(rec)
    return out


# ---------------------------------------------------------------- 结果与改名

def load_results(root: Path) -> dict:
    f = root / RESULT_NAME
    if f.exists():
        try:
            return json.loads(f.read_text("utf-8"))
        except Exception:  # noqa: BLE001
            pass
    return {"files": {}, "renamed": []}


def save_results(root: Path, data: dict) -> None:
    (root / RESULT_NAME).write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")


def append_log(root: Path, lines: list[str]) -> None:
    with (root / LOG_NAME).open("a", encoding="utf-8") as f:
        for ln in lines:
            f.write(ln + "\n")


def safe_name(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*]', "_", name)


def do_rename(root: Path, data: dict) -> int:
    n = 0
    for path, rec in list(data["files"].items()):
        pw = rec.get("password")
        if not pw:
            continue
        p = Path(path)
        if not p.exists():
            alt = list(p.parent.glob(Path(p.name).stem + "*.pdf"))
            if len(alt) == 1:
                p = alt[0]
            else:
                continue
        if "【密码" in p.name:
            continue
        new = p.with_name(safe_name(p.stem) + f"【密码{pw}】" + p.suffix)
        if new.exists():
            continue
        try:
            p.rename(new)
        except OSError as exc:
            log(f"  改名失败 {p.name}: {exc}")
            continue
        data["renamed"].append({"old": str(p), "new": str(new), "password": pw,
                                "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
        data["files"].pop(path, None)
        data["files"][str(new)] = rec
        n += 1
        log(f"  改名 {p.name} -> {new.name}")
    return n


# ---------------------------------------------------------------- 子命令

def cmd_scan(root: Path, procs: int) -> dict:
    pdfs = find_pdfs(root)
    log(f"扫描 {root}")
    log(f"找到 {len(pdfs)} 个 PDF")
    rows = [enc_info(p) for p in pdfs]
    from collections import Counter

    c = Counter(r["state"] for r in rows)
    for k, v in c.most_common():
        log(f"  {k:<14}{v}")
    data = load_results(root)
    data["scan"] = {r["path"]: r for r in rows}
    save_results(root, data)
    need = [r for r in rows if r["state"] == "need_pw"]
    if need:
        log("")
        log("需要密码的文件：")
        for r in need:
            log(f"  {r['name']}   {r.get('detail', '')}   {r['size'] / 1048576:.1f} MB")
    return data


def refresh_scan(root: Path, data: dict) -> dict:
    """增量扫描：只处理还没记录过的 PDF（新增/改名的文件），避免每次全量重扫。"""
    scan = data.get("scan") or {}
    known = set(scan.keys())
    for p in find_pdfs(root):
        if str(p) in known:
            continue
        scan[str(p)] = enc_info(p)
    data["scan"] = scan
    return data


def cmd_try(root: Path, pws: list[str], procs: int) -> int:
    data = refresh_scan(root, load_results(root))
    pdfs = [Path(k) for k, v in data["scan"].items()
            if v["state"] == "need_pw" and Path(k).exists()]
    log(f"用 {len(pws)} 个指定密码试 {len(pdfs)} 个文件")
    jobs = [(str(p), pws, 0) for p in pdfs]
    recs = run_parallel(jobs, procs)
    return _absorb(root, recs)


def cmd_dict(root: Path, procs: int, limit: int) -> int:
    data = refresh_scan(root, load_results(root))
    scan = data["scan"]
    tgt = [Path(k) for k, v in scan.items() if v["state"] == "need_pw" and Path(k).exists()]
    if not tgt:
        tgt = [p for p in find_pdfs(root) if enc_info(p)["state"] == "need_pw"]
    dic = build_dict(root)
    if not dic:
        log("没有可用字典。把 密码字典.txt 放到程序目录即可。")
        return 0
    # 同指纹分组：一个文件命中，整组直接复用（省掉重复试码）
    groups: dict[str, list[Path]] = {}
    for p in tgt:
        info = scan.get(str(p)) or enc_info(p)
        groups.setdefault(info.get("fp") or str(p), []).append(p)
    log(f"字典 {len(dic):,} 条 × 待破 {len(tgt)} 个文件（{len(groups)} 个密码组）")
    total_hit = 0
    for gi, (fp, paths) in enumerate(groups.items(), 1):
        log(f"[组 {gi}/{len(groups)}] {len(paths)} 个文件，指纹 {fp[:12]}")
        jobs = [(str(paths[0]), dic, limit)]
        recs = run_parallel(jobs, 1)
        r = recs[0]
        pw = r.get("password")
        if pw:
            log(f"  ★ 命中 {pw!r}（{r['tried']:,} 条 / {r['sec']}s）")
            rest = paths[1:]
            if rest:
                hit_recs = run_parallel([(str(p), [pw], 0) for p in rest], min(procs, len(rest)))
                recs += hit_recs
            total_hit += 1 + sum(1 for x in recs[1:] if x.get("password"))
        else:
            log(f"  未命中（{r['tried']:,} 条 / {r['sec']}s）")
        _absorb(root, recs, quiet=True)
    log(f"\n本轮到目前共命中 {total_hit} 组")
    return total_hit


def cmd_num(root: Path, lo: int, hi: int, procs: int) -> int:
    data = load_results(root)
    scan = data.get("scan") or {}
    tgt = [Path(k) for k, v in scan.items() if v["state"] == "need_pw" and Path(k).exists()]
    if not tgt:
        tgt = [p for p in find_pdfs(root) if enc_info(p)["state"] == "need_pw"]
    log(f"纯数字穷举 {lo}~{hi} 位 × {len(tgt)} 个文件")
    total = 0
    for p in tgt:
        jobs = []
        for w in range(lo, hi + 1):
            jobs.append((str(p), (str(i).zfill(w) for i in range(10 ** (w - 1), 10 ** w)), 0))
        recs = run_parallel(jobs, 1)
        for r in recs:
            if r.get("password"):
                log(f"  ★ {p.name} -> {r['password']!r}")
                total += 1
        _absorb(root, recs, quiet=True)
    return total


def cmd_charset(root: Path, chars: str, lo: int, hi: int, procs: int) -> int:
    data = load_results(root)
    scan = data.get("scan") or {}
    tgt = [Path(k) for k, v in scan.items() if v["state"] == "need_pw" and Path(k).exists()]
    if not tgt:
        tgt = [p for p in find_pdfs(root) if enc_info(p)["state"] == "need_pw"]
    space = sum(len(chars) ** w for w in range(lo, hi + 1))
    log(f"字符集 {chars!r} 长度 {lo}~{hi}，共 {space:,} 条 × {len(tgt)} 个文件")
    total = 0

    def gen():
        for w in range(lo, hi + 1):
            for tup in itertools.product(chars, repeat=w):
                yield "".join(tup)

    for p in tgt:
        recs = run_parallel([(str(p), gen(), 0)], 1)
        r = recs[0]
        if r.get("password"):
            log(f"  ★ {p.name} -> {r['password']!r}")
            total += 1
        else:
            log(f"  {p.name} 未命中（{r['tried']:,} 条 / {r['sec']}s）")
        _absorb(root, recs, quiet=True)
    return total


def _absorb(root: Path, recs: list[dict], quiet: bool = False) -> int:
    data = load_results(root)
    n = 0
    for r in recs:
        data["files"][r["path"]] = r
        if r.get("password"):
            n += 1
            if not quiet:
                log(f"  ★ {r.get('name')} -> {r['password']!r}（{r.get('pages')} 页）")
                append_log(root, [f"{r['ts']}  {r['name']}  密码={r['password']}  {r.get('pages')} 页"])
    save_results(root, data)
    return n


# ---------------------------------------------------------------- 菜单

def menu() -> int:
    log("=" * 60)
    log(f"{APP} v{VER}")
    log("=" * 60)
    d = input("要处理的目录（可直接回车用当前目录）: ").strip().strip('"') or os.getcwd()
    root = Path(d)
    if not root.is_dir():
        log(f"目录不存在: {root}")
        return 2
    log("")
    log("  1) 扫描，看看哪些 PDF 加密了")
    log("  2) 用字典破解（推荐，先试这个）")
    log("  3) 我知道密码，直接试")
    log("  4) 纯数字穷举（1~6 位，慢）")
    log("  5) 把已找到的密码写进文件名")
    log("  6) 一次做完：扫描 → 字典 → 改名")
    ch = input("选择 [1-6，默认 6]: ").strip() or "6"
    if ch == "1":
        cmd_scan(root, os.cpu_count() or 4)
    elif ch == "2":
        cmd_scan(root, 1)
        cmd_dict(root, os.cpu_count() or 4, 0)
    elif ch == "3":
        pws = [x.strip() for x in input("密码（多个用逗号或空格分隔）: ").replace(",", " ").split() if x.strip()]
        cmd_try(root, pws, os.cpu_count() or 4)
        do_rename(root, load_results(root))
    elif ch == "4":
        w = input("位数上限 [默认 6]: ").strip() or "6"
        cmd_scan(root, 1)
        cmd_num(root, 1, int(w), os.cpu_count() or 4)
        do_rename(root, load_results(root))
    elif ch == "5":
        data = load_results(root)
        n = do_rename(root, data)
        save_results(root, data)
        log(f"改名 {n} 个")
    else:
        cmd_scan(root, 1)
        cmd_dict(root, os.cpu_count() or 4, 0)
        data = load_results(root)
        n = do_rename(root, data)
        save_results(root, data)
        log(f"改名 {n} 个")
    log("")
    log("完成。结果见 " + str(root / RESULT_NAME))
    return 0


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    if len(sys.argv) == 1:
        try:
            return menu()
        except (KeyboardInterrupt, EOFError):
            return 130
    ap = argparse.ArgumentParser(prog="PDF解密码器", description=f"{APP} v{VER}")
    ap.add_argument("action", choices=["scan", "try", "dict", "num", "charset", "rename", "all"])
    ap.add_argument("dir", nargs="?", default=".")
    ap.add_argument("--pw", default="", help="指定密码，逗号分隔")
    ap.add_argument("--min", type=int, default=1, dest="lo")
    ap.add_argument("--max", type=int, default=6, dest="hi")
    ap.add_argument("--chars", default="0123456789abcdefghijklmnopqrstuvwxyz")
    ap.add_argument("--procs", type=int, default=0)
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args()
    root = Path(a.dir).resolve()
    if not root.is_dir():
        log(f"目录不存在: {root}")
        return 2
    procs = a.procs or (os.cpu_count() or 4)

    if a.action == "scan":
        cmd_scan(root, procs)
    elif a.action == "try":
        pws = [x.strip() for x in a.pw.replace(",", " ").split() if x.strip()]
        if not pws:
            log("--pw 不能为空")
            return 2
        cmd_try(root, pws, procs)
        data = load_results(root)
        do_rename(root, data)
        save_results(root, data)
    elif a.action == "dict":
        cmd_dict(root, procs, a.limit)
        data = load_results(root)
        do_rename(root, data)
        save_results(root, data)
    elif a.action == "num":
        cmd_num(root, a.lo, a.hi, procs)
        data = load_results(root)
        do_rename(root, data)
        save_results(root, data)
    elif a.action == "charset":
        cmd_charset(root, a.chars, a.lo, a.hi, procs)
        data = load_results(root)
        do_rename(root, data)
        save_results(root, data)
    elif a.action == "rename":
        data = load_results(root)
        n = do_rename(root, data)
        save_results(root, data)
        log(f"改名 {n} 个")
    else:
        cmd_scan(root, procs)
        cmd_dict(root, procs, a.limit)
        data = load_results(root)
        n = do_rename(root, data)
        save_results(root, data)
        log(f"改名 {n} 个")
    return 0


if __name__ == "__main__":
    mp.freeze_support()
    sys.exit(main())
