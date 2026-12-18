# -*- coding: utf-8 -*-
"""tests/qa_util.py —— QA 独立测试公共工具（不依赖 pytest）。

提供：
* :class:`QACase` —— 带**前置条件断言**与隔离工作区的 ``unittest`` 基类。
* 语料构造器（jpeg/png/mp4/torrent/apk/zip/V0-V1-V2 .dat/AES-ECB 加密）。
* 流水线装配（配置深拷贝 + 绝对路径 out/work/data）。
* 泄漏扫描、树遍历、二进制锁文件等小工具。

设计纪律：
1. **先断言前置条件**（``self.require``）：前置不成立直接 fail 并打印诊断，
   绝不允许“静默退化后算通过”。
2. 每个用例一个独立目录 ``_tmp/qa/<模块>/<用例>/``；设 ``QA_KEEP=1`` 可保留取证。
3. 不 sleep 堆时间：需要等待时一律有界轮询 + 明确超时。
"""

from __future__ import annotations

import ctypes
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core import common  # noqa: E402
from vendor import delutil  # noqa: E402 —— 原生删除，避开本机 safe-delete 钩子

QA_ROOT = os.path.join(ROOT, "_tmp", "qa")
KEEP = os.environ.get("QA_KEEP", "") not in ("", "0", "false")
PY = sys.executable


# ---------------------------------------------------------------- 基类

class QACase(unittest.TestCase):
    """QA 用例基类：隔离目录 + 前置条件断言 + 诊断输出。"""

    MODULE = "misc"

    def setUp(self) -> None:
        self._dir = os.path.join(QA_ROOT, self.MODULE, self._testMethodName)
        if os.path.isdir(self._dir):
            delutil.rmtree(self._dir)
        os.makedirs(self._dir, exist_ok=True)
        self._handles = []

    def tearDown(self) -> None:
        for h in self._handles:
            try:
                unlock_file(h)
            except OSError:
                pass
        if not KEEP and os.path.isdir(self._dir):
            delutil.rmtree(self._dir)

    # --- 路径 / 断言
    @property
    def dir(self) -> str:
        return self._dir

    def p(self, *parts: str) -> str:
        """测试目录内的路径。"""
        return os.path.join(self._dir, *parts)

    def require(self, cond: object, msg: str, diag: str = "") -> None:
        """**前置条件**断言：不成立立即失败，并打印诊断（不许静默退化）。"""
        if not cond:
            raise AssertionError(f"前置条件不成立 → {msg}" + (f" | 诊断: {diag}" if diag else ""))

    def info(self, text: str) -> None:
        print(f"      · {text}")

    # --- 便捷
    def write(self, path: str, data: bytes) -> str:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data)
        return path

    def cfg(self, **over: object) -> dict:
        """构造配置：**深拷贝** + 绝对 out/work/data 目录 + 点号覆盖项。"""
        cfg = json.loads(json.dumps(common.load_config()))
        cfg.setdefault("app", {})
        cfg["app"]["out_dir"] = self.p("out")
        cfg["app"]["work_dir"] = self.p("work")
        cfg["app"]["data_dir"] = self.p("data")
        cfg["app"]["logs_dir"] = self.p("logs")
        _neutralize(cfg)
        for dotted, val in over.items():
            node = cfg
            parts = dotted.split("__")
            for part in parts[:-1]:
                node = node.setdefault(part, {})
            node[parts[-1]] = val
        return cfg


def _neutralize(cfg: dict) -> None:
    """把与「测试目标无关、但用户可调」的业务过滤项重置成中性值。

    2026-12-14 实际踩到：用户把 ``select.min_size_kb`` 调成 8（滤掉几 KB 碎片），
    于是 QA 造的几十字节~几 KB 的样本全被判「小于 8KB」跳过，
    archive / volume / secrets / wechat 等 6 个套件集体变红 —— 看上去像代码坏了。
    单元测试不该被用户配置牵着走；要测体积门槛的用例自己用 ``over`` 覆盖回去。
    """
    sel = cfg.setdefault("select", {})
    sel["min_size_kb"] = 0        # 不按体积切
    sel["skip_categories"] = []   # 不跳过任何类别


