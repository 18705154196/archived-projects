# -*- coding: utf-8 -*-
"""core/win_crypto.py —— Windows CNG 加密底座（M8，纯 ctypes，零三方依赖）。

只走系统 DLL（``bcrypt.dll`` / ``crypt32.dll``），**不引入** cryptography / pycryptodome。
对外**只暴露三个函数**：

* :func:`aes_ecb_decrypt`      —— 微信 4.x ``.dat`` 的 AES-128-ECB（15 字节头方案）
* :func:`aes_gcm_decrypt`      —— 浏览器 ``Login Data`` 的 v10 短 payload
* :func:`dpapi_unprotect`      —— Chrome/Edge 的 master key（``DPAPI`` 前缀 blob）

**全部失败路径返回 ``None``，绝不抛异常、绝不返回垃圾明文**（DESIGN §7 风险表）。

实现注意（踩过的坑）：

1. CNG 的 AES 提供者**默认链模式是 CBC**。想真做 ECB 必须显式
   ``BCryptSetProperty(ChainingMode="ChainingModeECB")``——不设的话，
   “加密再解密”自测能过，但解真实 ECB 密文全是乱码。
2. ``BCRYPT_AUTHENTICATE_MODE_INFO`` 结构体字段顺序错一个就是段错误，
   所以这里一字不改地沿用已验证过的布局。
3. GCM 的 tag 校验失败表现为 ``BCryptDecrypt`` 返回非 0 NTSTATUS；这种情况必须
   返回 ``None`` 并让上层标 ``dpapi_failed`` / ``E_CRED_V20``，不许 ``try/except: pass``。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes as wt
from typing import Any, Optional

__all__ = ["aes_ecb_decrypt", "aes_gcm_decrypt", "dpapi_unprotect", "available"]

_bcrypt: Optional[Any] = None
_crypt32: Optional[Any] = None
_kernel32: Optional[Any] = None

NTSTATUS = ctypes.c_long


class _AuthModeInfo(ctypes.Structure):
    """``BCRYPT_AUTHENTICATE_MODE_INFO``（字段顺序不可改）。"""

    _fields_ = [
        ("cbSize", wt.ULONG),
        ("dwInfoVersion", wt.ULONG),
        ("pbNonce", ctypes.c_void_p),
        ("cbNonce", wt.ULONG),
        ("pbAuthData", ctypes.c_void_p),
        ("cbAuthData", wt.ULONG),
        ("pbTag", ctypes.c_void_p),
        ("cbTag", wt.ULONG),
        ("pbMacContext", ctypes.c_void_p),
        ("cbMacContext", wt.ULONG),
        ("cbAAD", wt.ULONG),
        ("cbData", ctypes.c_ulonglong),
        ("dwFlags", wt.ULONG),
    ]


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _load() -> bool:
    """惰性加载 DLL；非 Windows 或缺 DLL 时返回 False（调用方全部降级为 None）。"""
    global _bcrypt, _crypt32, _kernel32
    if _bcrypt is not None and _crypt32 is not None:
        return True
    try:
        _bcrypt = ctypes.WinDLL("bcrypt.dll")
        _crypt32 = ctypes.WinDLL("crypt32.dll", use_last_error=True)
        _kernel32 = ctypes.WinDLL("kernel32.dll")
    except (OSError, AttributeError):
        return False
    return True


def available() -> bool:
    """加密底座是否可用（只在 Windows 上可用）。"""
    return _load()


# ---------------------------------------------------------------- 内部：算法/密钥

def _open_algo(chaining: str = "") -> Any:
    """打开 AES 算法提供者，必要时设置链模式。"""
    assert _bcrypt is not None
    handle = ctypes.c_void_p()
    st = _bcrypt.BCryptOpenAlgorithmProvider(ctypes.byref(handle), "AES", None, 0)
    if st < 0:
        raise OSError(f"BCryptOpenAlgorithmProvider 失败 0x{st & 0xFFFFFFFF:08X}")
    if chaining:
        mode = ctypes.c_wchar_p(chaining)
        st = _bcrypt.BCryptSetProperty(
            handle, "ChainingMode", ctypes.cast(mode, ctypes.c_void_p),
            ctypes.sizeof(mode), 0)
        if st < 0:
            _bcrypt.BCryptCloseAlgorithmProvider(handle, 0)
            raise OSError(f"BCryptSetProperty({chaining}) 失败 0x{st & 0xFFFFFFFF:08X}")
    return handle


def _gen_key(algo: Any, key: bytes) -> Any:
    assert _bcrypt is not None
    kh = ctypes.c_void_p()
    st = _bcrypt.BCryptGenerateSymmetricKey(algo, ctypes.byref(kh), None, 0, key, len(key), 0)
    if st < 0:
        raise OSError(f"BCryptGenerateSymmetricKey 失败 0x{st & 0xFFFFFFFF:08X}")
    return kh


def _close(algo: Any, key_handle: Any) -> None:
    assert _bcrypt is not None
    try:
        if key_handle:
            _bcrypt.BCryptDestroyKey(key_handle)
    except Exception:  # noqa: BLE001
        pass
    try:
        if algo:
            _bcrypt.BCryptCloseAlgorithmProvider(algo, 0)
    except Exception:  # noqa: BLE001
        pass


def _unpad_pkcs7(raw: bytes, block: int = 16) -> bytes:
    """严格 PKCS7 去填充：填充字节必须 1..block 且全部相同，否则原样返回。"""
    if not raw:
        return raw
    pad = raw[-1]
    if pad < 1 or pad > block or pad > len(raw):
        return raw
    if raw[-pad:] != bytes([pad]) * pad:
        return raw
    return raw[:-pad]


def _decrypt_blocks(key: bytes, data: bytes, *, chaining: str, iv: Optional[bytes] = None,
                    unpad: bool = True) -> Optional[bytes]:
    """通用分组解密（内部用；对外不暴露，CBC 走 ``iv`` 参数）。

    Args:
        key: 16/24/32 字节对称密钥。
        data: 密文，长度必须是 16 的整数倍。
        chaining: ``ChainingModeECB`` / ``ChainingModeCBC``。
        iv: CBC 的 16 字节 IV。
        unpad: 是否做严格 PKCS7 去填充。
    """
    if not _load() or not key or not data or len(data) % 16 != 0:
        return None
    algo = None
    kh = None
    try:
        algo = _open_algo(chaining)
        kh = _gen_key(algo, key)
        buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
        iv_buf = None
        iv_ptr = None
        iv_len = 0
        if iv:
            iv_buf = (ctypes.c_ubyte * len(iv)).from_buffer_copy(iv)
            iv_ptr = ctypes.cast(iv_buf, ctypes.c_void_p)
            iv_len = len(iv)
        out = ctypes.create_string_buffer(len(data) + 32)
        written = wt.ULONG(0)
        st = _bcrypt.BCryptDecrypt(kh, ctypes.cast(buf, ctypes.c_void_p), len(data), None,
                                   iv_ptr, iv_len, out, len(out), ctypes.byref(written), 0)
        if st < 0:
            return None
        raw = out.raw[: written.value]
        return _unpad_pkcs7(raw) if unpad else raw
    except (OSError, ValueError):
        return None
    finally:
        _close(algo, kh)


# ---------------------------------------------------------------- 对外 1/3：AES-ECB

def aes_ecb_decrypt(key: bytes, data: bytes, *, unpad: bool = True) -> Optional[bytes]:
    """AES-ECB 解密（微信 4.x ``.dat`` 主用）。

    Args:
        key: 16 字节（AES-128）密钥。其它长度按 24/32 处理。
        data: 密文，长度必须是 16 的整数倍。
        unpad: 是否严格 PKCS7 去填充（默认 True）。

    Returns:
        明文 bytes；任何失败（长度不对/tag 不符/非 Windows）返回 ``None``。
    """
    if not isinstance(data, (bytes, bytearray)) or not data:
        return None
    if len(data) % 16 != 0:
        return None
    return _decrypt_blocks(bytes(key or b""), bytes(data), chaining="ChainingModeECB", unpad=unpad)


def aes_cbc_decrypt(key: bytes, data: bytes, *, iv: bytes, unpad: bool = True) -> Optional[bytes]:
    """AES-CBC 解密（部分 App 的容器用 CBC + 独立 IV）。

    ``unpad=True`` 时做严格 PKCS7 去填充；探测容器结构时应当用 ``unpad=False``，
    否则「填充不合法」会被误当成「key 不对」。
    """
    if not isinstance(data, (bytes, bytearray)) or not data or len(data) % 16 != 0:
        return None
    if not iv or len(iv) != 16:
        return None
    return _decrypt_blocks(bytes(key or b""), bytes(data), chaining="ChainingModeCBC",
                           iv=bytes(iv), unpad=unpad)


# ---------------------------------------------------------------- 对外 2/3：AES-GCM

def aes_gcm_decrypt(key: bytes, nonce: bytes, ct: bytes, tag: bytes,
                    aad: bytes = b"") -> Optional[bytes]:
    """AES-GCM 解密（浏览器 v10 短 payload）。

    GCM 是 AEAD：tag 校验失败**必须**返回 ``None``（不许把垃圾当明文返回）。
    """
    if not _load() or not key or not nonce or not tag:
        return None
    if not isinstance(ct, (bytes, bytearray)):
        return None
    algo = None
    kh = None
    try:
        algo = _open_algo("ChainingModeGCM")
        kh = _gen_key(algo, key)
        nonce_b = bytes(nonce)
        ct_b = bytes(ct)
        tag_b = bytes(tag)
        aad_b = bytes(aad or b"")
        nonce_c = (ctypes.c_ubyte * len(nonce_b)).from_buffer_copy(nonce_b)
        tag_c = (ctypes.c_ubyte * len(tag_b)).from_buffer_copy(tag_b)
        info = _AuthModeInfo()
        info.cbSize = ctypes.sizeof(_AuthModeInfo)
        info.dwInfoVersion = 1
        info.pbNonce = ctypes.cast(nonce_c, ctypes.c_void_p)
        info.cbNonce = len(nonce_b)
        aad_c = None
        if aad_b:
            aad_c = (ctypes.c_ubyte * len(aad_b)).from_buffer_copy(aad_b)
            info.pbAuthData = ctypes.cast(aad_c, ctypes.c_void_p)
            info.cbAuthData = len(aad_b)
        info.pbTag = ctypes.cast(tag_c, ctypes.c_void_p)
        info.cbTag = len(tag_b)
        src = (ctypes.c_ubyte * len(ct_b)).from_buffer_copy(ct_b)
        out = ctypes.create_string_buffer(len(ct_b) + 32)
        written = wt.ULONG(0)
        st = _bcrypt.BCryptDecrypt(kh, ctypes.cast(src, ctypes.c_void_p), len(ct_b),
                                   ctypes.byref(info), None, 0, out, len(out),
                                   ctypes.byref(written), 0)
        if st < 0:
            # 认证失败（tag 不符）——返回 None，不抛异常
            return None
        return out.raw[: written.value]
    except (OSError, ValueError, ctypes.ArgumentError):
        return None
    finally:
        _close(algo, kh)


# ---------------------------------------------------------------- 对外 3/3：DPAPI

def _blob(data: bytes) -> "tuple[_DataBlob, Any]":
    buf = ctypes.create_string_buffer(data, max(1, len(data)))
    blob = _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    return blob, buf


def dpapi_unprotect(blob: bytes) -> Optional[bytes]:
    """``CryptUnprotectData``：解当前用户作用域的 DPAPI blob。

    Chrome/Edge 的 ``Local State`` 里 ``os_crypt.encrypted_key`` 解 base64 后，
    前 5 个字节是 ASCII ``"DPAPI"`` 前缀——本函数会自动剥掉。失败返回 ``None``。
    """
    if not _load() or not blob:
        return None
    raw = bytes(blob)
    if raw[:5] == b"DPAPI":
        raw = raw[5:]
    if not raw:
        return None
    try:
        pin, _pin_buf = _blob(raw)
        pout = _DataBlob()
        ok = _crypt32.CryptUnprotectData(ctypes.byref(pin), None, None, None, None, 0,
                                         ctypes.byref(pout))
        if not ok:
            return None
        try:
            return ctypes.string_at(pout.pbData, pout.cbData)
        finally:
            _kernel32.LocalFree(pout.pbData)
    except (OSError, ctypes.ArgumentError):
        return None


# ---------------------------------------------------------------- 自测（已知向量）

if __name__ == "__main__":  # pragma: no cover
    # NIST SP800-38A AES-128-ECB 第一块已知向量
    k = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
    ct = bytes.fromhex("3ad77bb40d7a3660a89ecaf32466ef97")
    pt = bytes.fromhex("6bc1bee22e409f96e93d7e117393172a")
    got = aes_ecb_decrypt(k, ct, unpad=False)
    print("ECB known-vector", "PASS" if got == pt else "FAIL")

    # CBC 已知向量（内部函数，仅自测用）
    iv = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    ct2 = bytes.fromhex("7649abac8119b246cee98e9b12e9197d")
    pt2 = bytes.fromhex("6bc1bee22e409f96e93d7e117393172a")
    got2 = _decrypt_blocks(k, ct2, chaining="ChainingModeCBC", iv=iv, unpad=False)
    print("CBC known-vector", "PASS" if got2 == pt2 else "FAIL")

    # GCM：tag 故意改一个字节，必须返回 None
    key = bytes(range(32))
    nonce = bytes(range(12))
    tag = bytes(range(16))
    print("GCM bad-tag ->", aes_gcm_decrypt(key, nonce, b"\x00" * 16, tag))
    print("DPAPI empty ->", dpapi_unprotect(b"not-a-blob"))
