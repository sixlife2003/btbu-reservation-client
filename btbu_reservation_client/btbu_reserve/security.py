"""Credential protection using Windows DPAPI and centralized redaction."""
import base64
import ctypes
import os
from typing import Iterable


def mask_secret(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return "未设置"
    return "***" if len(value) < 8 else f"{value[:4]}…{value[-4:]}"


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _libraries():
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt.CryptProtectData.argtypes = [ctypes.POINTER(_Blob), ctypes.c_wchar_p,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(_Blob)]
    crypt.CryptUnprotectData.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(_Blob)]
    crypt.CryptProtectData.restype = crypt.CryptUnprotectData.restype = ctypes.c_int
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    return crypt, kernel


def is_dpapi_available() -> bool:
    if os.name != "nt":
        return False
    try:
        _libraries()
        return True
    except (AttributeError, OSError):
        return False


def _transform(data: bytes, decrypt: bool) -> bytes:
    crypt, kernel = _libraries()
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    source = _Blob(len(data), buffer)
    output = _Blob()
    operation = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    try:
        if not operation(ctypes.byref(source), None, None, None, None, 0x1, ctypes.byref(output)):
            raise ValueError("DPAPI 凭据解密失败" if decrypt else "DPAPI 凭据加密失败")
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        if output.pbData:
            kernel.LocalFree(ctypes.cast(output.pbData, ctypes.c_void_p))


def protect_secret(plain: str) -> str:
    if not plain or plain.startswith("dpapi:") or not is_dpapi_available():
        return plain
    return "dpapi:" + base64.b64encode(_transform(plain.encode("utf-8"), False)).decode("ascii")


def unprotect_secret(stored: str) -> str:
    if not stored.startswith("dpapi:"):
        return stored
    try:
        cipher = base64.b64decode(stored[6:], validate=True)
        if not cipher or not is_dpapi_available():
            raise ValueError("DPAPI 不可用或密文为空")
        return _transform(cipher, True).decode("utf-8")
    except (ValueError, OSError, UnicodeError) as exc:
        raise ValueError("DPAPI 凭据无效或无法在当前账户解密") from exc


def redact_sensitive(text: str, secrets: Iterable[str]) -> str:
    import re
    values = set()
    for secret in secrets:
        if not secret:
            continue
        values.add(str(secret))
        values.add(str(secret).strip())
        match = re.search(r"(?:^|;\s*)ic-cookie=([^;]+)", str(secret), re.I)
        if match:
            values.add(match.group(1).strip())
    values = {v for v in values if len(v) > 4}
    if not values:
        return str(text)
    pattern = "|".join(re.escape(v) for v in sorted(values, key=len, reverse=True))
    # One pass prevents reprocessing masked values containing another secret.
    return re.sub(pattern, lambda match: mask_secret(match.group()), str(text))