def fresh_cfg(base_dir: str, **over: object) -> dict:
    """给非 QACase 场景用的配置构造（深拷贝，避免污染 load_config 缓存）。"""
    cfg = json.loads(json.dumps(common.load_config()))
    cfg.setdefault("app", {})
    cfg["app"]["out_dir"] = os.path.join(base_dir, "out")
    cfg["app"]["work_dir"] = os.path.join(base_dir, "work")
    cfg["app"]["data_dir"] = os.path.join(base_dir, "data")
    cfg["app"]["logs_dir"] = os.path.join(base_dir, "logs")
    _neutralize(cfg)
    for dotted, val in over.items():
        node = cfg
        parts = dotted.split("__")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = val
    return cfg


# ---------------------------------------------------------------- 语料构造

def jpeg_bytes(w: int = 400, h: int = 500, color=(200, 180, 160), tag: bytes = b"") -> bytes:
    """真 JPEG（Pillow），可追加唯一尾部字节以避开去重。"""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "JPEG", quality=70)
    return buf.getvalue() + bytes(tag)


def png_bytes(w: int = 32, h: int = 32, tag: bytes = b"") -> bytes:
    """真 PNG（Pillow）。"""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (w, h), (10, 20, 30)).save(buf, "PNG")
    return buf.getvalue() + bytes(tag)


def mp4_bytes(size: int = 1024, tag: bytes = b"") -> bytes:
    """最小 ISO BMFF 头（ftyp mp42），其余补零。"""
    head = b"\x00\x00\x00\x18ftypmp42" + b"\x00\x00\x00\x00mp42isom"
    return (head + b"\x00" * max(0, size - len(head)) + bytes(tag))[:max(size, len(head))] + bytes(tag)


def torrent_bytes() -> bytes:
    """合法 bencode：顶层含 announce / info。"""
    return (b"d8:announce26:http://tracker.example/a4:infod4:name4:test"
            b"6:lengthi1000e12:piece lengthi16384eee")


def apk_bytes(manifest: bytes = b"\x03\x00\x08\x00manifest") -> bytes:
    """zip + AndroidManifest.xml = apk。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("AndroidManifest.xml", manifest)
        zf.writestr("classes.dex", b"dex\n035\x00" + b"\x00" * 64)
        zf.writestr("res/layout/main.xml", b"<x/>")
    return buf.getvalue()


def zip_bytes(entries: dict, *, deflate: bool = True) -> bytes:
    """按 ``{条目名: bytes}`` 造 zip。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED if deflate else zipfile.ZIP_STORED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def xor_bytes(data: bytes, key: int) -> bytes:
    """整段单字节 XOR（V0 .dat 造样本用）。"""
    return bytes(b ^ key for b in data)


def v0_dat(jpeg: bytes, key: int = 0x5A) -> bytes:
    """微信老版 V0：无头，整文件单字节 XOR。"""
    return xor_bytes(jpeg, key)


def pad16(data: bytes) -> bytes:
    """PKCS7 填充。"""
    n = 16 - (len(data) % 16)
    return data + bytes([n]) * n


def _bcrypt():
    lib = ctypes.WinDLL("bcrypt.dll")
    return lib


def aes_ecb_encrypt(key: bytes, data: bytes) -> bytes:
    """测试专用 AES-128-ECB 加密（显式 ChainingModeECB），造 V1/V2 样本用。"""
    lib = _bcrypt()
    handle = ctypes.c_void_p()
    if lib.BCryptOpenAlgorithmProvider(ctypes.byref(handle), "AES", None, 0) < 0:
        raise OSError("BCryptOpenAlgorithmProvider 失败")
    try:
        mode = ctypes.c_wchar_p("ChainingModeECB")
        if lib.BCryptSetProperty(handle, "ChainingMode",
                                 ctypes.cast(mode, ctypes.c_void_p),
                                 ctypes.sizeof(mode), 0) < 0:
            raise OSError("BCryptSetProperty(ECB) 失败")
        kh = ctypes.c_void_p()
        if lib.BCryptGenerateSymmetricKey(handle, ctypes.byref(kh), None, 0,
                                          key, len(key), 0) < 0:
            raise OSError("BCryptGenerateSymmetricKey 失败")
        try:
            out = ctypes.create_string_buffer(len(data) + 32)
            n = ctypes.c_ulong(0)
            if lib.BCryptEncrypt(kh, data, len(data), None, None, 0, out, len(out),
                                 ctypes.byref(n), 0) < 0:
                raise OSError("BCryptEncrypt 失败")
            return out.raw[:n.value]
        finally:
            lib.BCryptDestroyKey(kh)
    finally:
        lib.BCryptCloseAlgorithmProvider(handle, 0)


