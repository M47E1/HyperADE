"""Opt-in verification using a caller-owned CNG public-key handle."""

import os


def verify_cng(public_key_handle: int, data: bytes, signature: bytes) -> bool:
    """Verify data (or its digest, as required by the key provider).

    The caller imports and owns the BCRYPT_KEY_HANDLE. This is not a fallback
    for RFC 8032 keys and does not assert platform support for Ed25519.
    """
    if os.name != "nt":
        return False
    if (type(public_key_handle) is not int or public_key_handle <= 0
            or not isinstance(data, bytes) or len(data) >= 2**32
            or not isinstance(signature, bytes) or not 0 < len(signature) < 2**32):
        return False
    from ctypes import WinDLL, c_char_p, c_long, c_ulong, c_void_p

    verify = WinDLL("bcrypt").BCryptVerifySignature
    verify.argtypes = (c_void_p, c_void_p, c_char_p, c_ulong, c_char_p, c_ulong, c_ulong)
    verify.restype = c_long
    return verify(public_key_handle, None, data, len(data), signature, len(signature), 0) == 0