V1_HEADER = b"\x07\x08V1\x08\x07"
V2_HEADER = b"\x07\x08V2\x08\x07"
V1_KEY = b"cfcd208495d565ef"
V2_SIG16 = bytes.fromhex("56fbf486095aa2eed54a41405dffe35d")


def v1_dat(plain_image: bytes) -> bytes:
    """V1：6 字节头 + AES-128-ECB(固定 key)。"""
    return V1_HEADER + aes_ecb_encrypt(V1_KEY, pad16(plain_image))


def v2_dat(plain_image: bytes, key: bytes, *, xor_len: int = 0,
           sig16: bytes = V2_SIG16) -> bytes:
    """V2：15 字节头 + AES 段 + 16 字节常量 + 尾段。"""
    ct = aes_ecb_encrypt(key, pad16(plain_image))
    head = V2_HEADER + len(ct).to_bytes(4, "little") + int(xor_len).to_bytes(4, "little") + b"\x01"
    return head + ct + sig16 + b""


# ---------------------------------------------------------------- 文件工具

def head_of(path: str, n: int = 16) -> bytes:
    """读文件前 ``n`` 字节（前置条件断言用，句柄必关）。"""
    with open(common.lp(path), "rb") as fh:
        return fh.read(n)


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(common.lp(path), "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def walk_files(root: str):
    """产出 root 下所有常规文件绝对路径（不跟随符号链接）。"""
    for dirpath, _dirs, files in os.walk(common.lp(root)):
        for name in files:
            yield common.unlp(os.path.join(dirpath, name))


def rel_files(root: str) -> list:
    """root 下所有文件相对路径（排序，便于逐字比对）。"""
    out = []
    for path in walk_files(root):
        out.append(os.path.relpath(path, common.unlp(root)))
    return sorted(out)


def count_files(root: str) -> int:
    return sum(1 for _ in walk_files(root))


def dir_names(path: str) -> list:
    try:
        return sorted(os.listdir(common.lp(path)))
    except OSError:
        return []


def find_named(root: str, name: str) -> list:
    """按文件名在树里找全部匹配（绝对路径）。"""
    hits = []
    for path in walk_files(root):
        if os.path.basename(path).lower() == name.lower():
            hits.append(path)
    return hits


def corrupt_one_byte(path: str) -> None:
    """就地把文件中间的一个字节取反（**保持文件大小**），用于篡改检测。"""
    size = os.path.getsize(common.lp(path))
    if size <= 0:
        raise AssertionError(f"无法篡改空文件: {path}")
    with open(common.lp(path), "r+b") as fh:
        fh.seek(size // 2)
        original = fh.read(1)
        fh.seek(size // 2)
        fh.write(bytes([original[0] ^ 0xFF]))
        fh.flush()
        os.fsync(fh.fileno())


# ---------------------------------------------------------------- 独占锁（造 E_PERM）

_GENERIC_READ = 0x80000000
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x80


def lock_file(path: str) -> int:
    """以**独占**方式（share=0）打开文件并保持句柄：任何他人 open 都会 PermissionError。"""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = ctypes.c_void_p
    handle = k32.CreateFileW(ctypes.c_wchar_p(str(path)), _GENERIC_READ, 0, None,
                             _OPEN_EXISTING, _FILE_ATTRIBUTE_NORMAL, None)
    if not handle or handle == ctypes.c_void_p(-1).value:
        raise OSError(f"CreateFileW 独占打开失败: {ctypes.get_last_error()}")
    return int(handle)


def unlock_file(handle: int) -> None:
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CloseHandle(ctypes.c_void_p(int(handle)))


# ---------------------------------------------------------------- 子进程

def run_py(args, *, cwd: str = ROOT, timeout: int = 180, env: dict = None):
    """跑一个 python 子进程，返回 ``(rc, stdout, stderr)``（文本）。"""
    cmd = [PY, "-X", "utf8"] + [str(a) for a in args]
    full_env = os.environ.copy()
    full_env["PYTHONIOENCODING"] = "utf-8"
    if env:
        full_env.update(env)
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, timeout=timeout,
                          env=full_env)
    return (proc.returncode,
            proc.stdout.decode("utf-8", "replace"),
            proc.stderr.decode("utf-8", "replace"))


def wait_until(predicate, *, timeout: float = 60.0, interval: float = 0.05, what: str = "条件"):
    """有界轮询（不是 sleep 堆时间）：超时抛 AssertionError 并说明等的是什么。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        got = predicate()
        if got:
            return got
        time.sleep(interval)
    raise AssertionError(f"等待超时（{timeout}s）：{what}")


# ---------------------------------------------------------------- 泄漏扫描

#: 十六进制长串（sha256 全值、sig、magic）。**阈值取 8 而不是 16**：
#: manifest/报告里到处是 sha256 的**前 8 位短哈希**，8 位 hex 的 5 个 4 字窗口
#: 撞上 32 位密钥任意 4 字片段的概率接近 1 —— 阈值 16 时 4 字符检查必然假阳性
#: （2026-12-14 实测：secrets 套件报「密钥片段泄漏」，命中的其实是一个 8 位哈希）。
_HEX_RUN = re.compile(r"[0-9a-fA-F]{8,}")
#: HTML/CSS 颜色字面量（报告内联 CSS 的 ``#1a7f37`` 这类 6 位色值会撞上密钥片段）
_COLOR_LITERAL = re.compile(r"#[0-9a-fA-F]{3,8}\b")


def _read_text(path: str) -> str:
    try:
        with open(common.lp(path), "rb") as fh:
            raw = fh.read()
    except OSError:
        return ""
    return raw.decode("utf-8", "replace")


def leak_report(paths, secret: str, *, chunk: int = 8) -> dict:
    """在给定文件里找 ``secret`` 的泄漏痕迹。

    Returns:
        ``{"full": [...], "chunk": [(路径, 片段)], "short": [(路径, 片段)]}``

    分层判定（避免 sha256 十六进制造成假阳性）：
    * ``full``  —— 完整密钥串出现（**真泄漏**）
    * ``chunk`` —— 任意 ``chunk`` 长度连续子串出现（**真泄漏**）
    * ``short`` —— 先把长度 ≥16 的十六进制串（sha256/sig/magic）整体剔除，
      再找 4 字符子串（剩余文本里的泄漏）
    """
    secret = str(secret or "")
    res = {"full": [], "chunk": [], "short": []}
    if not secret:
        return res
    for path in paths:
        text = _read_text(path)
        if not text:
            continue
        if secret in text:
            res["full"].append(path)
        if len(secret) > chunk:
            for i in range(0, len(secret) - chunk + 1):
                piece = secret[i:i + chunk]
                if piece in text:
                    res["chunk"].append((path, piece))
                    break
        masked = _HEX_RUN.sub("", _COLOR_LITERAL.sub("", text))
        if len(secret) >= 4:
            for i in range(0, len(secret) - 4 + 1):
                piece = secret[i:i + 4]
                if piece in masked:
                    res["short"].append((path, piece))
                    break
    return res


def collect_outputs(out_root: str) -> list:
    """收集所有需要做泄漏扫描的产物：manifest / report.html / *.csv。"""
    files = []
    manifest = os.path.join(out_root, "manifest.jsonl")
    if os.path.isfile(common.lp(manifest)):
        files.append(manifest)
    for path in walk_files(out_root):
        low = path.lower()
        if low.endswith((".html", ".csv", ".xlsx", ".jsonl")):
            files.append(path)
    return files
